"""Unified combat evaluator (greedy StreamingCombatQueue & FastSearch) with per-char, per-kind,
Act 3 Boss, potion-usage, and Brier calibration reporting.

Usage:
  python -m rl.combat.eval --ckpt models/exit_v14.pt --fights target/codex/human_a10_bench.json --mode greedy
  python -m rl.combat.eval --ckpt models/exit_v14.pt --fights target/codex/human_a10_bosses.json --mode search --cover --exact-turn
"""

from __future__ import annotations

import argparse
import collections
import json
import time

import numpy as np
import torch

import sts2
from rl.common.cuda_graph import BucketedGraphRunner
from rl.common.device import DEV, amp_ctx, configure_cuda
from . import heads as H
from .models import C, EntityTransformer, load_combat
from .search import FastSearch


def _kind(enc: str) -> str:
    if "BOSS" in enc:
        return "boss"
    if "ELITE" in enc:
        return "elite"
    return "normal"


def _summarize(scenarios: list[dict], oc: np.ndarray, hp_end: np.ndarray, det: np.ndarray, p0: np.ndarray | None = None) -> dict:
    killed = oc == 1
    timed_out = oc == 5
    won = killed | timed_out  # Battleworn Dummy timeout (oc==5) is a non-lethal survival
    lost = oc == -1
    max_hp = np.array([max(1, int(s.get("max_hp", 80))) for s in scenarios], np.float32)
    pots_init = np.array([sum(1 for p in (s.get("potions") or []) if p) for s in scenarios], np.int32)
    pots_spent = det[:, 0] if det is not None and len(det) == len(oc) else np.zeros(len(oc), np.float32)
    lost_with_pot = int((lost & ((pots_init - np.rint(pots_spent).astype(np.int32)) > 0)).sum())
    lost_had_pot = int((lost & (pots_init > 0)).sum())

    by_char: dict[str, list[float]] = collections.defaultdict(list)
    by_kind: dict[str, list[float]] = collections.defaultdict(list)
    a3_boss: list[float] = []
    for i, s in enumerate(scenarios):
        w = float(won[i])
        by_char[str(s.get("character", "?"))].append(w)
        k = _kind(str(s.get("encounter", "")))
        by_kind[k].append(w)
        if k == "boss" and int(s.get("act", 0)) >= 2:
            a3_boss.append(w)

    out = {
        "n": int(len(oc)),
        "win": float(won.mean()) if len(oc) else 0.0,
        "kill": float(killed.mean()) if len(oc) else 0.0,
        "dummy_to": int(timed_out.sum()),
        "hp_frac_win": float((hp_end[won] / max_hp[won]).mean()) if won.any() else 0.0,
        "pots_spent": float(pots_spent.mean()) if len(oc) else 0.0,
        "lost": int(lost.sum()),
        "lost_with_unused_pot": lost_with_pot,
        "lost_had_pot": lost_had_pot,
        "a3_boss_win": float(np.mean(a3_boss)) if a3_boss else float("nan"),
        "a3_boss_n": len(a3_boss),
        "by_char": {k: (float(np.mean(v)), len(v)) for k, v in sorted(by_char.items())},
        "by_kind": {k: (float(np.mean(v)), len(v)) for k, v in sorted(by_kind.items())},
    }
    if p0 is not None and len(p0) == len(oc):
        out["brier"] = float(np.mean((p0 - won.astype(np.float32)) ** 2))
    return out


