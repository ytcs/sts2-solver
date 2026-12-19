"""Macro Entity Transformer (`MacroNet`: `V_macro` + `pi_macro`) over full STS2 run states.

Encodes:
  - 1 run-status token (HP, max HP, gold, act, floor, energy, orbs, potion slots, rarity/potion/removal state, screen)
  - 2 Act boss tokens (current Act boss #1 and Act 3 second boss)
  - up to MAX_DECK_UNIQ compressed deck tokens (unique (card_id, upgrade, enchant) + count)
  - up to MAX_RELIC_TOK owned relic tokens (relic_id + counter/flag)
  - up to MAX_POTIONS held potion tokens (potion_id)
  - up to MAX_OPTIONS legal choice tokens on the current screen (MAP, CARD_REWARD, REST, SHOP, ANCIENT, EVENT, POTION_SWAP)

Outputs:
  - `logits`: (B, MAX_OPTIONS) masked scores over legal options
  - `v_logit`: (B,) logit of `P(win the A10 run)` (`v_win = sigmoid(v_logit)` in (0, 1))
"""
from __future__ import annotations

import math
import os
import sys
from collections import Counter
from typing import Any

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "rl"))
import sts2  # noqa: E402
from model import DEV, TxBlock, mlp  # noqa: E402
from .sim import (  # noqa: E402
    ACT_IDX,
    ACT_NAMES,
    CARD_ID,
    CARD_META,
    CHARACTERS,
    ENCH_ID,
    ENC_ID,
    MAP_COLS,
    MAX_MAP_ROWS,
    MAX_MAP_TOK,
    MAX_OPTIONS,
    MAX_POTIONS,
    N_EVENTS,
    OPT_IDX,
    get_map_reach_enc,
    OPT_KINDS,
    POTION_ID,
    RELIC_ID,
    RELIC_RARITY_OF,
    ROOM_TYPES,
    SCREEN_IDX,
    SCREENS,
    MacroRunEnv,
)

CHAR_IDX = {c: i for i, c in enumerate(CHARACTERS)}
MAX_DECK_UNIQ = 48
MAX_RELIC_TOK = 40
MAX_REM_ELITES = 3
BASE_GLOBAL_DIM = 36
MICRO_GLOB_DIM = 10
GLOBAL_DIM = BASE_GLOBAL_DIM + MICRO_GLOB_DIM
CARD_TYPES = ("Attack", "Skill", "Power", "Status", "Curse", "Quest")
CARD_RARITIES = ("Basic", "Common", "Uncommon", "Rare", "Ancient")
REL_RARITIES = ("Starter", "Common", "Uncommon", "Rare", "Shop", "Ancient", "Event")
CARD_FEAT_DIM = len(CARD_TYPES) + (len(CARD_RARITIES) + 1) + 4  # 6 + 6 + 4 = 16
REL_FEAT_DIM = len(REL_RARITIES)  # 7


def _build_static_tables() -> tuple[torch.Tensor, torch.Tensor]:
    """Static card & relic metadata tables from data/catalog.json (zero extra env encoding cost)."""
    nm = sts2.names()
    ct_i = {k: i for i, k in enumerate(CARD_TYPES)}
    cr_i = {k: i for i, k in enumerate(CARD_RARITIES)}
    rr_i = {k: i for i, k in enumerate(REL_RARITIES)}
    c_tbl = np.zeros((len(nm["card"]) + 1, CARD_FEAT_DIM), np.float32)
    for idx, cid in enumerate(nm["card"], start=1):
        meta = CARD_META.get(cid)
        if not meta:
            continue
        ti = ct_i.get(meta.get("type", ""), -1)
        if ti >= 0:
            c_tbl[idx, ti] = 1.0
        ri = cr_i.get(meta.get("rarity", ""), len(CARD_RARITIES))
        c_tbl[idx, len(CARD_TYPES) + ri] = 1.0
        cost = meta.get("cost")
        is_x = bool(meta.get("x", False))
        unplay = (cost is None) or (isinstance(cost, (int, float)) and cost < 0)
        c_norm = 0.0 if (unplay or is_x) else float(np.clip(float(cost) / 3.0, 0.0, 2.0))
        is_basic_junk = cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))
        off = len(CARD_TYPES) + len(CARD_RARITIES) + 1
        c_tbl[idx, off + 0] = c_norm
        c_tbl[idx, off + 1] = 1.0 if is_x else 0.0
        c_tbl[idx, off + 2] = 1.0 if unplay else 0.0
        c_tbl[idx, off + 3] = 1.0 if is_basic_junk else 0.0
    r_tbl = np.zeros((len(nm["relic"]) + 1, REL_FEAT_DIM), np.float32)
    for idx, rid in enumerate(nm["relic"], start=1):
        rar = RELIC_RARITY_OF.get(rid, "")
        ri = rr_i.get(rar, -1)
        if ri >= 0:
            r_tbl[idx, ri] = 1.0
    return torch.from_numpy(c_tbl), torch.from_numpy(r_tbl)


_LOG1P_LUT = tuple(math.log1p(i) for i in range(512))


def _fast_log1p(x: int) -> float:
    return _LOG1P_LUT[x] if 0 <= x < 512 else math.log1p(max(0, x))


