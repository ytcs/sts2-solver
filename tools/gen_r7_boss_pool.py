#!/usr/bin/env python3
"""Build a high-leverage Act 0-2 Boss & Killer ExIt scenario pool for Dyna R7 Combat v8/v8b.

Combines:
  1. Real R5 + R6 Act 0/1/2 Bosses & lethal Elites (TERROR_EEL, INFESTED_PRISMS, etc.)
  2. Tightened/upgraded (`-4 basics`, `+4 upgrades`) copies of real R5+R6 Act 1 & Act 2 Boss decks
     so FastSearch ExIt discovers winning Act 2/3 Boss lines instead of dying 93% of the time on bloated decks.
  3. Balanced synthetic Tier-2 Boss Ladder across all 6 characters x all 12 bosses (with extra weight on
     Act 2 Glory Bosses and Act 0 Underdocks Bosses).
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from rl.macro.sim import CHARACTERS, CARD_META, MacroRunEnv  # noqa: E402

UNDERDOCKS_BOSSES = ("LAGAVULIN_MATRIARCH_BOSS", "WATERFALL_GIANT_BOSS", "SOUL_FYSH_BOSS")
OVERGROWTH_BOSSES = ("CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS", "VANTOM_BOSS")
ACT1_BOSSES = ("KNOWLEDGE_DEMON_BOSS", "KAISER_CRAB_BOSS", "THE_INSATIABLE_BOSS")
ACT2_BOSSES = ("AEONGLASS_BOSS", "TEST_SUBJECT_BOSS", "QUEEN_BOSS")
HARD_ELITES = ("TERROR_EEL_ELITE", "INFESTED_PRISMS_ELITE", "SOUL_NEXUS_ELITE", "DECIMILLIPEDE_ELITE", "PHANTASMAL_GARDENERS_ELITE")


def _cid(c):
    return c["id"] if isinstance(c, dict) else c


def _upg(c):
    return int(c.get("upgrade", 0)) if isinstance(c, dict) else 0


def tighten_scenario(sc: dict, remove_basics: int = 4, add_upgrades: int = 4, hp_floor_frac: float = 0.85,
                     rng: random.Random | None = None, tag: str = "tight") -> dict:
    rng = rng or random.Random(0)
    out = copy.deepcopy(sc)
    deck = list(out["deck"])
    # Remove up to `remove_basics` unupgraded Strike/Defend cards
    rem = 0
    kept = []
    for c in deck:
        cid = _cid(c)
        if rem < remove_basics and cid.startswith(("STRIKE_", "DEFEND_")) and _upg(c) == 0:
            rem += 1
            continue
        kept.append(c)
    # Upgrade up to `add_upgrades` non-basic upgradable cards
    up_cands = [i for i, c in enumerate(kept)
                if _upg(c) == 0 and not _cid(c).startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))
                and CARD_META.get(_cid(c), {}).get("max_upgrade", 0) > 0]
    rng.shuffle(up_cands)
    for i in up_cands[:add_upgrades]:
        c = kept[i]
        if isinstance(c, dict):
            c = dict(c)
            c["upgrade"] = 1
        else:
            c = {"id": c, "upgrade": 1}
        kept[i] = c
    out["deck"] = kept[:56]
    mhp = int(out.get("max_hp", 80))
    out["hp"] = max(int(out.get("hp", mhp)), int(round(hp_floor_frac * mhp)))
    out["name"] = f"{out.get('name', 'sc')}_{tag}"
    return out


def load_real_killers(paths: list[str], rng: random.Random):
    boss_a0, boss_a1, boss_a2, elites = [], [], [], []
    for p in paths:
        if not os.path.exists(p):
            continue
        scens = json.load(open(p))
        for sc in scens:
            enc = sc.get("encounter", "")
            if enc in UNDERDOCKS_BOSSES or enc in OVERGROWTH_BOSSES:
                boss_a0.append(sc)
            elif enc in ACT1_BOSSES:
                boss_a1.append(sc)
            elif enc in ACT2_BOSSES:
                boss_a2.append(sc)
            elif enc in HARD_ELITES:
                elites.append(sc)
    return boss_a0, boss_a1, boss_a2, elites


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", nargs="+", default=[
        "target/dyna/dyna_r5_fs_combats.json",
        "target/dyna/dyna_r6_fs_combats.json",
    ])
    ap.add_argument("--ladder", default="target/dyna/boss_ladder_v7.json", help="optional existing Tier-2 boss ladder JSON")
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=707)
    ap.add_argument("--target", type=int, default=1800)
    a = ap.parse_args()

    rng = random.Random(a.seed)
    b0, b1, b2, el = load_real_killers(a.real, rng)
    pool: list[dict] = []

    # 1. All real Act 2 Bosses (raw + tightened + swapped across all 3 Act 2 Bosses so every deck faces all 3!)
    for idx, sc in enumerate(b2):
        pool.append(sc)
        t1 = tighten_scenario(sc, remove_basics=4, add_upgrades=4, hp_floor_frac=0.90, rng=rng, tag="t4u4")
        pool.append(t1)
        t2 = tighten_scenario(sc, remove_basics=6, add_upgrades=6, hp_floor_frac=0.95, rng=rng, tag="t6u6")
        t2["encounter"] = ACT2_BOSSES[(idx + 1) % len(ACT2_BOSSES)]
        pool.append(t2)
        t3 = tighten_scenario(sc, remove_basics=6, add_upgrades=6, hp_floor_frac=0.95, rng=rng, tag="t6u6b")
        t3["encounter"] = ACT2_BOSSES[(idx + 2) % len(ACT2_BOSSES)]
        pool.append(t3)

    # 2. Real Act 1 Bosses (raw + tightened + promoted to Act 2 Boss with +4 upgrades & +1 energy!)
    rng.shuffle(b1)
    for idx, sc in enumerate(b1):
        pool.append(sc)
        if idx < 120:
            pool.append(tighten_scenario(sc, remove_basics=3, add_upgrades=3, hp_floor_frac=0.88, rng=rng, tag="a1t"))
        if idx < 160:
            # Promote strong Act 1 decks to Act 2 Bosses with extra boss relic energy + upgrades
            prom = tighten_scenario(sc, remove_basics=5, add_upgrades=6, hp_floor_frac=0.95, rng=rng, tag="prom_a2")
            prom["act"] = 2
            prom["total_floor"] = 50
            prom["max_energy"] = max(4, int(prom.get("max_energy", 3)))
            prom["encounter"] = ACT2_BOSSES[idx % len(ACT2_BOSSES)]
            pool.append(prom)

    # 3. Real Act 0 Underdocks Bosses (all!) + sampled Overgrowth Bosses + hard Elites
    ud0 = [sc for sc in b0 if sc["encounter"] in UNDERDOCKS_BOSSES]
    og0 = [sc for sc in b0 if sc["encounter"] in OVERGROWTH_BOSSES]
    rng.shuffle(ud0)
    rng.shuffle(og0)
    rng.shuffle(el)
    pool.extend(ud0[:180])
    # Also tighten a slice of Underdocks Bosses so v8 learns winning Lagavulin/Waterfall/SoulFysh lines
    for sc in ud0[:90]:
        pool.append(tighten_scenario(sc, remove_basics=2, add_upgrades=2, hp_floor_frac=0.90, rng=rng, tag="udt"))
    pool.extend(og0[:80])
    pool.extend(el[:140])

    # 4. Pull Act 1 & Act 2 Bosses from existing deck_pairs_v7 (tier2 & tight) if present
    dp7 = "target/dyna/deck_pairs_v7.json"
    if os.path.exists(dp7):
        dps = json.load(open(dp7))
        dp_good = [sc for sc in dps if sc.get("encounter") in ACT2_BOSSES + ACT1_BOSSES + UNDERDOCKS_BOSSES
                   and any(tag in sc.get("name", "") for tag in ("tier2", "tight", "minus2"))]
        rng.shuffle(dp_good)
        pool.extend(dp_good[:360])

    # 5. Optional boss ladder file
    if a.ladder and os.path.exists(a.ladder):
        lad = json.load(open(a.ladder))
        rng.shuffle(lad)
        pool.extend(lad[:300])

    # Balance & cap to target
    rng.shuffle(pool)
    if len(pool) > a.target:
        # Keep ALL Act 2 Bosses first, then fill with balanced Act 1 / Underdocks / Elites
        p_a2 = [s for s in pool if s["encounter"] in ACT2_BOSSES]
        p_rest = [s for s in pool if s["encounter"] not in ACT2_BOSSES]
        keep_a2 = min(len(p_a2), int(a.target * 0.50))
        pool = p_a2[:keep_a2] + p_rest[:a.target - keep_a2]
        rng.shuffle(pool)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(pool, open(a.out, "w"))
    from collections import Counter
    by_act = Counter(s.get("act", 0) for s in pool)
    by_char = Counter(s.get("character", "?") for s in pool)
    by_enc = Counter(s.get("encounter", "?") for s in pool)
    print(f"Built R7 Boss+Killer pool: {len(pool)} scenarios -> {a.out}", flush=True)
    print(f"  by act : {dict(sorted(by_act.items()))}", flush=True)
    print(f"  by char: {dict(sorted(by_char.items()))}", flush=True)
    print(f"  top enc: {by_enc.most_common(12)}", flush=True)


if __name__ == "__main__":
    main()