@torch.no_grad()
def eval_greedy(
    net,
    scenarios: list[dict],
    seed: int = 9001,
    n_slots: int = 256,
    max_steps: int = 600,
    goals_mode: str = "linear",
    amp: bool = True,
) -> dict:
    """Fast streaming greedy evaluation over `sts2.StreamingCombatQueue` + `BucketedGraphRunner`."""
    was_train = net.training
    net.eval()
    n = len(scenarios)
    is_eg = bool(getattr(net, "entity_goals", False))
    g_np = H.sample_goals(np.random.default_rng(0), n, sts2.SETUP_RELICS, max_potions=C["MAX_POTIONS"], mode=goals_mode) if is_eg else None
    g_t = {k: torch.from_numpy(v).to(DEV) for k, v in g_np.items()} if g_np is not None else None

    q = sts2.StreamingCombatQueue(n_slots=min(n_slots, max(1, n)), max_steps=max_steps, turn_cap=H.TURN_CAP, pin_cuda=(DEV.type == "cuda"))
    seeds = np.array([np.uint64(seed) * np.uint64(1_000_003) + np.uint64(i) for i in range(n)], dtype=np.uint64)
    active, _, E_max, L_max, n_dec = q.enqueue(scenarios, np.arange(n, dtype=np.int32), seeds)

    use_amp = bool(amp and DEV.type == "cuda")
    # Sparse decision-row CUDA graph buffers (cap=16 matches Rust StreamingCombatQueue.dec_rows!)
    DEC_CAP = 16
    s_rows = torch.zeros(DEC_CAP, dtype=torch.long, device=DEV)
    s_rw = torch.zeros(DEC_CAP, dtype=torch.float32, device=DEV)
    s_rows_h = torch.zeros(DEC_CAP, dtype=torch.int64, pin_memory=(DEV.type == "cuda"))
    s_rw_h = torch.zeros(DEC_CAP, dtype=torch.float32, pin_memory=(DEV.type == "cuda"))
    graphs: dict[tuple, BucketedGraphRunner] = {}

    def _get_runner(E_b: int, L_b: int, dec_mode: int) -> BucketedGraphRunner:
        # dec_mode: 0 = no decision rows, 1 = sparse <= 16 decision rows, 2 = full (> 16)
        key = (E_b, L_b, dec_mode)
        r = graphs.get(key)
        if r is None:
            shp = dict(E=E_b, L=L_b, has_dec=False) if dec_mode == 0 else (dict(E=E_b, L=L_b, rows=s_rows, rows_w=s_rw) if dec_mode == 1 else dict(E=E_b, L=L_b, has_dec=True))
            if is_eg:
                def _fn(o, m, hk, gw, pk, rg, _shp=shp):
                    return net(o, m, value=False, goals=dict(hp_knots=hk, global_w=gw, pot_keep=pk, relic_goals=rg), **_shp)[0].argmax(dim=-1).to(torch.int32)
            else:
                def _fn(o, m, _shp=shp):
                    return net(o, m, value=False, **_shp)[0].argmax(dim=-1).to(torch.int32)
            r = BucketedGraphRunner(_fn, buckets=(16, 32, 64, 128, 256, 512), dev=DEV, amp=use_amp, use_graphs=(DEV.type == "cuda"))
            graphs[key] = r
        return r

    oc = np.zeros(n, np.int32)
    hp_end = np.zeros(n, np.float32)
    det = np.zeros((n, sts2.DETAILS_COLS), np.float32)
    p0 = np.full(n, np.nan, np.float32)

    # First-frame win probability for Brier score
    if isinstance(net, EntityTransformer) and net.heads:
        fs = sts2.FightStarts(scenarios)
        obs0, _ = fs.observe(seed)
        for b in range(0, n, 256):
            ot = torch.from_numpy(obs0[b:b + 256]).to(DEV)
            gb = {k: v[b:b + 256] for k, v in g_t.items()} if g_t is not None else None
            with amp_ctx(use_amp, DEV):
                ol = net.heads_out(ot, goals=gb)
            p0[b:b + 256] = 1.0 - torch.softmax(ol.float(), 1)[:, 0].cpu().numpy()

    while active > 0:
        E_b = 8 if E_max > 4 else 4
        L_b = 64 if L_max > 32 else 32
        if n_dec == 0:
            dec_mode = 0
        elif n_dec <= DEC_CAP:
            dec_mode = 1
            s_rows_h.zero_()
            s_rw_h.zero_()
            s_rows_h[:n_dec] = torch.from_numpy(q.dec_rows[:n_dec].astype(np.int64))
            s_rw_h[:n_dec] = 1.0
            s_rows.copy_(s_rows_h, non_blocking=True)
            s_rw.copy_(s_rw_h, non_blocking=True)
        else:
            dec_mode = 2
        ot = (q.obs_t[:active] if q._pinned else torch.from_numpy(q.obs[:active])).to(DEV, non_blocking=True)
        mt = (q.mask_t[:active] if q._pinned else torch.from_numpy(q.mask[:active])).to(DEV, non_blocking=True)
        r = _get_runner(E_b, L_b, dec_mode)
        if is_eg:
            jids_t = torch.from_numpy(q.slot_job[:active].astype(np.int64)).to(DEV, non_blocking=True)
            ins = [ot, mt, g_t["hp_knots"][jids_t], g_t["global_w"][jids_t], g_t["pot_keep"][jids_t], g_t["relic_goals"][jids_t]]
        else:
            ins = [ot, mt]
        acts = r.run((E_b, L_b, dec_mode), ins, active)[0].cpu().numpy()
        active, _, E_max, L_max, n_dec = q.step(acts)
        if q.completed_count() > 0:
            jids, ocs, hps, dts, _, _ = q.drain_done()
            oc[jids] = ocs
            hp_end[jids] = hps
            det[jids] = dts

    if q.completed_count() > 0:
        jids, ocs, hps, dts, _, _ = q.drain_done()
        oc[jids] = ocs
        hp_end[jids] = hps
        det[jids] = dts

    if was_train:
        net.train()
    return _summarize(scenarios, oc, hp_end, det, p0=None if np.isnan(p0).any() else p0)


