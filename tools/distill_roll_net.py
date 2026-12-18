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
import heads as H  # noqa: E402
import sts2  # noqa: E402
from model import DEV, EntityTransformer, FastRollNet, load  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", required=True)
    ap.add_argument("--init", default=None, help="optional previous roll_net checkpoint for fast 1-2 epoch warm-start")
    ap.add_argument("--arch", choices=["transformer", "fast_roll"], default="fast_roll")
    ap.add_argument("--data", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--d", type=int, default=96)
    ap.add_argument("--e", type=int, default=24)
    ap.add_argument("--layers", type=int, default=1)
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
        a.arch = "fast_roll" if isinstance(student, FastRollNet) else "transformer"
        a.d, a.e, a.layers = student.d, student.e, student.layers
        a.nhead, a.ffn_mult = student.nhead, student.ffn_mult
    elif a.arch == "fast_roll":
        student = FastRollNet(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            obs=4, entity_goals=is_eg,
        ).to(DEV)
    else:
        student = EntityTransformer(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            heads=False, obs=4, entity_goals=is_eg,
        ).to(DEV)
    n_p = sum(p.numel() for p in student.parameters())
    print(f"Distill roll_net ({a.arch}): d={a.d} e={a.e} L={a.layers} eg={is_eg} ({n_p:,} params) from {a.teacher}", flush=True)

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
    C, SEC = teacher.C, teacher.SEC
    e_off, e_stride, e_max, dec_col = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"], SEC["decision"][0]
    pile_offs = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))

    def _shp(obs_np):
        occ = (obs_np[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5).any(0)
        E_b = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
        L_b = 1
        for po in pile_offs:
            L_b = max(L_b, int((obs_np[:, po:po + 128:2] > 0).sum(1).max()))
        L_b = min(64, max(1, L_b))
        d_rows = np.flatnonzero(obs_np[:, dec_col] > 0.5)
        if len(d_rows) == 0:
            return dict(E=E_b, L=L_b, has_dec=False)
        return dict(E=E_b, L=L_b, rows=torch.from_numpy(d_rows).to(DEV, non_blocking=True))

    # Sample diverse entity goals when distilling entity_goals models so price_enc/pot_keep weights are well-trained!
    ho_goals = H.sample_goals(rng, len(ho_obs), sts2.SETUP_RELICS, max_potions=C["MAX_POTIONS"], mode="mix") if is_eg else None

    # Replay all train rows ONCE and cache teacher top-probs ONCE (eliminates 4x Rust replays + 4x frozen teacher passes!)
    tr_obs_l, tr_mask_l, tr_tp_l = [], [], []
    tr_g_l = {k: [] for k in ("hp_knots", "global_w", "pot_keep", "relic_goals")} if is_eg else None
    with torch.no_grad():
        for c0 in range(0, len(tr), a.chunk):
            rows = data.rows([tr[i] for i in range(c0, min(c0 + a.chunk, len(tr)))])
            if not rows:
                continue
            o_c, m_c = rows[0], rows[1]
            tr_obs_l.append(o_c)
            tr_mask_l.append(m_c)
            g_c = H.sample_goals(rng, len(o_c), sts2.SETUP_RELICS, max_potions=C["MAX_POTIONS"], mode="mix") if is_eg else None
            if is_eg:
                for k in tr_g_l:
                    tr_g_l[k].append(g_c[k])
            tp_c = np.empty((len(o_c), m_c.shape[1]), np.float16)
            for s0 in range(0, len(o_c), a.mb):
                s1 = min(s0 + a.mb, len(o_c))
                ob = torch.from_numpy(o_c[s0:s1]).to(DEV, non_blocking=True)
                mk = torch.from_numpy(m_c[s0:s1]).to(DEV, non_blocking=True)
                gt = ({k: torch.from_numpy(v[s0:s1]).to(DEV, non_blocking=True) for k, v in g_c.items()} if is_eg else None)
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                    t_lg = teacher(ob, mk, value=False, goals=gt, **_shp(o_c[s0:s1]))[0].float()
                tp_c[s0:s1] = F.softmax(t_lg / a.temp, dim=-1).cpu().numpy().astype(np.float16)
            tr_tp_l.append(tp_c)
    tr_obs = np.concatenate(tr_obs_l, axis=0)
    tr_mask = np.concatenate(tr_mask_l, axis=0)
    tr_tp = np.concatenate(tr_tp_l, axis=0)
    tr_goals = {k: np.concatenate(v, axis=0) for k, v in tr_g_l.items()} if is_eg else None
    del tr_obs_l, tr_mask_l, tr_tp_l, tr_g_l
    print(f"Cached {len(tr_obs):,} train rows + teacher targets in {time.time() - t0:.1f}s", flush=True)

    @torch.no_grad()
    def eval_ho():
        student.eval()
        kl_s, top1_s, tot = 0.0, 0.0, 0
        for s0 in range(0, len(ho_obs), a.mb):
            s1 = min(s0 + a.mb, len(ho_obs))
            shp = _shp(ho_obs[s0:s1])
            ob = torch.from_numpy(ho_obs[s0:s1]).to(DEV, non_blocking=True)
            mk = torch.from_numpy(ho_mask[s0:s1]).to(DEV, non_blocking=True)
            gt = ({k: torch.from_numpy(v[s0:s1]).to(DEV, non_blocking=True) for k, v in ho_goals.items()} if is_eg else None)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                t_lg = teacher(ob, mk, value=False, goals=gt, **shp)[0].float()
                s_lg = student(ob, mk, value=False, goals=gt, **shp)[0].float()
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
        lr_now = a.lr * max(0.05, 0.5 * (1.0 + np.cos(np.pi * ep / max(a.epochs, 1))))
        for pg in opt.param_groups:
            pg["lr"] = lr_now
        loss_s, nb = 0.0, 0
        sh = rng.permutation(len(tr_obs))
        for s0 in range(0, len(tr_obs), a.mb):
            ib = sh[s0:s0 + a.mb]
            ob_np = tr_obs[ib]
            shp = _shp(ob_np)
            ob = torch.from_numpy(ob_np).to(DEV, non_blocking=True)
            mk = torch.from_numpy(tr_mask[ib]).to(DEV, non_blocking=True)
            t_p = torch.from_numpy(tr_tp[ib]).to(DEV, non_blocking=True).float()
            gt = ({k: torch.from_numpy(v[ib]).to(DEV, non_blocking=True) for k, v in tr_goals.items()} if is_eg else None)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                s_lg = student(ob, mk, value=False, goals=gt, **shp)[0].float()
            s_lp = F.log_softmax(s_lg / a.temp, dim=-1)
            t_lp = torch.log(t_p.clamp(min=1e-8))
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
        "args": dict(arch=a.arch, d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=False, obs_version=4, entity_goals=is_eg),
        "distill": vars(a),
    }, a.out)
    print(f"Saved distilled roll_net -> {a.out} ({time.time() - t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