def encode_run_batch(envs: list[MacroRunEnv], overrides: list[dict] | None = None,
                     micro_feats: np.ndarray | None = None) -> dict[str, np.ndarray]:
    """Pack a list of MacroRunEnvs (optionally with lightweight counterfactual overrides for shadow pricing) into compact numpy tensors."""
    B = len(envs)
    char_id = np.zeros(B, np.uint8)
    act_id = np.zeros(B, np.uint8)
    glob = np.zeros((B, GLOBAL_DIM), np.float32)
    boss_id = np.zeros((B, 2), np.int16)
    rem_elite_id = np.zeros((B, MAX_REM_ELITES), np.int16)
    elig_events = np.zeros((B, N_EVENTS), np.uint8)
    deck_cid = np.zeros((B, MAX_DECK_UNIQ), np.int16)
    deck_upg = np.zeros((B, MAX_DECK_UNIQ), np.uint8)
    deck_enc = np.zeros((B, MAX_DECK_UNIQ), np.uint8)
    deck_cnt = np.zeros((B, MAX_DECK_UNIQ), np.float32)
    deck_grow = np.zeros((B, MAX_DECK_UNIQ), np.float32)
    rel_id = np.zeros((B, MAX_RELIC_TOK), np.int16)
    rel_val = np.zeros((B, MAX_RELIC_TOK), np.float32)
    pot_id = np.zeros((B, MAX_POTIONS), np.int16)
    map_room = np.zeros((B, MAX_MAP_ROWS, MAP_COLS), np.uint8)
    map_edges = np.zeros((B, MAX_MAP_ROWS, MAP_COLS, 3), np.bool_)
    map_cur = np.zeros((B, 2), np.uint8)
    map_tok_rc = np.zeros((B, MAX_MAP_TOK, 2), np.uint8)
    map_tok_mask = np.zeros((B, MAX_MAP_TOK), np.bool_)
    opt_kind = np.zeros((B, MAX_OPTIONS), np.uint8)
    opt_cid = np.zeros((B, MAX_OPTIONS), np.int16)
    opt_upg = np.zeros((B, MAX_OPTIONS), np.uint8)
    opt_enc_id = np.zeros((B, MAX_OPTIONS), np.uint8)
    opt_rid = np.zeros((B, MAX_OPTIONS), np.int16)
    opt_pid = np.zeros((B, MAX_OPTIONS), np.int16)
    opt_eid = np.zeros((B, MAX_OPTIONS), np.int16)
    opt_nums = np.zeros((B, MAX_OPTIONS, 6), np.float32)
    opt_mask = np.zeros((B, MAX_OPTIONS), np.bool_)
    opt_map_rc = np.zeros((B, MAX_OPTIONS, 2), np.uint8)
    opt_is_map = np.zeros((B, MAX_OPTIONS), np.bool_)

    scr_denom = max(1, len(SCREENS) - 1)
    for b, e in enumerate(envs):
        ov = overrides[b] if overrides is not None else None
        hp = ov["hp"] if (ov and "hp" in ov) else e.hp
        max_hp = ov["max_hp"] if (ov and "max_hp" in ov) else e.max_hp
        gold = ov["gold"] if (ov and "gold" in ov) else e.gold
        pots = ov["potions"] if (ov and "potions" in ov) else e.potions
        rprops = ov["relic_props"] if (ov and "relic_props" in ov) else e.relic_props
        extra_upg = ov.get("extra_upg", 0) if ov else 0

        sub = e.map["sub"].get((e.row, e.col), (0, 0, 0, 0, 0, 0, 0))
        char_id[b] = CHAR_IDX.get(e.character, 0)
        act_id[b] = ACT_IDX.get(e.act_name, 0)
        glob[b, :27] = (
            hp / max(1.0, float(max_hp)),
            _fast_log1p(hp) * 0.2,
            _fast_log1p(max(1, max_hp)) * 0.2,
            _fast_log1p(gold) / 7.0,
            e.act * 0.5,
            e.floor * 0.02,
            e.max_energy * 0.2,
            e.base_orb_slots * 0.2,
            e.max_potion_slots * 0.2,
            len(e.deck) / 35.0,
            e.rarity_offset * 2.5,
            e.potion_chance,
            (100 + 50 * e.removals) / 300.0,
            SCREEN_IDX.get(e.screen, 0) / scr_denom,
            sub[0] * 0.125,
            sub[1] / 6.0,
            sub[2] / 3.0,
            sub[3] * 0.1,
            sub[5] / 6.0,
            sub[6] / 15.0,
            e.weak_left / 3.0,
            e.unknown_odds["M"],
            e.unknown_odds["S"],
            e.unknown_odds["T"],
            1.0 if e.last_room == "S" else 0.0,
            float(e.boss_phase),
            1.0 if e.darv_seen else 0.0,
        )
        # Lossless reachable Act map DAG from current (row, col) (lazily computed & cached on e.map!)
        renc = get_map_reach_enc(e.map, e.row, e.col)
        if renc is not None:
            map_room[b], map_edges[b], fut = renc
            map_cur[b, 0] = e.row
            map_cur[b, 1] = e.col
            k_tok = min(len(fut), MAX_MAP_TOK)
            if k_tok > 0:
                map_tok_rc[b, :k_tok] = fut[:k_tok]
                map_tok_mask[b, :k_tok] = True
        for j, b_enc in enumerate(e.bosses[:2]):
            boss_id[b, j] = ENC_ID.get(b_enc, 0) + 1
        for j, el_enc in enumerate(e.remaining_elites()[:MAX_REM_ELITES]):
            rem_elite_id[b, j] = ENC_ID.get(el_enc, 0) + 1

        # Exact per-env deck signature & cached deck encoding + draw-density stats (unchanged on ~62% of consecutive steps!)
        deck_sig = tuple((c.cid, c.upgrade, c.enchant, c.growth) for c in e.deck)
        if not extra_upg and not (ov and ov.get("drop_card")):
            dc = getattr(e, "_enc_deck_cache", None)
            if dc is not None and dc[0] == deck_sig:
                _, d_c, d_u, d_e, d_n, d_g, d_stats = dc
            else:
                cnt = Counter(deck_sig)
                d_c = np.zeros(MAX_DECK_UNIQ, np.int16)
                d_u = np.zeros(MAX_DECK_UNIQ, np.uint8)
                d_e = np.zeros(MAX_DECK_UNIQ, np.uint8)
                d_n = np.zeros(MAX_DECK_UNIQ, np.float32)
                d_g = np.zeros(MAX_DECK_UNIQ, np.float32)
                n_dk = max(1, len(e.deck))
                n_bas = n_cur = n_atk = n_skl = n_pwr = n_upg = n_enc = 0
                cost_sum = 0.0
                cost_n = 0
                for j, ((cid, up, en, gr), k) in enumerate(cnt.items()):
                    if j < MAX_DECK_UNIQ:
                        d_c[j] = CARD_ID.get(cid, 0) + 1
                        d_u[j] = 3 if up > 3 else (0 if up < 0 else up)
                        d_e[j] = (ENCH_ID.get(en, 0) + 1) if en else 0
                        d_n[j] = _fast_log1p(k) * 0.5
                        d_g[j] = _fast_log1p(gr) / 3.0
                    meta = CARD_META.get(cid, {})
                    ct = meta.get("type", "")
                    if cid.startswith(("STRIKE_", "DEFEND_")):
                        n_bas += k
                    if ct == "Curse" or cid == "ASCENDERS_BANE":
                        n_cur += k
                    elif ct == "Attack":
                        n_atk += k
                    elif ct == "Skill":
                        n_skl += k
                    elif ct == "Power":
                        n_pwr += k
                    if up > 0:
                        n_upg += k
                    if en:
                        n_enc += k
                    co = meta.get("cost")
                    if isinstance(co, (int, float)) and co >= 0 and not meta.get("x", False):
                        cost_sum += float(co) * k
                        cost_n += k
                inv_n = 1.0 / float(n_dk)
                d_stats = (
                    5.0 / max(5.0, float(n_dk)),  # exact draw probability of any single card in a 5-card hand
                    n_bas * inv_n,
                    n_cur * inv_n,
                    n_atk * inv_n,
                    n_skl * inv_n,
                    n_pwr * inv_n,
                    n_upg * inv_n,
                    n_enc * inv_n,
                    (cost_sum / max(1, cost_n)) / 3.0,
                )
                e._enc_deck_cache = (deck_sig, d_c, d_u, d_e, d_n, d_g, d_stats)
            deck_cid[b] = d_c
            deck_upg[b] = d_u
            deck_enc[b] = d_e
            deck_cnt[b] = d_n
            deck_grow[b] = d_g
            glob[b, 27:36] = d_stats
        else:
            cnt = Counter(deck_sig)
            items = list(cnt.items())
            if extra_upg and items:
                target_i = next((i for i, ((cid, up, _, _), _) in enumerate(items) if up == 0 and not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), None)
                if target_i is None:
                    target_i = next((i for i, ((_, up, _, _), _) in enumerate(items) if up == 0), None)
                if target_i is not None:
                    (cid, up, en, gr), k = items[target_i]
                    items[target_i] = ((cid, 1, en, gr), k)
            if ov and ov.get("drop_card") and len(items) > 1:
                di = next((i for i, ((cid, _, _, _), _) in enumerate(items) if not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), 0)
                (cid, up, en, gr), k = items[di]
                if k > 1:
                    items[di] = ((cid, up, en, gr), k - 1)
                else:
                    items.pop(di)
            n_dk = max(1, sum(k for _, k in items))
            n_bas = n_cur = n_atk = n_skl = n_pwr = n_upg = n_enc = 0
            cost_sum = 0.0
            cost_n = 0
            for j, ((cid, up, en, gr), k) in enumerate(items):
                if j < MAX_DECK_UNIQ:
                    deck_cid[b, j] = CARD_ID.get(cid, 0) + 1
                    deck_upg[b, j] = 3 if up > 3 else (0 if up < 0 else up)
                    deck_enc[b, j] = (ENCH_ID.get(en, 0) + 1) if en else 0
                    deck_cnt[b, j] = _fast_log1p(k) * 0.5
                    deck_grow[b, j] = _fast_log1p(gr) / 3.0
                meta = CARD_META.get(cid, {})
                ct = meta.get("type", "")
                if cid.startswith(("STRIKE_", "DEFEND_")):
                    n_bas += k
                if ct == "Curse" or cid == "ASCENDERS_BANE":
                    n_cur += k
                elif ct == "Attack":
                    n_atk += k
                elif ct == "Skill":
                    n_skl += k
                elif ct == "Power":
                    n_pwr += k
                if up > 0:
                    n_upg += k
                if en:
                    n_enc += k
                co = meta.get("cost")
                if isinstance(co, (int, float)) and co >= 0 and not meta.get("x", False):
                    cost_sum += float(co) * k
                    cost_n += k
            inv_n = 1.0 / float(n_dk)
            glob[b, 27:36] = (
                5.0 / max(5.0, float(n_dk)),
                n_bas * inv_n, n_cur * inv_n, n_atk * inv_n, n_skl * inv_n,
                n_pwr * inv_n, n_upg * inv_n, n_enc * inv_n,
                (cost_sum / max(1, cost_n)) / 3.0,
            )

        if micro_feats is not None:
            glob[b, BASE_GLOBAL_DIM:GLOBAL_DIM] = micro_feats[b]
        else:
            mg = getattr(e, "_micro_glob", None)
            if mg is not None:
                glob[b, BASE_GLOBAL_DIM:GLOBAL_DIM] = mg
        # State-conditioned eligible unvisited event pool (exact cache keyed by full dependency tuple!)
        rel_sig = tuple(e.relics)
        if ov is None:
            ev_key = (e.act_name, len(e.visited_events), hp, max_hp, gold, len(pots), rel_sig, deck_sig)
            ec = getattr(e, "_enc_ev_cache", None)
            if ec is not None and ec[0] == ev_key:
                elig_events[b] = ec[1]
            else:
                em = e.eligible_event_mask()
                e._enc_ev_cache = (ev_key, em)
                elig_events[b] = em
        else:
            old_s = (e.hp, e.max_hp, e.gold, e.potions)
            e.hp, e.max_hp, e.gold, e.potions = hp, max_hp, gold, pots
            elig_events[b] = e.eligible_event_mask()
            e.hp, e.max_hp, e.gold, e.potions = old_s

        for j, r in enumerate(e.relics[:MAX_RELIC_TOK]):
            rel_id[b, j] = RELIC_ID.get(r, 0) + 1
            if r == "WUPPY" and e.wuppy_max_hp > 0:
                rel_val[b, j] = float(e.wuppy_hp) / float(e.wuppy_max_hp)
            else:
                rel_val[b, j] = float(rprops.get(r, 0)) * 0.1
        for j, p in enumerate(pots[:MAX_POTIONS]):
            pot_id[b, j] = POTION_ID.get(p, 0) + 1
        if ov is None and e.stage == "decision":
            for j, o in enumerate(e.options[:MAX_OPTIONS]):
                opt_mask[b, j] = True
                opt_kind[b, j] = OPT_IDX[o.kind]
                opt_cid[b, j] = o.card_id
                opt_upg[b, j] = 3 if o.upgrade > 3 else (0 if o.upgrade < 0 else o.upgrade)
                opt_enc_id[b, j] = getattr(o, "enchant_id", 0)
                opt_rid[b, j] = o.relic_id
                opt_pid[b, j] = o.potion_id
                opt_eid[b, j] = o.event_id
                opt_nums[b, j] = o.nums
                if o.kind == "MAP" and o.payload is not None:
                    opt_map_rc[b, j, 0] = int(o.payload[0])
                    opt_map_rc[b, j, 1] = int(o.payload[1])
                    opt_is_map[b, j] = True

    return dict(
        char_id=char_id, act_id=act_id, glob=glob, boss_id=boss_id,
        rem_elite_id=rem_elite_id, elig_events=elig_events,
        deck_cid=deck_cid, deck_upg=deck_upg, deck_enc=deck_enc, deck_cnt=deck_cnt, deck_grow=deck_grow,
        rel_id=rel_id, rel_val=rel_val, pot_id=pot_id,
        map_room=map_room, map_edges=map_edges, map_cur=map_cur,
        map_tok_rc=map_tok_rc, map_tok_mask=map_tok_mask,
        opt_kind=opt_kind, opt_cid=opt_cid, opt_upg=opt_upg, opt_enc_id=opt_enc_id, opt_rid=opt_rid, opt_pid=opt_pid, opt_eid=opt_eid,
        opt_nums=opt_nums, opt_mask=opt_mask, opt_map_rc=opt_map_rc, opt_is_map=opt_is_map,
    )


