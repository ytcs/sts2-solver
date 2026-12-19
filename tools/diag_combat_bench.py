#!/usr/bin/env python3
"""Forensic combat diagnostic on human_a10_bench.json: Greedy vs FastSearch vs Human winners.

Breaks down win rate, HP lost, potions used, timeouts, step lengths (>128 truncation),
initial win-prob p0 on losses, and worst encounters by Character and Act(1-indexed) x Room.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import sts2  # noqa: E402
from fastsearch import FastSearch  # noqa: E402
from model import C, DEV, EntityTransformer, load as load_combat  # noqa: E402
from ppo import _host_shape_kwargs  # noqa: E402

MAX_POTIONS = C["MAX_POTIONS"]
N_SR = len(sts2.SETUP_RELICS)


def room_type(enc: str) -> str:
    e = str(enc).upper()
    if "_BOSS" in e or e.endswith("BOSS"):
        return "BOSS"
    if "_ELITE" in e or e.endswith("ELITE"):
        return "ELITE"
    return "HALL"


def build_goals(scens, pot_mode="room"):
    n = len(scens)
    hp_knots = np.broadcast_to(H.DEFAULT_HP_KNOTS, (n, H.HP_KNOTS)).copy()
    global_w = np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (n, H.N_GLOBAL_W)).copy()
    pot_keep = np.zeros((n, MAX_POTIONS), np.float32)
    if pot_mode == "room":
        for i, sc in enumerate(scens):
            rt = room_type(sc["encounter"])
            act = int(sc.get("act", 0))
            if rt == "HALL":
                pot_keep[i] = 0.20
            elif rt == "ELITE":
                pot_keep[i] = 0.10
            elif rt == "BOSS" and act < 2:
                pot_keep[i] = 0.04
            else:
                pot_keep[i] = 0.0
                hp_knots[i] = 0.0
                global_w[i] = 0.0
    elif pot_mode == "win":
        hp_knots[:] = 0.0
        global_w[:] = 0.0
    relic_goals = np.zeros((n, N_SR, 2), np.float32)
    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


@torch.no_grad()
def run_greedy(net, scens, goals, seed=42000, max_steps=600, batch=256):
    n = len(scens)
    env = sts2.VecEnv(n, scens, seed=seed, max_steps=max_steps, win=H.WIN, loss=H.LOSS,
                      hp_bonus=H.HP_BONUS, round_robin=True, turn_cap=H.TURN_CAP)
    obs, mask = env.reset()
    is_tx = isinstance(net, EntityTransformer)
    g_t = {k: torch.from_numpy(v).to(DEV) for k, v in goals.items()}
    use_amp = (DEV.type == "cuda")

    p0 = np.empty(n, np.float32)
    for b in range(0, n, batch):
        ob_b = obs[b:b + batch]
        shp = _host_shape_kwargs(ob_b, DEV) if is_tx else {}
        ot = torch.from_numpy(ob_b).to(DEV, non_blocking=True)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
            ol = net.heads_out(ot, goals={k: v[b:b + batch] for k, v in g_t.items()}, **shp)
        p0[b:b + batch] = 1.0 - torch.softmax(ol.float(), 1)[:, 0].cpu().numpy()

    finished = np.zeros(n, bool)
    oc_all = np.zeros(n, np.int8)
    hp_end = np.zeros(n, np.int32)
    steps_all = np.zeros(n, np.int32)
    pots_used = np.zeros(n, np.int32)
    pots_left = np.zeros(n, np.int32)
    step = 0
    while not finished.all() and step < max_steps + 5:
        acts = np.zeros(n, np.int32)
        active = np.flatnonzero(~finished)
        for b in range(0, len(active), batch):
            idx = active[b:b + batch]
            ob_b = obs[idx]
            shp = _host_shape_kwargs(ob_b, DEV) if is_tx else {}
            ot = torch.from_numpy(ob_b).to(DEV, non_blocking=True)
            mt = torch.from_numpy(mask[idx]).to(DEV, non_blocking=True)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                lg = net(ot, mt, value=False, goals={k: v[idx] for k, v in g_t.items()}, **shp)[0]
            acts[idx] = lg.argmax(1).cpu().numpy().astype(np.int32)
        obs, mask, _r, done, info = env.step(acts)
        newly = (~finished) & (done > 0)
        if newly.any():
            ei = env.episode_info()
            er = env.episode_resources()
            eg = env.episode_goals()
            oc = info["outcome"][newly]
            oc_all[newly] = oc
            hp_end[newly] = np.rint(ei["hp_end_abs"][newly]).astype(np.int32)
            steps_all[newly] = ei["length"][newly]
            pots_used[newly] = np.rint(er[newly, 0]).astype(np.int32)
            kept_bits = (eg[newly, 1].astype(np.int64))
            pots_left[newly] = np.array([int(int(x).bit_count()) for x in kept_bits], np.int32)
            finished[newly] = True
        step += 1
    return dict(oc=oc_all, hp_end=hp_end, steps=steps_all, pots_used=pots_used, pots_left=pots_left, p0=p0)


def run_fastsearch(net, scens, goals, seed=42000, K=32, M=3, futures=128, conf_skip=0.96, sh=False, max_steps=600):
    n = len(scens)
    fs = FastSearch(net, M=M, K=K, max_steps=max_steps, cover=True, exact_turn=True, futures=futures,
                    roots=512, conf_skip=conf_skip, sh=sh, amp=(DEV.type == "cuda"), groups=2)
    seeds = np.arange(seed, seed + n, dtype=np.uint64)
    res = fs.run(scens, np.arange(n, dtype=np.uint32), seeds, goals=goals)
    oc = np.rint(res[:, 1]).astype(np.int8)
    won = (oc == 1) | (oc == 5)
    hp_end = np.where(won, np.rint(res[:, 6]).astype(np.int32), 0)
    pots_used = np.rint(fs.details[:, 0]).astype(np.int32) if fs.details.shape[1] > 0 else np.zeros(n, np.int32)
    return dict(oc=oc, hp_end=hp_end, pots_used=pots_used)


def summarize(label, scens, g_res, fs_res=None):
    n = len(scens)
    gw = g_res["oc"] == 1
    gt = g_res["oc"] == 5
    gl = g_res["oc"] == -1
    h_hp = np.array([int((s.get("meta") or {}).get("human_hp_lost", 0)) for s in scens], np.float32)
    h_pt = np.array([int((s.get("meta") or {}).get("human_pots_used", 0)) for s in scens], np.float32)
    g_hp = np.array([max(0, int(s["hp"]) - int(g_res["hp_end"][i])) for i, s in enumerate(scens)], np.float32)

    print(f"\n================ {label} (n={n}) ================")
    print(f"Greedy   : win={100*gw.mean():5.2f}% ({gw.sum()}/{n}) | loss={gl.sum()} timeout={gt.sum()} | "
          f"win_hp_lost={g_hp[gw].mean() if gw.any() else 0:.1f} (human={h_hp[gw].mean() if gw.any() else 0:.1f}) | "
          f"pots={g_res['pots_used'].mean():.2f} (human={h_pt.mean():.2f})")
    if gl.any() or gt.any():
        bad = ~gw
        print(f"Greedy losses/timeouts (n={bad.sum()}): "
              f"avg_steps={g_res['steps'][bad].mean():.1f} (wins={g_res['steps'][gw].mean() if gw.any() else 0:.1f}) | "
              f"steps>128: {int((g_res['steps'][bad] > 128).sum())}/{bad.sum()} | "
              f"died_holding_pot: {int((g_res['pots_left'][bad] > 0).sum())}/{bad.sum()} | "
              f"mean_p0={g_res['p0'][bad].mean():.3f} (p0>0.7: {int((g_res['p0'][bad] > 0.7).sum())}/{bad.sum()})")
    if fs_res is not None:
        fw = fs_res["oc"] == 1
        ft = fs_res["oc"] == 5
        fl = fs_res["oc"] == -1
        f_hp = np.array([max(0, int(s["hp"]) - int(fs_res["hp_end"][i])) for i, s in enumerate(scens)], np.float32)
        both_w = gw & fw
        fs_save = (~gw) & fw
        fs_drop = gw & (~fw)
        print(f"FastSrch : win={100*fw.mean():5.2f}% ({fw.sum()}/{n}) | loss={fl.sum()} timeout={ft.sum()} | "
              f"win_hp_lost={f_hp[fw].mean() if fw.any() else 0:.1f} (human={h_hp[fw].mean() if fw.any() else 0:.1f}) | "
              f"pots={fs_res['pots_used'].mean():.2f} | rescued={fs_save.sum()} dropped={fs_drop.sum()} both={both_w.sum()}")

    print("\n--- By Character ---")
    chars = sorted({s["character"] for s in scens})
    for ch in chars:
        idx = np.array([i for i, s in enumerate(scens) if s["character"] == ch])
        a3b = np.array([i for i in idx if int(scens[i]["act"]) == 2 and room_type(scens[i]["encounter"]) == "BOSS"])
        g_all = 100 * gw[idx].mean()
        g_a3 = 100 * gw[a3b].mean() if len(a3b) else float("nan")
        if fs_res is not None:
            f_all = 100 * (fs_res["oc"][idx] == 1).mean()
            f_a3 = 100 * (fs_res["oc"][a3b] == 1).mean() if len(a3b) else float("nan")
            print(f"  {ch:12s} (n={len(idx):3d}, A3B={len(a3b):2d}): Greedy={g_all:5.1f}% (A3B {g_a3:5.1f}%) | FS={f_all:5.1f}% (A3B {f_a3:5.1f}%)")
        else:
            print(f"  {ch:12s} (n={len(idx):3d}, A3B={len(a3b):2d}): Greedy={g_all:5.1f}% (A3B {g_a3:5.1f}%)")

    print("\n--- By Act (1-indexed) x Room ---")
    for act in (0, 1, 2):
        for rt in ("HALL", "ELITE", "BOSS"):
            idx = np.array([i for i, s in enumerate(scens) if int(s["act"]) == act and room_type(s["encounter"]) == rt])
            if not len(idx):
                continue
            g_w = 100 * gw[idx].mean()
            g_to = int(gt[idx].sum())
            g_pl = int((g_res["pots_left"][idx][~gw[idx]] > 0).sum())
            if fs_res is not None:
                f_w = 100 * (fs_res["oc"][idx] == 1).mean()
                f_to = int((fs_res["oc"][idx] == 5).sum())
                print(f"  Act {act+1} {rt:5s} (n={len(idx):3d}): Greedy={g_w:5.1f}% (to={g_to}, die_w_pot={g_pl}) | FS={f_w:5.1f}% (to={f_to})")
            else:
                print(f"  Act {act+1} {rt:5s} (n={len(idx):3d}): Greedy={g_w:5.1f}% (to={g_to}, die_w_pot={g_pl})")

    print("\n--- Top Lost Encounters ---")
    by_enc = defaultdict(lambda: [0, 0, 0])
    for i, s in enumerate(scens):
        e = s["encounter"]
        by_enc[e][0] += 1
        by_enc[e][1] += int(gw[i])
        if fs_res is not None:
            by_enc[e][2] += int(fs_res["oc"][i] == 1)
    ranked = sorted(by_enc.items(), key=lambda kv: (kv[1][0] - (kv[1][2] if fs_res is not None else kv[1][1]), kv[1][0]), reverse=True)
    for e, (tot, g_ok, f_ok) in ranked[:15]:
        losses = tot - (f_ok if fs_res is not None else g_ok)
        if losses == 0:
            break
        if fs_res is not None:
            print(f"  {e:28s}: Greedy {g_ok:2d}/{tot:2d} ({100*g_ok/tot:5.1f}%) | FS {f_ok:2d}/{tot:2d} ({100*f_ok/tot:5.1f}%)")
        else:
            print(f"  {e:28s}: Greedy {g_ok:2d}/{tot:2d} ({100*g_ok/tot:5.1f}%)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ckpt", required=True)
    ap.add_argument("--scenarios", default="target/codex/human_a10_bench.json")
    ap.add_argument("--pot-mode", choices=["room", "win", "zero"], default="win")
    ap.add_argument("--no-fs", action="store_true")
    ap.add_argument("--K", type=int, default=32)
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--futures", type=int, default=128)
    ap.add_argument("--max-steps", type=int, default=600)
    ap.add_argument("--seed", type=int, default=42000)
    a = ap.parse_args()

    scens = json.load(open(a.scenarios))
    net = load_combat(a.ckpt).to(DEV).eval()
    goals = build_goals(scens, pot_mode=a.pot_mode)

    t0 = time.time()
    g_res = run_greedy(net, scens, goals, seed=a.seed, max_steps=a.max_steps)
    t_g = time.time() - t0
    print(f"Greedy done in {t_g:.1f}s (max_steps={a.max_steps}, pot_mode={a.pot_mode})", flush=True)

    fs_res = None
    if not a.no_fs:
        t1 = time.time()
        fs_res = run_fastsearch(net, scens, goals, seed=a.seed, K=a.K, M=a.M, futures=a.futures, max_steps=a.max_steps)
        print(f"FastSearch (K={a.K}, M={a.M}, fut={a.futures}) done in {time.time() - t1:.1f}s", flush=True)

    summarize(f"{os.path.basename(a.ckpt)} [{a.pot_mode}]", scens, g_res, fs_res)


if __name__ == "__main__":
    main()
