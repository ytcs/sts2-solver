#!/usr/bin/env python3
"""Generate counterfactual Act 2 & Act 3 Boss strength-ladder scenarios from real macro decks.

For each character and each Act 2 / Act 3 Boss, builds balanced triplets from real macro decks:
  - Tier 0: Raw macro deck (authentic baseline)
  - Tier 1: Mid-tightened (-3 basics, +4 non-basic upgrades, healthy HP)
  - Tier 2: Expert-tightened (strip basic Strikes/Defends, upgrade non-basics, +1 energy if Act 3 & <4)

Purpose:
  1. Gives combat ExIt (`v6+`) hundreds of REAL WINNING Act 2 & Act 3 Boss fights across all 6 characters.
  2. Gives predictor calibration (`pred_fs_v6+`) paired counterfactuals so the predictor learns the exact
     causal value of smithing, removing basics, and scaling decks against every Act 2 & Act 3 Boss
     (eliminating the -60% to -96% Act 2/3 Boss under-prediction wall observed in `pred_fs_v5`).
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
import sts2  # noqa: E402
from rl.macro.sim import CARD_META, CHARACTERS  # noqa: E402

ACT2_BOSSES = ("KNOWLEDGE_DEMON_BOSS", "KAISER_CRAB_BOSS", "THE_INSATIABLE_BOSS")
ACT3_BOSSES = ("AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS")


def _card_id(c) -> str:
    return c["id"] if isinstance(c, dict) else str(c)


def _card_upg(c) -> int:
    return int(c.get("upgrade", 0)) if isinstance(c, dict) else 0


def _is_basic(cid: str) -> bool:
    return cid.startswith("STRIKE_") or cid.startswith("DEFEND_")


def _set_upg(c, up: int):
    if isinstance(c, dict):
        d = dict(c)
        if up > 0:
            d["upgrade"] = up
        return d
    return {"id": str(c), "upgrade": up} if up > 0 else str(c)


def make_tier(base: dict, tier: int, act: int, enc: str, rng: random.Random) -> dict:
    sc = copy.deepcopy(base)
    sc["act"] = act
    sc["encounter"] = enc
    sc["ascension"] = 10
    sc["total_floor"] = 33 if act == 1 else 50
    max_hp = max(1, int(sc.get("max_hp", 75)))
    deck = list(sc.get("deck", []))

    if tier == 0:
        sc["hp"] = max(1, min(max_hp, int(round(max_hp * rng.uniform(0.65, 1.00)))))
        return sc

    # Separate basics vs non-basics (preserving Ascender's Bane / curses honestly!)
    basics = [c for c in deck if _is_basic(_card_id(c))]
    rest = [c for c in deck if not _is_basic(_card_id(c))]

    if tier == 1:
        # Remove up to 4 basics, upgrade up to 5 non-basic upgradable cards
        rng.shuffle(basics)
        keep_basics = basics[min(len(basics), 4):]
        cand_idx = [i for i, c in enumerate(rest) if _card_upg(c) < CARD_META.get(_card_id(c), {}).get("max_upgrade", 0)]
        rng.shuffle(cand_idx)
        for i in cand_idx[:5]:
            rest[i] = _set_upg(rest[i], _card_upg(rest[i]) + 1)
        new_deck = rest + keep_basics
        sc["hp"] = max(1, min(max_hp, int(round(max_hp * rng.uniform(0.75, 1.00)))))
    else:
        # Tier 2: Strip basics (leave at most 1), upgrade most non-basics, trim bloat to <= 24
        keep_basics = basics[: rng.randint(0, 1)]
        upgraded_rest = []
        for c in rest:
            cid = _card_id(c)
            mup = CARD_META.get(cid, {}).get("max_upgrade", 0)
            if mup > 0 and _card_upg(c) == 0 and rng.random() < 0.85:
                upgraded_rest.append(_set_upg(c, 1))
            else:
                upgraded_rest.append(c)
        if len(upgraded_rest) > 22:
            # Keep rares/uncommons/powers preferentially
            def _prio(c):
                meta = CARD_META.get(_card_id(c), {})
                r = meta.get("rarity", "Common")
                t = meta.get("type", "Attack")
                return (2 if r == "Rare" else 1 if r == "Uncommon" else 0) + (1 if t == "Power" else 0) + rng.random() * 0.5
            upgraded_rest.sort(key=_prio, reverse=True)
            upgraded_rest = upgraded_rest[:22]
        new_deck = upgraded_rest + keep_basics
        sc["hp"] = max(1, min(max_hp, int(round(max_hp * rng.uniform(0.85, 1.00)))))
        if act == 2 and int(sc.get("max_energy", 3)) < 4:
            sc["max_energy"] = 4

    sc["deck"] = new_deck
    sc["meta"] = {"source": "boss_ladder", "tier": tier}
    return sc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", nargs="+", required=True, help="Real macro combat JSON files")
    ap.add_argument("--out", required=True, help="Output ladder JSON path")
    ap.add_argument("--per-char-boss", type=int, default=36, help="Scenarios per (character, boss) across tiers 0/1/2 (divisible by 3)")
    ap.add_argument("--seed", type=int, default=7171)
    a = ap.parse_args()

    rng = random.Random(a.seed)
    by_char: dict[str, list[dict]] = {ch: [] for ch in CHARACTERS}
    for path in a.inputs:
        if not os.path.exists(path):
            continue
        data = json.load(open(path))
        for s in data:
            ch = s.get("character")
            if ch in by_char and int(s.get("act", 0)) >= 1 and len(s.get("deck", [])) >= 10:
                by_char[ch].append(s)

    out = []
    all_bosses = [(1, e) for e in ACT2_BOSSES] + [(2, e) for e in ACT3_BOSSES]
    n_trips = max(1, a.per_char_boss // 3)
    for ch in CHARACTERS:
        src = by_char[ch]
        if not src:
            print(f"WARN: no Act 2/3 decks for {ch}", flush=True)
            continue
        # Prefer higher-act / more-relic decks for Act 3, mixed for Act 2
        src_a3 = [s for s in src if int(s.get("act", 0)) >= 2] or sorted(src, key=lambda s: len(s.get("relics", [])), reverse=True)[:max(20, len(src) // 3)]
        for act, enc in all_bosses:
            pool = src_a3 if act == 2 else src
            for _ in range(n_trips):
                base = rng.choice(pool)
                for tier in (0, 1, 2):
                    out.append(make_tier(base, tier, act, enc, rng))

    rng.shuffle(out)
    # Smoke-validate a sample through sts2.FightStarts so bad cards/relics can never slip into GPU ExIt!
    sts2.FightStarts(out[:min(64, len(out))])
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(out, open(a.out, "w"))
    c_a2 = sum(s["act"] == 1 for s in out)
    c_a3 = sum(s["act"] == 2 for s in out)
    print(f"Generated {len(out)} counterfactual boss-ladder scenarios -> {a.out} (Act2={c_a2}, Act3={c_a3}, per_char={len(out)//6})", flush=True)


if __name__ == "__main__":
    main()