def encode_shadow_batch(envs: list[MacroRunEnv], owners: list[int], overrides: list[dict]) -> dict[str, np.ndarray]:
    """Fast (~8-10x) bit-identical base-once + patch encoder for `shadow_goals` counterfactual queries."""
    # Encode the unique combat envs once (using override={} so options are skipped cleanly)
    n = len(envs)
    base = encode_run_batch(envs, overrides=[{} for _ in range(n)])
    ow = np.asarray(owners, dtype=np.int64)
    out = {k: v[ow].copy() for k, v in base.items()}
    # Precompute deck stats & Counter once per unique env that needs overrides
    deck_stats_cache: dict[int, tuple] = {}
    deck_items_cache: dict[int, list] = {}
    glob = out["glob"]
    elig_events = out["elig_events"]
    pot_id = out["pot_id"]
    rel_val = out["rel_val"]
    deck_cid = out["deck_cid"]
    deck_upg = out["deck_upg"]
    deck_enc = out["deck_enc"]
    deck_cnt = out["deck_cnt"]
    deck_grow = out["deck_grow"]

    for q, (ei, ov) in enumerate(zip(owners, overrides)):
        if not ov:
            continue
        e = envs[ei]
        changed_ev = False
        hp = e.hp
        max_hp = e.max_hp
        gold = e.gold
        pots = e.potions
        if "hp" in ov or "max_hp" in ov:
            hp = ov.get("hp", e.hp)
            max_hp = ov.get("max_hp", e.max_hp)
            glob[q, 0] = hp / max(1.0, float(max_hp))
            glob[q, 1] = np.log1p(max(0, hp)) / 5.0
            glob[q, 2] = np.log1p(max(1, max_hp)) / 5.0
            changed_ev = True
        if "gold" in ov:
            gold = ov["gold"]
            glob[q, 3] = np.log1p(max(0, gold)) / 7.0
            changed_ev = True
        if "potions" in ov:
            pots = ov["potions"]
            pot_id[q].fill(0)
            for j, p in enumerate(pots[:MAX_POTIONS]):
                pot_id[q, j] = POTION_ID.get(p, 0) + 1
            changed_ev = True
        if changed_ev:
            ds = deck_stats_cache.get(ei)
            if ds is None:
                ds = e._event_deck_stats()
                deck_stats_cache[ei] = ds
            old_s = (e.hp, e.max_hp, e.gold, e.potions)
            e.hp, e.max_hp, e.gold, e.potions = hp, max_hp, gold, pots
            elig_events[q] = e.eligible_event_mask(deck_stats=ds)
            e.hp, e.max_hp, e.gold, e.potions = old_s
        if "relic_props" in ov:
            rprops = ov["relic_props"]
            for j, r in enumerate(e.relics[:MAX_RELIC_TOK]):
                if r != "WUPPY" or e.wuppy_max_hp <= 0:
                    rel_val[q, j] = float(rprops.get(r, 0)) / 10.0
        if ov.get("extra_upg") or ov.get("drop_card"):
            base_items = deck_items_cache.get(ei)
            if base_items is None:
                base_items = list(Counter((c.cid, c.upgrade, c.enchant, c.growth) for c in e.deck).items())
                deck_items_cache[ei] = base_items
            items = list(base_items)
            if ov.get("extra_upg") and items:
                target_i = next((i for i, ((cid, up, _, _), _) in enumerate(items) if up == 0 and not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), None)
                if target_i is None:
                    target_i = next((i for i, ((_, up, _, _), _) in enumerate(items) if up == 0), None)
                if target_i is not None:
                    (cid, up, en, gr), k = items[target_i]
                    items[target_i] = ((cid, 1, en, gr), k)
            if ov.get("drop_card") and len(items) > 1:
                di = next((i for i, ((cid, _, _, _), _) in enumerate(items) if not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), 0)
                (cid, up, en, gr), k = items[di]
                if k > 1:
                    items[di] = ((cid, up, en, gr), k - 1)
                else:
                    items.pop(di)
            deck_cid[q].fill(0)
            deck_upg[q].fill(0)
            deck_enc[q].fill(0)
            deck_cnt[q].fill(0.0)
            deck_grow[q].fill(0.0)
            for j, ((cid, up, en, gr), k) in enumerate(items[:MAX_DECK_UNIQ]):
                deck_cid[q, j] = CARD_ID.get(cid, 0) + 1
                deck_upg[q, j] = min(3, max(0, up))
                deck_enc[q, j] = (ENCH_ID.get(en, 0) + 1) if en else 0
                deck_cnt[q, j] = np.log1p(k) / 2.0
                deck_grow[q, j] = np.log1p(max(0, gr)) / 3.0
    return out


