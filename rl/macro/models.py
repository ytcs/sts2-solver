"""Macro neural architectures (`MacroNet`, `MapDAGEncoder`, `PredLiteNet`) over Rust `sts2.BatchMacroEnv`.

- Shares ONE static card/relic feature table loaded directly from `data/catalog.json`.
- Weight-compatible (`strict=True`) with `models/macro_v7_bc_clean.pt` and `PredLiteNet` v2 checkpoints.
- Handles both `state_only=True` Afterstate Value `V(s')` and full policy+value `pi(a|s), V(s)` queries.
"""

from __future__ import annotations

import json
import os

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

import sts2
from rl.combat import heads as H
from rl.combat.models import TxBlock, mlp
from rl.common.device import DEV, amp_ctx

MC = sts2.macro_consts()
BASE_GLOBAL_DIM = int(MC["BASE_GLOBAL_DIM"])
MICRO_GLOB_DIM = int(MC["MICRO_GLOB_DIM"])
GLOBAL_DIM = int(MC["GLOBAL_DIM"])
MAX_DECK_UNIQ = int(MC["MAX_DECK_UNIQ"])
MAX_RELIC_TOK = int(MC["MAX_RELIC_TOK"])
MAX_OPTIONS = int(MC["MAX_OPTIONS"])
MAX_MAP_ROWS = int(MC["MAX_MAP_ROWS"])
MAP_COLS = int(MC["MAP_COLS"])
MAX_MAP_TOK = int(MC["MAX_MAP_TOK"])
N_EVENTS_DIM = int(MC["N_EVENTS_DIM"])
CHARACTERS = tuple(MC["CHARACTERS"])
ACT_NAMES = tuple(MC["ACT_NAMES"])
MAX_POTIONS = sts2.layout()["consts"]["MAX_POTIONS"]

N_ROOM_TYPES = 8
N_OPT_KINDS = 12
SCREEN_REST = 2  # Rust macro_run::SCREEN_REST (0=MAP, 1=CARD_REWARD, 2=REST, ...)

CARD_TYPES = ("Attack", "Skill", "Power", "Status", "Curse", "Quest")
CARD_RARITIES = ("Basic", "Common", "Uncommon", "Rare", "Ancient")
REL_RARITIES = ("Starter", "Common", "Uncommon", "Rare", "Shop", "Ancient", "Event")
CARD_FEAT_DIM = len(CARD_TYPES) + (len(CARD_RARITIES) + 1) + 4  # 16
REL_FEAT_DIM = len(REL_RARITIES)  # 7

PL_DECK_SLOTS = 48
PL_REL_SLOTS = 32
PL_SCALAR_DIM = 14

_STATIC_TABLES: tuple[torch.Tensor, torch.Tensor] | None = None


def static_feature_tables() -> tuple[torch.Tensor, torch.Tensor]:
    """Build ONE shared `(card_feats, rel_feats)` metadata table from `data/catalog.json`."""
    global _STATIC_TABLES
    if _STATIC_TABLES is not None:
        return _STATIC_TABLES
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    cat = json.load(open(os.path.join(root, "data", "catalog.json")))
    card_meta = {c["id"]: c for pool in cat["cards"].values() for c in pool}
    rel_rar = {r["id"]: r.get("rarity", "") for pool in cat["relics"].values() for r in pool}
    nm = sts2.names()
    ct_i = {k: i for i, k in enumerate(CARD_TYPES)}
    cr_i = {k: i for i, k in enumerate(CARD_RARITIES)}
    rr_i = {k: i for i, k in enumerate(REL_RARITIES)}

    c_tbl = np.zeros((len(nm["card"]) + 1, CARD_FEAT_DIM), np.float32)
    off = len(CARD_TYPES) + len(CARD_RARITIES) + 1
    for idx, cid in enumerate(nm["card"], start=1):
        meta = card_meta.get(cid)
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
        c_tbl[idx, off + 0] = 0.0 if (unplay or is_x) else float(np.clip(float(cost) / 3.0, 0.0, 2.0))
        c_tbl[idx, off + 1] = 1.0 if is_x else 0.0
        c_tbl[idx, off + 2] = 1.0 if unplay else 0.0
        c_tbl[idx, off + 3] = 1.0 if cid.startswith(("STRIKE_", "DEFEND_", "ASCENDERS_BANE")) else 0.0

    r_tbl = np.zeros((len(nm["relic"]) + 1, REL_FEAT_DIM), np.float32)
    for idx, rid in enumerate(nm["relic"], start=1):
        ri = rr_i.get(rel_rar.get(rid, ""), -1)
        if ri >= 0:
            r_tbl[idx, ri] = 1.0
    _STATIC_TABLES = (torch.from_numpy(c_tbl), torch.from_numpy(r_tbl))
    return _STATIC_TABLES


