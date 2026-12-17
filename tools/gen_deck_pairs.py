#!/usr/bin/env python3
"""Generate paired counterfactual deck-tightening & bloat Boss/Elite scenarios from real macro runs.

For each sampled real macro Boss fight across all 6 characters and Acts 0/1/2, emits 5 matched variants:
  0. raw    : authentic macro deck
  1. minus2 : -2 basic Strikes/Defends (fine-grained shop removal gradient)
  2. tight  : -4 basics + 4 non-basic upgrades (strong mid/late deck)
  3. bloat  : +6 junk basics/commons OR Reflections duplicate_all + BAD_LUCK (explicitly penalizes deck bloat!)
  4. tier2  : 0-1 basics, 85% non-basic upgrades, <=22 cards, 4E in Act 2 (high-win ceiling)

Evaluated with real FastSearch (`rl/macro/eval_scenarios_fs.py` or `calibrate.py`), these matched counterfactuals
teach `EntityTransformer` (with `pile_mean_enc`) the exact causal sign of basic removal, smithing, skipping junk,
and avoiding deck duplication across all 6 characters and all 12 A10 bosses.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys
from collections import defaultdict

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from rl.macro.sim import CARD_META, CHARACTERS  # noqa: E402

ACT_BOSSES = {
    0: ("VANTOM_BOSS", "WATERFALL_GIANT_BOSS", "LAGAVULIN_MATRIARCH_BOSS", "SOUL_FYSH_BOSS", "CEREMONIAL_BEAST_BOSS", "THE_KIN_BOSS"),
    1: ("KNOWLEDGE_DEMON_BOSS", "KAISER_CRAB_BOSS", "THE_INSATIABLE_BOSS"),
    2: ("AEONGLASS_BOSS", "QUEEN_BOSS", "TEST_SUBJECT_BOSS"),
}


def _cid(c) -> str:
    return c["id"] if isinstance(c, dict) else str(c)


def _upg(c) -> int:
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


def make_variants(base: dict, rng: random.Random) -> list[dict]:
    act = int(base["act"])
    ch = base["character"]
    max_hp = max(1, int(base.get("max_hp", 75)))
    hp_common = max(1, min(max_hp, int(round(max_hp * rng.uniform(0.75, 0.98)))))
    b0 = copy.deepcopy(base)
    b0["ascension"] = 10
    b0["hp"] = hp_common
    b0["deck"] = list(b0["deck"])[:56]
    b0["meta"] = {"source": "deck_pairs", "variant": "raw"}

    deck = list(b0["deck"])
    basics = [c for c in deck if _is_basic(_cid(c))]
    rest = [c for c in deck if not _is_basic(_cid(c))]

    # 1. minus2: remove up to 2 basics
    v1 = copy.deepcopy(b0)
    b_shuf = list(basics)
    rng.shuffle(b_shuf)
    v1["deck"] = (rest + b_shuf[min(len(b_shuf), 2):])[:56]
    v1["meta"] = {"source": "deck_pairs", "variant": "minus2"}

    # 2. tight: remove up to 4 basics + upgrade up to 4 non-basics
    v2 = copy.deepcopy(b0)
    b_shuf2 = list(basics)
    rng.shuffle(b_shuf2)
    r2 = list(rest)
    cand = [i for i, c in enumerate(r2) if _upg(c) < CARD_META.get(_cid(c), {}).get("max_upgrade", 0)]
    rng.shuffle(cand)
    for i in cand[:4]:
        r2[i] = _set_upg(r2[i], _upg(r2[i]) + 1)
    v2["deck"] = (r2 + b_shuf2[min(len(b_shuf2), 4):])[:56]
    v2["meta"] = {"source": "deck_pairs", "variant": "tight"}

    # 3. bloat: 50% Reflections duplicate_all + BAD_LUCK, 50% +6 starter Strike/Defends
    v3 = copy.deepcopy(b0)
    if rng.random() < 0.50:
        v3["deck"] = (deck + deck + ["BAD_LUCK"])[:56]
        v3["meta"] = {"source": "deck_pairs", "variant": "dup_all"}
    else:
        junk = [f"STRIKE_{ch}", f"DEFEND_{ch}"] * 3
        v3["deck"] = (deck + junk)[:56]
        v3["meta"] = {"source": "deck_pairs", "variant": "junk6"}

    # 4. tier2: strip basics (<=1 left), upgrade ~85% of non-basics, trim <=22, 4E in Act 2
    v4 = copy.deepcopy(b0)
    r4 = []
    for c in rest:
        cid = _cid(c)
        mup = CARD_META.get(cid, {}).get("max_upgrade", 0)
        if mup > 0 and _upg(c) == 0 and rng.random() < 0.85:
            r4.append(_set_upg(c, 1))
        else:
            r4.append(c)
    if len(r4) > 21:
        def _prio(c):
            m = CARD_META.get(_cid(c), {})
            return (2 if m.get("rarity") == "Rare" else 1 if m.get("rarity") == "Uncommon" else 0) + (1 if m.get("type") == "Power" else 0) + rng.random() * 0.4
        r4.sort(key=_prio, reverse=True)
        r4 = r4[:21]
    v4["deck"] = (r4 + basics[:rng.randint(0, 1)])[:56]
    if act == 2 and int(v4.get("max_energy", 3)) < 4:
        v4["max_energy"] = 4
    v4["meta"] = {"source": "deck_pairs", "variant": "tier2"}

    return [b0, v1, v2, v3, v4]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--per-char-act", type=int, default=14, help="Base fights per (char, act) x 5 variants")
    ap.add_argument("--seed", type=int, default=8181)
    a = ap.parse_args()

    rng = random.Random(a.seed)
    pools: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for p in a.inputs:
        for sc in json.load(open(p)):
            if sc.get("encounter", "").endswith("_BOSS") and sc.get("character") in CHARACTERS:
                pools[(sc["character"], int(sc["act"]))].append(sc)
    # Fallback: if any (char, 2) pool is small, also allow Act 1 boss decks promoted to Act 2 bosses
    for ch in CHARACTERS:
        if len(pools[(ch, 2)]) < a.per_char_act and pools[(ch, 1)]:
            for sc in pools[(ch, 1)]:
                c = copy.deepcopy(sc)
                c["act"] = 2
                c["total_floor"] = 50
                c["encounter"] = rng.choice(ACT_BOSSES[2])
                pools[(ch, 2)].append(c)

    out = []
    for ch in CHARACTERS:
        for act in (0, 1, 2):
            src = list(pools[(ch, act)])
            if not src:
                continue
            rng.shuffle(src)
            for k in range(a.per_char_act):
                base = copy.deepcopy(src[k % len(src)])
                base["encounter"] = ACT_BOSSES[act][k % len(ACT_BOSSES[act])]
                out.extend(make_variants(base, rng))

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    json.dump(out, open(a.out, "w"))
    print(f"Generated {len(out)} counterfactual deck-pair scenarios -> {a.out}")


if __name__ == "__main__":
    main()
