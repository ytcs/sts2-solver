#!/usr/bin/env python3
"""Generate authentic macro-built A10 combat scenarios across all 6 characters & Acts 1-3 for Dyna micro training.

Rolls out `MacroNet` inside `MacroRunEnv` (using `PredictorBackend`, with an optional `--p-survive-floor` so runs
regularly sample Act 2 & Act 3 decks, elites, and double bosses even before MacroNet reaches high win rate) and
exports a balanced JSON pool of real macro-built combat scenarios (hallways, elites, bosses).

Usage:
  python tools/gen_macro_combats.py --macro-ckpt models/macro_r1_ema.pt \
      --combat-ckpt models/ppo_v115_d192_eg_v22_ema.pt --n 20000 --out target/train/dyna_macro_r1.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import sts2  # noqa: E402
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.model import encode_run_batch, load_macro, to_device  # noqa: E402
from rl.macro.sim import CHARACTERS, MacroRunEnv, PredictorBackend  # noqa: E402


class DeepExploreBackend:
    """PredictorBackend wrapper that enforces a minimum survival floor during sampling so Act 2/3 decks are well-covered."""

    def __init__(self, inner: PredictorBackend, p_survive_floor: float = 0.0):
        self.inner = inner
        self.p_survive_floor = float(p_survive_floor)

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list=None, rng: np.random.Generator | None = None):
        rng = rng or np.random.default_rng(0)
        hp_before = [e.hp for e in envs]
        max_before = [e.max_hp for e in envs]
        pc_before = [e.pending_combat for e in envs]
        self.inner.resolve_batch(envs, goals_list=goals_list, rng=rng)
        if self.p_survive_floor <= 0.0:
            return
        # If an env died during deep-act exploration sampling, probabilistically revive at modest HP so we also harvest Act 2/3 decks
        for i, e in enumerate(envs):
            if e.done and not e.won and rng.random() < self.p_survive_floor:
                e.done = False
                e.won = False
                e.pending_combat = pc_before[i]
                hp_surv = max(1, int(round(max(0.25 * max_before[i], hp_before[i] * 0.55))))
                e.apply_combat_result(won=True, hp_end=hp_surv, pots_kept_mask=(1 << len(e.potions)) - 1)


@torch.no_grad()
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--macro-ckpt", required=True)
    ap.add_argument("--combat-ckpt", required=True)
    ap.add_argument("--n", type=int, default=20000)
    ap.add_argument("--envs", type=int, default=192)
    ap.add_argument("--temp", type=float, default=0.8, help="sampling temperature on MacroNet policy for deck diversity")
    ap.add_argument("--p-survive-floor", type=float, default=0.75, help="probabilistic survival floor to harvest Act 2/3 decks")
    ap.add_argument("--boss-mult", type=int, default=3, help="extra sampling weight for boss combats")
    ap.add_argument("--elite-mult", type=int, default=2, help="extra sampling weight for elite combats")
    ap.add_argument("--seed", type=int, default=8000)
    ap.add_argument("--out", required=True)
    ap.add_argument("--hard-out", default=None, help="optional path to also save boss+elite subset for ExIt collection")
    a = ap.parse_args()

    mnet = load_macro(a.macro_ckpt, dev=DEV).eval()
    cnet = load_combat(a.combat_ckpt).to(DEV).eval()
    backend = DeepExploreBackend(PredictorBackend(cnet, device=DEV, shuffles=1), p_survive_floor=a.p_survive_floor)

    rng = np.random.default_rng(a.seed)
    envs = [MacroRunEnv(seed=int(rng.integers(0, 1 << 31)), character=CHARACTERS[i % len(CHARACTERS)]) for i in range(a.envs)]
    collected: list[dict] = []
    by_act, by_kind, by_char = Counter(), Counter(), Counter()
    t0 = time.time()

    while len(collected) < a.n:
        b_np = encode_run_batch(envs)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=(DEV.type == "cuda")):
            lg, _ = mnet(to_device(b_np, dev=DEV), policy=True)
        lg_f = lg.float()
        if a.temp > 0:
            probs = torch.softmax(lg_f / a.temp, dim=-1)
            acts = torch.multinomial(probs, 1).squeeze(1).cpu().numpy()
        else:
            acts = lg_f.argmax(1).cpu().numpy()
        c_idx = []
        for i, e in enumerate(envs):
            e.step(int(acts[i]))
            if e.done:
                e.reset(seed=int(rng.integers(0, 1 << 31)), character=CHARACTERS[i % len(CHARACTERS)])
            elif e.stage == "combat":
                c_idx.append(i)
        while c_idx and len(collected) < a.n:
            c_envs = [envs[i] for i in c_idx]
            for e in c_envs:
                pc = e.pending_combat
                if pc and not pc.get("fur_coat"):
                    sc = pc["scenario"]
                    kind = pc["kind"]
                    mult = a.boss_mult if kind == "boss" else (a.elite_mult if kind == "elite" else 1)
                    for m_i in range(mult):
                        if len(collected) >= a.n:
                            break
                        sc_copy = dict(sc)
                        if m_i > 0:
                            sc_copy["seed"] = f"{sc['seed']}-m{m_i}"
                        collected.append(sc_copy)
                        by_act[e.act] += 1
                        by_kind[kind] += 1
                        by_char[e.character] += 1
            backend.resolve_batch(c_envs, rng=rng)
            nxt = []
            for i in c_idx:
                if envs[i].done:
                    envs[i].reset(seed=int(rng.integers(0, 1 << 31)), character=CHARACTERS[i % len(CHARACTERS)])
                elif envs[i].stage == "combat":
                    nxt.append(i)
            c_idx = nxt

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    out_list = collected[:a.n]
    json.dump(out_list, open(a.out, "w"))
    print(f"{len(out_list)} macro combats -> {a.out} ({time.time()-t0:.1f}s) | acts={dict(by_act)} | kinds={dict(by_kind)} | chars={dict(by_char)}", flush=True)
    if a.hard_out:
        hard = [sc for sc in out_list if "BOSS" in sc["encounter"] or "ELITE" in sc["encounter"]]
        os.makedirs(os.path.dirname(os.path.abspath(a.hard_out)), exist_ok=True)
        json.dump(hard, open(a.hard_out, "w"))
        print(f"  + {len(hard)} boss/elite macro combats -> {a.hard_out}", flush=True)


if __name__ == "__main__":
    main()