class MapDAGEncoder(nn.Module):
    """Bottom-up DP message-passing encoder over the exact reachable Act map DAG `(17 x 7)`."""

    def __init__(self, d: int, map_ctx: bool = True):
        super().__init__()
        d_m = max(32, d // 2)
        self.d_m = d_m
        self.map_ctx = bool(map_ctx)
        self.room_emb = nn.Embedding(N_ROOM_TYPES + 1, d_m, padding_idx=0)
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

    def forward(self, map_room: torch.Tensor, map_edges: torch.Tensor, map_cur: torch.Tensor, ctx: torch.Tensor | None = None) -> torch.Tensor:
        map_room_l = map_room.long()
        map_cur_l = map_cur.long()
        rel_r = (self._rows_idx[None, :] - map_cur_l[:, 0:1]).clamp(0, MAX_MAP_ROWS - 1)
        act = map_room > 0
        act_f = act.float().unsqueeze(-1)
        room_h = self.room_emb(map_room_l)
        if self.map_ctx and ctx is not None:
            room_h = room_h * (1.0 + 0.5 * torch.tanh(self.ctx_gate(ctx))[:, None, None, :]) + self.ctx_proj(ctx)[:, None, None, :]
        h0 = (room_h + self.row_emb(rel_r).unsqueeze(2) + self.col_emb(self._cols_idx)[None, None, :, :]) * act_f

        edges_b = map_edges.bool()
        edges_f = edges_b.float()
        edges_fu = edges_f.unsqueeze(-1)
        not_edges_u = (~edges_b).unsqueeze(-1)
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
            kids = torch.stack([nxt_pad[:, :-2], nxt_pad[:, 1:-1], nxt_pad[:, 2:]], dim=2)
            max_c = kids.masked_fill(not_edges_u[:, r], -1e4).max(dim=2).values * has_k_all[:, r]
            mean_c = (kids * edges_fu[:, r]).sum(dim=2) * inv_deg_all[:, r]
            h_mid = F.relu(pre_all[:, r] + F.linear(torch.cat([max_c, mean_c], dim=-1), w_mm))
            rows_h[r] = (h0[:, r] + self.dag_upd[2](h_mid)) * act_f[:, r]

        r1 = rows_h[1]
        assert r1 is not None
        m1 = act[:, 1]
        m1_f = m1.float().unsqueeze(-1)
        deg1 = m1_f.sum(dim=1, keepdim=True)
        max_1 = r1.masked_fill(~m1.unsqueeze(-1), -1e4).max(dim=1, keepdim=True).values * (deg1 > 0).float()
        mean_1 = (r1 * m1_f).sum(dim=1, keepdim=True) / deg1.clamp(min=1.0)
        b0 = h0[:, 0]
        rows_h[0] = (b0 + self.row0_upd(torch.cat([b0, max_1.expand(-1, MAP_COLS, -1), mean_1.expand(-1, MAP_COLS, -1)], dim=-1))) * act[:, 0].float().unsqueeze(-1)
        return self.out_proj(torch.stack(rows_h, dim=1))


class MacroNet(nn.Module):
    """Entity-token Transformer + Act Map-DAG encoder for A10 macro (`pi(a|s)` & Afterstate Value `V(s')`)."""

    def __init__(
        self,
        d: int = 192,
        e: int = 48,
        layers: int = 4,
        nhead: int = 6,
        ffn_mult: int = 2,
        static_feats: bool = True,
        map_ctx: bool = True,
        glob_dim: int = GLOBAL_DIM,
        opt_enc_feat: bool = True,
        n_events: int = N_EVENTS_DIM,
    ):
        super().__init__()
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.static_feats = bool(static_feats)
        self.map_ctx = bool(map_ctx)
        self.glob_dim = int(glob_dim)
        self.opt_enc_feat = bool(opt_enc_feat)
        self.n_events = int(n_events)

        nm = sts2.names()
        self.card_emb = nn.Embedding(len(nm["card"]) + 1, e, padding_idx=0)
        self.upg_emb = nn.Embedding(4, 8)
        self.enc_emb = nn.Embedding(len(nm["enchantment"]) + 1, 8, padding_idx=0)
        self.rel_emb = nn.Embedding(len(nm["relic"]) + 1, e, padding_idx=0)
        self.pot_emb = nn.Embedding(len(nm["potion"]) + 1, e, padding_idx=0)
        self.boss_emb = nn.Embedding(len(nm["encounter"]) + 1, e, padding_idx=0)
        self.char_emb = nn.Embedding(max(6, len(CHARACTERS)), 16)
        self.act_emb = nn.Embedding(len(ACT_NAMES), 8)
        self.event_emb = nn.Embedding(self.n_events + 1, 16, padding_idx=0)
        self.opt_kind_emb = nn.Embedding(N_OPT_KINDS, 16)

        cf_d = CARD_FEAT_DIM if self.static_feats else 0
        rf_d = REL_FEAT_DIM if self.static_feats else 0
        oe_d = 8 if self.opt_enc_feat else 0
        if self.static_feats:
            c_tbl, r_tbl = static_feature_tables()
            self.register_buffer("card_feats", c_tbl, persistent=False)
            self.register_buffer("rel_feats", r_tbl, persistent=False)

        self.glob_enc = mlp(self.glob_dim + 16 + 8, d, d)
        self.boss_enc = mlp(e, d, d)
        self.deck_enc = mlp(e + 8 + 8 + 2 + cf_d, d, d)
        self.rel_enc = mlp(e + 1 + rf_d, d, d)
        self.pot_enc = mlp(e, d, d)
        self.map_enc = MapDAGEncoder(d, map_ctx=self.map_ctx)
        self.elig_ev_enc = mlp(self.n_events, d, d)
        self.opt_enc = mlp(16 + e + 8 + oe_d + e + e + 16 + 6 + cf_d + rf_d, 2 * d, d)

        self.tok_type = nn.Embedding(9, d)
        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)
        self.opt_head = mlp(2 * d, d, 1)
        self.val_head = mlp(d, d, 1)

    def _run_blocks(self, x: torch.Tensor, valid: torch.Tensor, n_opt: int = 0) -> tuple[torch.Tensor, torch.Tensor | None]:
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
        return x[:, 0], (x[:, -n_opt:] if n_opt > 0 else None)

    def _align_events(self, ev: torch.Tensor, dtype: torch.dtype) -> torch.Tensor:
        w = ev.shape[1]
        if w == self.n_events:
            return ev.to(dtype)
        if w > self.n_events:
            return ev[:, :self.n_events].to(dtype)
        return F.pad(ev.to(dtype), (0, self.n_events - w))

    def _encode_options(self, batch: dict[str, torch.Tensor], h_map: torch.Tensor, b_idx: torch.Tensor, tw8: torch.Tensor, m_opt: int):
        o_p = batch["opt_mask"][:, :m_opt].bool()
        orc = batch["opt_map_rc"][:, :m_opt].long()
        o_map = h_map[b_idx.unsqueeze(1), orc[..., 0].clamp(0, MAX_MAP_ROWS - 1), orc[..., 1].clamp(0, MAP_COLS - 1)] * batch["opt_is_map"][:, :m_opt].float().unsqueeze(-1)
        opt_cid_l = batch["opt_cid"][:, :m_opt].long().clamp(0, self.card_emb.num_embeddings - 1)
        opt_rid_l = batch["opt_rid"][:, :m_opt].long().clamp(0, self.rel_emb.num_embeddings - 1)
        o_parts = [
            self.opt_kind_emb(batch["opt_kind"][:, :m_opt].long().clamp(0, N_OPT_KINDS - 1)),
            self.card_emb(opt_cid_l),
            self.upg_emb(batch["opt_upg"][:, :m_opt].long().clamp(0, 3)),
        ]
        if self.opt_enc_feat:
            o_en = batch["opt_enc_id"][:, :m_opt].long().clamp(0, self.enc_emb.num_embeddings - 1) if "opt_enc_id" in batch else opt_cid_l.new_zeros(opt_cid_l.shape)
            o_parts.append(self.enc_emb(o_en))
        o_parts.extend([
            self.rel_emb(opt_rid_l),
            self.pot_emb(batch["opt_pid"][:, :m_opt].long().clamp(0, self.pot_emb.num_embeddings - 1)),
            self.event_emb(batch["opt_eid"][:, :m_opt].long().clamp(0, self.n_events)),
            batch["opt_nums"][:, :m_opt],
        ])
        if self.static_feats:
            o_parts.append(self.card_feats[opt_cid_l])
            o_parts.append(self.rel_feats[opt_rid_l])
        return self.opt_enc(torch.cat(o_parts, -1)) + o_map + tw8, o_p

    def forward(
        self,
        batch: dict[str, torch.Tensor],
        policy: bool = True,
        state_only: bool = False,
        both: bool = False,
        k_pack: int = 127,
        max_opt: int = MAX_OPTIONS,
    ):
        B = batch["glob"].shape[0]
        dev = batch["glob"].device
        tw = self.tok_type.weight
        b_idx = torch.arange(B, device=dev)

        char_a = self.char_emb(batch["char_id"].long().clamp(0, self.char_emb.num_embeddings - 1))
        act_a = self.act_emb(batch["act_id"].long().clamp(0, self.act_emb.num_embeddings - 1))

        boss_l = batch["boss_id"].long().clamp(0, self.boss_emb.num_embeddings - 1)
        b_p = boss_l > 0
        b_t = self.boss_enc(self.boss_emb(boss_l)) + tw[1]

        rem_el_l = batch["rem_elite_id"].long().clamp(0, self.boss_emb.num_embeddings - 1)
        el_p = rem_el_l > 0
        el_t = self.boss_enc(self.boss_emb(rem_el_l)) + tw[2]

        deck_cid = batch["deck_cid"].long().clamp(0, self.card_emb.num_embeddings - 1)
        d_p = deck_cid > 0
        d_parts = [
            self.card_emb(deck_cid),
            self.upg_emb(batch["deck_upg"].long().clamp(0, 3)),
            self.enc_emb(batch["deck_enc"].long().clamp(0, self.enc_emb.num_embeddings - 1)),
            batch["deck_cnt"].unsqueeze(-1),
            batch["deck_grow"].unsqueeze(-1),
        ]
        if self.static_feats:
            d_parts.append(self.card_feats[deck_cid])
        d_t = self.deck_enc(torch.cat(d_parts, -1)) + tw[3]

        rel_id = batch["rel_id"].long().clamp(0, self.rel_emb.num_embeddings - 1)
        r_p = rel_id > 0
        r_parts = [self.rel_emb(rel_id), batch["rel_val"].unsqueeze(-1)]
        if self.static_feats:
            r_parts.append(self.rel_feats[rel_id])
        r_t = self.rel_enc(torch.cat(r_parts, -1)) + tw[4]

        pot_l = batch["pot_id"].long().clamp(0, self.pot_emb.num_embeddings - 1)
        p_p = pot_l > 0
        p_t = self.pot_enc(self.pot_emb(pot_l)) + tw[5]

        ev_t = (self.elig_ev_enc(self._align_events(batch["elig_events"], batch["glob"].dtype)) + tw[7]).unsqueeze(1)
        ones_b1 = torch.ones(B, 1, dtype=torch.bool, device=dev)
        map_cur_l = batch["map_cur"].long()
        mrc = batch["map_tok_rc"].long()
        m_p = batch["map_tok_mask"].bool()

        if self.map_ctx:
            d_m = (d_t * d_p.float().unsqueeze(-1)).sum(1) / d_p.float().sum(1, keepdim=True).clamp(min=1.0)
            r_m = (r_t * r_p.float().unsqueeze(-1)).sum(1) / r_p.float().sum(1, keepdim=True).clamp(min=1.0)
            b_m = (b_t * b_p.float().unsqueeze(-1)).sum(1) / b_p.float().sum(1, keepdim=True).clamp(min=1.0)
            ent_ctx = 0.5 * d_m + 0.5 * r_m + 0.5 * b_m
        else:
            ent_ctx = None

        g_raw = batch["glob"][:, :self.glob_dim]
        if both:
            g_opt = self.glob_enc(torch.cat([g_raw, char_a, act_a], -1))
            g_in_st = g_raw.clone()
            g_in_st[:, 13] = 0.0
            g_st = self.glob_enc(torch.cat([g_in_st, char_a, act_a], -1))
            if self.map_ctx:
                hm = self.map_enc(
                    batch["map_room"].repeat(2, 1, 1),
                    batch["map_edges"].repeat(2, 1, 1, 1),
                    batch["map_cur"].repeat(2, 1),
                    ctx=torch.cat([g_opt + ent_ctx, g_st + ent_ctx], dim=0),
                )
                h_map_opt, h_map_st = hm[:B], hm[B:]
            else:
                h_map_opt = h_map_st = self.map_enc(batch["map_room"], batch["map_edges"], batch["map_cur"], ctx=None)

            g_t_opt = (g_opt + h_map_opt[b_idx, map_cur_l[:, 0].clamp(0, MAX_MAP_ROWS - 1), map_cur_l[:, 1].clamp(0, MAP_COLS - 1)] + tw[0]).unsqueeze(1)
            m_t_opt = h_map_opt[b_idx.unsqueeze(1), mrc[..., 0].clamp(0, MAX_MAP_ROWS - 1), mrc[..., 1].clamp(0, MAP_COLS - 1)] + tw[6]
            ent_opt = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t_opt, ev_t], 1)
            ent_p = torch.cat([b_p, el_p, d_p, r_p, p_p, m_p, ones_b1], 1)
            pk_idx = torch.topk(ent_p.to(torch.uint8), k_pack, dim=1, sorted=False).indices if ent_opt.shape[1] > k_pack else None
            if pk_idx is not None:
                ent_opt = ent_opt.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
                ent_p = ent_p.gather(1, pk_idx)

            m_opt = min(int(max_opt), MAX_OPTIONS)
            o_t, o_p = self._encode_options(batch, h_map_opt, b_idx, tw[8], m_opt)
            g_o, o_o = self._run_blocks(torch.cat([g_t_opt, ent_opt, o_t], 1), torch.cat([ones_b1, ent_p, o_p], 1), n_opt=m_opt)
            vl_opt = self.val_head(g_o.float()).squeeze(-1)
            logits = self.opt_head(torch.cat([o_o, g_o.unsqueeze(1).expand(-1, m_opt, -1)], -1)).squeeze(-1).masked_fill(~o_p, -1e9)
            if m_opt < MAX_OPTIONS:
                logits = F.pad(logits, (0, MAX_OPTIONS - m_opt), value=-1e9)

            g_t_st = (g_st + h_map_st[b_idx, map_cur_l[:, 0].clamp(0, MAX_MAP_ROWS - 1), map_cur_l[:, 1].clamp(0, MAP_COLS - 1)] + tw[0]).unsqueeze(1)
            if self.map_ctx:
                m_t_st = h_map_st[b_idx.unsqueeze(1), mrc[..., 0].clamp(0, MAX_MAP_ROWS - 1), mrc[..., 1].clamp(0, MAP_COLS - 1)] + tw[6]
                ent_st = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t_st, ev_t], 1)
                if pk_idx is not None:
                    ent_st = ent_st.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
            else:
                ent_st = ent_opt
            g_st_o, _ = self._run_blocks(torch.cat([g_t_st, ent_st], 1), torch.cat([ones_b1, ent_p], 1), n_opt=0)
            return logits, vl_opt, self.val_head(g_st_o.float()).squeeze(-1)

        g_in = g_raw.clone() if state_only else g_raw
        if state_only:
            g_in[:, 13] = 0.0
        g_base = self.glob_enc(torch.cat([g_in, char_a, act_a], -1))
        h_map = self.map_enc(batch["map_room"], batch["map_edges"], batch["map_cur"], ctx=(g_base + ent_ctx) if ent_ctx is not None else None)
        g_t = (g_base + h_map[b_idx, map_cur_l[:, 0].clamp(0, MAX_MAP_ROWS - 1), map_cur_l[:, 1].clamp(0, MAP_COLS - 1)] + tw[0]).unsqueeze(1)
        m_t = h_map[b_idx.unsqueeze(1), mrc[..., 0].clamp(0, MAX_MAP_ROWS - 1), mrc[..., 1].clamp(0, MAP_COLS - 1)] + tw[6]
        ent = torch.cat([b_t, el_t, d_t, r_t, p_t, m_t, ev_t], 1)
        ent_p = torch.cat([b_p, el_p, d_p, r_p, p_p, m_p, ones_b1], 1)
        if ent.shape[1] > k_pack:
            pk_idx = torch.topk(ent_p.to(torch.uint8), k_pack, dim=1, sorted=False).indices
            ent = ent.gather(1, pk_idx.unsqueeze(-1).expand(-1, -1, self.d))
            ent_p = ent_p.gather(1, pk_idx)

        if state_only:
            g_o, _ = self._run_blocks(torch.cat([g_t, ent], 1), torch.cat([ones_b1, ent_p], 1), n_opt=0)
            return None, self.val_head(g_o.float()).squeeze(-1)

        m_opt = min(int(max_opt), MAX_OPTIONS)
        o_t, o_p = self._encode_options(batch, h_map, b_idx, tw[8], m_opt)
        g_o, o_o = self._run_blocks(torch.cat([g_t, ent, o_t], 1), torch.cat([ones_b1, ent_p, o_p], 1), n_opt=(m_opt if policy else 0))
        v_logit = self.val_head(g_o.float()).squeeze(-1)
        if not policy:
            return None, v_logit
        logits = self.opt_head(torch.cat([o_o, g_o.unsqueeze(1).expand(-1, m_opt, -1)], -1)).squeeze(-1).masked_fill(~o_p, -1e9)
        if m_opt < MAX_OPTIONS:
            logits = F.pad(logits, (0, MAX_OPTIONS - m_opt), value=-1e9)
        return logits, v_logit