def batch_trim_lens(b_np: dict[str, np.ndarray]) -> tuple[int, int, int]:
    """Compute exact CPU max active lengths `(md, mr, mm)` for left-packed deck/relic/map tokens (zero GPU sync)."""
    d_occ = (b_np["deck_cid"] > 0).any(0)
    md = int(np.flatnonzero(d_occ)[-1]) + 1 if d_occ.any() else 1
    r_occ = (b_np["rel_id"] > 0).any(0)
    mr = int(np.flatnonzero(r_occ)[-1]) + 1 if r_occ.any() else 1
    m_occ = b_np["map_tok_mask"].any(0)
    mm = int(np.flatnonzero(m_occ)[-1]) + 1 if m_occ.any() else 1
    return md, mr, mm


class MapDAGEncoder(nn.Module):
    """Vectorized bottom-up DP message-passing encoder over the exact reachable Act map DAG `(16 x 7)`.

    Sweeps rows `14 -> 1` along planar `(c-1, c, c+1)` edges and aggregates all active row-1 starts into row 0
    (Ancient), capturing joint room counts, ordering (e.g. Shop -> Elite -> Rest), and bailout fork structure.
    """

    def __init__(self, d: int, map_ctx: bool = False):
        super().__init__()
        d_m = max(32, d // 2)
        self.d_m = d_m
        self.map_ctx = bool(map_ctx)
        self.room_emb = nn.Embedding(len(ROOM_TYPES) + 1, d_m, padding_idx=0)
        self.row_emb = nn.Embedding(MAX_MAP_ROWS, d_m)
        self.col_emb = nn.Embedding(MAP_COLS, d_m)
        if self.map_ctx:
            self.ctx_gate = nn.Linear(d, d_m)
            self.ctx_proj = nn.Linear(d, d_m)
            nn.init.zeros_(self.ctx_gate.weight)
            nn.init.zeros_(self.ctx_gate.bias)
            nn.init.zeros_(self.ctx_proj.weight)
            nn.init.zeros_(self.ctx_proj.bias)
        self.dag_upd = mlp(3 * d_m + 3, 2 * d_m, d_m)
        self.row0_upd = mlp(3 * d_m, 2 * d_m, d_m)
        self.out_proj = nn.Linear(d_m, d)
        self.register_buffer("_rows_idx", torch.arange(MAX_MAP_ROWS, dtype=torch.long), persistent=False)
        self.register_buffer("_cols_idx", torch.arange(MAP_COLS, dtype=torch.long), persistent=False)

    def forward(self, map_room: torch.Tensor, map_edges: torch.Tensor, map_cur: torch.Tensor,
                ctx: torch.Tensor | None = None) -> torch.Tensor:
        # map_room: (B, 16, 7), map_edges: (B, 16, 7, 3), map_cur: (B, 2), ctx: (B, d) -> returns (B, 16, 7, d)
        # Relative distance from current row so embeddings generalize across floors
        map_room_l = map_room.long()
        map_cur_l = map_cur.long()
        rel_r = (self._rows_idx[None, :] - map_cur_l[:, 0:1]).clamp(0, MAX_MAP_ROWS - 1)  # (B, 16)
        act = (map_room > 0)
        act_f = act.float().unsqueeze(-1)
        room_h = self.room_emb(map_room_l)
        if self.map_ctx and ctx is not None:
            scale = 1.0 + 0.5 * torch.tanh(self.ctx_gate(ctx))[:, None, None, :]
            shift = self.ctx_proj(ctx)[:, None, None, :]
            room_h = room_h * scale + shift
        h0 = (
            room_h
            + self.row_emb(rel_r).unsqueeze(2)
            + self.col_emb(self._cols_idx)[None, None, :, :]
        ) * act_f

        # Hoist per-row masks/weights AND loop-invariant br/edges GEMM outside the 14-row sweep!
        edges_f = map_edges.float()
        edges_fu = edges_f.unsqueeze(-1)
        not_edges_u = (~map_edges).unsqueeze(-1)
        deg_all = edges_fu.sum(dim=3)
        has_k_all = (deg_all > 0).float()
        inv_deg_all = 1.0 / deg_all.clamp(min=1.0)
        d_m = h0.shape[-1]
        w0, b0_l = self.dag_upd[0].weight, self.dag_upd[0].bias
        pre_all = F.linear(h0, w0[:, :d_m], b0_l) + F.linear(edges_f, w0[:, 3 * d_m:])
        w_mm = w0[:, d_m:3 * d_m]

        rows_h: list[torch.Tensor | None] = [None] * MAX_MAP_ROWS
        rows_h[MAX_MAP_ROWS - 1] = h0[:, MAX_MAP_ROWS - 1]
        for r in range(MAX_MAP_ROWS - 2, 0, -1):
            nxt = rows_h[r + 1]
            assert nxt is not None
            nxt_pad = F.pad(nxt, (0, 0, 1, 1))
            kids = torch.stack([nxt_pad[:, :-2], nxt_pad[:, 1:-1], nxt_pad[:, 2:]], dim=2)  # (B, 7, 3, d_m)
            max_c = kids.masked_fill(not_edges_u[:, r], -1e4).max(dim=2).values * has_k_all[:, r]
            mean_c = (kids * edges_fu[:, r]).sum(dim=2) * inv_deg_all[:, r]
            br = h0[:, r]
            h_mid = F.relu(pre_all[:, r] + F.linear(torch.cat([max_c, mean_c], dim=-1), w_mm))
            rows_h[r] = (br + self.dag_upd[2](h_mid)) * act_f[:, r]

        # Row 0 (Ancient) connects to all active row-1 starts
        r1 = rows_h[1]
        assert r1 is not None
        m1 = act[:, 1]
        m1_f = m1.float().unsqueeze(-1)
        deg1 = m1_f.sum(dim=1, keepdim=True)
        has1 = (deg1 > 0).float()
        max_1 = r1.masked_fill(~m1.unsqueeze(-1), -1e4).max(dim=1, keepdim=True).values * has1
        mean_1 = (r1 * m1_f).sum(dim=1, keepdim=True) / deg1.clamp(min=1.0)
        b0 = h0[:, 0]
        rows_h[0] = (b0 + self.row0_upd(torch.cat([b0, max_1.expand(-1, MAP_COLS, -1), mean_1.expand(-1, MAP_COLS, -1)], dim=-1))) * act[:, 0].float().unsqueeze(-1)

        return self.out_proj(torch.stack(rows_h, dim=1))


class MacroNet(nn.Module):
    """Entity-token Transformer + lossless Act Map-DAG encoder for A10 macro (`pi_macro`, `V_macro`)."""

    def __init__(self, d: int = 128, e: int = 32, layers: int = 4, nhead: int = 4, ffn_mult: int = 2,
                 static_feats: bool = False, map_ctx: bool = False, glob_dim: int = GLOBAL_DIM, opt_enc_feat: bool = True):
        super().__init__()
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.static_feats = bool(static_feats)
        self.map_ctx = bool(map_ctx)
        self.glob_dim = int(glob_dim)
        self.opt_enc_feat = bool(opt_enc_feat)
        nm = sts2.names()
        self.card_emb = nn.Embedding(len(nm["card"]) + 1, e, padding_idx=0)
        self.upg_emb = nn.Embedding(4, 8)
        self.enc_emb = nn.Embedding(len(nm["enchantment"]) + 1, 8, padding_idx=0)
        self.rel_emb = nn.Embedding(len(nm["relic"]) + 1, e, padding_idx=0)
        self.pot_emb = nn.Embedding(len(nm["potion"]) + 1, e, padding_idx=0)
        self.boss_emb = nn.Embedding(len(nm["encounter"]) + 1, e, padding_idx=0)
        self.char_emb = nn.Embedding(max(6, len(CHARACTERS)), 16)
        self.act_emb = nn.Embedding(len(ACT_NAMES), 8)
        self.event_emb = nn.Embedding(N_EVENTS + 1, 16, padding_idx=0)
        self.opt_kind_emb = nn.Embedding(len(OPT_KINDS), 16)

        cf_d = CARD_FEAT_DIM if self.static_feats else 0
        rf_d = REL_FEAT_DIM if self.static_feats else 0
        oe_d = 8 if self.opt_enc_feat else 0
        if self.static_feats:
            c_tbl, r_tbl = _build_static_tables()
            self.register_buffer("card_feats", c_tbl, persistent=False)
            self.register_buffer("rel_feats", r_tbl, persistent=False)

        self.glob_enc = mlp(self.glob_dim + 16 + 8, d, d)
        self.boss_enc = mlp(e, d, d)
        self.deck_enc = mlp(e + 8 + 8 + 2 + cf_d, d, d)
        self.rel_enc = mlp(e + 1 + rf_d, d, d)
        self.pot_enc = mlp(e, d, d)
        self.map_enc = MapDAGEncoder(d, map_ctx=self.map_ctx)
        self.elig_ev_enc = mlp(N_EVENTS, d, d)
        self.opt_enc = mlp(16 + e + 8 + oe_d + e + e + 16 + 6 + cf_d + rf_d, 2 * d, d)

        # 9 token types: 0 global, 1 boss, 2 rem_elite, 3 deck, 4 relic, 5 potion, 6 map_node, 7 elig_events, 8 option
        self.tok_type = nn.Embedding(9, d)
        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)

        self.opt_head = mlp(2 * d, d, 1)
        self.val_head = mlp(d, d, 1)
        self._use_jagged = os.environ.get("STS2_MACRO_JAGGED", "0") == "1"

    def _run_blocks(self, x: torch.Tensor, valid: torch.Tensor, unpack_opts: torch.Tensor | None = None):
        """Run all Transformer blocks + final_norm. Returns `(g_o, o_o_or_None)`.
        When `STS2_MACRO_JAGGED=1` on CUDA, packs only valid tokens into a nested jagged tensor for true
        FlashAttention-2 varlen SDPA + zero padded FFN compute."""
        if self._use_jagged and x.is_cuda:
            lens = valid.sum(1, dtype=torch.int64)
            offsets = F.pad(lens.cumsum(0), (1, 0))
            vals = x[valid]
            nj = torch.nested.nested_tensor_from_jagged(vals, offsets)
            for blk in self.blocks:
                nj = blk.forward_jagged(nj)
            nj = self.final_norm(nj)
            out_v = nj.values()
            g_o = out_v[offsets[:-1]]
            if unpack_opts is None:
                return g_o, None
            B, M = unpack_opts.shape
            o_o = out_v.new_zeros(B, M, self.d)
            is_opt = torch.cat([valid.new_zeros(B, valid.shape[1] - M), unpack_opts], dim=1)
            o_o[unpack_opts] = out_v[is_opt[valid]]
            return g_o, o_o
        S0 = x.shape[1]
        pad_n = (-S0) % 8 if x.is_cuda else 0
        if pad_n:
            x = F.pad(x, (0, 0, 0, pad_n))
            valid = F.pad(valid, (0, pad_n), value=False)
        attn_mask = (torch.where(valid, 0.0, -1e4).to(x.dtype)[:, None, None, :]) if x.is_cuda else valid[:, None, None, :]
        for blk in self.blocks:
            x = blk(x, attn_mask)
        if pad_n:
            x = x[:, :S0]
        x = self.final_norm(x)
        return x[:, 0], (x[:, -unpack_opts.shape[1]:] if unpack_opts is not None else None)

    @torch.no_grad()
    def init_from_combat(self, combat_ckpt: str, target_rms: float = 0.35):
        """Transfer pretrained combat card/upgrade/enchant/relic/potion embeddings from an EntityTransformer checkpoint."""
        ck = torch.load(combat_ckpt, map_location="cpu", weights_only=False)
        sd = ck["net"] if isinstance(ck, dict) and "net" in ck else ck

        def _copy(dst: nn.Embedding, src: torch.Tensor, keep_pad: bool = True):
            n = min(dst.weight.shape[0], src.shape[0])
            w = src[:n].float().clone()
            d_dst, d_src = dst.weight.shape[1], w.shape[1]
            if d_src > d_dst:
                w = w[:, :d_dst]
            elif d_src < d_dst:
                pad = torch.zeros(n, d_dst - d_src, dtype=w.dtype)
                w = torch.cat([w, pad], dim=1)
            sl = w[1:] if keep_pad else w
            rms = float(sl.pow(2).mean().sqrt().item()) if sl.numel() else 1.0
            if rms > 1e-6:
                w = w * (target_rms / rms)
            if keep_pad:
                w[0].zero_()
            dst.weight[:n].copy_(w.to(dst.weight.device, dtype=dst.weight.dtype))

        if "card.card.weight" in sd:
            cw = sd["card.card.weight"].float()
            if "pile.emb.weight" in sd and sd["pile.emb.weight"].shape[0] >= cw.shape[0]:
                cw = 0.5 * (cw + sd["pile.emb.weight"][:cw.shape[0]].float())
            _copy(self.card_emb, cw, keep_pad=True)
        if "card.upg.weight" in sd:
            _copy(self.upg_emb, sd["card.upg.weight"], keep_pad=False)
        if "card.ench.weight" in sd:
            _copy(self.enc_emb, sd["card.ench.weight"], keep_pad=True)
        if "relic.emb.weight" in sd:
            _copy(self.rel_emb, sd["relic.emb.weight"][:self.rel_emb.num_embeddings], keep_pad=True)
        if "potion.weight" in sd:
            _copy(self.pot_emb, sd["potion.weight"], keep_pad=True)

    def forward(self, batch: dict[str, torch.Tensor], policy: bool = True, state_only: bool = False,
                both: bool = False, trim: tuple[int, int, int] | None = None, k_pack: int = 167,
                max_opt: int = MAX_OPTIONS):
        B = batch["glob"].shape[0]
        dev = batch["glob"].device
        tw = self.tok_type.weight
        b_idx = torch.arange(B, device=dev)

        char_a = self.char_emb(batch["char_id"].long())
        act_a = self.act_emb(batch["act_id"].long())

        boss_l = batch["boss_id"].long()
        b_p = boss_l > 0
        b_t = self.boss_enc(self.boss_emb(boss_l)) + tw[1]

        rem_el_l = batch["rem_elite_id"].long()
        el_p = rem_el_l > 0
        el_t = self.boss_enc(self.boss_emb(rem_el_l)) + tw[2]

        if trim is not None:
            md, mr, mm = trim
            deck_cid = batch["deck_cid"][:, :md].long()
            deck_upg = batch["deck_upg"][:, :md].long()
            deck_enc = batch["deck_enc"][:, :md].long()
            deck_cnt = batch["deck_cnt"][:, :md]
            deck_grow = batch["deck_grow"][:, :md]
            rel_id = batch["rel_id"][:, :mr].long()
            rel_val = batch["rel_val"][:, :mr]
            m_p = batch["map_tok_mask"][:, :mm]
            mrc = batch["map_tok_rc"][:, :mm].long()
        else:
            deck_cid = batch["deck_cid"].long()
            deck_upg = batch["deck_upg"].long()
            deck_enc = batch["deck_enc"].long()
            deck_cnt = batch["deck_cnt"]
            deck_grow = batch["deck_grow"]
            rel_id = batch["rel_id"].long()
            rel_val = batch["rel_val"]
            m_p = batch["map_tok_mask"]
            mrc = batch["map_tok_rc"].long()

        d_p = deck_cid > 0
        d_parts = [
            self.card_emb(deck_cid),
            self.upg_emb(deck_upg),
            self.enc_emb(deck_enc),
            deck_cnt.unsqueeze(-1),
            deck_grow.unsqueeze(-1),
        ]
        if self.static_feats:
            d_parts.append(self.card_feats[deck_cid])
        d_t = self.deck_enc(torch.cat(d_parts, -1)) + tw[3]

        r_p = rel_id > 0
        r_parts = [self.rel_emb(rel_id), rel_val.unsqueeze(-1)]
        if self.static_feats:
            r_parts.append(self.rel_feats[rel_id])
        r_t = self.rel_enc(torch.cat(r_parts, -1)) + tw[4]

        pot_l = batch["pot_id"].long()
        p_p = pot_l > 0
        p_t = self.pot_enc(self.pot_emb(pot_l)) + tw[5]

        ev_t = (self.elig_ev_enc(batch["elig_events"].to(batch["glob"].dtype)) + tw[7]).unsqueeze(1)
        ev_p = torch.ones(B, 1, dtype=torch.bool, device=dev)
        ones_b1 = torch.ones(B, 1, dtype=torch.bool, device=dev)
        map_cur_l = batch["map_cur"].long()

        if self.map_ctx:
            d_m = (d_t * d_p.float().unsqueeze(-1)).sum(1) / d_p.float().sum(1, keepdim=True).clamp(min=1.0)
            r_m = (r_t * r_p.float().unsqueeze(-1)).sum(1) / r_p.float().sum(1, keepdim=True).clamp(min=1.0)
            b_m = (b_t * b_p.float().unsqueeze(-1)).sum(1) / b_p.float().sum(1, keepdim=True).clamp(min=1.0)
            ent_ctx = 0.5 * d_m + 0.5 * r_m + 0.5 * b_m
        else:
            ent_ctx = None

        def _run_map(g_base: torch.Tensor):
            ctx = (g_base + ent_ctx) if ent_ctx is not None else None
            return self.map_enc(batch["map_room"], batch["map_edges"], batch["map_cur"], ctx=ctx)

        if both:
            # Share all entity embeddings across policy+V_opt and screen-invariant V_state passes
            g_raw = batch["glob"][:, :self.glob_dim]
            g_opt = self.glob_enc(torch.cat([g_raw, char_a, act_a], -1))
            g_in_st = g_raw.clone()
            g_in_st[:, 13] = 0.0
            g_st = self.glob_enc(torch.cat([g_in_st, char_a, act_a], -1))

            if self.map_ctx:
                # Stack (g_opt, g_st) into ONE 2*B MapDAGEncoder sweep instead of running the 15-row loop twice!
                ctx_both = torch.cat([g_opt + ent_ctx, g_st + ent_ctx], dim=0)
                h_map_both = self.map_enc(
                    batch["map_room"].repeat(2, 1, 1),
                    batch["map_edges"].repeat(2, 1, 1, 1),
                    batch["map_cur"].repeat(2, 1),
                    ctx=ctx_both,
                )
                h_map_opt, h_map_st = h_map_both[:B], h_map_both[B:]
            else:
                h_map_opt = _run_map(g_opt)
                h_map_st = h_map_opt

            h_cur_opt = h_map_opt[b_idx, map_cur_l[:, 0], map_cur_l[:, 1]]
            g_t_opt = (g_opt + h_cur_opt + tw[0]).unsqueeze(1)
            m_t_opt = h_map_opt[b_idx.unsqueeze(1), mrc[..., 0], mrc[..., 1]] + tw[6]

            m_opt = min(int(max_opt), MAX_OPTIONS)
            o_p = batch["opt_mask"][:, :m_opt]
            orc = batch["opt_map_rc"][:, :m_opt].long()
            o_map = h_map_opt[b_idx.unsqueeze(1), orc[..., 0], orc[..., 1]] * batch["opt_is_map"][:, :m_opt].float().unsqueeze(-1)
            opt_cid_l = batch["opt_cid"][:, :m_opt].long()
            opt_rid_l = batch["opt_rid"][:, :m_opt].long()
            o_parts = [
                self.opt_kind_emb(batch["opt_kind"][:, :m_opt].long()),
                self.card_emb(opt_cid_l),
                self.upg_emb(batch["opt_upg"][:, :m_opt].long()),
            ]
            if self.opt_enc_feat:
                o_en = batch["opt_enc_id"][:, :m_opt].long() if "opt_enc_id" in batch else opt_cid_l.new_zeros(opt_cid_l.shape)
                o_parts.append(self.enc_emb(o_en))
            o_parts.extend([
                self.rel_emb(opt_rid_l),
                self.pot_emb(batch["opt_pid"][:, :m_opt].long()),
                self.event_emb(batch["opt_eid"][:, :m_opt].long()),
                batch["opt_nums"][:, :m_opt],
            ])
            if self.static_feats:
                o_parts.append(self.card_feats[opt_cid_l])
                o_parts.append(self.rel_feats[opt_rid_l])
            o_t = self.opt_enc(torch.cat(o_parts, -1)) + o_map + tw[8]

            # Compact permutation-invariant entity packing: static k_pack (63/79/95/119) cuts attention & FFN FLOPs with zero valid-token loss!
            ent_opt = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t_opt, ev_t], 1)
            ent_p = torch.cat([b_p, el_p, d_p, r_p, p_p, m_p, ev_p], 1)
            if ent_opt.shape[1] > k_pack:
                pk_idx = torch.topk(ent_p.to(torch.uint8), k_pack, dim=1, sorted=False).indices
                ent_opt = ent_opt.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
                ent_p_pk = ent_p.gather(1, pk_idx)
            else:
                pk_idx = None
                ent_p_pk = ent_p

            x_opt = torch.cat([g_t_opt, ent_opt, o_t], 1)
            v_opt_m = torch.cat([ones_b1, ent_p_pk, o_p], 1)
            g_o, o_o = self._run_blocks(x_opt, v_opt_m, unpack_opts=o_p)
            vl_opt = self.val_head(g_o.float()).squeeze(-1)
            logits = self.opt_head(torch.cat([o_o, g_o.unsqueeze(1).expand(-1, m_opt, -1)], -1)).squeeze(-1)
            logits = logits.masked_fill(~o_p, -1e9)
            if m_opt < MAX_OPTIONS:
                logits = F.pad(logits, (0, MAX_OPTIONS - m_opt), value=-1e9)

            h_cur_st = h_map_st[b_idx, map_cur_l[:, 0], map_cur_l[:, 1]]
            g_t_st = (g_st + h_cur_st + tw[0]).unsqueeze(1)
            if not self.map_ctx:
                ent_st = ent_opt
            else:
                m_t_st = h_map_st[b_idx.unsqueeze(1), mrc[..., 0], mrc[..., 1]] + tw[6]
                ent_st = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t_st, ev_t], 1)
                if pk_idx is not None:
                    ent_st = ent_st.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
            x_st = torch.cat([g_t_st, ent_st], 1)
            v_st_m = torch.cat([ones_b1, ent_p_pk], 1)
            g_st_o, _ = self._run_blocks(x_st, v_st_m, unpack_opts=None)
            vl_st = self.val_head(g_st_o.float()).squeeze(-1)
            return logits, vl_opt, vl_st

        g_in = batch["glob"][:, :self.glob_dim]
        if state_only:
            g_in = g_in.clone()
            g_in[:, 13] = 0.0  # screen-invariant state value V_macro(state)
        g_base = self.glob_enc(torch.cat([g_in, char_a, act_a], -1))
        h_map = _run_map(g_base)
        h_cur = h_map[b_idx, map_cur_l[:, 0], map_cur_l[:, 1]]  # (B, d)
        g_t = (g_base + h_cur + tw[0]).unsqueeze(1)
        m_t = h_map[b_idx.unsqueeze(1), mrc[..., 0], mrc[..., 1]] + tw[6]

        ent = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t, ev_t], 1)
        ent_p = torch.cat([b_p, el_p, d_p, r_p, p_p, m_p, ev_p], 1)
        if ent.shape[1] > k_pack:
            pk_idx = torch.topk(ent_p.to(torch.uint8), k_pack, dim=1, sorted=False).indices
            ent = ent.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
            ent_p = ent_p.gather(1, pk_idx)

        if state_only:
            x = torch.cat([g_t, ent], 1)
            valid = torch.cat([ones_b1, ent_p], 1)
            o_p = None
            m_opt = MAX_OPTIONS
        else:
            m_opt = min(int(max_opt), MAX_OPTIONS)
            o_p = batch["opt_mask"][:, :m_opt]
            orc = batch["opt_map_rc"][:, :m_opt].long()
            o_map = h_map[b_idx.unsqueeze(1), orc[..., 0], orc[..., 1]] * batch["opt_is_map"][:, :m_opt].float().unsqueeze(-1)
            opt_cid_l = batch["opt_cid"][:, :m_opt].long()
            opt_rid_l = batch["opt_rid"][:, :m_opt].long()
            o_parts = [
                self.opt_kind_emb(batch["opt_kind"][:, :m_opt].long()),
                self.card_emb(opt_cid_l),
                self.upg_emb(batch["opt_upg"][:, :m_opt].long()),
            ]
            if self.opt_enc_feat:
                o_en = batch["opt_enc_id"][:, :m_opt].long() if "opt_enc_id" in batch else opt_cid_l.new_zeros(opt_cid_l.shape)
                o_parts.append(self.enc_emb(o_en))
            o_parts.extend([
                self.rel_emb(opt_rid_l),
                self.pot_emb(batch["opt_pid"][:, :m_opt].long()),
                self.event_emb(batch["opt_eid"][:, :m_opt].long()),
                batch["opt_nums"][:, :m_opt],
            ])
            if self.static_feats:
                o_parts.append(self.card_feats[opt_cid_l])
                o_parts.append(self.rel_feats[opt_rid_l])
            o_t = self.opt_enc(torch.cat(o_parts, -1)) + o_map + tw[8]
            x = torch.cat([g_t, ent, o_t], 1)
            valid = torch.cat([ones_b1, ent_p, o_p], 1)

        g_o, o_o = self._run_blocks(x, valid, unpack_opts=(None if (state_only or not policy) else o_p))
        v_logit = self.val_head(g_o.float()).squeeze(-1)
        if state_only or not policy:
            return None, v_logit
        logits = self.opt_head(torch.cat([o_o, g_o.unsqueeze(1).expand(-1, m_opt, -1)], -1)).squeeze(-1)
        logits = logits.masked_fill(~o_p, -1e9)
        if m_opt < MAX_OPTIONS:
            logits = F.pad(logits, (0, MAX_OPTIONS - m_opt), value=-1e9)
        return logits, v_logit


