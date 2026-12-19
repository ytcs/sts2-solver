"""Distill a fast `FastRollNet` rollout policy from a teacher `EntityTransformer`.

Usage:
  python -m rl.combat.distill --teacher models/exit_v14.pt --fights target/codex/human_a10_train.json --out models/fast_roll_v14.pt --amp
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np
import torch
import torch.nn.functional as F

import sts2
from rl.common.ckpt import save_ckpt
from rl.common.device import DEV, amp_ctx, configure_cuda
from rl.common.losses import cosine_lr, masked_logp
from . import heads as H
from .eval import eval_greedy, format_report
from .models import C, FastRollNet, SEC, load_combat

POT_K = C["MAX_POTIONS"]


def distill(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    scen = [s for f in a.fights for s in json.load(open(f))]
    teacher = load_combat(a.teacher, DEV).eval()
    student = FastRollNet(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, entity_goals=bool(getattr(teacher, "entity_goals", True))).to(DEV)
    s_args = dict(arch="fast_roll", d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=2, obs_version=4, entity_goals=student.entity_goals)
    opt = torch.optim.AdamW(student.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))

    env = sts2.VecEnv(a.envs, scen, seed=a.seed, max_steps=300, turn_cap=H.TURN_CAP)
    obs_np, mask_np = env.reset()
    goals_np = H.sample_goals(rng, a.envs, sts2.SETUP_RELICS, max_potions=POT_K, mode="mix")
    goals_t = {k: torch.from_numpy(v).to(DEV) for k, v in goals_np.items()}

    for step in range(1, a.steps + 1):
        t0 = time.time()
        e_m, l_m, dec_r = env.shape_meta()
        E_b, L_b = (8 if e_m > 4 else 4), (64 if l_m > 32 else 32)
        shp = dict(E=E_b, L=L_b, has_dec=(len(dec_r) > 0))
        ot = torch.from_numpy(obs_np).to(DEV, non_blocking=True)
        mt = torch.from_numpy(mask_np).to(DEV, non_blocking=True)

        with torch.no_grad(), amp_ctx(use_amp, DEV):
            t_lg = teacher(ot, mt, value=False, goals=goals_t if teacher.entity_goals else None, **shp)[0]
            t_pr = torch.softmax(t_lg.float() / a.temp, dim=-1)
            act = torch.multinomial(t_pr.clamp(min=0), 1).squeeze(1)

        lr = cosine_lr(step - 1, a.steps, a.lr, 0.05)
        for g in opt.param_groups:
            g["lr"] = lr
        with amp_ctx(use_amp, DEV):
            s_lg = student(ot, mt, value=False, goals=goals_t if student.entity_goals else None, **shp)[0]
        s_lp = masked_logp(s_lg, mt)
        loss = -(t_pr * s_lp.clamp(min=-30.0)).sum(1).mean()
        opt.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(student.parameters(), 1.0)
        opt.step()

        obs_np, mask_np, _, done_np, _ = env.step(act.cpu().numpy().astype(np.int32))
        di = np.flatnonzero(done_np > 0)
        if len(di):
            ng = H.sample_goals(rng, len(di), sts2.SETUP_RELICS, max_potions=POT_K, mode="mix")
            for k, v in ng.items():
                goals_np[k][di] = v
                goals_t[k][di] = torch.from_numpy(v).to(DEV, non_blocking=True)

        if step % a.log_every == 0 or step == a.steps:
            agree = float((s_lg.argmax(1) == t_lg.argmax(1)).float().mean().item())
            print(f"step {step}/{a.steps} kl={loss.item():.4f} top1={agree * 100:.1f}% lr={lr:.2e} ({time.time() - t0:.2f}s)", flush=True)

    if a.eval:
        ev_sc = [s for f in a.eval for s in json.load(open(f))][:256]
        t_ev = time.time()
        print("EVAL " + format_report(eval_greedy(student, ev_sc), time.time() - t_ev), flush=True)
    save_ckpt(a.out, student, args=s_args)
    print(f"saved -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", required=True)
    ap.add_argument("--fights", nargs="+", required=True)
    ap.add_argument("--eval", nargs="+", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--envs", type=int, default=256)
    ap.add_argument("--steps", type=int, default=2000)
    ap.add_argument("--log-every", type=int, default=100)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--temp", type=float, default=1.0)
    ap.add_argument("--d", type=int, default=96)
    ap.add_argument("--e", type=int, default=24)
    ap.add_argument("--layers", type=int, default=1)
    ap.add_argument("--nhead", type=int, default=4)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--amp", action="store_true")
    distill(ap.parse_args())


if __name__ == "__main__":
    main()
