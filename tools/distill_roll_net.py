#!/usr/bin/env python3
"""Distill a fast lightweight EntityTransformer rollout policy (`roll_net`) from a teacher combat checkpoint.

Usage:
  python tools/distill_roll_net.py --teacher models/ppo_v115_d192_eg_v8_ema.pt \
      --data target/exit_v8_000.npz --out models/roll_v8_d96_l2.pt --d 96 --layers 2 --epochs 4
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import exit as ex  # noqa: E402
from model import DEV, EntityTransformer, load  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", required=True)
    ap.add_argument("--init", default=None, help="optional previous roll_net checkpoint for fast 1-2 epoch warm-start")
    ap.add_argument("--data", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--d", type=int, default=96)
    ap.add_argument("--e", type=int, default=24)
    ap.add_argument("--layers", type=int, default=2)
    ap.add_argument("--nhead", type=int, default=4)
    ap.add_argument("--ffn-mult", type=int, default=2)
    ap.add_argument("--epochs", type=int, default=4)
    ap.add_argument("--mb", type=int, default=2048)
    ap.add_argument("--chunk", type=int, default=1024)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--temp", type=float, default=1.0)
    ap.add_argument("--holdout", type=float, default=0.05)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()

    t0 = time.time()
    teacher = load(a.teacher).to(DEV).eval()
    for p in teacher.parameters():
        p.requires_grad_(False)
    is_eg = bool(getattr(teacher, "entity_goals", False))
    if a.init:
        student = load(a.init).to(DEV).train()
        a.d, a.e, a.layers = student.d, student.e, student.layers
        a.nhead, a.ffn_mult = student.nhead, student.ffn_mult
    else:
        student = EntityTransformer(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            heads=False, obs=4, entity_goals=is_eg,
        ).to(DEV)
    n_p = sum(p.numel() for p in student.parameters())
    print(f"Distill roll_net: d={a.d} e={a.e} L={a.layers} eg={is_eg} ({n_p:,} params) from {a.teacher}", flush=True)

    data = ex.Data(a.data)
    rng = np.random.default_rng(a.seed)
    idx = rng.permutation(len(data))
    nh = max(1, int(len(idx) * a.holdout))
    ho = [data.index[i] for i in idx[:nh]]
    tr = [data.index[i] for i in idx[nh:]]
    ho_rows = data.rows(ho)
    ho_obs, ho_mask = ho_rows[0], ho_rows[1]

    opt = torch.optim.AdamW(student.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))
    use_amp = (DEV.type == "cuda")

    @torch.no_grad()
    def eval_ho():
        student.eval()
        kl_s, top1_s, tot = 0.0, 0.0, 0
        for s0 in range(0, len(ho_obs), a.mb):
            ob = torch.from_numpy(ho_obs[s0:s0 + a.mb]).to(DEV)
            mk = torch.from_numpy(ho_mask[s0:s0 + a.mb]).to(DEV)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                t_lg = teacher(ob, mk, value=False)[0].float()
                s_lg = student(ob, mk, value=False)[0].float()
            t_p = F.softmax(t_lg / a.temp, dim=-1)
            s_lp = F.log_softmax(s_lg / a.temp, dim=-1)
            t_lp = F.log_softmax(t_lg / a.temp, dim=-1)
            kl = (t_p * (t_lp - s_lp)).sum(-1).mean().item()
            agree = (s_lg.argmax(-1) == t_lg.argmax(-1)).float().mean().item()
            bs = len(ob)
            kl_s += kl * bs
            top1_s += agree * bs
            tot += bs
        return kl_s / max(tot, 1), top1_s / max(tot, 1)

    for ep in range(a.epochs):
        student.train()
        order = rng.permutation(len(tr))
        lr_now = a.lr * max(0.05, 0.5 * (1.0 + np.cos(np.pi * ep / max(a.epochs, 1))))
        for pg in opt.param_groups:
            pg["lr"] = lr_now
        loss_s, nb = 0.0, 0
        for c0 in range(0, len(tr), a.chunk):
            rows = data.rows([tr[i] for i in order[c0:c0 + a.chunk]])
            obs, mask = rows[0], rows[1]
            sh = rng.permutation(len(obs))
            for s0 in range(0, len(obs), a.mb):
                ib = sh[s0:s0 + a.mb]
                ob = torch.from_numpy(obs[ib]).to(DEV, non_blocking=True)
                mk = torch.from_numpy(mask[ib]).to(DEV, non_blocking=True)
                with torch.no_grad(), torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                    t_lg = teacher(ob, mk, value=False)[0].float()
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                    s_lg = student(ob, mk, value=False)[0].float()
                t_p = F.softmax(t_lg / a.temp, dim=-1)
                s_lp = F.log_softmax(s_lg / a.temp, dim=-1)
                t_lp = F.log_softmax(t_lg / a.temp, dim=-1)
                loss = (t_p * (t_lp - s_lp)).sum(-1).mean()
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(student.parameters(), 1.0)
                opt.step()
                loss_s += loss.item()
                nb += 1
        ho_kl, ho_acc = eval_ho()
        print(f"ep {ep + 1}/{a.epochs}: train_kl={loss_s / max(nb, 1):.4f} holdout_kl={ho_kl:.4f} top1_agree={100*ho_acc:.2f}% lr={lr_now:.2e} ({time.time() - t0:.1f}s)", flush=True)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    torch.save({
        "net": {k: v.cpu() for k, v in student.state_dict().items()},
        "args": dict(arch="transformer", d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=False, obs_version=4, entity_goals=is_eg),
        "distill": vars(a),
    }, a.out)
    print(f"Saved distilled roll_net -> {a.out} ({time.time() - t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