def snap_trim_bucket(trim: tuple[int, int, int]) -> tuple[int, int, int]:
    """Snap active `(md, mr, mm)` up to one of 2 static compile-friendly buckets."""
    md, mr, mm = trim
    if md <= 28 and mr <= 16 and mm <= MAX_MAP_TOK:
        return (28, 16, MAX_MAP_TOK)
    return (MAX_DECK_UNIQ, MAX_RELIC_TOK, MAX_MAP_TOK)


def pad_batch_np(b_np: dict[str, np.ndarray], target_b: int) -> dict[str, np.ndarray]:
    """Pad a numpy run batch to fixed batch size `target_b` by repeating row 0 (for static-shape torch.compile)."""
    n = b_np["glob"].shape[0]
    if n == target_b:
        return b_np
    pad = target_b - n
    out = {}
    for k, v in b_np.items():
        if pad > 0:
            rep = np.repeat(v[:1], pad, axis=0)
            out[k] = np.concatenate([v, rep], axis=0)
        else:
            out[k] = v[:target_b]
    return out


def snap_k_pack(max_ent: int) -> int:
    return 95 if max_ent <= 95 else (127 if max_ent <= 127 else 167)


def snap_max_opt(max_opt: int) -> int:
    return 16 if max_opt <= 16 else MAX_OPTIONS


