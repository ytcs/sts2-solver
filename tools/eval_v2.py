#!/usr/bin/env python3
"""Comprehensive GPU evaluation suite for Stage 4 EntityTransformer (v1 & v2 entity-attached goals).

Measures:
  1. Full 1,500-fight eval.json (linear, macro, hoard, win_only) + 6-char breakdown + decile calibration bias.
  2. Per-slot potion discrimination (pot_keep = [0.35, 0] vs [0, 0.35]).
  3. Setup-relic stalling separation (sr_hit at bonus=0.0 vs bonus=0.12 across all 11 SETUP_RELICS).
  4. Apples-to-apples 62-fight benchmark (eval[0..63] -gap0, no Dummies) vs Blind PIMC (72.6%) & GeWin (79.0%):
     Pure Greedy, FastSearch M=3 K=8, M=3 K=8+exact, cover K=32+exact.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(ROOT, "rl"))
import sts2  # noqa: E402
import heads as H  # noqa: E402
from model import DEV, EntityTransformer, load  # noqa: E402
from fastsearch import FastSearch  # noqa: E402


def _make_goals(n: int, mode: str = "macro", pot_keep_vec: list[float] | None = None, relic_bonus: float = 0.0) -> dict[str, np.ndarray]:
    R = len(sts2.SETUP_RELICS)
    per = np.array([p for _, p in sts2.SETUP_RELICS], np.int32)
    tgt = np.where(per > 1, per - 1, 0).astype(np.float32)
    hp_knots = np.zeros((n, H.HP_KNOTS), np.float32)
    global_w = np.zeros((n, H.N_GLOBAL_W), np.float32)
    pot_keep = np.zeros((n, 9), np.float32)
    relic_goals = np.zeros((n, R, 2), np.float32)
    relic_goals[:, :, 0] = tgt[None, :]
    relic_goals[:, :, 1] = relic_bonus
    if mode == "linear":
        hp_knots[:] = H.DEFAULT_HP_KNOTS
    elif mode == "macro":
        hp_knots[:] = H.DEFAULT_HP_KNOTS
        global_w[:] = H.DEFAULT_MACRO_GLOBAL_W
        pot_keep[:] = 0.06
    elif mode == "hoard":
        hp_knots[:] = H.DEFAULT_HP_KNOTS
        global_w[:] = H.DEFAULT_MACRO_GLOBAL_W
        pot_keep[:] = 0.35
    elif mode == "win_only":
        hp_knots[:] = 0.01 * H.HP_KNOT_X
    if pot_keep_vec is not None:
        pot_keep[:] = 0.0
        for k, v in enumerate(pot_keep_vec):
            pot_keep[:, k] = v
    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


@torch.no_grad()
def run_greedy(net, scens: list[dict], goals_np: dict[str, np.ndarray], seed: int = 777, batch: int = 512):
    n = len(scens)
    is_eg = isinstance(net, EntityTransformer) and net.entity_goals
    vec = sts2.VecEnv(n, scens, seed=seed, max_steps=300, round_robin=True, turn_cap=H.TURN_CAP)
    obs, mask = vec.reset()
    # Record initial root P(win) prediction for calibration / Brier
    p_win_root = np.zeros(n, np.float32)
    g_t = {k: torch.from_numpy(v).to(DEV) for k, v in goals_np.items()} if is_eg else None
    for b in range(0, n, batch):
        ot = torch.from_numpy(obs[b:b + batch]).to(DEV)
        if is_eg:
            gb = {k: v[b:b + batch] for k, v in g_t.items()}
            ol = net.heads_out_goals(ot, gb)[0]
        else:
            ol = net.heads_out(ot)
        pr = torch.softmax(ol.float(), 1)
        p_win_root[b:b + batch] = (1.0 - pr[:, 0]).cpu().numpy()

    finished = np.zeros(n, bool)
    wins = np.zeros(n, np.float32)
    vals = np.zeros(n, np.float32)
    pots_spent = np.zeros(n, np.float32)
    pots_root_m = np.zeros(n, np.int32)
    pots_kept_m = np.zeros(n, np.int32)
    sr_end = np.full((n, len(sts2.SETUP_RELICS)), -1.0, np.float32)

    for _ in range(305):
        if finished.all():
            break
        acts = np.zeros(n, np.int32)
        active = np.flatnonzero(~finished)
        for b in range(0, len(active), batch):
            idx = active[b:b + batch]
            ot = torch.from_numpy(obs[idx]).to(DEV)
            mt = torch.from_numpy(mask[idx]).to(DEV)
            if is_eg:
                gb = {k: v[idx] for k, v in g_t.items()}
                lg = net(ot, mt, value=False, goals=gb)[0]
            else:
                lg = net(ot, mt, value=False)[0]
            acts[idx] = lg.argmax(1).cpu().numpy().astype(np.int32)
        obs, mask, _, done, info = vec.step(acts)
        newly = (~finished) & (done > 0)
        if newly.any():
            ei = vec.episode_info()
            er = vec.episode_resources()
            eg = vec.episode_goals()
            idx_n = np.flatnonzero(newly)
            oc = info["outcome"][idx_n]
            hp_abs = ei["hp_end_abs"][idx_n]
            mhp = ei["max_hp_end"][idx_n]
            wins[idx_n] = (oc == 1).astype(np.float32)
            pots_spent[idx_n] = er[idx_n, 0]
            pots_root_m[idx_n] = eg[idx_n, 0].astype(np.int32)
            pots_kept_m[idx_n] = eg[idx_n, 1].astype(np.int32)
            sr_end[idx_n] = eg[idx_n, 2:]
            # Exact entity-goal terminal value
            sub_g = {k: v[idx_n] for k, v in goals_np.items()}
            vals[idx_n] = H.terminal_reward_goals(oc, hp_abs, mhp, er[idx_n], eg[idx_n], **sub_g)
            finished[idx_n] = True

    brier = float(np.mean((p_win_root - wins) ** 2))
    # Decile calibration bias
    order = np.argsort(p_win_root)
    dec_bias = []
    for d in range(10):
        sl = order[d * n // 10:(d + 1) * n // 10]
        if len(sl):
            dec_bias.append(abs(float(p_win_root[sl].mean() - wins[sl].mean())))
    return dict(
        win=float(wins.mean()), val=float(vals.mean()), brier=brier,
        dec_mean=float(np.mean(dec_bias)), dec_max=float(np.max(dec_bias)),
        pots=float(pots_spent.mean()), wins=wins, vals=vals,
        pots_root_m=pots_root_m, pots_kept_m=pots_kept_m, sr_end=sr_end,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ckpt")
    ap.add_argument("--eval", default="data/train/eval.json")
    ap.add_argument("--skip-search", action="store_true")
    a = ap.parse_args()

    net = load(a.ckpt).to(DEV).eval()
    scens = json.load(open(a.eval))
    n = len(scens)
    is_eg = isinstance(net, EntityTransformer) and net.entity_goals
    print(f"Loaded {a.ckpt} (entity_goals={is_eg}, params={sum(p.numel() for p in net.parameters()):,}, dev={DEV}) on {n} fights", flush=True)

    # 1. Full 1,500-fight eval across modes
    for mode in ("linear", "macro", "hoard", "win_only"):
        t0 = time.time()
        r = run_greedy(net, scens, _make_goals(n, mode), seed=777)
        print(f"  eval({mode:8s}, {time.time()-t0:4.1f}s): win={r['win']:.3f} val={r['val']:+.3f} brier={r['brier']:.4f} "
              f"dec_bias={r['dec_mean']:.3f}(max {r['dec_max']:.3f}) pots={r['pots']:.2f}", flush=True)
        if mode == "macro":
            by_ch = {}
            for i, s in enumerate(scens):
                by_ch.setdefault(s["character"], []).append(r["wins"][i])
            print("    per-char:", " ".join(f"{k[:3]}={np.mean(v):.3f}" for k, v in sorted(by_ch.items())), flush=True)

    # 2. Per-slot potion discrimination test (fights with >= 2 root potions)
    two_p = [s for s in scens if len(s.get("potions", [])) >= 2]
    if is_eg and two_p:
        r0 = run_greedy(net, two_p, _make_goals(len(two_p), "macro", pot_keep_vec=[0.35, 0.0]), seed=888)
        r1 = run_greedy(net, two_p, _make_goals(len(two_p), "macro", pot_keep_vec=[0.0, 0.35]), seed=888)
        k0_0 = float(((r0["pots_kept_m"] & 1) > 0).mean())
        k1_0 = float(((r0["pots_kept_m"] & 2) > 0).mean())
        k0_1 = float(((r1["pots_kept_m"] & 1) > 0).mean())
        k1_1 = float(((r1["pots_kept_m"] & 2) > 0).mean())
        print(f"  per-slot potion test (n={len(two_p)}): keep[0]=0.35 -> kept(s0={k0_0:.3f}, s1={k1_0:.3f}) | "
              f"keep[1]=0.35 -> kept(s0={k0_1:.3f}, s1={k1_1:.3f}) | sep={(k0_0-k0_1)+(k1_1-k1_0):+.3f}", flush=True)

    # 3. Setup-relic stalling separation test
    sr_names = {sts2.names()["relic"][rid] for rid, _ in sts2.SETUP_RELICS}
    sr_scens = [s for s in scens if any((r if isinstance(r, str) else r["id"]) in sr_names for r in s.get("relics", []))]
    if is_eg and sr_scens:
        per = np.array([p for _, p in sts2.SETUP_RELICS], np.int32)
        tgt = np.where(per > 1, per - 1, 0).astype(np.float32)
        r_lo = run_greedy(net, sr_scens, _make_goals(len(sr_scens), "macro", relic_bonus=0.0), seed=999)
        r_hi = run_greedy(net, sr_scens, _make_goals(len(sr_scens), "macro", relic_bonus=0.12), seed=999)
        def hit_rate(r):
            hits, tot = 0, 0
            for i in range(len(sr_scens)):
                if r["wins"][i] < 0.5:
                    continue
                for ri in range(len(sts2.SETUP_RELICS)):
                    v = r["sr_end"][i, ri]
                    if v >= 0:
                        tot += 1
                        if abs(v - tgt[ri]) < 0.5:
                            hits += 1
            return hits / max(tot, 1), tot
        h0, n0 = hit_rate(r_lo)
        h1, n1 = hit_rate(r_hi)
        print(f"  setup-relic stalling test (n={len(sr_scens)}): bonus=0.0 -> hit={h0:.3f}(n={n0}) | bonus=0.12 -> hit={h1:.3f}(n={n1}) | delta={h1-h0:+.3f}", flush=True)

    # 4. Exact 62-fight apples-to-apples benchmark (eval[0..63] -gap0, no Dummies) vs Blind PIMC 72.6% / GeWin 79.0%
    if not a.skip_search:
        sub62 = []
        for s in scens[:64]:
            if "BATTLEWORN_DUMMY" in s.get("encounter", ""):
                continue
            sc2 = dict(s)
            sc2["seed"] = f"{s['seed']}-gap0"
            sub62.append(sc2)
        print(f"\n=== 62-fight apples-to-apples benchmark (n={len(sub62)}, Blind PIMC=72.6% val=+0.630, GeWin=79.0% val=+0.822) ===", flush=True)
        rg = run_greedy(net, sub62, _make_goals(len(sub62), "macro"), seed=0)
        print(f"  Pure Greedy:        win={rg['win']:.3f} ({int(round(rg['win']*len(sub62)))}/{len(sub62)}) val={rg['val']:+.3f}", flush=True)
        seeds = np.zeros(len(sub62), np.uint64)
        idx = np.arange(len(sub62), dtype=np.uint32)
        for label, kw in [
            ("M=3 K=8", dict(M=3, K=8, cover=False, exact_turn=False)),
            ("M=3 K=8 + exact", dict(M=3, K=8, cover=False, exact_turn=True)),
            ("cover K=32 + exact", dict(M=3, K=32, cover=True, exact_turn=True)),
        ]:
            t0 = time.time()
            fs = FastSearch(net, hp_cap=True, roots=64, groups=1, amp=(DEV.type == "cuda"),
                            pot_cost=0.06, stolen_cost=0.1, gold_cost=0.0005, maxhp_cost=0.008, **kw)
            res = fs.run(sub62, idx, seeds)
            w = (res[:, 1] == 1).astype(np.float32)
            # Compute default macro val (WIN + 0.5*hp_frac - 0.06*pots_spent, loss=-1)
            v_def = np.where(w > 0.5, 1.0 + 0.5 * res[:, 3], -1.0)
            print(f"  {label:18s}: win={w.mean():.3f} ({int(w.sum())}/{len(sub62)}) val_hp={v_def.mean():+.3f} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