class _ResMLP(nn.Module):
    def __init__(self, d: int, dropout: float = 0.0):
        super().__init__()
        self.norm = nn.LayerNorm(d)
        self.fc1 = nn.Linear(d, d * 2)
        self.fc2 = nn.Linear(d * 2, d)
        self.drop = nn.Dropout(dropout) if dropout > 0.0 else nn.Identity()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x + self.drop(self.fc2(self.drop(F.gelu(self.fc1(self.norm(x))))))


class _QueryCrossAttn(nn.Module):
    def __init__(self, d_tok: int, nhead: int = 4):
        super().__init__()
        self.nhead = nhead
        self.hd = d_tok // nhead
        self.nq = nn.LayerNorm(d_tok)
        self.nk = nn.LayerNorm(d_tok)
        self.q_proj = nn.Linear(d_tok, d_tok)
        self.kv_proj = nn.Linear(d_tok, 2 * d_tok)
        self.o_proj = nn.Linear(d_tok, d_tok)
        self.ffn_n = nn.LayerNorm(d_tok)
        self.ffn = nn.Sequential(nn.Linear(d_tok, d_tok * 2), nn.GELU(), nn.Linear(d_tok * 2, d_tok))

    def forward(self, q: torch.Tensor, kv: torch.Tensor, kv_mask: torch.Tensor) -> torch.Tensor:
        B, K, D = q.shape
        S = kv.shape[1]
        qh = self.q_proj(self.nq(q)).view(B, K, self.nhead, self.hd).transpose(1, 2)
        kh, vh = self.kv_proj(self.nk(kv)).view(B, S, 2, self.nhead, self.hd).unbind(2)
        safe_mask = kv_mask.clone()
        safe_mask[:, 0] = True
        out = F.scaled_dot_product_attention(qh, kh.transpose(1, 2), vh.transpose(1, 2), attn_mask=safe_mask[:, None, None, :])
        q = q + self.o_proj(out.transpose(1, 2).contiguous().view(B, K, D))
        return q + self.ffn(self.ffn_n(q))


