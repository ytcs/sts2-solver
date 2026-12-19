#!/usr/bin/env python3
"""AlphaGo-style Human A10 Macro Behavior Cloning (`MacroNet` warm-start) from solo Spire Codex v0.115.0 replays.

Reconstructs the exact visible `MacroRunEnv` state at every real solo human A10 winning decision across:
  - MAP (multi-path routing: Elite / Rest / Shop / Event / Monster, with exact Act DAG for Map GNN)
  - CARD_REWARD (card draft vs SKIP)
  - REST (HEAL vs SMITH(exact card) vs special rest options)
  - SHOP (BUY CARD / RELIC / POTION / REMOVE / LEAVE)
  - DECK_PICK (card removal & upgrade selection)
  - ANCIENT (Ancient relic selection)

Zero hidden information: uses strictly what the human saw on screen, encoded via `encode_run_batch([env])`.

Usage:
  python tools/train_macro_bc.py extract --raw-dir target/codex/raw --out target/codex/human_macro_bc.npz
  python tools/train_macro_bc.py train --data target/codex/human_macro_bc.npz --init models/macro_v3_r8_ema.pt --out models/macro_v3_bc.pt
"""
from __future__ import annotations

import argparse
import copy
import glob
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import Counter

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))

import sts2  # noqa: E402
from rl.macro.sim import (  # noqa: E402
    ACT_IDX,
    ACT_NAMES,
    CARD_ID,
    CARD_META,
    CHARACTERS,
    ENC_ID,
    ENCH_ID,
    EVENT_BY_ID,
    MAX_MAP_ROWS,
    MAX_OPTIONS,
    MAP_COLS,
    POTION_ID,
    RELIC_ID,
    ROOM_IDX,
    SCREENS,
    DeckCard,
    MacroRunEnv,
    RunOption,
    _finalize_map,
)
from rl.macro.model import GLOBAL_DIM, encode_run_batch  # noqa: E402
import fuzz_gen_mix as fg  # noqa: E402

ACT_UP_TO_NAME = {k.upper(): k for k in ACT_NAMES}
EVENT_UP_TO_ID = {re.sub(r"[^A-Z0-9]", "", k.upper()): k for k in EVENT_BY_ID}

KIND_TO_RT = {
    "monster": "M",
    "elite": "E",
    "restsite": "R",
    "shop": "S",
    "event": "?",
    "unknown": "?",
    "treasure": "T",
    "ancient": "A",
    "boss": "B",
}


def _parse_coord(s: str) -> tuple[int, int] | None:
    if not s or "," not in s:
        return None
    try:
        x, y = s.split(",", 1)
        return int(y), int(x)  # (row, col)
    except ValueError:
        return None


def _build_map_from_event(ev: dict) -> dict | None:
    nodes = ev.get("nodes") or []
    if not nodes:
        return None
    boss_rc = _parse_coord(ev.get("boss_coord", ""))
    max_r = 0
    raw_nodes: dict[tuple[int, int], tuple[str, list[tuple[int, int]]]] = {}
    for nd in nodes:
        rc = _parse_coord(nd.get("coord", ""))
        if rc is None:
            continue
        r, c = rc
        if boss_rc and rc == boss_rc:
            continue
        if not (0 <= r < MAX_MAP_ROWS and 0 <= c < MAP_COLS):
            continue
        rt = KIND_TO_RT.get(str(nd.get("kind", "monster")).lower(), "M")
        kids = []
        for kc in nd.get("children") or []:
            krc = _parse_coord(kc)
            if krc and krc != boss_rc and krc[0] == r + 1 and 0 <= krc[1] < MAP_COLS:
                kids.append(krc)
        raw_nodes[(r, c)] = (rt, kids)
        max_r = max(max_r, r)

    rows = max_r + 1
    if rows < 2 or rows > MAX_MAP_ROWS:
        return None
    edges: list[dict[int, set[int]]] = [{} for _ in range(rows)]
    active: list[set[int]] = [set() for _ in range(rows)]
    rtype: dict[tuple[int, int], str] = {}

    # Row 0 Ancient start node
    anc_rc = _parse_coord(ev.get("ancient_coord", "3,0")) or (0, 3)
    ar, ac = anc_rc
    if ar == 0 and 0 <= ac < MAP_COLS:
        active[0].add(ac)
        rtype[(0, ac)] = "A"
        edges[0][ac] = set()

    for (r, c), (rt, kids) in raw_nodes.items():
        if r >= rows:
            continue
        active[r].add(c)
        rtype[(r, c)] = rt
        edges[r].setdefault(c, set())
        for kr, kc in kids:
            if kr < rows and (kr, kc) in raw_nodes:
                edges[r][c].add(kc)

    # Connect row 0 ancient node to all row-1 active nodes if empty
    if active[0] and not any(edges[0].values()) and rows > 1:
        for ac0 in active[0]:
            edges[0][ac0] = set(active[1])

    for r in range(rows):
        for c in active[r]:
            edges[r].setdefault(c, set())

    return _finalize_map(rows, edges, active, rtype)