def pick_greedy_action(lg_row: np.ndarray, env: MacroRunEnv) -> int:
    """Greedy macro action with hierarchical REST grouping (fixes 5.2x flat-argmax over-healing bias
    when 10-15 split UPGRADE logits compete against a single HEAL logit)."""
    n_opt = len(env.options)
    if n_opt <= 1:
        return 0
    sub = lg_row[:n_opt].astype(np.float64)
    if env.screen != "REST":
        return int(np.argmax(sub))
    m = float(np.max(sub))
    p = np.exp(sub - m)
    p /= max(float(p.sum()), 1e-12)
    g_prob: dict[str, float] = {}
    g_best: dict[str, tuple[float, int]] = {}
    for i, opt in enumerate(env.options):
        k = opt.kind
        g_prob[k] = g_prob.get(k, 0.0) + float(p[i])
        li = float(sub[i])
        if k not in g_best or li > g_best[k][0]:
            g_best[k] = (li, i)
    best_k = max(g_prob, key=lambda k: g_prob[k])
    return g_best[best_k][1]


def rest_group_logp(lg_row: np.ndarray, env: MacroRunEnv) -> np.ndarray:
    """Log-prior for 1-step macro lookahead: on REST, credits each option with its kind's total
    probability mass `log(sum_{j in kind} p_j) + (lg_i - max_{j in kind} lg_j)` so split UPGRADE
    options are not penalized by -log(15) relative to single HEAL."""
    n_opt = len(env.options)
    sub = lg_row[:n_opt].astype(np.float64)
    m = float(np.max(sub))
    lse = m + math.log(max(float(np.exp(sub - m).sum()), 1e-12))
    lp = sub - lse
    if env.screen != "REST" or n_opt <= 1:
        return lp.astype(np.float32)
    p = np.exp(lp)
    g_prob: dict[str, float] = {}
    g_max: dict[str, float] = {}
    for i, opt in enumerate(env.options):
        k = opt.kind
        g_prob[k] = g_prob.get(k, 0.0) + float(p[i])
        li = float(sub[i])
        if k not in g_max or li > g_max[k]:
            g_max[k] = li
    out = np.empty(n_opt, np.float32)
    for i, opt in enumerate(env.options):
        k = opt.kind
        out[i] = math.log(max(g_prob[k], 1e-12)) + (float(sub[i]) - g_max[k])
    return out


