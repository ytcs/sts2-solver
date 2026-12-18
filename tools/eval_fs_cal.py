#!/usr/bin/env python3
"""Evaluate a scenario JSON with FastSearch (cover + exact_turn) and write `<stem>_meta.npz` for `calibrate.py`."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import sts2  # noqa: E402
from fastsearch import FastSearch  # noqa: E402
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.sim import MAX_POTIONS, SETUP_RELICS  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--combat-ckpt", required=True)
    ap.add_argument("--roll-ckpt", default=None, help="optional distilled lightweight rollout net")
    ap.add_argument("--scenarios", required=True)
    ap.add_argument("--K", type=int, default=32)
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--futures", type=int, default=0, help="total futures cap per decision (e.g. 128 -> ~2.5x faster with cover)")
    ap.add_argument("--roots", type=int, default=512)
    ap.add_argument("--conf-skip", type=float, default=0.96, help="skip root search when top-1 policy prob >= conf_skip")
    ap.add_argument("--sh", action="store_true", help="enable 2-stage Sequential Halving CRN racing")
    ap.add_argument("--cover", action="store_true", default=True)
    ap.add_argument("--exact-turn", action="store_true", default=True)
    ap.add_argument("--seed", type=int, default=42000)
    ap.add_argument("--batch", type=int, default=0, help="scenarios per FastSearch run (0 = all in one wave for zero tail drain)")
    a = ap.parse_args()

    scens = json.load(open(a.scenarios))
    n = len(scens)
    net = load_combat(a.combat_ckpt).to(DEV).eval()
    rnet = load_combat(a.roll_ckpt).to(DEV).eval() if a.roll_ckpt else None
    fs = FastSearch(net, roll_net=rnet, M=a.M, K=a.K, cover=a.cover, exact_turn=a.exact_turn, futures=a.futures,
                    roots=a.roots, conf_skip=a.conf_skip, sh=a.sh, amp=(DEV.type == "cuda"), groups=2)

    oc_all = np.zeros(n, np.int8)
    hp_all = np.zeros(n, np.int32)
    seed_all = np.arange(a.seed, a.seed + n, dtype=np.uint64)
    det_all = np.zeros((n, sts2.DETAILS_COLS), np.float32)

    # Default macro goals so `_meta.npz` matches `dyna.py` calibration schema cleanly
    n_sr = len(SETUP_RELICS)
    hp_knots = np.broadcast_to(H.DEFAULT_HP_KNOTS, (n, H.HP_KNOTS)).copy()
    global_w = np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (n, H.N_GLOBAL_W)).copy()
    pot_keep = np.full((n, MAX_POTIONS), 0.04, np.float32)
    relic_goals = np.zeros((n, n_sr, 2), np.float32)

    t0 = time.time()
    step_b = n if a.batch <= 0 else a.batch
    for s0 in range(0, n, step_b):
        sub = scens[s0:s0 + step_b]
        m = len(sub)
        g_sub = dict(
            hp_knots=hp_knots[s0:s0 + m],
            global_w=global_w[s0:s0 + m],
            pot_keep=pot_keep[s0:s0 + m],
            relic_goals=relic_goals[s0:s0 + m],
        )
        res = fs.run(sub, np.arange(m, dtype=np.uint32), seed_all[s0:s0 + m], goals=g_sub)
        oc = np.rint(res[:, 1]).astype(np.int8)
        won = (oc == 1) | (oc == 5)
        hp_end = np.where(won, np.rint(res[:, 6]).astype(np.int32), 0)
        oc_all[s0:s0 + m] = oc
        hp_all[s0:s0 + m] = hp_end
        det_all[s0:s0 + m] = fs.details
        print(f"  [{s0 + m}/{n}] elapsed={time.time() - t0:.1f}s wins={(oc_all[:s0 + m] > 0).sum()}/{s0 + m} ({100 * (oc_all[:s0 + m] > 0).mean():.1f}%)", flush=True)

    stem = a.scenarios[:-5] if a.scenarios.endswith(".json") else a.scenarios
    meta_path = f"{stem}_meta.npz"
    np.savez_compressed(
        meta_path,
        idx=np.arange(n, dtype=np.int32),
        oc=oc_all, hp_end=hp_all, seed=seed_all, details=det_all,
        hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals,
    )
    dt = time.time() - t0
    print(f"Done {n} fights in {dt:.1f}s ({n / max(dt, 1e-6):.2f}/s) -> {meta_path}", flush=True)

    by_v = defaultdict(lambda: [0, 0, []])
    for i, sc in enumerate(scens):
        m = sc.get("meta") or {}
        key = (int(sc.get("act", 0)), str(m.get("variant", m.get("tier", "base"))))
        w = int(oc_all[i] > 0)
        by_v[key][0] += w
        by_v[key][1] += 1
        if w:
            by_v[key][2].append(max(0, int(sc["hp"]) - int(hp_all[i])))
    for (act, v), (w, tot, dmgs) in sorted(by_v.items()):
        print(f"  Act{act} {v:10s}: {w:3d}/{tot:3d} ({100 * w / max(tot, 1):5.1f}%) | win_dmg={np.mean(dmgs) if dmgs else 0:.1f}", flush=True)


if __name__ == "__main__":
    main()
