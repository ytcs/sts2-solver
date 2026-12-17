#!/usr/bin/env python3
"""Automated Dyna combat & failure-mode autopsy + hard-fight ExIt pool exporter.

Inspects real-run combats saved by `rl/macro/dyna.py` or `rl/macro/lookahead.py` (`*.json` + `*_meta.npz`),
prints per-character & per-act win rates, unused potions at death, top killer encounters, and optionally
exports all losses + near-miss fights (`hp_end / max_hp < threshold`) for targeted Stage 4 ExIt/PPO.

Usage:
  python tools/run_autopsy.py target/dyna/dyna_r3_fs_combats.json \
      --export-hard target/train/r3_killers.json --near-miss 0.30
"""
from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict

import numpy as np


def _kind(enc: str) -> str:
    if "BOSS" in enc:
        return "boss"
    if "ELITE" in enc:
        return "elite"
    return "hallway"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("combats", nargs="+", help="one or more combat JSON files (with sidecar *_meta.npz)")
    ap.add_argument("--export-hard", default=None, help="save all lost + near-miss combats to JSON for targeted ExIt/PPO")
    ap.add_argument("--near-miss", type=float, default=0.30, help="HP fraction threshold for near-miss wins")
    ap.add_argument("--top", type=int, default=15)
    a = ap.parse_args()

    rows = []
    for path in a.combats:
        scens = json.load(open(path))
        stem = path[:-5] if path.endswith(".json") else path
        mp = f"{stem}_meta.npz"
        if not os.path.exists(mp):
            print(f"[warn] no meta sidecar {mp} (skipping outcomes for {path})")
            continue
        z = np.load(mp)
        idx, oc, hp_end, det = z["idx"], z["oc"], z["hp_end"], z["details"]
        for k in range(len(idx)):
            sc = scens[int(idx[k])]
            rows.append((sc, int(oc[k]), int(hp_end[k]), det[k]))

    if not rows:
        print("No combat rows with _meta.npz found.")
        return

    n = len(rows)
    wins = sum(1 for _, oc, _, _ in rows if oc == 1)
    print(f"=== COMBAT AUTOPSY ({n:,} fights, overall win={wins}/{n} = {100*wins/n:.2f}%) ===")

    # By Act & Room Kind
    print("\nBy Act & Room Kind:")
    by_ak = defaultdict(list)
    for sc, oc, hp_e, _ in rows:
        by_ak[(int(sc["act"]), _kind(sc["encounter"]))].append((oc == 1, sc["hp"], hp_e, sc["max_hp"]))
    for (act, kind), vs in sorted(by_ak.items()):
        wr = np.mean([x[0] for x in vs])
        dmg = np.mean([max(0, x[1] - x[2]) for x in vs if x[0]]) if any(x[0] for x in vs) else 0.0
        print(f"  Act {act} {kind:7s}: n={len(vs):4d}  win={100*wr:5.1f}%  mean_dmg_on_win={dmg:4.1f}")

    # By Character
    print("\nBy Character:")
    by_ch = defaultdict(list)
    for sc, oc, hp_e, _ in rows:
        by_ch[sc["character"]].append((oc == 1, sc["hp"], hp_e, sc["max_hp"], _kind(sc["encounter"])))
    for ch, vs in sorted(by_ch.items()):
        wr = np.mean([x[0] for x in vs])
        b_vs = [x for x in vs if x[4] == "boss"]
        b_wr = np.mean([x[0] for x in b_vs]) if b_vs else 0.0
        print(f"  {ch:12s}: n={len(vs):4d}  all_win={100*wr:5.1f}%  boss_win={100*b_wr:5.1f}% ({sum(x[0] for x in b_vs)}/{len(b_vs)})")

    # Top Killer Encounters + unused potions at death!
    losses = [(sc, det) for sc, oc, _, det in rows if oc == -1]
    kill_ctr = Counter(sc["encounter"] for sc, _ in losses)
    print(f"\nTop {a.top} Killer Encounters (total losses={len(losses)}):")
    for enc, cnt in kill_ctr.most_common(a.top):
        es = [(sc, det) for sc, det in losses if sc["encounter"] == enc]
        m_hp = np.mean([sc["hp"] / max(1, sc["max_hp"]) for sc, _ in es])
        m_dk = np.mean([len(sc["deck"]) for sc, _ in es])
        m_upg = np.mean([sum(isinstance(c, dict) and c.get("upgrade", 0) > 0 for c in sc["deck"]) for sc, _ in es])
        m_pot_in = np.mean([len(sc["potions"]) for sc, _ in es])
        # det[15] is pots_kept_mask -> count bits kept at death!
        m_pot_left = np.mean([bin(int(det[15])).count("1") for _, det in es])
        print(f"  {enc:28s}: {cnt:3d} losses | enter_hp={100*m_hp:4.0f}% deck={m_dk:4.1f} upg={m_upg:3.1f} pots_in={m_pot_in:.1f} pots_unspent={m_pot_left:.1f}")

    if a.export_hard:
        hard = []
        for sc, oc, hp_e, _ in rows:
            if oc == -1 or (oc == 1 and hp_e / max(1, sc["max_hp"]) < a.near_miss):
                hard.append(sc)
        os.makedirs(os.path.dirname(os.path.abspath(a.export_hard)), exist_ok=True)
        json.dump(hard, open(a.export_hard, "w"))
        print(f"\nExported {len(hard):,} hard fights (losses + <{int(100*a.near_miss)}% HP wins) -> {a.export_hard}")


if __name__ == "__main__":
    main()