def _deck_from_cards(cards: list[dict], known_cards: set[str], known_enchants: set[str]) -> list[DeckCard]:
    out = []
    for c in cards:
        cid = c.get("id", "")
        if cid not in known_cards:
            continue
        up = int(c.get("up", 0) or 0)
        ench = c.get("enchantment")
        if ench not in known_enchants:
            ench = None
        ea = int(c.get("amount", 1) or 1) if ench else 0
        out.append(DeckCard(cid=cid, upgrade=up, enchant=ench, enchant_amt=ea))
    return out


def extract_run(raw_path: str, known_cards: set[str], known_relics: set[str],
                known_potions: set[str], known_enchants: set[str],
                collect_micro: bool = False) -> tuple[str, list[tuple[dict, int, str, tuple | None]], list[dict]]:
    try:
        lines = [json.loads(l) for l in open(raw_path, "r", encoding="utf-8", errors="ignore") if l.strip()]
    except Exception:
        return "", [], []
    if not lines:
        return "", [], []
    hdr = next((x for x in lines if x.get("t") == "header"), None)
    if not hdr:
        return "", [], []
    if hdr.get("game_mode") != "standard" or hdr.get("modifiers"):
        return "", [], []
    if int(hdr.get("player_count", 1) or 1) != 1:
        return "", [], []
    if any(m.get("affects_gameplay") for m in hdr.get("mods") or []):
        return "", [], []
    ch = hdr.get("character", "")
    if ch not in fg.STARTERS:
        return "", [], []

    run_hash = os.path.splitext(os.path.basename(raw_path))[0]
    env = MacroRunEnv(seed=1)
    env.reset(character=ch, seed=1)
    _, starter_relic, hp0, base_energy, base_orbs = fg.STARTERS[ch]
    env.max_hp = int(hdr.get("starting_max_hp", hp0))
    env.hp = env.max_hp
    env.gold = 99
    env.max_energy = base_energy
    env.base_orb_slots = base_orbs
    env.relics = [starter_relic] if starter_relic in known_relics else []
    env.relic_props = {}
    env.potions = []
    env.max_potion_slots = 2
    env.removals = 0
    env.act = 0
    env.floor = 0
    env.bosses = ["WATERFALL_GIANT_BOSS"]
    env.boss_phase = 0

    # Index outcomes, card reward acquires, and rest choices by decision_id for O(1) lookup
    outcomes: dict[int, dict] = {}
    acquires_by_did: dict[int, dict] = {}
    rest_by_did: dict[int, dict] = {}
    for ev in lines:
        t = ev.get("t")
        if t == "outcome" and "decision_id" in ev:
            outcomes[int(ev["decision_id"])] = ev
        elif t == "acquire" and "decision_id" in ev and ev.get("source") == "reward":
            acquires_by_did[int(ev["decision_id"])] = ev
        elif t == "rest" and "decision_id" in ev:
            rest_by_did[int(ev["decision_id"])] = ev

    samples: list[tuple[dict, int, str]] = []
    backplay_snaps: list[dict] = []
    snapped_acts: set[int] = set()
    in_combat = False
    n = len(lines)

    def _maybe_snap_backplay():
        if env.act in (1, 2) and env.act not in snapped_acts and len(env.deck) >= 8 and len(env.relics) >= 1:
            snapped_acts.add(env.act)
            backplay_snaps.append(dict(
                run_hash=run_hash,
                character=env.character,
                act=int(env.act),
                act_name=env.act_name,
                floor=int(env.floor),
                hp=int(env.hp),
                max_hp=int(env.max_hp),
                gold=int(env.gold),
                max_energy=int(env.max_energy),
                base_orb_slots=int(env.base_orb_slots),
                max_potion_slots=int(env.max_potion_slots),
                removals=int(env.removals),
                darv_seen=bool(env.darv_seen),
                deck=[
                    dict(cid=c.cid, upgrade=int(c.upgrade), enchant=c.enchant, enchant_amt=int(c.enchant_amt), growth=int(c.growth))
                    for c in env.deck
                ],
                relics=list(env.relics),
                relic_props={k: int(v) for k, v in env.relic_props.items()},
                potions=list(env.potions),
                visited_events=sorted(env.visited_events),
            ))

    def _record(act_idx: int, scr_name: str):
        if len(env.options) < 2 or not (0 <= act_idx < len(env.options)):
            return
        enc = encode_run_batch([env])
        mf_item = None
        if collect_micro:
            from rl.macro.micro_feats import _state_sig, build_mf_probes
            pr_e, hp_e, mhp_e, meta_e = build_mf_probes(env)
            mf_item = (_state_sig(env), pr_e, hp_e, mhp_e, meta_e)
        samples.append((enc, act_idx, scr_name, mf_item))

    for i, ev in enumerate(lines):
        t = ev.get("t")
        if "floor" in ev:
            env.floor = int(ev["floor"])
        if "act" in ev:
            env.act = max(0, min(2, int(ev["act"]) - 1))

        if t == "act":
            nm = str(ev.get("name", "")).upper()
            if nm in ACT_UP_TO_NAME:
                env.act_name = ACT_UP_TO_NAME[nm]
            elif str(ev.get("name", "")) in ACT_IDX:
                env.act_name = str(ev.get("name", ""))
        elif t == "map":
            m = _build_map_from_event(ev)
            if m is not None:
                env.map = m
                anc_rc = _parse_coord(ev.get("ancient_coord", "3,0")) or (0, 3)
                env.row, env.col = anc_rc
            boss_s = ev.get("boss", "")
            if boss_s in ENC_ID:
                env.bosses = [boss_s]
            _maybe_snap_backplay()
        elif t == "resume":
            if "hp" in ev:
                env.hp = max(1, int(ev["hp"]))
            if "max_hp" in ev:
                env.max_hp = max(1, int(ev["max_hp"]))
            if "gold" in ev:
                env.gold = max(0, int(ev["gold"]))
            if isinstance(ev.get("relics"), list):
                rs = [r.get("id") if isinstance(r, dict) else r for r in ev["relics"]]
                env.relics = [r for r in rs if r and r in known_relics]
                env.max_potion_slots = 2 + (2 if "POTION_BELT" in env.relics else 0)
            if isinstance(ev.get("potions"), list):
                ps = [p.get("id") if isinstance(p, dict) else p for p in ev["potions"] if p]
                env.potions = [p for p in ps if p and p in known_potions][:env.max_potion_slots]
        elif t == "deck" and not in_combat:
            if isinstance(ev.get("cards"), list):
                d = _deck_from_cards(ev["cards"], known_cards, known_enchants)
                if d:
                    env.deck = d
        elif t == "hp" and ev.get("dst") == "player" and "hp" in ev:
            env.hp = max(1, min(env.max_hp, int(ev["hp"])))
        elif t == "max_hp" and ev.get("dst") == "player":
            if "max_hp" in ev:
                env.max_hp = max(1, int(ev["max_hp"]))
            if "hp" in ev:
                env.hp = max(1, min(env.max_hp, int(ev["hp"])))
        elif t == "gold" and "gold" in ev:
            env.gold = max(0, int(ev["gold"]))
        elif t == "relic":
            rid = ev.get("id")
            if rid and rid in known_relics and rid not in env.relics:
                env.relics.append(rid)
                env.max_potion_slots = 2 + (2 if "POTION_BELT" in env.relics else 0)
        elif t in ("relic_lost", "relic_remove"):
            rid = ev.get("id")
            if rid in env.relics:
                env.relics.remove(rid)
        elif t == "relic_counter":
            rid = ev.get("id")
            if rid and "n" in ev:
                try:
                    env.relic_props[rid] = int(ev["n"])
                except (TypeError, ValueError):
                    pass
        elif t == "potion_got":
            pid = ev.get("id")
            if pid and pid in known_potions and len(env.potions) < env.max_potion_slots:
                env.potions.append(pid)
        elif t in ("potion_dropped", "potion_used"):
            pid = ev.get("id")
            if pid in env.potions:
                env.potions.remove(pid)
        elif t == "combat_start":
            in_combat = True
        elif t == "combat_end":
            in_combat = False

        # --- Macro decisions ---
        elif t == "decision":
            dt = ev.get("decision_type", "")
            did = int(ev.get("decision_id", -1))
            out = outcomes.get(did)
            raw_opts = ev.get("options") or []

            # 1. MAP NODE
            if dt == "map_node" and out is not None:
                from_rc = _parse_coord(ev.get("from", ""))
                chosen_rc = _parse_coord(out.get("option_id", ""))
                if from_rc and chosen_rc and from_rc[0] < env.map["rows"] - 1:
                    env.row, env.col = from_rc
                    nr = from_rc[0] + 1
                    cands = []
                    for o in raw_opts:
                        if not o.get("selectable", True):
                            continue
                        orc = _parse_coord(o.get("option_id", ""))
                        if orc and orc[0] == nr and orc in env.map["rtype"]:
                            cands.append(orc)
                    if len(cands) >= 2 and chosen_rc in cands:
                        cands = sorted(set(cands))
                        env.screen = "MAP"
                        env.stage = "decision"
                        env.options = []
                        act_idx = -1
                        for idx_o, (r_o, c_o) in enumerate(cands[:MAX_OPTIONS]):
                            rt = env.map["rtype"][(r_o, c_o)]
                            sub = env.map["sub"].get((r_o, c_o), (0, 0, 0, 0, 0, 0, 1))
                            env.options.append(RunOption(
                                "MAP", payload=(r_o, c_o, False),
                                nums=(ROOM_IDX[rt] / 7.0, sub[0] / 8.0, sub[1] / 6.0, sub[2] / 3.0, sub[3] / 10.0, sub[6] / 15.0),
                            ))
                            if (r_o, c_o) == chosen_rc:
                                act_idx = idx_o
                        if act_idx >= 0:
                            _record(act_idx, "MAP")
                    env.row, env.col = chosen_rc

            # 2. CARD REWARD (picks come via t=="acquire", skips come via t=="outcome")
            elif dt == "card_reward":
                acq = acquires_by_did.get(did)
                if out is not None or acq is not None:
                    opts = [RunOption("SKIP")]
                    idx_map: dict[int, int] = {}
                    for o in raw_opts:
                        cid = o.get("option_id", "")
                        if cid not in known_cards:
                            continue
                        up = int(o.get("up", 0) or 0)
                        idx_map[int(o.get("option_index", -1))] = len(opts)
                        opts.append(RunOption("CARD", payload=(cid, up, None, 0), card_id=CARD_ID[cid] + 1, upgrade=up))
                    if len(opts) >= 2:
                        env.screen = "CARD_REWARD"
                        env.stage = "decision"
                        env.options = opts[:MAX_OPTIONS]
                        if acq is not None:
                            oi = int(acq.get("option_index", -1))
                            if oi in idx_map and idx_map[oi] < len(env.options):
                                _record(idx_map[oi], "CARD_REWARD")
                        elif out is not None and out.get("outcome") in ("skip", "skipped"):
                            _record(0, "CARD_REWARD")
                        elif out is not None and out.get("outcome") == "chosen":
                            oi = int(out.get("option_index", -1))
                            if oi in idx_map and idx_map[oi] < len(env.options):
                                _record(idx_map[oi], "CARD_REWARD")

            # 3. ANCIENT (3 relics) & NON-ANCIENT EVENTS
            elif dt == "event" and out is not None and out.get("outcome") == "chosen":
                relic_opts = [o for o in raw_opts if o.get("grants_relic") in known_relics]
                chosen_oi = int(out.get("option_index", -1))
                if len(relic_opts) >= 2:
                    opts = []
                    act_idx = -1
                    for o in relic_opts:
                        rid = o["grants_relic"]
                        if int(o.get("option_index", -2)) == chosen_oi:
                            act_idx = len(opts)
                        opts.append(RunOption("RELIC", payload=rid, relic_id=RELIC_ID[rid] + 1))
                    if act_idx >= 0:
                        env.screen = "ANCIENT"
                        env.stage = "decision"
                        env.options = opts[:MAX_OPTIONS]
                        _record(act_idx, "ANCIENT")
                else:
                    raw_ev_id = str(ev.get("event_id", ""))
                    sim_ev_id = EVENT_UP_TO_ID.get(re.sub(r"[^A-Z0-9]", "", raw_ev_id.upper()))
                    if sim_ev_id and sim_ev_id in EVENT_BY_ID:
                        env.visited_events.add(sim_ev_id)
                        sim_ev = EVENT_BY_ID[sim_ev_id]
                        if sim_ev.get("options"):
                            env._build_event_options(sim_ev_id, sim_ev["options"])
                            if env.screen == "EVENT" and len(env.options) >= 2:
                                chosen_o = next((o for o in raw_opts if int(o.get("option_index", -2)) == chosen_oi), None)
                                chosen_oid = str((chosen_o or {}).get("option_id", out.get("option_id", "")))
                                tail_key = chosen_oid.rsplit(".", 1)[-1].upper() if chosen_oid else ""
                                act_idx = next(
                                    (k for k, o in enumerate(env.options) if str(o.payload[1]).upper() == tail_key),
                                    -1,
                                )
                                if 0 <= act_idx < len(env.options):
                                    _record(act_idx, "EVENT")

            # 4. REST SITE (HEAL vs SMITH(exact card) vs special)
            elif dt == "rest":
                rev = rest_by_did.get(did)
                if rev is not None:
                    env._rest_taken = set()
                    env._open_rest(fresh_entry=False)
                    if env.screen == "REST" and len(env.options) >= 2:
                        choice = str(rev.get("option", "")).lower()
                        act_idx = -1
                        if choice == "heal":
                            act_idx = next((k for k, o in enumerate(env.options) if o.kind == "HEAL"), -1)
                        elif choice == "smith":
                            act_idx = next((k for k, o in enumerate(env.options) if o.kind == "UPGRADE" and o.payload == "SMITH"), -1)
                            if act_idx >= 0:
                                _record(act_idx, "REST")
                                act_idx = -1
                            # Also record the 2nd-stage DECK_PICK("upgrade") card choice
                            upg_cid = None
                            for j in range(i + 1, min(n, i + 30)):
                                ej = lines[j]
                                if ej.get("t") == "upgrade":
                                    upg_cid = ej.get("id")
                                    break
                                if ej.get("t") in ("room_exit", "combat_start"):
                                    break
                            if upg_cid and upg_cid in CARD_ID:
                                want_cid = CARD_ID[upg_cid] + 1
                                env._open_deck_pick("upgrade", cost=0, return_screen="rest_smith")
                                if env.screen == "DECK_PICK" and len(env.options) >= 2:
                                    pk_idx = next((k for k, o in enumerate(env.options) if o.card_id == want_cid), -1)
                                    if pk_idx >= 0:
                                        _record(pk_idx, "DECK_PICK")
                        else:
                            tag = choice.upper()
                            act_idx = next((k for k, o in enumerate(env.options) if o.kind == "REST_SPECIAL" and o.payload == tag), -1)
                        if act_idx >= 0:
                            _record(act_idx, "REST")

            # 5. DECK PICK (REMOVE / UPGRADE / TRANSFORM / ENCHANT)
            elif dt in ("deck_select_remove", "deck_select_upgrade", "deck_select_transform", "deck_select_enchant") and out is not None and out.get("outcome") == "select":
                sel = out.get("selected_option_indices") or []
                if sel:
                    sel_oi = int(sel[0])
                    chosen_o = next((o for o in raw_opts if int(o.get("option_index", -1)) == sel_oi), None)
                    if chosen_o and chosen_o.get("option_id") in CARD_ID:
                        want_cid = CARD_ID[chosen_o["option_id"]] + 1
                        want_up = int(chosen_o.get("up", 0) or 0)
                        dp_mode = dt.replace("deck_select_", "")
                        en_spec = None
                        if dp_mode == "enchant":
                            en_nm = str(chosen_o.get("enchant", "")).upper()
                            if en_nm not in ENCH_ID:
                                en_nm = "SHARP"
                            en_spec = (en_nm, 1, None)
                        env._open_deck_pick(dp_mode, cost=0, return_screen="queue", enchant_spec=en_spec)
                        if env.screen == "DECK_PICK" and len(env.options) >= 2:
                            act_idx = next(
                                (k for k, o in enumerate(env.options) if o.card_id == want_cid and o.upgrade == want_up),
                                next((k for k, o in enumerate(env.options) if o.card_id == want_cid), -1),
                            )
                            if act_idx >= 0:
                                _record(act_idx, "DECK_PICK")

        # 6. SHOP (each shop snapshot -> either next buy/remove or LEAVE/SKIP!)
        elif t == "shop":
            env.gold = max(0, int(ev.get("gold", env.gold)))
            rem_cost = int(ev.get("removal_cost", 100))
            rem_stocked = bool(ev.get("removal_stocked", False))
            opts = [RunOption("SKIP")]
            card_slot_to_opt: dict[tuple[str, int], int] = {}

            for c in ev.get("cards") or []:
                if not c.get("stocked", False):
                    continue
                cid = c.get("id", "")
                pr = int(c.get("cost", 9999))
                if cid in known_cards and pr <= env.gold and len(opts) < MAX_OPTIONS - 1:
                    card_slot_to_opt[("card", int(c.get("slot", -1)))] = len(opts)
                    opts.append(RunOption("CARD", payload=("shop", 0, cid, pr), card_id=CARD_ID[cid] + 1, upgrade=0, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            for r in ev.get("relics") or []:
                if not r.get("stocked", False):
                    continue
                rid = r.get("id", "")
                pr = int(r.get("cost", 9999))
                if rid in known_relics and pr <= env.gold and len(opts) < MAX_OPTIONS - 1:
                    card_slot_to_opt[("relic", int(r.get("slot", -1)))] = len(opts)
                    opts.append(RunOption("RELIC", payload=("shop", 0, rid, pr), relic_id=RELIC_ID[rid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            for p in ev.get("potions") or []:
                if not p.get("stocked", False):
                    continue
                pid = p.get("id", "")
                pr = int(p.get("cost", 9999))
                if pid in known_potions and pr <= env.gold and "SOZU" not in env.relics and len(opts) < MAX_OPTIONS - 1:
                    card_slot_to_opt[("potion", int(p.get("slot", -1)))] = len(opts)
                    opts.append(RunOption("POTION", payload=("shop", 0, pid, pr), potion_id=POTION_ID[pid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            rem_opt = -1
            if rem_stocked and rem_cost <= env.gold and env._removable_count() > 0 and len(opts) < MAX_OPTIONS:
                rem_opt = len(opts)
                opts.append(RunOption("REMOVE", payload=("shop_rem", rem_cost), price=rem_cost, nums=(rem_cost / 300.0, 1.0, 0, 0, 0, 0)))

            if len(opts) >= 2:
                env.screen = "SHOP"
                env.stage = "decision"
                env.options = opts[:MAX_OPTIONS]
                # Look ahead for next buy before next shop / room_exit
                act_idx = 0  # default SKIP (left shop)
                for j in range(i + 1, min(n, i + 40)):
                    ej = lines[j]
                    tj = ej.get("t")
                    if tj == "buy":
                        kind = str(ej.get("kind", "")).lower()
                        if kind == "removal_service":
                            act_idx = rem_opt
                        else:
                            act_idx = card_slot_to_opt.get((kind, int(ej.get("slot", -1))), -1)
                        break
                    elif tj in ("shop", "room_exit", "combat_start"):
                        break
                if act_idx >= 0:
                    _record(act_idx, "SHOP")

    return run_hash, samples, backplay_snaps


def cmd_extract(a):
    names = sts2.names()
    known_cards = set(names["card"])
    known_relics = set(names["relic"])
    known_potions = set(names["potion"])
    known_enchants = set(names.get("enchantment", []))

    paths = sorted(glob.glob(os.path.join(a.raw_dir, "*.ndjson")))
    all_encs = []
    all_acts = []
    all_scr = []
    all_val = []
    all_bp: list[dict] = []
    scr_cnt = Counter()
    act_cnt = Counter()
    n_runs = 0
    t0 = time.time()

    mf_ext = None
    if a.micro_ckpt:
        from model import DEV, load as load_combat
        from rl.macro.micro_feats import MicroFeatureExtractor
        from rl.macro.sim import PredictorBackend
        cnet = load_combat(a.micro_ckpt)
        mf_ext = MicroFeatureExtractor(
            PredictorBackend(cnet, device=DEV, shuffles=a.micro_shuffles, compile_net=False),
            shuffles=a.micro_shuffles,
        )
        print(f"Loaded micro readiness extractor from {a.micro_ckpt} (shuffles={a.micro_shuffles}, dev={DEV})", flush=True)

    mf_jobs: list[tuple] = []
    for p in paths:
        res = extract_run(p, known_cards, known_relics, known_potions, known_enchants, collect_micro=(mf_ext is not None))
        rh, samps, bp_snaps = res
        if not samps:
            continue
        n_runs += 1
        all_bp.extend(bp_snaps)
        h = int(hashlib.md5(rh.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        is_val = 1 if h < a.val_frac else 0
        for enc, act_idx, scr_name, mf_item in samps:
            idx_e = len(all_encs)
            all_encs.append(enc)
            all_acts.append(act_idx)
            all_scr.append(scr_name)
            all_val.append(is_val)
            scr_cnt[scr_name] += 1
            act_cnt[int(enc["act_id"][0])] += 1
            if mf_item is not None:
                sig, pr_e, hp_e, mhp_e, meta_e = mf_item
                mf_jobs.append((idx_e, -1, -1, sig, pr_e, hp_e, mhp_e, meta_e))

    assert all_encs, "No macro BC samples extracted!"
    if mf_ext is not None and mf_jobs:
        from rl.macro.model import BASE_GLOBAL_DIM
        t_mf = time.time()
        chunk_sz = 256
        for s0 in range(0, len(mf_jobs), chunk_sz):
            out_vecs = mf_ext.eval_worker_jobs(mf_jobs[s0:s0 + chunk_sz])
            for idx_e, _ti, _lg, vec in out_vecs:
                all_encs[idx_e]["glob"][0, BASE_GLOBAL_DIM:GLOBAL_DIM] = vec
            if (s0 // chunk_sz) % 10 == 0 or s0 + chunk_sz >= len(mf_jobs):
                print(f"  micro_feats: {min(s0 + chunk_sz, len(mf_jobs)):,}/{len(mf_jobs):,} "
                      f"(hits={mf_ext.cache_hits:,} misses={mf_ext.cache_misses:,}, {time.time() - t_mf:.1f}s)", flush=True)
    keys = list(all_encs[0].keys())
    packed = {k: np.concatenate([e[k] for e in all_encs], axis=0) for k in keys}
    packed["act"] = np.asarray(all_acts, dtype=np.int16)
    packed["is_val"] = np.asarray(all_val, dtype=np.uint8)
    scr_vocab = sorted(scr_cnt.keys())
    scr_to_i = {s: i for i, s in enumerate(scr_vocab)}
    packed["scr_id"] = np.asarray([scr_to_i[s] for s in all_scr], dtype=np.uint8)
    packed["scr_vocab"] = np.array(scr_vocab)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    np.savez_compressed(a.out, **packed)
    print(f"Extracted {len(all_acts):,} solo human A10 macro decisions from {n_runs} runs in {time.time() - t0:.1f}s -> {a.out}", flush=True)
    print(f"  by screen: {dict(scr_cnt.most_common())}", flush=True)
    print(f"  by act_id: {dict(sorted(act_cnt.items()))}", flush=True)
    print(f"  train={sum(v == 0 for v in all_val):,} val={sum(v == 1 for v in all_val):,}", flush=True)
    if a.save_backplay:
        os.makedirs(os.path.dirname(os.path.abspath(a.save_backplay)), exist_ok=True)
        with open(a.save_backplay, "w") as f:
            json.dump(all_bp, f)
        bp_by = Counter((s["act"], s["character"]) for s in all_bp)
        print(f"Saved {len(all_bp)} Backplay Act 2/3 start checkpoints -> {a.save_backplay} | Act2={sum(s['act']==1 for s in all_bp)} Act3={sum(s['act']==2 for s in all_bp)}", flush=True)
        for act_i in (1, 2):
            cstr = " ".join(f"{c[:3]}={bp_by[(act_i, c)]}" for c in CHARACTERS)
            print(f"  Backplay Act {act_i+1}: {cstr}", flush=True)


def cmd_train(a):
    import torch
    import torch.nn.functional as F
    from model import DEV
    from rl.macro.model import MacroNet, load_macro

    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True

    z = np.load(a.data, allow_pickle=False)
    scr_vocab = [str(s) for s in z["scr_vocab"].tolist()]
    act = z["act"].astype(np.int64)
    is_val = z["is_val"].astype(bool)
    scr_id = z["scr_id"].astype(np.int64)
    obs_keys = [k for k in z.files if k not in ("act", "is_val", "scr_id", "scr_vocab")]
    obs_np = {k: z[k] for k in obs_keys}

    tr_idx = np.flatnonzero(~is_val)
    va_idx = np.flatnonzero(is_val)

    # Inverse-frequency gentle screen + character balancing so all 6 chars & REST/SHOP/ANCIENT get equal gradient
    scr_counts = np.bincount(scr_id[tr_idx], minlength=len(scr_vocab)).astype(np.float32)
    scr_w_tbl = (scr_counts.mean() / np.maximum(scr_counts, 1.0)) ** 0.35
    scr_w_tbl /= scr_w_tbl.mean()
    ch_id = obs_np["char_id"].astype(np.int64)
    ch_counts = np.bincount(ch_id[tr_idx], minlength=len(CHARACTERS)).astype(np.float32)
    ch_w_tbl = (ch_counts.mean() / np.maximum(ch_counts, 1.0)) ** 0.50
    ch_w_tbl /= ch_w_tbl.mean()
    tr_w = scr_w_tbl[scr_id] * ch_w_tbl[ch_id]
    tr_w /= tr_w[tr_idx].mean()

    if a.init:
        net = load_macro(a.init).to(DEV).train()
        ck = torch.load(a.init, map_location="cpu", weights_only=False)
        net_args = ck.get("args", dict(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead))
    else:
        g_dim_data = int(obs_np["glob"].shape[1])
        net = MacroNet(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            static_feats=a.static_feats, map_ctx=a.map_ctx,
            glob_dim=g_dim_data, opt_enc_feat=True,
        ).to(DEV).train()
        net_args = dict(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            static_feats=a.static_feats, map_ctx=a.map_ctx,
            glob_dim=g_dim_data, opt_enc_feat=True, bc_screens=list(scr_vocab),
        )
        if a.init_emb_from_combat:
            net.init_from_combat(a.init_emb_from_combat)
            print(f"Initialized clean MacroNet embeddings from combat checkpoint: {a.init_emb_from_combat}", flush=True)
    net_args["bc_screens"] = list(scr_vocab)

    ema_net = copy.deepcopy(net).eval()
    for p in ema_net.parameters():
        p.requires_grad_(False)
    net_params = list(net.parameters())
    ema_params = list(ema_net.parameters())

    # Move entire dataset to GPU once (compact int16/uint8 -> <100 MB!)
    obs_g = {k: torch.from_numpy(v).to(DEV) for k, v in obs_np.items()}
    act_g = torch.from_numpy(act).to(DEV)
    w_g = torch.from_numpy(tr_w.astype(np.float32)).to(DEV)

    opt = torch.optim.AdamW(net_params, lr=a.lr, weight_decay=a.wd, fused=(DEV.type == "cuda"))
    amp = a.amp and DEV.type == "cuda"

    @torch.no_grad()
    def eval_split(m_net, idxs):
        m_net.eval()
        tot_loss, tot_ok, tot_n = 0.0, 0, 0
        per_scr = {i: [0, 0] for i in range(len(scr_vocab))}
        for s0 in range(0, len(idxs), a.mb):
            ib = torch.from_numpy(idxs[s0:s0 + a.mb]).to(DEV)
            batch = {k: v[ib] for k, v in obs_g.items()}
            y = act_g[ib]
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                lg, _ = m_net(batch)
            loss = F.cross_entropy(lg.float(), y, reduction="sum")
            pred = lg.argmax(1)
            ok = (pred == y).cpu().numpy()
            s_np = scr_id[idxs[s0:s0 + a.mb]]
            for si, oki in zip(s_np, ok):
                per_scr[int(si)][0] += int(oki)
                per_scr[int(si)][1] += 1
            tot_loss += float(loss.item())
            tot_ok += int(ok.sum())
            tot_n += len(y)
        m_net.train()
        scr_s = " ".join(f"{scr_vocab[i]}={100*c[0]/max(c[1],1):.1f}%" for i, c in per_scr.items() if c[1] > 0)
        return tot_loss / max(tot_n, 1), tot_ok / max(tot_n, 1), scr_s

    l0, a0, s0_str = eval_split(net, va_idx)
    print(f"BC start: train={len(tr_idx):,} val={len(va_idx):,} | val_before loss={l0:.4f} acc={100*a0:.1f}% ({s0_str})", flush=True)

    best_loss = 1e9
    best_sd = None
    opt_step = 0
    t_start = time.time()
    n_steps_tot = a.epochs * ((len(tr_idx) + a.mb - 1) // a.mb)

    for ep in range(1, a.epochs + 1):
        perm = tr_idx[rng.permutation(len(tr_idx))]
        tr_loss, tr_n = 0.0, 0
        for s0 in range(0, len(perm), a.mb):
            opt_step += 1
            frac = (opt_step - 1) / max(1, n_steps_tot)
            lr_now = a.lr * max(0.05, 0.5 * (1.0 + math.cos(math.pi * frac)))
            for pg in opt.param_groups:
                pg["lr"] = lr_now
            ib = torch.from_numpy(perm[s0:s0 + a.mb]).to(DEV)
            batch = {k: v[ib] for k, v in obs_g.items()}
            y = act_g[ib]
            wt = w_g[ib]
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                lg, _ = net(batch)
            lp = F.log_softmax(lg.float(), dim=-1)
            nll = -lp.gather(1, y.unsqueeze(1)).squeeze(1)
            if a.smooth > 0.0:
                m_f = batch["opt_mask"].float()
                uni = -(lp.clamp(min=-30.0) * m_f).sum(1) / m_f.sum(1).clamp(min=1.0)
                ce = (1.0 - a.smooth) * nll + a.smooth * uni
            else:
                ce = nll
            loss = (ce * wt).mean()
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net_params, 1.0)
            opt.step()
            decay = min(0.99, (1.0 + opt_step) / (10.0 + opt_step))
            with torch.no_grad():
                torch._foreach_mul_(ema_params, decay)
                torch._foreach_add_(ema_params, net_params, alpha=1.0 - decay)
            tr_loss += float(loss.item()) * len(y)
            tr_n += len(y)

        vl, va, vs = eval_split(ema_net, va_idx)
        if vl < best_loss:
            best_loss = vl
            best_sd = {k: v.detach().cpu().clone() for k, v in ema_net.state_dict().items()}
        if ep == 1 or ep % 2 == 0 or ep == a.epochs:
            print(f"ep {ep:2d}/{a.epochs}: tr_loss={tr_loss/max(tr_n,1):.4f} | val_loss={vl:.4f} val_acc={100*va:.1f}% ({vs}) lr={lr_now:.2e} ({time.time()-t_start:.1f}s)", flush=True)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    sd = best_sd if best_sd is not None else {k: v.detach().cpu() for k, v in ema_net.state_dict().items()}
    torch.save({"net": sd, "args": net_args, "bc": vars(a)}, a.out)
    stem, ext = os.path.splitext(a.out)
    torch.save({"net": sd, "args": net_args, "bc": vars(a)}, f"{stem}_ema{ext}")
    print(f"Saved BC MacroNet (best val_loss={best_loss:.4f}) -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    ex = sub.add_parser("extract")
    ex.add_argument("--raw-dir", default="target/codex/raw")
    ex.add_argument("--out", default="target/codex/human_macro_bc.npz")
    ex.add_argument("--save-backplay", default=None, help="optional JSON path to export Act 2/3 start Backplay checkpoints")
    ex.add_argument("--micro-ckpt", default=None, help="optional combat checkpoint (e.g. models/exit_v14.pt) to populate 10-d combat-readiness global features")
    ex.add_argument("--micro-shuffles", type=int, default=2)
    ex.add_argument("--val-frac", type=float, default=0.12)

    tr = sub.add_parser("train")
    tr.add_argument("--data", required=True)
    tr.add_argument("--init", default=None)
    tr.add_argument("--out", required=True)
    tr.add_argument("--d", type=int, default=192)
    tr.add_argument("--e", type=int, default=48)
    tr.add_argument("--layers", type=int, default=4)
    tr.add_argument("--nhead", type=int, default=6)
    tr.add_argument("--ffn-mult", type=int, default=2)
    tr.add_argument("--static-feats", action="store_true")
    tr.add_argument("--map-ctx", action="store_true")
    tr.add_argument("--init-emb-from-combat", default=None)
    tr.add_argument("--epochs", type=int, default=16)
    tr.add_argument("--mb", type=int, default=256)
    tr.add_argument("--lr", type=float, default=5e-4)
    tr.add_argument("--wd", type=float, default=1e-3)
    tr.add_argument("--smooth", type=float, default=0.03)
    tr.add_argument("--amp", action="store_true")
    tr.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()
    cmd_extract(a) if a.cmd == "extract" else cmd_train(a)


if __name__ == "__main__":
    main()