class PredLiteNet(nn.Module):
    """Fast DeepSet + K-Query Synergy Cross-Attention combat outcome oracle (~0.3ms/256 probes on GPU)."""

    def __init__(self, d: int = 256, e: int = 48, n_blocks: int = 3, version: int = 2, dropout: float = 0.0, res_cap: float = 0.0):
        super().__init__()
        self.d, self.e, self.n_blocks = d, e, n_blocks
        self.version = int(version)
        self.dropout = float(dropout)
        self.res_cap = float(res_cap)
        self.n_sr = len(sts2.SETUP_RELICS)

        nm = sts2.names()
        self.card_emb = nn.Embedding(len(nm["card"]) + 1, e, padding_idx=0)
        self.upg_emb = nn.Embedding(4, 12)
        self.enc_emb = nn.Embedding(len(nm["enchantment"]) + 1, 12, padding_idx=0)
        self.rel_emb = nn.Embedding(len(nm["relic"]) + 1, e, padding_idx=0)
        self.pot_emb = nn.Embedding(len(nm["potion"]) + 1, 32, padding_idx=0)
        self.boss_enc_emb = nn.Embedding(len(nm["encounter"]) + 1, 64, padding_idx=0)
        self.char_emb = nn.Embedding(max(6, len(CHARACTERS)), 24)

        if self.version >= 2:
            c_tbl, r_tbl = static_feature_tables()
            self.register_buffer("card_feat_tbl", c_tbl, persistent=False)
            self.register_buffer("rel_feat_tbl", r_tbl, persistent=False)
            c_in_dim = e + CARD_FEAT_DIM + 12 + 12 + 1
            r_in_dim = e + REL_FEAT_DIM
            self.k_queries = 4
            self.q_seed = nn.Parameter(torch.randn(1, self.k_queries, d // 2) * 0.02)
            self.q_ctx_proj = nn.Linear(64 + 24 + PL_SCALAR_DIM + 8, d // 2)
            self.q_attn1 = _QueryCrossAttn(d // 2, nhead=4)
            self.q_attn2 = _QueryCrossAttn(d // 2, nhead=4)
            extra_in = self.k_queries * (d // 2) + 8
        else:
            c_in_dim = e + 12 + 12 + 1
            r_in_dim = e
            extra_in = 0

        self.card_proj = nn.Sequential(nn.Linear(c_in_dim, d // 2), nn.GELU(), nn.Linear(d // 2, d // 2))
        self.rel_proj = nn.Sequential(nn.Linear(r_in_dim, d // 2), nn.GELU(), nn.Linear(d // 2, d // 2))
        self.pot_proj = nn.Sequential(nn.Linear(32, 64), nn.GELU(), nn.Linear(64, 64))

        in_dim = 5 * (d // 2) + 64 + 64 + 24 + PL_SCALAR_DIM + 16 + extra_in + (H.NC if self.res_cap > 0.0 else 0)
        self.goal_proj = nn.Sequential(nn.Linear(H.HP_KNOTS + H.N_GLOBAL_W + MAX_POTIONS, 32), nn.GELU(), nn.Linear(32, 16))
        self.in_proj = nn.Sequential(nn.Linear(in_dim, d), nn.GELU())
        self.blocks = nn.ModuleList([_ResMLP(d, dropout=self.dropout) for _ in range(n_blocks)])
        self.final_norm = nn.LayerNorm(d)
        self.outcome_head = nn.Linear(d, H.NC)
        if self.res_cap > 0.0:
            nn.init.zeros_(self.outcome_head.weight)
            nn.init.zeros_(self.outcome_head.bias)
        self.res_head = nn.Linear(d, H.N_GLOBAL_W)
        self.pot_keep_head = nn.Sequential(nn.Linear(d + 64 + 1, 64), nn.GELU(), nn.Linear(64, 1))
        self.sr_head = nn.Linear(d, self.n_sr)

    def forward(self, b: dict[str, torch.Tensor], goals: dict[str, torch.Tensor] | None = None, base_P: torch.Tensor | None = None):
        dc = b["deck_cid"].long().clamp(0, self.card_emb.num_embeddings - 1)
        d_mask = (dc > 0).float()
        cnt = b["deck_cnt"].float() * d_mask
        tot_cards = cnt.sum(1, keepdim=True).clamp(min=1.0)
        d_enc = b["deck_enc"].long().clamp(0, self.enc_emb.num_embeddings - 1)

        if self.version >= 2:
            cf = self.card_feat_tbl[dc]
            c_in = torch.cat([
                self.card_emb(dc), cf.to(self.card_emb.weight.dtype),
                self.upg_emb(b["deck_upg"].long().clamp(0, 3)), self.enc_emb(d_enc),
                torch.log1p(cnt).unsqueeze(-1) / 2.0,
            ], dim=-1)
        else:
            cf = None
            c_in = torch.cat([
                self.card_emb(dc), self.upg_emb(b["deck_upg"].long().clamp(0, 3)),
                self.enc_emb(d_enc), torch.log1p(cnt).unsqueeze(-1) / 2.0,
            ], dim=-1)
        ch = self.card_proj(c_in)
        cw = cnt.unsqueeze(-1)
        d_mean = (ch * cw).sum(1) / tot_cards
        d_sum = (ch * cw).sum(1) / 10.0
        d_max = ch.masked_fill(d_mask.unsqueeze(-1) < 0.5, -1e4).max(1).values * (d_mask.sum(1, keepdim=True) > 0).float()

        rid = b["rel_id"].long().clamp(0, self.rel_emb.num_embeddings - 1)
        r_mask_b = rid > 0
        r_mask = r_mask_b.float().unsqueeze(-1)
        r_in = torch.cat([self.rel_emb(rid), self.rel_feat_tbl[rid].to(self.rel_emb.weight.dtype)], dim=-1) if self.version >= 2 else self.rel_emb(rid)
        rh = self.rel_proj(r_in) * r_mask
        r_sum = rh.sum(1) / 5.0
        r_mean = rh.sum(1) / r_mask.sum(1).clamp(min=1.0)

        pid = b["pot_id"].long().clamp(0, self.pot_emb.num_embeddings - 1)
        ph = self.pot_proj(self.pot_emb(pid)) * (pid > 0).float().unsqueeze(-1)
        p_sum = ph.sum(1) / 2.0

        B = dc.shape[0]
        if goals is not None:
            g_in = torch.cat([goals["hp_knots"], goals["global_w"], goals["pot_keep"]], dim=-1)
            pk_in = goals["pot_keep"]
        else:
            g_in = dc.new_zeros((B, H.HP_KNOTS + H.N_GLOBAL_W + MAX_POTIONS), dtype=ch.dtype)
            pk_in = dc.new_full((B, MAX_POTIONS), 0.06, dtype=ch.dtype)
        g_h = self.goal_proj(g_in.to(ch.dtype))

        enc_e = self.boss_enc_emb(b["enc_id"].long().clamp(0, self.boss_enc_emb.num_embeddings - 1))
        char_e = self.char_emb(b["char_id"].long().clamp(0, self.char_emb.num_embeddings - 1))
        scal_t = b["scal"].to(ch.dtype)
        feats = [d_mean, d_sum, d_max, r_sum, r_mean, p_sum, enc_e, char_e, scal_t, g_h]

        if self.version >= 2:
            w_norm = cw / tot_cards.unsqueeze(-1)
            comp = torch.cat([
                (cf[:, :, 0:1] * w_norm).sum(1), (cf[:, :, 1:2] * w_norm).sum(1),
                (cf[:, :, 2:3] * w_norm).sum(1), (cf[:, :, 4:5] * w_norm).sum(1),
                (cf[:, :, 8:9] * w_norm).sum(1), (cf[:, :, 9:10] * w_norm).sum(1),
                (((d_enc > 0).float().unsqueeze(-1)) * w_norm).sum(1),
                (cf[:, :, 12:13] * w_norm).sum(1),
            ], dim=-1).to(ch.dtype)
            ctx = self.q_ctx_proj(torch.cat([enc_e, char_e, scal_t, comp], dim=-1))
            q = self.q_seed.expand(B, -1, -1) + ctx.unsqueeze(1)
            kv = torch.cat([ch, rh], dim=1)
            kv_m = torch.cat([dc > 0, r_mask_b], dim=1)
            q = self.q_attn2(self.q_attn1(q, kv, kv_m), kv, kv_m)
            feats.extend([comp, q.reshape(B, -1)])

        if self.res_cap > 0.0:
            feats.append(base_P.to(ch.dtype) if base_P is not None else dc.new_full((B, H.NC), 1.0 / H.NC, dtype=ch.dtype))
        h = self.in_proj(torch.cat(feats, dim=-1))
        for blk in self.blocks:
            h = blk(h)
        hf = self.final_norm(h).float()
        ol = self.outcome_head(hf)
        if self.res_cap > 0.0 and base_P is not None:
            ol = torch.log(base_P.float().clamp(min=1e-6)) + self.res_cap * torch.tanh(ol / self.res_cap)
        rn = self.res_head(hf)
        pk_ctx = torch.cat([hf.unsqueeze(1).expand(-1, MAX_POTIONS, -1), ph.float(), (pk_in.float() * 3.0).unsqueeze(-1)], dim=-1)
        return ol, rn, self.pot_keep_head(pk_ctx).squeeze(-1), self.sr_head(hf)


def pick_actions(
    logits: np.ndarray,
    opt_mask: np.ndarray,
    opt_kind: np.ndarray,
    screens: np.ndarray,
    greedy: bool = True,
    rng: np.random.Generator | None = None,
) -> np.ndarray:
    """Select actions from macro logits with hierarchical REST grouping (prevents SMITH mass dilution)."""
    B = logits.shape[0]
    out = np.zeros(B, np.int32)
    for i in range(B):
        m = opt_mask[i].astype(bool)
        idx = np.flatnonzero(m)
        if len(idx) <= 1:
            out[i] = int(idx[0]) if len(idx) else 0
            continue
        sub = logits[i, idx].astype(np.float64)
        sub -= sub.max()
        p = np.exp(sub)
        p /= max(float(p.sum()), 1e-12)
        if not greedy and rng is not None:
            out[i] = int(idx[int(rng.choice(len(idx), p=p))])
            continue
        if int(screens[i]) != SCREEN_REST:
            out[i] = int(idx[int(np.argmax(sub))])
            continue
        # Hierarchical REST grouping: sum prob mass per opt_kind, pick best option inside winning kind
        g_prob: dict[int, float] = {}
        g_best: dict[int, tuple[float, int]] = {}
        for pos, a_i in enumerate(idx):
            k = int(opt_kind[i, a_i])
            g_prob[k] = g_prob.get(k, 0.0) + float(p[pos])
            li = float(sub[pos])
            if k not in g_best or li > g_best[k][0]:
                g_best[k] = (li, int(a_i))
        best_k = max(g_prob, key=lambda k: g_prob[k])
        out[i] = g_best[best_k][1]
    return out


def rest_group_logp(logits_row: np.ndarray, opt_mask_row: np.ndarray, opt_kind_row: np.ndarray, is_rest: bool) -> np.ndarray:
    """Prior log-probabilities with hierarchical REST grouping for Afterstate/CRN blending."""
    idx = np.flatnonzero(opt_mask_row.astype(bool))
    out = np.full(len(logits_row), -1e9, np.float32)
    if len(idx) == 0:
        return out
    sub = logits_row[idx].astype(np.float64)
    m = float(sub.max())
    lse = m + float(np.log(max(float(np.exp(sub - m).sum()), 1e-12)))
    lp = sub - lse
    if not is_rest or len(idx) <= 1:
        out[idx] = lp.astype(np.float32)
        return out
    p = np.exp(lp)
    g_prob: dict[int, float] = {}
    g_max: dict[int, float] = {}
    for pos, a_i in enumerate(idx):
        k = int(opt_kind_row[a_i])
        g_prob[k] = g_prob.get(k, 0.0) + float(p[pos])
        if k not in g_max or float(sub[pos]) > g_max[k]:
            g_max[k] = float(sub[pos])
    for pos, a_i in enumerate(idx):
        k = int(opt_kind_row[a_i])
        out[a_i] = float(np.log(max(g_prob[k], 1e-12)) + (float(sub[pos]) - g_max[k]))
    return out


def snap_k_pack(obs_np: dict[str, np.ndarray]) -> int:
    """Exact zero-truncation entity sequence bucket (64 / 96 / 128) for `MacroNet`."""
    cnt = (
        (obs_np["boss_id"] > 0).sum(1)
        + (obs_np["rem_elite_id"] > 0).sum(1)
        + (obs_np["deck_cid"] > 0).sum(1)
        + (obs_np["rel_id"] > 0).sum(1)
        + (obs_np["pot_id"] > 0).sum(1)
        + obs_np["map_tok_mask"].astype(np.bool_).sum(1)
        + 1
    )
    mx = int(cnt.max()) if len(cnt) else 1
    return 64 if mx <= 64 else (96 if mx <= 96 else 128)


class CompiledMacroRunner:
    """Static-bucket `torch.compile(dynamic=False)` wrapper for `MacroNet` (1.6x-2.3x faster on GPU)."""

    _EVAL_BUCKETS = (64, 128, 256, 512, 1024)

    def __init__(self, net: MacroNet, dev: torch.device = DEV, amp: bool = True, enable_compile: bool = True):
        self.net = net
        self.dev = dev
        self.amp = bool(amp and dev.type == "cuda")
        self.enabled = bool(enable_compile and dev.type == "cuda")
        self._st_fns: dict[tuple[int, int], object] = {}
        self._pol_fns: dict[tuple[int, int], object] = {}
        self._tr_fns: dict[tuple[int, int], object] = {}

    @staticmethod
    def _pad_bt(bt: dict[str, torch.Tensor], bk: int) -> dict[str, torch.Tensor]:
        n = int(bt["glob"].shape[0])
        if n == bk:
            return bt
        pad = bk - n
        return {k: torch.cat([v, v[:1].expand((pad,) + v.shape[1:])], dim=0) for k, v in bt.items()}

    @torch.no_grad()
    def eval_state(self, obs_np: dict[str, np.ndarray], batch: int = 1024) -> np.ndarray:
        n = int(obs_np["glob"].shape[0])
        if n == 0:
            return np.zeros(0, np.float32)
        kp = snap_k_pack(obs_np)
        out = np.empty(n, np.float32)
        for s0 in range(0, n, batch):
            s1 = min(s0 + batch, n)
            m = s1 - s0
            bt = {k: torch.from_numpy(v[s0:s1]).to(self.dev, non_blocking=True) for k, v in obs_np.items()}
            if self.enabled and m <= self._EVAL_BUCKETS[-1]:
                bk = next(b for b in self._EVAL_BUCKETS if b >= m)
                fn = self._st_fns.get((bk, kp))
                if fn is None:
                    fn = torch.compile(lambda b_, _kp=kp: torch.sigmoid(self.net(b_, policy=False, state_only=True, k_pack=_kp)[1].float()), dynamic=False)
                    self._st_fns[(bk, kp)] = fn
                with amp_ctx(self.amp, self.dev):
                    out[s0:s1] = fn(self._pad_bt(bt, bk))[:m].cpu().numpy()
            else:
                with amp_ctx(self.amp, self.dev):
                    _, vl = self.net(bt, policy=False, state_only=True, k_pack=kp)
                out[s0:s1] = torch.sigmoid(vl.float()).cpu().numpy()
        return out

    @torch.no_grad()
    def eval_policy(self, obs_np: dict[str, np.ndarray], batch: int = 512) -> np.ndarray:
        n = int(obs_np["glob"].shape[0])
        if n == 0:
            return np.zeros((0, MAX_OPTIONS), np.float32)
        kp = snap_k_pack(obs_np)
        out = np.empty((n, MAX_OPTIONS), np.float32)
        for s0 in range(0, n, batch):
            s1 = min(s0 + batch, n)
            m = s1 - s0
            bt = {k: torch.from_numpy(v[s0:s1]).to(self.dev, non_blocking=True) for k, v in obs_np.items()}
            if self.enabled and m <= self._EVAL_BUCKETS[-1]:
                bk = next(b for b in self._EVAL_BUCKETS if b >= m)
                fn = self._pol_fns.get((bk, kp))
                if fn is None:
                    fn = torch.compile(lambda b_, _kp=kp: self.net(b_, policy=True, k_pack=_kp)[0].float(), dynamic=False)
                    self._pol_fns[(bk, kp)] = fn
                with amp_ctx(self.amp, self.dev):
                    out[s0:s1] = fn(self._pad_bt(bt, bk))[:m].cpu().numpy()
            else:
                with amp_ctx(self.amp, self.dev):
                    lg = self.net(bt, policy=True, k_pack=kp)[0]
                out[s0:s1] = lg.float().cpu().numpy()
        return out

    def train_both(self, bt: dict[str, torch.Tensor], mb: int, kp: int = 128):
        if not self.enabled or int(bt["glob"].shape[0]) != mb:
            return self.net(bt, policy=True, both=True, k_pack=kp)
        key = (mb, kp)
        fn = self._tr_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda b_, _kp=kp: self.net(b_, policy=True, both=True, k_pack=_kp), dynamic=False)
            self._tr_fns[key] = fn
        return fn(bt)


def load_macro(path: str, dev: torch.device = DEV) -> MacroNet:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    a = ck.get("args", {})
    sd = ck["net"] if "net" in ck else ck
    g_dim = int(a.get("glob_dim", sd["glob_enc.0.weight"].shape[1] - 24))
    n_ev = int(sd["elig_ev_enc.0.weight"].shape[1])
    net = MacroNet(
        d=int(a.get("d", 192)),
        e=int(a.get("e", 48)),
        layers=int(a.get("layers", 4)),
        nhead=int(a.get("nhead", 6)),
        ffn_mult=int(a.get("ffn_mult", 2)),
        static_feats=bool(a.get("static_feats", True)),
        map_ctx=bool(a.get("map_ctx", True)),
        glob_dim=g_dim,
        opt_enc_feat=bool(a.get("opt_enc_feat", True)),
        n_events=n_ev,
    )
    net.load_state_dict(sd, strict=True)
    return net.to(dev).eval()


def load_pred_lite(path: str, dev: torch.device = DEV) -> PredLiteNet:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    a = ck.get("args", {})
    sd = ck["net"] if "net" in ck else ck
    net = PredLiteNet(
        d=int(a.get("d", 256)),
        e=int(a.get("e", 48)),
        n_blocks=int(a.get("n_blocks", 3)),
        version=int(a.get("version", 2)),
        dropout=float(a.get("dropout", 0.0)),
        res_cap=float(a.get("res_cap", 0.0)),
    )
    net.load_state_dict(sd, strict=True)
    return net.to(dev).eval()