def eval_search(
    net,
    scenarios: list[dict],
    seed: int = 9001,
    M: int = 3,
    K: int = 8,
    roots: int = 256,
    cover: bool = False,
    futures: int = 0,
    exact_turn: bool = False,
    conf_skip: float = 1.0,
    sh: bool = False,
    force_potions: bool = True,
    leaf_turns: int = 2,
    roll_net=None,
    goals_mode: str = "linear",
    amp: bool = True,
) -> dict:
    n = len(scenarios)
    is_eg = bool(getattr(net, "entity_goals", False))
    goals = H.sample_goals(np.random.default_rng(0), n, sts2.SETUP_RELICS, max_potions=C["MAX_POTIONS"], mode=goals_mode) if is_eg else None
    fs = FastSearch(
        net, roll_net=roll_net, M=M, K=K, roots=min(roots, max(1, n)), amp=amp,
        cover=cover, futures=futures, exact_turn=exact_turn, conf_skip=conf_skip,
        sh=sh, force_potions=force_potions, leaf_turns=leaf_turns,
    )
    js = np.arange(n, dtype=np.uint32)
    jd = np.array([np.uint64(seed) * np.uint64(1_000_003) + np.uint64(i) for i in range(n)], dtype=np.uint64)
    res = fs.run(scenarios, js, jd, goals=goals)
    out = _summarize(scenarios, np.rint(res[:, 1]).astype(np.int32), res[:, 6], fs.details)
    out["stats"] = fs.stats
    return out


def format_report(res: dict, dt: float) -> str:
    chars = " ".join(f"{k[:3]}:{v * 100:.1f}%({n})" for k, (v, n) in res["by_char"].items())
    kinds = " ".join(f"{k}:{v * 100:.1f}%({n})" for k, (v, n) in res["by_kind"].items())
    a3 = f"{res['a3_boss_win'] * 100:.1f}%({res['a3_boss_n']})" if res["a3_boss_n"] else "n/a"
    brier = f" brier={res['brier']:.4f}" if "brier" in res else ""
    return (
        f"n={res['n']} win={res['win'] * 100:.2f}% a3_boss={a3} hp_win={res['hp_frac_win'] * 100:.1f}% "
        f"pots={res['pots_spent']:.2f} lost_unused_pot={res['lost_with_unused_pot']}/{res['lost_had_pot']}{brier} ({dt:.1f}s)\n"
        f"  kinds: {kinds}\n  chars: {chars}"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", required=True)
    ap.add_argument("--roll-ckpt", default=None)
    ap.add_argument("--fights", nargs="+", required=True)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--mode", choices=["greedy", "search"], default="greedy")
    ap.add_argument("--goals-mode", choices=["linear", "macro", "hoard", "boss"], default="linear")
    ap.add_argument("--seed", type=int, default=9001)
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--roots", type=int, default=256)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--futures", type=int, default=0)
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--conf-skip", type=float, default=1.0)
    ap.add_argument("--sh", action="store_true")
    ap.add_argument("--leaf-turns", type=int, default=2)
    ap.add_argument("--force-potions", action=argparse.BooleanOptionalAction, default=True)
    a = ap.parse_args()

    configure_cuda()
    scen = [s for f in a.fights for s in json.load(open(f))]
    if a.limit > 0:
        scen = scen[:a.limit]
    net = load_combat(a.ckpt, DEV)
    roll_net = load_combat(a.roll_ckpt, DEV) if a.roll_ckpt else None
    t0 = time.time()
    if a.mode == "greedy":
        res = eval_greedy(net, scen, seed=a.seed, goals_mode=a.goals_mode)
    else:
        res = eval_search(
            net, scen, seed=a.seed, M=a.M, K=a.K, roots=a.roots, cover=a.cover,
            futures=a.futures, exact_turn=a.exact_turn, conf_skip=a.conf_skip,
            sh=a.sh, force_potions=a.force_potions, leaf_turns=a.leaf_turns, roll_net=roll_net, goals_mode=a.goals_mode,
        )
    print(format_report(res, time.time() - t0), flush=True)


if __name__ == "__main__":
    main()
