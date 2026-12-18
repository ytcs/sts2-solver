#!/usr/bin/env python3
"""Build a fresh, balanced, high-leverage Combat ExIt & PPO pool across all 6 characters.

Mixes:
  1. Act 2 Glory Bosses (real R5-R8 decks tightened/upgraded + promoted Act 1 decks + fresh Tier-2 synthetic decks)
  2. Act 1 Hive Bosses (real + tightened + synthetic)
  3. Act 0 Bosses (Underdocks + Overgrowth, real + tightened)
  4. Top Elite Killers (real + tightened across all 3 acts)
  5. Fresh diverse curriculum fights (all characters, random relics/potions/setup-relics, disjoint seed from eval.json)

Always validates every scenario with sts2.VecEnv so zero invalid scenarios enter ExIt/PPO.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys
from collections import Counter

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import sts2  # noqa: E402
from gen_curriculum import Curriculum  # noqa: E402
from rl.macro.sim import CARD_META, CHARACTERS  # noqa: E402

UNDERDOCKS_BOSSES = ("LAGAVULIN_MATRIARCH_BOSS", "WATERFALL_GIANT_BOSS", "SOUL_FYSH_BOSS")
OVERGROWTH_BOSSES = ("CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS", "VANTOM_BOSS")
ACT0_BOSSES = UNDERDOCKS_BOSSES + OVERGROWTH_BOSSES
ACT1_BOSSES = ("KNOWLEDGE_DEMON_BOSS", "KAISER_CRAB_BOSS", "THE_INSATIABLE_BOSS")
ACT2_BOSSES = ("AEONGLASS_BOSS", "TEST_SUBJECT_BOSS", "QUEEN_BOSS")
HARD_ELITES = (
    "TERROR_EEL_ELITE", "INFESTED_PRISMS_ELITE", "SOUL_NEXUS_ELITE", "DECIMILLIPEDE_ELITE",
    "PHANTASMAL_GARDENERS_ELITE", "PHROG_PARASITE_ELITE", "BYRDONIS_ELITE",
    "SKULKING_COLONY_ELITE", "BYGONE_EFFIGY_ELITE", "KNIGHTS_ELITE", "MECHA_KNIGHT_ELITE",
)


def _cid(c):
    return c["id"] if isinstance(c, dict) else c


def _upg(c):
    return int(c.get("upgrade", 0)) if isinstance(c, dict) else 0


def tighten(sc: dict, remove_basics: int, add_upgrades: int, hp_floor_frac: float, rng: random.Random, tag: str) -> dict:
    out = copy.deepcopy(sc)
    rem = 0
    kept = []
    for c in out["deck"]:
        cid = _cid(c)
        if rem < remove_basics and cid.startswith(("STRIKE_", "DEFEND_")) and _upg(c) == 0:
            rem += 1
            continue
        kept.append(c)
    up_cands = [
        i for i, c in enumerate(kept)
        if _upg(c) == 0
        and not _cid(c).startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))
        and CARD_META.get(_cid(c), {}).get("max_upgrade", 0) > 0
    ]
    rng.shuffle(up_cands)
    for i in up_cands[:add_upgrades]:
        c = kept[i]
        kept[i] = dict(c, upgrade=1) if isinstance(c, dict) else {"id": c, "upgrade": 1}
    out["deck"] = kept[:56]
    mhp = int(out.get("max_hp", 80))
    out["hp"] = max(int(out.get("hp", mhp)), int(round(hp_floor_frac * mhp)))
    out["name"] = f"{out.get('name', 'sc')}_{tag}"
    return out


def validate_all(scens: list[dict]) -> list[dict]:
    out = []
    for s0 in range(0, len(scens), 512):
        chunk = scens[s0:s0 + 512]
        stack = [chunk]
        while stack:
            g = stack.pop()
            if not g:
                continue
            try:
                sts2.VecEnv(1, g, seed=0)
                out.extend(g)
            except Exception:
                if len(g) > 1:
                    h = len(g) // 2
                    stack.append(g[h:])
                    stack.append(g[:h])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", nargs="*", default=[])
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=901)
    ap.add_argument("--target", type=int, default=4200, help="pre-filter candidate pool size")
    ap.add_argument("--char-boost", default="FOOL:1.25,SILENT:1.2,REGENT:1.15,NECROBINDER:1.1",
                    help="comma list of CHAR:weight to upsample weaker characters")
    a = ap.parse_args()

    rng = random.Random(a.seed)
    boost = {ch: 1.0 for ch in CHARACTERS}
    for tok in a.char_boost.split(","):
        if ":" in tok:
            k, v = tok.split(":", 1)
            if k in boost:
                boost[k] = float(v)

    b0, b1, b2, el = [], [], [], []
    for p in a.real:
        if not os.path.exists(p):
            continue
        for sc in json.load(open(p)):
            enc = sc.get("encounter", "")
            if enc in ACT0_BOSSES:
                b0.append(sc)
            elif enc in ACT1_BOSSES:
                b1.append(sc)
            elif enc in ACT2_BOSSES:
                b2.append(sc)
            elif enc in HARD_ELITES:
                el.append(sc)

    rng.shuffle(b0)
    rng.shuffle(b1)
    rng.shuffle(b2)
    rng.shuffle(el)

    cur = Curriculum(os.path.join(ROOT, "data", "catalog.json"))
    chars_w = list(CHARACTERS)
    w_vec = [boost[c] for c in chars_w]

    pool_a2, pool_a1, pool_a0, pool_el, pool_cur = [], [], [], [], []

    # 1. Act 2 Bosses from real runs (raw + tightened + swapped across all 3 bosses) + promoted Act 1 + synthetic Tier-2
    for idx, sc in enumerate(b2[:220]):
        pool_a2.append(sc)
        pool_a2.append(tighten(sc, 4, 4, 0.90, rng, f"s{a.seed}_t4"))
        t2 = tighten(sc, 6, 6, 0.95, rng, f"s{a.seed}_t6")
        t2["encounter"] = ACT2_BOSSES[(idx + 1) % len(ACT2_BOSSES)]
        pool_a2.append(t2)
    for idx, sc in enumerate(b1[:300]):
        prom = tighten(sc, 5, 6, 0.95, rng, f"s{a.seed}_pa2")
        prom["act"] = 2
        prom["total_floor"] = 50
        prom["max_energy"] = max(4, int(prom.get("max_energy", 3)))
        prom["encounter"] = ACT2_BOSSES[idx % len(ACT2_BOSSES)]
        pool_a2.append(prom)
    # Fresh synthetic Act 2 Bosses across all 6 chars & 3 bosses (stronger 4-energy decks with upgrades/potions/relics)
    for i in range(600):
        ch = rng.choices(chars_w, w_vec)[0]
        sc = cur.scenario(i, f"c2_{a.seed}", "full", 5, character=ch, act=2, encounters=set(ACT2_BOSSES), setup_relic_prob=0.15)
        sc["max_energy"] = max(4, int(sc.get("max_energy", 3)))
        sc["hp"] = max(sc["hp"], int(round(sc["max_hp"] * rng.uniform(0.65, 1.0))))
        pool_a2.append(tighten(sc, 4, 4, 0.70, rng, "syn"))

    # 2. Act 1 Bosses (real + tightened + fresh synthetic)
    for idx, sc in enumerate(b1[:350]):
        pool_a1.append(sc)
        if idx < 220:
            pool_a1.append(tighten(sc, 3, 3, 0.88, rng, f"s{a.seed}_a1t"))
    for i in range(420):
        ch = rng.choices(chars_w, w_vec)[0]
        sc = cur.scenario(i, f"c1_{a.seed}", "full", 5, character=ch, act=1, encounters=set(ACT1_BOSSES), setup_relic_prob=0.15)
        sc["hp"] = max(sc["hp"], int(round(sc["max_hp"] * rng.uniform(0.55, 1.0))))
        pool_a1.append(tighten(sc, 2, 3, 0.60, rng, "syn"))

    # 3. Act 0 Bosses (real Underdocks + Overgrowth + tightened + synthetic)
    for idx, sc in enumerate(b0[:350]):
        pool_a0.append(sc)
        if idx < 180:
            pool_a0.append(tighten(sc, 2, 2, 0.88, rng, f"s{a.seed}_a0t"))
    for i in range(250):
        ch = rng.choices(chars_w, w_vec)[0]
        sc = cur.scenario(i, f"c0_{a.seed}", "full", 4, character=ch, act=0, encounters=set(ACT0_BOSSES), setup_relic_prob=0.15)
        sc["hp"] = max(sc["hp"], int(round(sc["max_hp"] * rng.uniform(0.55, 1.0))))
        pool_a0.append(sc)

    # 4. Hard Elites (real + tightened + synthetic across all 3 acts)
    for idx, sc in enumerate(el[:320]):
        pool_el.append(sc)
        if idx < 140:
            pool_el.append(tighten(sc, 2, 2, 0.85, rng, f"s{a.seed}_elt"))
    for i in range(300):
        ch = rng.choices(chars_w, w_vec)[0]
        sc = cur.scenario(i, f"cel_{a.seed}", "full", 5, character=ch, rooms={"Elite"}, setup_relic_prob=0.20)
        pool_el.append(sc)

    # 5. Diverse full curriculum (disjoint seed from eval.json!) for general combat mastery & setup-relic/potion control
    n_cur = max(400, int(a.target * 0.14))
    for i in range(n_cur):
        ch = rng.choices(chars_w, w_vec)[0]
        sc = cur.scenario(i, f"cgen_{a.seed}", "full", 5, character=ch, setup_relic_prob=0.25)
        pool_cur.append(sc)

    def _take(lst, n):
        rng.shuffle(lst)
        return lst[:n]

    T = a.target
    pool = (
        _take(pool_a2, int(T * 0.36))
        + _take(pool_a1, int(T * 0.24))
        + _take(pool_a0, int(T * 0.13))
        + _take(pool_el, int(T * 0.14))
        + _take(pool_cur, T - int(T * 0.36) - int(T * 0.24) - int(T * 0.13) - int(T * 0.14))
    )
    rng.shuffle(pool)
    pool = validate_all(pool)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(pool, open(a.out, "w"))
    print(f"Built combat pool: {len(pool)} valid scenarios -> {a.out}", flush=True)
    print(f"  by act : {dict(sorted(Counter(s.get('act', 0) for s in pool).items()))}", flush=True)
    print(f"  by char: {dict(sorted(Counter(s.get('character', '?') for s in pool).items()))}", flush=True)
    print(f"  top enc: {Counter(s.get('encounter', '?') for s in pool).most_common(12)}", flush=True)


if __name__ == "__main__":
    main()