class StaticMacroRunner:
    """Static-shape (`dynamic=False`) torch.compile + CUDA-graph slab wrapper for MacroNet.

    Avoids PyTorch Inductor's 9.5-min SymPy `dynamic=True` stall on `MapDAGEncoder`'s 15-row loop
    by compiling static `(md, mr, mm, k_pack, max_opt)` buckets per fixed batch size (`train_b`, `pol_b`, `state_b`).
    For `eval_policy_slab`, copies the entire pinned contiguous group slab in ONE `cudaMemcpyAsync` and replays
    a captured CUDA graph (zero Python launch overhead, reads live weights in-place!).
    """

    def __init__(self, net: MacroNet, compile_cuda: bool = True, train_b: int = 1024, pol_b: int = 256, state_b: int = 1024):
        self.net = net
        self.enabled = compile_cuda and (next(net.parameters()).device.type == "cuda")
        self.train_b = train_b
        self.pol_b = pol_b
        self.state_b = state_b
        self._train_fns: dict[tuple, Any] = {}
        self._train_pol_fns: dict[tuple, Any] = {}
        self._pol_fns: dict[tuple, Any] = {}
        self._pol_slab_graphs: dict[tuple, Any] = {}
        self._state_fns: dict[tuple, Any] = {}
        self._gpool = torch.cuda.graph_pool_handle() if self.enabled else None

    def train_both(self, bt: dict[str, torch.Tensor], trim: tuple[int, int, int], max_ent: int = 167, max_opt: int = MAX_OPTIONS):
        # Runs only 4 mbs/upd (8% of minibatches); keeping it eager saves ~65s Inductor compile & ~4 GB VRAM!
        return self.net(bt, policy=True, both=True, trim=trim, k_pack=snap_k_pack(max_ent), max_opt=snap_max_opt(max_opt))

    def train_pol(self, bt: dict[str, torch.Tensor], trim: tuple[int, int, int], max_ent: int = 167, max_opt: int = MAX_OPTIONS):
        kp = snap_k_pack(max_ent)
        mo = snap_max_opt(max_opt)
        if not self.enabled or bt["glob"].shape[0] != self.train_b:
            return self.net(bt, policy=True, both=False, trim=trim, k_pack=kp, max_opt=mo)
        # Fixed full embedding slice + (kp, mo) sequence bucket -> at most 2-3 compiles total across entire run!
        key = (kp, mo)
        fn = self._train_pol_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda b, _kp=kp, _mo=mo: self.net(b, policy=True, both=False, trim=None, k_pack=_kp, max_opt=_mo), dynamic=False)
            self._train_pol_fns[key] = fn
        return fn(bt)

    def eval_policy_gpu(self, bt: dict[str, torch.Tensor], trim: tuple[int, int, int], max_ent: int = 167, max_opt: int = MAX_OPTIONS):
        n = bt["glob"].shape[0]
        if not self.enabled or n != self.pol_b:
            return self.net(bt, policy=True, trim=trim, k_pack=snap_k_pack(max_ent), max_opt=snap_max_opt(max_opt))
        # Single static bucket for frozen ref_net forward-only pass (zero entity truncation!)
        key = (n, 167, MAX_OPTIONS)
        fn = self._pol_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda b: self.net(b, policy=True, trim=None, k_pack=167, max_opt=MAX_OPTIONS), dynamic=False)
            self._pol_fns[key] = fn
        return fn(bt)

    @staticmethod
    def _unpack_slab_gpu(slab_gpu: torch.Tensor, spec: list[tuple[str, tuple[int, ...], torch.dtype, int, int]]) -> dict[str, torch.Tensor]:
        return {k: slab_gpu[off:off + nb].view(dt).reshape(shape) for k, shape, dt, off, nb in spec}

    def eval_policy_slab(self, host_slab_t: torch.Tensor, spec: list[tuple[str, tuple[int, ...], torch.dtype, int, int]],
                         trim: tuple[int, int, int], dev=DEV, amp: bool = True):
        """Copy contiguous host byte slab in 1 single H2D DMA + replay CUDA-graphed static compiled `MacroNet`."""
        n = spec[0][1][0]
        if not self.enabled or getattr(self.net, "_use_jagged", False):
            gpu_slab = host_slab_t.to(dev, non_blocking=True)
            bt = self._unpack_slab_gpu(gpu_slab, spec)
            with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=amp and dev.type == "cuda"):
                return self.net(bt, policy=True, trim=trim)
        bk = snap_trim_bucket(trim)
        gkey = (n, bk, bool(amp))
        entry = self._pol_slab_graphs.get(gkey)
        if entry is None:
            static_slab = torch.empty_like(host_slab_t, device=dev)
            static_slab.copy_(host_slab_t, non_blocking=True)
            static_bt = self._unpack_slab_gpu(static_slab, spec)
            fn = self._pol_fns.get((n, bk))
            if fn is None:
                fn = torch.compile(lambda b, _bk=bk: self.net(b, policy=True, trim=_bk), dynamic=False)
                self._pol_fns[(n, bk)] = fn
            st = torch.cuda.Stream()
            st.wait_stream(torch.cuda.current_stream())
            with torch.cuda.stream(st), torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                for _ in range(3):
                    fn(static_bt)
            torch.cuda.current_stream().wait_stream(st)
            cg = torch.cuda.CUDAGraph()
            with torch.no_grad(), torch.cuda.graph(cg, pool=self._gpool), torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                out_lg, out_vl = fn(static_bt)
            entry = (cg, static_slab, out_lg, out_vl)
            self._pol_slab_graphs[gkey] = entry
        cg, static_slab, out_lg, out_vl = entry
        static_slab.copy_(host_slab_t, non_blocking=True)
        cg.replay()
        return out_lg, out_vl

    def eval_policy(self, b_np: dict[str, np.ndarray], dev=DEV, amp: bool = True, trim: tuple[int, int, int] | None = None):
        n = b_np["glob"].shape[0]
        if trim is None:
            trim = batch_trim_lens(b_np)
        if not self.enabled or n > self.pol_b:
            bt = to_device(b_np, dev=dev)
            with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=amp and dev.type == "cuda"):
                return self.net(bt, policy=True, trim=trim)
        bk = snap_trim_bucket(trim)
        fn = self._pol_fns.get((self.pol_b, bk))
        if fn is None:
            fn = torch.compile(lambda b, _bk=bk: self.net(b, policy=True, trim=_bk), dynamic=False)
            self._pol_fns[(self.pol_b, bk)] = fn
        bt = to_device(b_np if n == self.pol_b else pad_batch_np(b_np, self.pol_b), dev=dev)
        with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=amp and dev.type == "cuda"):
            lg, vl = fn(bt)
        return (lg, vl) if n == self.pol_b else (lg[:n], vl[:n])

    def eval_state(self, b_np: dict[str, np.ndarray], dev=DEV, amp: bool = True) -> torch.Tensor:
        n = b_np["glob"].shape[0]
        trim = batch_trim_lens(b_np)
        if not self.enabled:
            bt = to_device(b_np, dev=dev)
            with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=amp and dev.type == "cuda"):
                _, vl = self.net(bt, policy=False, state_only=True, trim=trim)
            return vl
        bk = snap_trim_bucket(trim)
        fn = self._state_fns.get(bk)
        if fn is None:
            fn = torch.compile(lambda b, _bk=bk: self.net(b, policy=False, state_only=True, trim=_bk), dynamic=False)
            self._state_fns[bk] = fn
        outs = []
        for s0 in range(0, n, self.state_b):
            take = min(self.state_b, n - s0)
            sub_np = {k: v[s0:s0 + take] for k, v in b_np.items()}
            bt = to_device(pad_batch_np(sub_np, self.state_b), dev=dev)
            with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=amp and dev.type == "cuda"):
                _, vl = fn(bt)
            outs.append(vl[:take])
        return torch.cat(outs, dim=0) if len(outs) > 1 else outs[0]


