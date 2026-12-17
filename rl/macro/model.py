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

import os
import sys
from collections import Counter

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
    OPT_KINDS,
    POTION_ID,
    RELIC_ID,
    ROOM_TYPES,
    SCREEN_IDX,
    SCREENS,
    MacroRunEnv,
)

CHAR_IDX = {c: i for i, c in enumerate(CHARACTERS)}
MAX_DECK_UNIQ = 48
MAX_RELIC_TOK = 40
MAX_REM_ELITES = 3
GLOBAL_DIM = 27


def encode_run_batch(envs: list[MacroRunEnv], overrides: list[dict] | None = None) -> dict[str, np.ndarray]:
    """Pack a list of MacroRunEnvs (optionally with lightweight counterfactual overrides for shadow pricing) into numpy tensors."""
    B = len(envs)
    char_id = np.zeros(B, np.int64)
    act_id = np.zeros(B, np.int64)
    glob = np.zeros((B, GLOBAL_DIM), np.float32)
    boss_id = np.zeros((B, 2), np.int64)
    rem_elite_id = np.zeros((B, MAX_REM_ELITES), np.int64)
    elig_events = np.zeros((B, N_EVENTS), np.float32)
    deck_cid = np.zeros((B, MAX_DECK_UNIQ), np.int64)
    deck_upg = np.zeros((B, MAX_DECK_UNIQ), np.int64)
    deck_enc = np.zeros((B, MAX_DECK_UNIQ), np.int64)
    deck_cnt = np.zeros((B, MAX_DECK_UNIQ), np.float32)
    deck_grow = np.zeros((B, MAX_DECK_UNIQ), np.float32)
    rel_id = np.zeros((B, MAX_RELIC_TOK), np.int64)
    rel_val = np.zeros((B, MAX_RELIC_TOK), np.float32)
    pot_id = np.zeros((B, MAX_POTIONS), np.int64)
    map_room = np.zeros((B, MAX_MAP_ROWS, MAP_COLS), np.int64)
    map_edges = np.zeros((B, MAX_MAP_ROWS, MAP_COLS, 3), np.bool_)
    map_cur = np.zeros((B, 2), np.int64)
    map_tok_rc = np.zeros((B, MAX_MAP_TOK, 2), np.int64)
    map_tok_mask = np.zeros((B, MAX_MAP_TOK), np.bool_)
    opt_kind = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_cid = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_upg = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_rid = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_pid = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_eid = np.zeros((B, MAX_OPTIONS), np.int64)
    opt_nums = np.zeros((B, MAX_OPTIONS, 6), np.float32)
    opt_mask = np.zeros((B, MAX_OPTIONS), np.bool_)
    opt_map_rc = np.zeros((B, MAX_OPTIONS, 2), np.int64)
    opt_is_map = np.zeros((B, MAX_OPTIONS), np.bool_)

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
        glob[b] = [
            hp / max(1.0, float(max_hp)),
            np.log1p(max(0, hp)) / 5.0,
            np.log1p(max(1, max_hp)) / 5.0,
            np.log1p(max(0, gold)) / 7.0,
            e.act / 2.0,
            e.floor / 50.0,
            e.max_energy / 5.0,
            e.base_orb_slots / 5.0,
            e.max_potion_slots / 5.0,
            len(e.deck) / 35.0,
            e.rarity_offset / 0.4,
            e.potion_chance,
            (100 + 50 * e.removals) / 300.0,
            SCREEN_IDX.get(e.screen, 0) / max(1, len(SCREENS) - 1),
            sub[0] / 8.0,  # max elites left in act
            sub[1] / 6.0,  # max campfires left in act
            sub[2] / 3.0,  # max shops left in act
            sub[3] / 10.0,  # max events left in act
            sub[5] / 6.0,  # min unavoidable elites left in act
            sub[6] / 15.0,  # floors to boss
            e.weak_left / 3.0,  # remaining easy-pool hallway fights before hard pool
            e.unknown_odds["M"],  # ? room pity odds: Monster
            e.unknown_odds["S"],  # ? room pity odds: Shop
            e.unknown_odds["T"],  # ? room pity odds: Treasure
            1.0 if e.last_room == "S" else 0.0,  # shop excluded immediately after shop
            float(e.boss_phase),  # Act 3 A10 double-boss phase (0 or 1)
            1.0 if e.darv_seen else 0.0,  # Act 2 Darv seen -> shifts Act 3 Ancient pool
        ]
        # Lossless reachable Act map DAG from current (row, col)
        rmask = e.map["reach"].get((e.row, e.col))
        if rmask is not None:
            map_room[b] = e.map["grid_room"] * rmask
            map_edges[b] = e.map["grid_edges"] & rmask[:, :, None]
            map_cur[b, 0] = e.row
            map_cur[b, 1] = e.col
            rc_all = e.map["reach_rc"][(e.row, e.col)]
            fut = rc_all[rc_all[:, 0] > e.row]
            k_tok = min(len(fut), MAX_MAP_TOK)
            if k_tok > 0:
                map_tok_rc[b, :k_tok] = fut[:k_tok]
                map_tok_mask[b, :k_tok] = True
        for j, b_enc in enumerate(e.bosses[:2]):
            boss_id[b, j] = ENC_ID.get(b_enc, 0) + 1
        # Remaining possible Act elites (no repeat until all 3 seen)
        for j, el_enc in enumerate(e.remaining_elites()[:MAX_REM_ELITES]):
            rem_elite_id[b, j] = ENC_ID.get(el_enc, 0) + 1
        # State-conditioned eligible unvisited event pool in current Act (respects gold/HP/potions overrides!)
        if ov is None:
            elig_events[b] = e.eligible_event_mask()
        else:
            old_s = (e.hp, e.max_hp, e.gold, e.potions)
            e.hp, e.max_hp, e.gold, e.potions = hp, max_hp, gold, pots
            elig_events[b] = e.eligible_event_mask()
            e.hp, e.max_hp, e.gold, e.potions = old_s
        # Compressed deck tokens (preserve permanent card growth counters too)
        cnt = Counter((c.cid, c.upgrade, c.enchant, c.growth) for c in e.deck)
        items = list(cnt.items())
        if extra_upg and items:
            # Prefer upgrading a non-starter unupgraded card (more representative than STRIKE)
            target_i = next((i for i, ((cid, up, _, _), _) in enumerate(items) if up == 0 and not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), None)
            if target_i is None:
                target_i = next((i for i, ((_, up, _, _), _) in enumerate(items) if up == 0), None)
            if target_i is not None:
                (cid, up, en, gr), k = items[target_i]
                items[target_i] = ((cid, 1, en, gr), k)
        if ov and ov.get("drop_card") and len(items) > 1:
            # Counterfactual losing a non-basic deck card (for cards_lost shadow price)
            di = next((i for i, ((cid, _, _, _), _) in enumerate(items) if not cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE"))), 0)
            (cid, up, en, gr), k = items[di]
            if k > 1:
                items[di] = ((cid, up, en, gr), k - 1)
            else:
                items.pop(di)
        for j, ((cid, up, en, gr), k) in enumerate(items[:MAX_DECK_UNIQ]):
            deck_cid[b, j] = CARD_ID.get(cid, 0) + 1
            deck_upg[b, j] = min(3, max(0, up))
            deck_enc[b, j] = (ENCH_ID.get(en, 0) + 1) if en else 0
            deck_cnt[b, j] = np.log1p(k) / 2.0
            deck_grow[b, j] = np.log1p(max(0, gr)) / 3.0
        for j, r in enumerate(e.relics[:MAX_RELIC_TOK]):
            rel_id[b, j] = RELIC_ID.get(r, 0) + 1
            if r == "WUPPY" and e.wuppy_max_hp > 0:
                rel_val[b, j] = float(e.wuppy_hp) / float(e.wuppy_max_hp)
            else:
                rel_val[b, j] = float(rprops.get(r, 0)) / 10.0
        for j, p in enumerate(pots[:MAX_POTIONS]):
            pot_id[b, j] = POTION_ID.get(p, 0) + 1
        if ov is None and e.stage == "decision":
            for j, o in enumerate(e.options[:MAX_OPTIONS]):
                opt_mask[b, j] = True
                opt_kind[b, j] = OPT_IDX[o.kind]
                opt_cid[b, j] = o.card_id
                opt_upg[b, j] = min(3, max(0, o.upgrade))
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
        opt_kind=opt_kind, opt_cid=opt_cid, opt_upg=opt_upg, opt_rid=opt_rid, opt_pid=opt_pid, opt_eid=opt_eid,
        opt_nums=opt_nums, opt_mask=opt_mask, opt_map_rc=opt_map_rc, opt_is_map=opt_is_map,
    )


class MapDAGEncoder(nn.Module):
    """Vectorized bottom-up DP message-passing encoder over the exact reachable Act map DAG `(16 x 7)`.

    Sweeps rows `14 -> 1` along planar `(c-1, c, c+1)` edges and aggregates all active row-1 starts into row 0
    (Ancient), capturing joint room counts, ordering (e.g. Shop -> Elite -> Rest), and bailout fork structure.
    """

    def __init__(self, d: int):
        super().__init__()
        d_m = max(32, d // 2)
        self.d_m = d_m
        self.room_emb = nn.Embedding(len(ROOM_TYPES) + 1, d_m, padding_idx=0)
        self.row_emb = nn.Embedding(MAX_MAP_ROWS, d_m)
        self.col_emb = nn.Embedding(MAP_COLS, d_m)
        self.dag_upd = mlp(3 * d_m + 3, 2 * d_m, d_m)
        self.row0_upd = mlp(3 * d_m, 2 * d_m, d_m)
        self.out_proj = nn.Linear(d_m, d)

    def forward(self, map_room: torch.Tensor, map_edges: torch.Tensor, map_cur: torch.Tensor) -> torch.Tensor:
        # map_room: (B, 16, 7), map_edges: (B, 16, 7, 3), map_cur: (B, 2) -> returns (B, 16, 7, d)
        dev = map_room.device
        rows_idx = torch.arange(MAX_MAP_ROWS, device=dev)
        # Relative distance from current row so embeddings generalize across floors
        rel_r = (rows_idx[None, :] - map_cur[:, 0:1]).clamp(0, MAX_MAP_ROWS - 1)  # (B, 16)
        cols_idx = torch.arange(MAP_COLS, device=dev)
        act = (map_room > 0)
        h0 = (
            self.room_emb(map_room)
            + self.row_emb(rel_r).unsqueeze(2)
            + self.col_emb(cols_idx)[None, None, :, :]
        ) * act.float().unsqueeze(-1)

        rows_h: list[torch.Tensor | None] = [None] * MAX_MAP_ROWS
        rows_h[MAX_MAP_ROWS - 1] = h0[:, MAX_MAP_ROWS - 1]
        for r in range(MAX_MAP_ROWS - 2, 0, -1):
            nxt = rows_h[r + 1]
            assert nxt is not None
            nxt_pad = F.pad(nxt, (0, 0, 1, 1))
            kids = torch.stack([nxt_pad[:, :-2], nxt_pad[:, 1:-1], nxt_pad[:, 2:]], dim=2)  # (B, 7, 3, d_m)
            er = map_edges[:, r]  # (B, 7, 3) bool
            er_f = er.float().unsqueeze(-1)
            deg = er_f.sum(dim=2)
            has_k = (deg > 0).float()
            max_c = kids.masked_fill(~er.unsqueeze(-1), -1e4).max(dim=2).values * has_k
            mean_c = (kids * er_f).sum(dim=2) / deg.clamp(min=1.0)
            br = h0[:, r]
            rows_h[r] = (br + self.dag_upd(torch.cat([br, max_c, mean_c, er.float()], dim=-1))) * act[:, r].float().unsqueeze(-1)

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

    def __init__(self, d: int = 128, e: int = 32, layers: int = 4, nhead: int = 4, ffn_mult: int = 2):
        super().__init__()
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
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

        self.glob_enc = mlp(GLOBAL_DIM + 16 + 8, d, d)
        self.boss_enc = mlp(e, d, d)
        self.deck_enc = mlp(e + 8 + 8 + 2, d, d)
        self.rel_enc = mlp(e + 1, d, d)
        self.pot_enc = mlp(e, d, d)
        self.map_enc = MapDAGEncoder(d)
        self.elig_ev_enc = mlp(N_EVENTS, d, d)
        self.opt_enc = mlp(16 + e + 8 + e + e + 16 + 6, 2 * d, d)

        # 9 token types: 0 global, 1 boss, 2 rem_elite, 3 deck, 4 relic, 5 potion, 6 map_node, 7 elig_events, 8 option
        self.tok_type = nn.Embedding(9, d)
        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)

        self.opt_head = mlp(2 * d, d, 1)
        self.val_head = mlp(d, d, 1)

    def forward(self, batch: dict[str, torch.Tensor], policy: bool = True, state_only: bool = False):
        B = batch["glob"].shape[0]
        dev = batch["glob"].device
        tw = self.tok_type.weight
        b_idx = torch.arange(B, device=dev)

        # Bottom-up Act map DAG embeddings: (B, 16, 7, d)
        h_map = self.map_enc(batch["map_room"], batch["map_edges"], batch["map_cur"])
        h_cur = h_map[b_idx, batch["map_cur"][:, 0], batch["map_cur"][:, 1]]  # (B, d)

        g_in = batch["glob"]
        if state_only:
            g_in = g_in.clone()
            g_in[:, 13] = 0.0  # screen-invariant state value V_macro(state)
        g_t = (self.glob_enc(torch.cat([g_in, self.char_emb(batch["char_id"]), self.act_emb(batch["act_id"])], -1)) + h_cur + tw[0]).unsqueeze(1)
        b_p = batch["boss_id"] > 0
        b_t = self.boss_enc(self.boss_emb(batch["boss_id"])) + tw[1]

        el_p = batch["rem_elite_id"] > 0
        el_t = self.boss_enc(self.boss_emb(batch["rem_elite_id"])) + tw[2]

        d_p = batch["deck_cid"] > 0
        d_t = self.deck_enc(torch.cat([
            self.card_emb(batch["deck_cid"]),
            self.upg_emb(batch["deck_upg"]),
            self.enc_emb(batch["deck_enc"]),
            batch["deck_cnt"].unsqueeze(-1),
            batch["deck_grow"].unsqueeze(-1),
        ], -1)) + tw[3]

        r_p = batch["rel_id"] > 0
        r_t = self.rel_enc(torch.cat([self.rel_emb(batch["rel_id"]), batch["rel_val"].unsqueeze(-1)], -1)) + tw[4]

        p_p = batch["pot_id"] > 0
        p_t = self.pot_enc(self.pot_emb(batch["pot_id"])) + tw[5]

        m_p = batch["map_tok_mask"]
        mrc = batch["map_tok_rc"]
        m_t = h_map[b_idx.unsqueeze(1), mrc[..., 0], mrc[..., 1]] + tw[6]

        ev_t = (self.elig_ev_enc(batch["elig_events"]) + tw[7]).unsqueeze(1)
        ev_p = torch.ones(B, 1, dtype=torch.bool, device=dev)

        if state_only:
            x = torch.cat([g_t, b_t, el_t, d_t, r_t, p_t, m_t, ev_t], 1)
            valid = torch.cat([torch.ones(B, 1, dtype=torch.bool, device=dev), b_p, el_p, d_p, r_p, p_p, m_p, ev_p], 1)
        else:
            o_p = batch["opt_mask"]
            orc = batch["opt_map_rc"]
            o_map = h_map[b_idx.unsqueeze(1), orc[..., 0], orc[..., 1]] * batch["opt_is_map"].float().unsqueeze(-1)
            o_t = self.opt_enc(torch.cat([
                self.opt_kind_emb(batch["opt_kind"]),
                self.card_emb(batch["opt_cid"]),
                self.upg_emb(batch["opt_upg"]),
                self.rel_emb(batch["opt_rid"]),
                self.pot_emb(batch["opt_pid"]),
                self.event_emb(batch["opt_eid"]),
                batch["opt_nums"],
            ], -1)) + o_map + tw[8]
            x = torch.cat([g_t, b_t, el_t, d_t, r_t, p_t, m_t, ev_t, o_t], 1)
            valid = torch.cat([torch.ones(B, 1, dtype=torch.bool, device=dev), b_p, el_p, d_p, r_p, p_p, m_p, ev_p, o_p], 1)

        attn_mask = valid[:, None, None, :]
        for blk in self.blocks:
            x = blk(x, attn_mask)
        x = self.final_norm(x)

        g_o = x[:, 0]
        v_logit = self.val_head(g_o.float()).squeeze(-1)
        if state_only or not policy:
            return None, v_logit
        o_o = x[:, -MAX_OPTIONS:]
        logits = self.opt_head(torch.cat([o_o, g_o.unsqueeze(1).expand(-1, MAX_OPTIONS, -1)], -1)).squeeze(-1)
        logits = logits.masked_fill(~o_p, -1e9)
        return logits, v_logit


def to_device(batch_np: dict[str, np.ndarray], dev=DEV) -> dict[str, torch.Tensor]:
    return {k: torch.from_numpy(v).to(dev, non_blocking=True) for k, v in batch_np.items()}


def load_macro(path: str, dev=DEV) -> MacroNet:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    a = ck.get("args", {})
    net = MacroNet(d=int(a.get("d", 128)), e=int(a.get("e", 32)), layers=int(a.get("layers", 4)), nhead=int(a.get("nhead", 4)), ffn_mult=int(a.get("ffn_mult", 2)))
    net.load_state_dict(ck["net"], strict=True)
    return net.to(dev).eval()