def to_device(batch_np: dict[str, np.ndarray], dev=DEV) -> dict[str, torch.Tensor]:
    return {k: torch.from_numpy(v).to(dev, non_blocking=True) for k, v in batch_np.items()}


def load_macro(path: str, dev=DEV, force_map_ctx: bool = False) -> MacroNet:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    a = ck.get("args", {})
    use_ctx = bool(a.get("map_ctx", False)) or bool(force_map_ctx)
    sd = ck["net"]
    g_dim = int(a.get("glob_dim", sd["glob_enc.0.weight"].shape[1] - 24))
    has_oe = bool(a.get("opt_enc_feat", False))
    net = MacroNet(
        d=int(a.get("d", 128)), e=int(a.get("e", 32)), layers=int(a.get("layers", 4)),
        nhead=int(a.get("nhead", 4)), ffn_mult=int(a.get("ffn_mult", 2)),
        static_feats=bool(a.get("static_feats", False)),
        map_ctx=use_ctx, glob_dim=g_dim, opt_enc_feat=has_oe,
    )
    if force_map_ctx and not bool(a.get("map_ctx", False)):
        miss, unexp = net.load_state_dict(sd, strict=False)
        bad = [k for k in miss if not k.startswith(("map_enc.ctx_gate.", "map_enc.ctx_proj."))]
        assert not bad and not unexp, f"unexpected keys: miss={bad}, unexp={unexp}"
    else:
        net.load_state_dict(sd, strict=True)
    return net.to(dev).eval()
