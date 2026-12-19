"""obs_v4 combat networks: `EntityTransformer` (policy + distributional outcome/goals value) & `FastRollNet`.

Weight-compatible (`strict=True`) with `models/exit_v14.pt` (`EntityTransformer`, 5,383,981 params).
"""

from __future__ import annotations

import math

import torch
import torch.nn as nn
import torch.nn.functional as F

import sts2
from rl.common.device import DEV
from . import heads as H

LAY = sts2.layout()
C = LAY["consts"]
SEC = {n: (o, s) for n, o, s in LAY["sections"]}
SEC_SL = {n: slice(o, o + s) for n, (o, s) in SEC.items()}

DERIVED_FLAG = (1, 4, 5, 9)
DERIVED_NUM = (0, 2, 3, 6, 7, 8)
X_POW, X_PILE = 24, 40
X_PILEX, X_REL = 32, 16
N_CTYPE, N_RARITY = 7, 11
DEATH_KINDS = 5
DEATH_NUM = (1, 2, 4, 7, 8, 9)


def S(x: torch.Tensor) -> torch.Tensor:
    return torch.sign(x) * torch.log1p(x.abs())


def scale(x: torch.Tensor, div: torch.Tensor, rec: torch.Tensor) -> torch.Tensor:
    return x * rec if x.is_cuda else x / div


def sl(obs: torch.Tensor, name: str, sec=SEC) -> torch.Tensor:
    o, s = sec[name]
    return obs[:, o:o + s]


def mlp(i: int, h: int, o: int) -> nn.Sequential:
    return nn.Sequential(nn.Linear(i, h), nn.ReLU(), nn.Linear(h, o))


def zlin(i: int, o: int) -> nn.Linear:
    m = nn.Linear(i, o, bias=False)
    nn.init.zeros_(m.weight)
    return m


def mlp_x(m: nn.Sequential, x: torch.Tensor, side: torch.Tensor) -> torch.Tensor:
    return m[2](F.relu(m[0](x) + side))


def lethal_scale(d: torch.Tensor) -> torch.Tensor:
    num = torch.cat([d[..., 0:1], d[..., 2:4], d[..., 6:9]], -1)
    flg = torch.cat([d[..., 1:2], d[..., 4:6], d[..., 9:10]], -1)
    return torch.cat([S(num) / 2.0, num.clamp(-20, 20) / 20.0, flg], -1)


class Bag(nn.Module):
    def __init__(self, n: int, e: int, channels: int):
        super().__init__()
        self.n, self.k = n + 1, channels
        self.emb = nn.Embedding(self.k * self.n, e, padding_idx=0)
        self.register_buffer("offs", torch.arange(self.k).view(1, 1, -1) * self.n, persistent=False)

    def forward(self, ids: torch.Tensor, w: torch.Tensor) -> torch.Tensor:
        lead = ids.shape[:-1]
        L = ids.shape[-1]
        ids = ids.reshape(-1, L)
        w = w.reshape(-1, L, self.k)
        nz = ids > 0
        full = (ids.unsqueeze(-1) + self.offs * nz.unsqueeze(-1)).reshape(-1, L * self.k)
        psw = (w * nz.unsqueeze(-1)).reshape(-1, L * self.k)
        if L == 1:
            emb = F.embedding(full, self.emb.weight, padding_idx=0)
            out = (emb * psw.unsqueeze(-1)).sum(1)
            return out.view(*lead, self.emb.embedding_dim)
        out = F.embedding_bag(full, self.emb.weight, per_sample_weights=psw, mode="sum", padding_idx=0)
        return out.view(*lead, self.emb.embedding_dim)


class PowerPool(nn.Module):
    def __init__(self, n_powers: int, e: int):
        super().__init__()
        self.bag = Bag(n_powers, e, 4)

    def forward(self, pw: torch.Tensor, spw: torch.Tensor | None = None) -> torch.Tensor:
        pid = pw[..., 0].long().clamp(0, self.bag.n - 1)
        a = pw[..., 1]
        if spw is None:
            spw = S(pw)
        f = [torch.ones_like(a), spw[..., 1] / 2.0, a.clamp(-10, 10) / 10.0, spw[..., 2] / 2.0]
        return self.bag(pid, torch.stack(f, -1))


class CardEnc(nn.Module):
    def __init__(self, d: int, e: int, nx: int = 0, x4: int = 0):
        super().__init__()
        if nx:
            self.x = zlin(nx, 2 * d)
        self.x4 = x4
        if x4:
            self.x_v4 = zlin(x4, 2 * d)
        self.card = nn.Embedding(C["N_CARDS"] + 1, e, padding_idx=0)
        self.upg = nn.Embedding(4, 8)
        self.ench = nn.Embedding(C["N_ENCHANTMENTS"] + 1, 8)
        self.aff = nn.Embedding(C["N_AFFLICTIONS"] + 1, 8)
        self.net = mlp(e + 24 + 8 + 16, 2 * d, d)
        self.register_buffer("bit_idx", torch.arange(8), persistent=False)
        self.register_buffer("num_div", torch.tensor([1.0, 1.0, 2.0, 2.0, 2.0, 2.0, 2.0, 1.0, 1.0, 2.0, 1.0, 1.0, 1.0, 2.0, 2.0, 1.0]), persistent=False)
        self.register_buffer("num_rec", self.num_div.reciprocal(), persistent=False)

    def forward(self, f: torch.Tensor, extra: torch.Tensor, sf=None, sextra=None, xin=None) -> torch.Tensor:
        cid = f[..., 0].long().clamp(0, self.card.num_embeddings - 1)
        kw = f[..., 4].long().unsqueeze(-1)
        bits = ((kw >> self.bit_idx) & 1).float()
        if sf is None:
            sf = S(f)
        if sextra is None:
            sextra = S(extra[..., :2])
        parts = [
            sf[..., 2:3], f[..., 3:4], sf[..., 6:11], (f[..., 0:1] > 0).float(), sextra,
            (f[..., 2:3] < 0).float(), torch.sign(f[..., 6:7]), extra[..., 2:3], sf[..., 12:15],
        ]
        num = scale(torch.cat(parts, -1), self.num_div, self.num_rec)
        x = torch.cat([
            self.card(cid),
            self.upg(f[..., 1].long().clamp(0, 3)),
            self.ench(f[..., 5].long().clamp(0, self.ench.num_embeddings - 1)),
            self.aff(f[..., 11].long().clamp(0, self.aff.num_embeddings - 1)),
            bits, num,
        ], -1)
        if xin is None:
            return self.net(x)
        side = self.x(xin)
        if self.x4:
            side = side + self.x_v4(f[..., 15:15 + self.x4])
        return mlp_x(self.net, x, side)


class TxBlock(nn.Module):
    def __init__(self, d: int, nhead: int = 4, ffn_mult: int = 2):
        super().__init__()
        assert d % nhead == 0, (d, nhead)
        self.d, self.nhead, self.hd = d, nhead, d // nhead
        self.n1 = nn.LayerNorm(d)
        self.qkv = nn.Linear(d, 3 * d, bias=False)
        self.proj = nn.Linear(d, d, bias=False)
        self.n2 = nn.LayerNorm(d)
        self.ffn = nn.Sequential(nn.Linear(d, d * ffn_mult), nn.GELU(), nn.Linear(d * ffn_mult, d))

    def forward(self, x: torch.Tensor, attn_mask: torch.Tensor) -> torch.Tensor:
        B, S_, D = x.shape
        q, k, v = self.qkv(self.n1(x)).view(B, S_, 3, self.nhead, self.hd).unbind(2)
        y = F.scaled_dot_product_attention(q.transpose(1, 2), k.transpose(1, 2), v.transpose(1, 2), attn_mask=attn_mask)
        x = x + self.proj(y.transpose(1, 2).reshape(B, S_, D))
        return x + self.ffn(self.n2(x))


class CrossBlock(nn.Module):
    def __init__(self, d: int, nhead: int = 4, ffn_mult: int = 2):
        super().__init__()
        self.d, self.nhead, self.hd = d, nhead, d // nhead
        self.nq = nn.LayerNorm(d)
        self.nkv = nn.LayerNorm(d)
        self.q = nn.Linear(d, d, bias=False)
        self.kv = nn.Linear(d, 2 * d, bias=False)
        self.proj = nn.Linear(d, d, bias=False)
        self.n2 = nn.LayerNorm(d)
        self.ffn = nn.Sequential(nn.Linear(d, d * ffn_mult), nn.GELU(), nn.Linear(d * ffn_mult, d))

    def forward(self, qx: torch.Tensor, kvx: torch.Tensor, attn_mask: torch.Tensor) -> torch.Tensor:
        B, Q_, D = qx.shape
        S_ = kvx.shape[1]
        q = self.q(self.nq(qx)).view(B, Q_, self.nhead, self.hd).transpose(1, 2)
        k, v = self.kv(self.nkv(kvx)).view(B, S_, 2, self.nhead, self.hd).unbind(2)
        y = F.scaled_dot_product_attention(q, k.transpose(1, 2), v.transpose(1, 2), attn_mask=attn_mask)
        qx = qx + self.proj(y.transpose(1, 2).reshape(B, Q_, D))
        return qx + self.ffn(self.n2(qx))


class EntityTransformer(nn.Module):
    """Character-agnostic entity-token transformer over obs_v4 with entity-attached macro goals."""

    def __init__(self, d: int = 192, e: int = 48, layers: int = 6, nhead: int = 6, ffn_mult: int = 2, heads: bool = True, entity_goals: bool = True):
        super().__init__()
        self.arch = "transformer"
        self.obs = 4
        self.entity_goals = bool(entity_goals)
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.C, self.SEC = C, SEC
        self.heads = heads

        self.pp_player, self.pp_enemy, self.pp_osty = (PowerPool(C["N_POWERS"], e) for _ in range(3))
        self.px_player, self.px_enemy, self.px_osty = (Bag(C["N_POWERS"], X_POW, 4) for _ in range(3))
        cx = X_POW + 2 * len(DERIVED_NUM) + len(DERIVED_FLAG) + e + 1
        self.relic_x = Bag(C["N_RELICS"], X_REL, 2)
        self.relic_status = Bag(C["N_RELICS"], X_REL, 2)
        self.pet_mon = nn.Embedding(C["N_MONSTERS"] + 1, e, padding_idx=0)
        self.death_kind = nn.Embedding(DEATH_KINDS, 4)
        self.pile_x = Bag(C["N_CARDS"], X_PILE, 2)
        self.pilex = nn.Linear(e + 8 + 8 + 6, X_PILEX)
        self.pilex_v4 = nn.Linear(12, X_PILEX, bias=False)
        self.card = CardEnc(d, e, nx=N_CTYPE + N_RARITY + 2 * (e + 3 + 2) + 2, x4=C["CARD_F"] - 15)
        self.mon = nn.Embedding(C["N_MONSTERS"] + 1, e, padding_idx=0)
        self.kind = nn.Embedding(16, 8)
        self.node = nn.Embedding(C["LOOK_NODES"] + 8, 8, padding_idx=0)
        self.relic = Bag(C["N_RELICS"], e, 2)
        self.potion = nn.Embedding(C["N_POTIONS"] + 1, e, padding_idx=0)
        self.potion_enc = mlp(e + (2 if self.entity_goals else 1), d, d)
        self.orb = nn.Embedding(C["N_ORBS"] + 2, 4, padding_idx=0)
        self.pile = Bag(C["N_CARDS"], e, 2)
        self.pile_enc = nn.ModuleList([mlp(e + 1 + X_PILE + X_PILEX, d, d) for _ in range(3)])
        self.pile_mean_enc = nn.ModuleList([zlin(e + X_PILE + 2, d) for _ in range(3)])
        n_player_in = (
            8 + 5 + 3 + 3 * e + C["MAX_ORBS"] * 4 + C["MAX_ORBS"] * 2 + 1 + 4 + e
            + 2 * cx + X_REL + C["PLAYERX_F"] + 2 + e + 3 + e + X_REL + C["KNOWN_TOP_MAX"] * (e + 2)
        )
        self.player_enc = mlp(n_player_in, 2 * d, d)
        n_enemy_in = e + e + 7 + 3 * (8 + 3) + 4 * 8 + C["LOOK_H"] * (C["LOOK_NODES"] + 1) + C["MOVE_STATE_F"] * 8 + cx + 4 + len(DEATH_NUM) + 3 + 2
        self.enemy_enc = mlp(n_enemy_in, 2 * d, d)
        self.doom_v4 = zlin(3, d)
        pnames = sts2.names()["power"]
        self._doom_pid = (pnames.index("DOOM_POWER") + 1) if "DOOM_POWER" in pnames else -1
        self.price_enc = mlp((H.HP_KNOTS + H.N_GLOBAL_W) if self.entity_goals else H.PRICE_DIM, d, d)
        self.dec_src = nn.Embedding(10, 8)
        base = [0, 0, C["N_CARDS"], C["N_CARDS"] + C["N_POTIONS"], C["N_CARDS"] + C["N_POTIONS"] + C["N_RELICS"]]
        self.register_buffer("src_base", torch.tensor(base), persistent=False)
        self.src_id = nn.Embedding(base[-1] + C["N_MONSTERS"] + 1, 8, padding_idx=0)
        self.played = nn.Linear(d, d)
        self.cand_sum = nn.Linear(d, d)
        self.dec_enc = mlp(8 + 7 + 8, d, d)
        self.tok_type = nn.Embedding(10 if self.entity_goals else 9, d)
        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)
        self.cand_cross = CrossBlock(d, nhead=nhead, ffn_mult=ffn_mult)

        self.u_card = mlp(d, d, d)
        self.v_tgt = mlp(d, d, d)
        self.v_none = nn.Parameter(torch.zeros(d))
        self.b_card = mlp(d, d, 1)
        self.x_tgt = nn.Linear(2, 1, bias=False)
        self.u_pot = mlp(d, d, d)
        self.b_pot = mlp(2 * d + 1, d, 1) if self.entity_goals else mlp(d, d, 1)
        self.disc_pot = mlp(2 * d + 1, d, 1) if self.entity_goals else mlp(d, d, 1)
        self.pick = mlp(3 * d, d, 1)
        self.confirm = mlp(3 * d, d, 1)
        self.end = mlp(3 * d, d, 1)

        self.value = mlp(3 * d, 2 * d, 1)
        if heads:
            self.outcome = mlp(3 * d, 2 * d, H.NC)
        self.res_head = mlp(3 * d, d, H.N_GLOBAL_W if self.entity_goals else H.N_RES)
        if self.entity_goals:
            sr_list = sts2.SETUP_RELICS
            self.n_sr = len(sr_list)
            self.register_buffer("setup_rid", torch.tensor([rid + 1 for rid, _ in sr_list], dtype=torch.long), persistent=False)
            self.register_buffer("setup_period", torch.tensor([per for _, per in sr_list], dtype=torch.float32), persistent=False)
            self.sr_emb = nn.Embedding(self.n_sr, e)
            self.sr_enc = mlp(e + 6, d, d)
            self.pot_keep_head = mlp(2 * d + 1, d, 1)
            self.relic_hit_head = mlp(2 * d + 1, d, 1)
            self.register_buffer("default_hp_knots", torch.tensor(H.DEFAULT_HP_KNOTS.tolist()), persistent=False)
            self.register_buffer("default_global_w", torch.tensor(H.DEFAULT_GLOBAL_W.tolist()), persistent=False)
            self.register_buffer("global_scale", torch.tensor(H.GLOBAL_SCALE.tolist()), persistent=False)

        self.register_buffer("default_price", torch.tensor(H.DEFAULT_LINEAR_PRICE.tolist()), persistent=False)
        self.register_buffer("price_scale", torch.tensor(H.PRICE_SCALE.tolist()), persistent=False)
        self.register_buffer("sc_div", torch.tensor([3.0, 1.0, 3.0, 1.0, 1.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("esc_div", torch.tensor([3.0, 1.0, 3.0, 3.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("inum_div", torch.tensor([2.0, 1.0]), persistent=False)
        for k in ("sc", "esc", "inum"):
            self.register_buffer(f"{k}_rec", getattr(self, f"{k}_div").reciprocal(), persistent=False)
        self._pile_fused_w = None
        self._pile_fused_ver = None

    def train(self, mode: bool = True):
        self._pile_fused_ver = None
        return super().train(mode)

    def sync_eval_caches(self):
        w1, w2 = self.pile.emb.weight, self.pile_x.emb.weight
        ver = (w1._version, w2._version)
        fw = self._pile_fused_w
        if fw is None or fw.device != w1.device or fw.dtype != w1.dtype or fw.shape != (w1.shape[0], w1.shape[1] + w2.shape[1]):
            with torch.no_grad():
                self._pile_fused_w = torch.cat([w1, w2], dim=-1).contiguous()
            self._pile_fused_ver = ver
        elif self._pile_fused_ver != ver:
            with torch.no_grad():
                torch.cat([w1, w2], dim=-1, out=fw)
            self._pile_fused_ver = ver
        return self._pile_fused_w

    def _v3_creatures(self, obs, pw, E):
        B, P = obs.shape[0], C["OBS_POWERS"]
        cx = obs[:, SEC_SL["creature_x"]].view(B, C["OBS_CREATURES"], C["CX_F"])
        cx = torch.cat([cx[:, :1 + E], cx[:, -1:]], 1)
        a, x2 = pw[..., 1], cx[..., :P]
        ch = torch.stack([torch.ones_like(a), a.clamp(-50, 50) / 50.0, S(x2) / 2.0, x2.clamp(-50, 50) / 50.0], -1)
        pid = pw[..., 0].long().clamp(0, C["N_POWERS"])
        xp = self.px_player(pid[:, :1], ch[:, :1])
        xe = self.px_enemy(pid[:, 1:1 + E], ch[:, 1:1 + E])
        xo = self.px_osty(pid[:, -1:], ch[:, -1:])
        dv = lethal_scale(cx[..., P + 2:])
        cr = self.card.card(cx[..., P].long().clamp(0, C["N_CARDS"]))
        per = torch.cat([torch.cat([xp, xe, xo], 1), dv, cr, cx[..., P + 1:P + 2]], -1)
        return torch.cat([per[:, 0], per[:, -1]], -1), per[:, 1:1 + E]

    def _v4_death(self, obs, pl, E):
        x = obs[:, SEC_SL["enemy_death_x"]].view(obs.shape[0], C["OBS_MAX_ENEMIES"], C["DEATH_F"])[:, :E]
        margin = (x[..., 4] - (pl[:, 0] + pl[:, 2]).unsqueeze(1)) * (x[..., 4] > 0).to(x.dtype)
        dnum = torch.cat([x[..., 1:3], x[..., 4:5], x[..., 7:10]], -1)
        dflg = torch.cat([x[..., 3:4], x[..., 5:7]], -1)
        return torch.cat([
            self.death_kind(x[..., 0].long().clamp(0, DEATH_KINDS - 1)), S(dnum) / 3.0, dflg,
            (S(margin) / 3.0).unsqueeze(-1), (margin.clamp(-20, 20) / 20.0).unsqueeze(-1),
        ], -1)

    def _v4_player(self, obs, rid):
        B, P, PF = obs.shape[0], C["OBS_POWERS"], C["POWER_F"]
        px = S(obs[:, SEC_SL["player_x"]]) / 2.0
        ar = obs[:, SEC_SL["arrows"]]
        arrows = torch.stack([(ar == 1).sum(1), (ar == 2).sum(1)], -1).to(obs.dtype) / 4.0
        pets = obs[:, SEC_SL["pets"]].view(B, C["OBS_PETS"], C["PET_F"])
        present = (pets[..., 0] > 0).to(obs.dtype).unsqueeze(-1)
        pet = torch.cat([
            self.pet_mon(pets[..., 0].long().clamp(0, C["N_MONSTERS"])), S(pets[..., 1:4]) / 3.0,
            self.pp_osty(pets[..., 4:4 + P * PF].reshape(B, -1, P, PF)),
        ], -1)
        st = obs[:, SEC_SL["relic_status"]]
        rs = self.relic_status(rid, torch.stack([(st == 1).to(obs.dtype), (st == 2).to(obs.dtype)], -1))
        return torch.cat([px, arrows, (pet * present).sum(1), rs], -1)

    def _known_top(self, obs):
        x = obs[:, SEC_SL["known_top"]].view(obs.shape[0], C["KNOWN_TOP_MAX"], C["CARD_F"])
        present = (x[..., :1] > 0).to(obs.dtype)
        f = torch.cat([self.card.card(x[..., 0].long().clamp(0, C["N_CARDS"])), x[..., 1:2], present], -1) * present
        return f.flatten(1)

    def _pile_extras(self, px):
        px = px.view(px.shape[0], -1, C["PILEX_F"])
        ce = self.card
        f = torch.cat([
            ce.card(px[..., 0].long().clamp(0, C["N_CARDS"])),
            ce.ench(px[..., 2].long().clamp(0, ce.ench.num_embeddings - 1)),
            ce.aff(px[..., 4].long().clamp(0, ce.aff.num_embeddings - 1)),
            px[..., 1:2], S(torch.cat([px[..., 3:4], px[..., 5:9]], -1)) / 2.0,
        ], -1)
        bits = ((px[..., 10].long().unsqueeze(-1) >> ce.bit_idx) & 1).to(px.dtype)
        h = self.pilex(f) + self.pilex_v4(torch.cat([px[..., 9:10] / 3.0, (px[..., 9:10] < 0).to(px.dtype), bits, px[..., 11:13]], -1))
        return (F.relu(h) * (px[..., :1] > 0).to(f.dtype)).sum(1)

    def _v3_cards(self, xc, tgt_f=None):
        oh = lambda x, n: F.one_hot(x.long().clamp(0, n - 1), n).to(xc.dtype)
        parts = [oh(xc[..., 0], N_CTYPE), oh(xc[..., 1], N_RARITY)]
        for j in (0, 1):
            p, am, tg = xc[..., 2 + 3 * j], xc[..., 3 + 3 * j], xc[..., 4 + 3 * j]
            ids = p.long().clamp(0, C["N_POWERS"]).unsqueeze(-1)
            w = torch.stack([(p > 0).to(xc.dtype), S(am) / 2.0, am.clamp(-10, 10) / 10.0, torch.zeros_like(am)], -1).unsqueeze(-2)
            emb = torch.where((tg == 1).unsqueeze(-1), self.pp_player.bag(ids, w), self.pp_enemy.bag(ids, w))
            parts += [emb, oh(tg, 4)[..., 1:], S(am).unsqueeze(-1) / 2.0, (am.clamp(-10, 10) / 10.0).unsqueeze(-1)]
        parts.append(tgt_f if tgt_f is not None else xc.new_zeros(*xc.shape[:-1], 2))
        return torch.cat(parts, -1)

    def _unpack_goals(self, goals, B, K, dev, dt):
        if goals is None:
            return (
                self.default_hp_knots.to(device=dev, dtype=dt).expand(B, H.HP_KNOTS),
                self.default_global_w.to(device=dev, dtype=dt).expand(B, H.N_GLOBAL_W),
                torch.zeros(B, K, device=dev, dtype=dt),
                torch.zeros(B, self.n_sr, 2, device=dev, dtype=dt),
            )
        return (
            goals["hp_knots"].to(device=dev, dtype=dt),
            goals["global_w"].to(device=dev, dtype=dt),
            goals["pot_keep"].to(device=dev, dtype=dt),
            goals["relic_goals"].to(device=dev, dtype=dt),
        )

    def heads_out(self, obs, price=None, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads=True, price=price, goals=goals, **shape)

    def leaf_out(self, obs, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads="leaf", goals=goals, **shape)

    def heads_out_goals(self, obs, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads="goals", goals=goals, **shape)

    def forward(
        self, obs, mask, policy=True, value=True, outcome=False, _heads=False, price=None, goals=None, resources=False,
        E=None, L=None, has_dec=None, rows=None, rows_w=None,
    ):
        B = obs.shape[0]
        if obs.shape[1] != C["OBS_SIZE"]:
            raise ValueError(f"observation rows of {obs.shape[1]} floats, want {C['OBS_SIZE']}")
        H_, Em, K, Q = C["MAX_HAND"], C["OBS_MAX_ENEMIES"], C["MAX_POTIONS"], C["OBS_MAX_CANDS"]
        P, PF, T = C["OBS_POWERS"], C["POWER_F"], C["MAX_CREATURES"]
        dev = obs.device
        _S = SEC_SL

        g, pl = obs[:, _S["global"]], obs[:, _S["player"]]
        relics = obs[:, _S["relics"]].view(B, -1, 2)
        potions = obs[:, _S["potions"]].view(B, K, 2)
        hand = obs[:, _S["hand"]].view(B, H_, C["CARD_F"])
        enemies = obs[:, _S["enemies"]].view(B, Em, C["ENEMY_F"])
        dec, regent, osty, orbs = obs[:, _S["decision"]], obs[:, _S["regent"]], obs[:, _S["osty"]], obs[:, _S["orbs"]]
        look = obs[:, _S["look"]].view(B, Em, C["LOOK_H"], C["LOOK_NODES"] + 1)
        moves = obs[:, _S["enemy_moves"]].view(B, Em, C["MOVE_STATE_F"])
        if E is None:
            E = max(1, int((enemies[..., 0] > 0.5).any(0).nonzero().max().item() + 1)) if (enemies[..., 0] > 0.5).any() else 1
        enemies, look, moves = enemies[:, :E], look[:, :E], moves[:, :E]

        sg, spl, senemies = S(g), S(pl), S(enemies)
        sosty, sorbs, sregent = S(osty), S(orbs), S(regent)
        gsc = torch.cat([sg[:, 0:2], sg[:, 6:9]], 1) / 2.0
        sc = scale(torch.cat([spl[:, 0:1], (pl[:, 0] / pl[:, 1].clamp(min=1)).unsqueeze(1), spl[:, 2:8]], 1), self.sc_div, self.sc_rec)
        pw = torch.cat([pl[:, 8:8 + PF * P].view(B, 1, P, PF), enemies[..., 8:8 + PF * P].reshape(B, E, P, PF), osty[:, 4:4 + PF * P].view(B, 1, P, PF)], 1)
        spw = torch.cat([spl[:, 8:8 + PF * P].view(B, 1, P, PF), senemies[..., 8:8 + PF * P].reshape(B, E, P, PF), sosty[:, 4:4 + PF * P].view(B, 1, P, PF)], 1)
        ppow = self.pp_player(pw[:, :1], spw[:, :1])[:, 0]
        epow = self.pp_enemy(pw[:, 1:1 + E], spw[:, 1:1 + E])
        opow = self.pp_osty(pw[:, -1:], spw[:, -1:])[:, 0]
        xp_cr, xe_cr = self._v3_creatures(obs, pw, E)
        rid = relics[..., 0].long().clamp(0, C["N_RELICS"])
        rx_raw = obs[:, _S["relic_x"]].view(B, -1, 2)
        rb = self.relic(rid, torch.stack([torch.ones_like(relics[..., 1]), S(relics[..., 1]) / 2.0], -1))
        rxb = self.relic_x(rid, S(rx_raw) / 2.0)
        pid = potions[..., 0].long().clamp(0, C["N_POTIONS"])
        pb = self.potion(pid).sum(1)
        orb_kind = orbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)
        orb_e = self.orb(orb_kind[..., 0].long().clamp(0, C["N_ORBS"] + 1)).flatten(1)
        orb_v = torch.cat([sorbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)[..., 1:3].flatten(1) / 2.0, sorbs[:, -1:]], 1)
        osty_f = torch.cat([osty[:, :2], sosty[:, 2:4] / 3.0, opow], 1)
        player = self.player_enc(torch.cat([
            sc, gsc, g[:, 2:5], ppow, rb, pb, orb_e, orb_v, osty_f,
            xp_cr, rxb, self._v4_player(obs, rid), self._known_top(obs),
        ], 1))

        if self.entity_goals:
            hp_knots, global_w, pot_keep, relic_goals = self._unpack_goals(goals, B, K, dev, obs.dtype)
            price_tok = self.price_enc(torch.cat([hp_knots, global_w * self.global_scale.to(device=dev, dtype=obs.dtype)], 1))
            sr_match = rid.unsqueeze(1) == self.setup_rid[None, :, None]
            has_sr = sr_match.any(-1)
            sr_cnt = sr_match.sum(-1).clamp(min=1).to(obs.dtype)
            cur_val = (sr_match.to(obs.dtype) * rx_raw[..., 0].unsqueeze(1)).sum(-1) / sr_cnt
            per = self.setup_period.to(device=dev, dtype=obs.dtype)
            cyc = per > 1.5
            per_safe = per.clamp(min=1.0)
            cur_mod = torch.where(cyc, torch.remainder(cur_val, per_safe), cur_val.clamp(0.0, 1.0))
            sr_tgt, sr_bonus = relic_goals[..., 0], relic_goals[..., 1]
            sr_dist = torch.where(cyc, torch.remainder(sr_tgt - cur_mod, per_safe) / per_safe, (cur_mod - sr_tgt).abs())
            sr_at = ((cur_mod - sr_tgt).abs() < 0.5).to(obs.dtype)
            sr_feats = torch.stack([cur_mod / per_safe, sr_tgt / per_safe, sr_dist, sr_at, sr_bonus / H.MAX_RELIC_BONUS, (sr_bonus > 0).to(obs.dtype)], -1)
            sr_t = self.sr_enc(torch.cat([self.sr_emb.weight.unsqueeze(0).expand(B, -1, -1), sr_feats], -1))
        else:
            pr = self.default_price.to(device=dev, dtype=obs.dtype).expand(B, H.PRICE_DIM) if price is None else price.to(device=dev, dtype=obs.dtype)
            price_tok = self.price_enc(pr * self.price_scale.to(device=dev, dtype=obs.dtype))

        ep = enemies[..., 0] > 0.5
        mon = self.mon(enemies[..., 2].long().clamp(0, C["N_MONSTERS"]))
        esc = scale(torch.cat([
            senemies[..., 3:4], (enemies[..., 3] / enemies[..., 4].clamp(min=1)).unsqueeze(-1),
            senemies[..., 5:6], senemies[..., 4:5], enemies[..., 6:8], ep.float().unsqueeze(-1),
        ], -1), self.esc_div, self.esc_rec)
        iv = enemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        siv = senemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        ie = self.kind(iv[..., 0].long().clamp(0, 15))
        inum = torch.cat([scale(siv[..., 1:3], self.inum_div, self.inum_rec), (S(iv[..., 1] * iv[..., 2]) / 3.0).unsqueeze(-1)], -1)
        perf = enemies[..., 8 + PF * P + 9:8 + PF * P + 13].long().clamp(0, C["LOOK_NODES"] + 7)
        pe = self.node(perf).flatten(2)
        lk = torch.cat([look[..., :-1], S(look[..., -1:]) / 3.0], -1).flatten(2)
        me = self.node(moves.long().clamp(0, C["LOOK_NODES"] + 7)).flatten(2)
        enemy = self.enemy_enc(torch.cat([mon, epow, esc, torch.cat([ie, inum], -1).flatten(2), pe, lk, me, xe_cr, self._v4_death(obs, pl, E)], -1))
        if self._doom_pid > 0:
            epw_raw = enemies[..., 8:8 + PF * P].view(B, E, P, PF)
            doom_amt = ((epw_raw[..., 0].long() == self._doom_pid).to(obs.dtype) * epw_raw[..., 1]).sum(-1)
            en_hp = enemies[..., 3]
            has_doom = (doom_amt > 0.5) & ep & (en_hp > 0.5)
            d_margin = (doom_amt - en_hp) * has_doom.to(obs.dtype)
            d_lethal = ((doom_amt >= en_hp) & has_doom).to(obs.dtype)
            enemy = enemy + self.doom_v4(torch.stack([d_lethal, d_margin.clamp(-20.0, 20.0) / 20.0, S(d_margin) / 3.0], -1))
        cid = enemies[..., 1].long().clamp(0, T - 1)

        hp_ = hand[..., 0] > 0
        alive = ep & (enemies[..., 6] > 0.5)
        tgt_raw = obs[:, _S["hand_tgt"]].view(B, H_, Em)[..., :E]
        big = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, -1e9)).amax(-1).clamp(min=0)
        small = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, 1e9)).amin(-1).clamp(max=1e6) * alive.any(-1, keepdim=True)
        tgt_f = torch.stack([S(big) / 2.0, S(small) / 2.0], -1)
        hand_t = self.card(
            hand, torch.stack([regent[:, :H_], osty[:, -H_:], torch.zeros_like(osty[:, -H_:])], -1),
            S(hand), torch.stack([sregent[:, :H_], sosty[:, -H_:]], -1),
            xin=self._v3_cards(obs[:, _S["hand_x"]].view(B, H_, C["CARDX_F"]), tgt_f),
        )
        if self.entity_goals:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2], (pot_keep * 3.0).unsqueeze(-1)], -1))
        else:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2]], -1))
        pot_p = pid > 0

        if rows is None:
            if has_dec is None:
                rows = (dec[:, 0] > 0.5).nonzero().squeeze(1)
            else:
                rows = torch.arange(B, device=dev) if has_dec else torch.zeros(0, dtype=torch.long, device=dev)
        sdec_head = S(dec[:, :8])
        if len(rows):
            cands = dec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
            rg = regent[rows, H_:H_ + Q]
            cand_t = self.card(
                cands[..., :C["CARD_F"]], torch.stack([rg, torch.zeros_like(rg), cands[..., C["CARD_F"]]], -1),
                S(cands[..., :C["CARD_F"]]), torch.stack([sregent[rows, H_:H_ + Q], torch.zeros_like(rg)], -1),
                xin=self._v3_cards(obs[:, _S["cand_x"]][rows].view(len(rows), Q, C["CARDX_F"])),
            )
            cand_p = cands[..., 0] > 0
        else:
            cand_t = cand_p = None
        src = obs[:, _S["dec_source"]]
        kind = src[:, 0].long().clamp(0, 4)
        dec_t = self.dec_enc(torch.cat([
            self.dec_src(dec[:, 1].long().clamp(0, 9)), dec[:, 0:1], sdec_head[:, 2:5], dec[:, 5:7], sdec_head[:, 7:8],
            self.src_id(((self.src_base[kind] + src[:, 1].long()) * (kind > 0)).clamp(0, self.src_id.num_embeddings - 1)),
        ], 1))
        if len(rows):
            pc = obs[:, _S["played"]]
            spc = S(pc)
            CF = C["CARD_F"]
            pt = self.card(
                pc[:, None, :CF], torch.stack([pc[:, CF], pc[:, CF + 1], torch.zeros_like(pc[:, CF])], -1)[:, None],
                spc[:, None, :CF], spc[:, None, CF:CF + 2], xin=self._v3_cards(obs[:, _S["played_x"]][:, None]),
            ).squeeze(1)
            dec_t = dec_t + self.played(pt) * (pc[:, :1] > 0).to(pt.dtype)
        put = (
            (lambda base, x: base.index_copy(0, rows, x.to(base.dtype)))
            if rows_w is None
            else (lambda base, x: base.index_add(0, rows, (x * rows_w.view(-1, *[1] * (x.dim() - 1)).to(x.dtype)).to(base.dtype)))
        )
        if len(rows):
            dec_t = dec_t + put(torch.zeros_like(dec_t), self.cand_sum((cand_t * cand_p.unsqueeze(-1)).sum(1) / 4.0))

        sizes = S(obs[:, _S["pile_sizes"]]) / 3.0
        pv_list = [obs[:, _S["draw"]].view(B, -1, 2), obs[:, _S["discard"]].view(B, -1, 2), obs[:, _S["exhaust"]].view(B, -1, 2)]
        L_max = (max(L) if isinstance(L, (tuple, list)) else int(L)) if L is not None else max(1, max(int((p[..., 0] > 0).sum(1).max().item()) for p in pv_list))
        pv_all = torch.cat([p[:, :L_max] for p in pv_list], dim=0)
        p_ids = pv_all[..., 0].long().clamp(0, C["N_CARDS"])
        p_up = (pv_all[..., 1] > 0).to(obs.dtype)
        p_w = torch.stack([1.0 - p_up, p_up], -1) / 4.0
        if not self.training and not torch.compiler.is_compiling():
            fw = self.sync_eval_caches()
            nz_b = p_ids > 0
            full_p = (p_ids.unsqueeze(-1) + self.pile.offs * nz_b.unsqueeze(-1)).reshape(-1, L_max * 2)
            psw_p = (p_w * nz_b.unsqueeze(-1)).reshape(-1, L_max * 2)
            both_p = F.embedding_bag(full_p, fw, per_sample_weights=psw_p, mode="sum", padding_idx=0)
            e_p = self.pile.emb.embedding_dim
            p_sum_all, px_sum_all = both_p[:, :e_p], both_p[:, e_p:]
        else:
            p_sum_all = self.pile(p_ids, p_w)
            px_sum_all = self.pile_x(p_ids, p_w)
        p_ex_all = self._pile_extras(torch.cat([obs[:, _S["draw_x"]], obs[:, _S["discard_x"]], obs[:, _S["exhaust_x"]]], dim=0))
        nz_all = (p_ids > 0).to(obs.dtype)
        cnt_all = nz_all.sum(1, keepdim=True)
        inv_cnt_all = (cnt_all > 0).to(obs.dtype) / cnt_all.clamp(min=1.0)
        scale_m_all = 4.0 * inv_cnt_all
        up_frac_all = (nz_all * p_up).sum(1, keepdim=True) * inv_cnt_all
        m_in_all = torch.cat([p_sum_all * scale_m_all, px_sum_all * scale_m_all, inv_cnt_all, up_frac_all], 1)
        piles = [
            self.pile_enc[k](torch.cat([p_sum_all[k * B:(k + 1) * B], sizes[:, k:k + 1], px_sum_all[k * B:(k + 1) * B], p_ex_all[k * B:(k + 1) * B]], 1))
            + self.pile_mean_enc[k](m_in_all[k * B:(k + 1) * B])
            for k in range(3)
        ]

        tw = self.tok_type.weight
        toks = [
            (player + tw[0]).unsqueeze(1),
            (price_tok + tw[1]).unsqueeze(1),
            (piles[0] + tw[2]).unsqueeze(1),
            (piles[1] + tw[3]).unsqueeze(1),
            (piles[2] + tw[4]).unsqueeze(1),
            (dec_t + tw[5]).unsqueeze(1),
            enemy + tw[6],
            hand_t + tw[7],
            pot_t + tw[8],
        ]
        vparts = [torch.ones(B, 6, dtype=torch.bool, device=dev), ep, hp_, pot_p]
        if self.entity_goals:
            toks.append(sr_t + tw[9])
            vparts.append(has_sr)
        x = torch.cat(toks, 1)
        valid = torch.cat(vparts, 1)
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
            attn_mask = attn_mask[..., :S0]
        x = self.final_norm(x)
        player_o, price_o, dec_o = x[:, 0], x[:, 1], x[:, 5]
        enemy_o = x[:, 6:6 + E]
        hand_o = x[:, 6 + E:6 + E + H_]
        pot_o = x[:, 6 + E + H_:6 + E + H_ + K]
        sr_o = x[:, 6 + E + H_ + K:] if self.entity_goals else None
        gctx = torch.cat([player_o, price_o, dec_o], 1)

        if _heads == "goals":
            ol, rn = self.outcome_logits(gctx), self.res_logits(gctx)
            if self.entity_goals:
                return ol, rn, self._pot_keep_logits(pot_o, price_o, pot_keep), self._relic_hit_logits(sr_o, price_o, sr_bonus), pot_p, has_sr
            return ol, rn, ol.new_zeros(B, K), ol.new_zeros(B, self.n_sr), pot_p, torch.zeros(B, self.n_sr, dtype=torch.bool, device=dev)
        if _heads == "leaf":
            p = torch.softmax(self.outcome_logits(gctx).float(), 1)
            if not self.entity_goals:
                return torch.cat([p, p.new_zeros(B, 1)], 1)
            p_surv = 1.0 - p[:, 0]
            extra = (self.res_logits(gctx).float() * self.global_scale.float() * global_w.float()).sum(1)
            extra = extra - p_surv * (pot_p.float() * pot_keep.float() * (1.0 - torch.sigmoid(self._pot_keep_logits(pot_o, price_o, pot_keep).float()))).sum(1)
            extra = extra + p_surv * (has_sr.float() * sr_bonus.float() * torch.sigmoid(self._relic_hit_logits(sr_o, price_o, sr_bonus).float())).sum(1)
            return torch.cat([p, extra.unsqueeze(1)], 1)
        if _heads:
            return self.outcome_logits(gctx)
        if not policy:
            if self.entity_goals:
                ol, rn = self.outcome_logits(gctx), self.res_logits(gctx)
                pk_l, rh_l = self._pot_keep_logits(pot_o, price_o, pot_keep), self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return None, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l)
            return None, self._value(gctx, obs, price=price)

        v = self.v_tgt(enemy_o) * ep.unsqueeze(-1)
        V = torch.zeros(B, T + 1, self.d, device=dev, dtype=v.dtype)
        V[:, T] = self.v_none
        V = V.scatter_add(1, cid.unsqueeze(-1).expand(-1, E, self.d), v)
        inv_s = 1.0 / math.sqrt(self.d)
        play = torch.einsum("bhd,btd->bht", self.u_card(hand_o), V) * inv_s + self.b_card(hand_o)
        dt = self.x_tgt(torch.stack([S(tgt_raw) / 2.0, S(tgt_raw - hand[..., 6].unsqueeze(-1)) / 2.0], -1)).squeeze(-1) * alive.unsqueeze(1).to(play.dtype)
        play = play.scatter_add(2, cid.unsqueeze(1).expand(-1, play.shape[1], -1), dt.to(play.dtype))
        if self.entity_goals:
            pot_ctx = torch.cat([pot_o, price_o.unsqueeze(1).expand(-1, K, -1), (pot_keep * 3.0).unsqueeze(-1)], -1)
            pot_l = torch.einsum("bkd,btd->bkt", self.u_pot(pot_o), V) * inv_s + self.b_pot(pot_ctx)
            disc = self.disc_pot(pot_ctx).squeeze(-1)
        else:
            pot_l = torch.einsum("bkd,btd->bkt", self.u_pot(pot_o), V) * inv_s + self.b_pot(pot_o)
            disc = self.disc_pot(pot_o).squeeze(-1)
        pick = torch.zeros(B, C["MAX_PICK"], device=dev)
        if len(rows):
            cand_o = self.cand_cross(cand_t, x[rows], attn_mask[rows])
            dr = dec_o[rows].unsqueeze(1).expand(-1, Q, -1)
            pr_r = price_o[rows].unsqueeze(1).expand(-1, Q, -1)
            pv_ = self.pick(torch.cat([cand_o, dr, pr_r], -1)).squeeze(-1)
            pick = put(pick, F.pad(pv_, (0, C["MAX_PICK"] - Q)))
        logits = torch.cat([self.end(gctx), play.flatten(1), pot_l.flatten(1), disc, pick, self.confirm(gctx)], 1)
        if len(rows):
            cand_sel = cands[..., C["CARD_F"]] > 0.5
            if rows_w is None:
                undo = torch.zeros(B, C["MAX_PICK"], dtype=torch.bool, device=dev)
                undo[rows, :Q] = cand_sel
            else:
                undo = put(torch.zeros(B, C["MAX_PICK"], device=dev), F.pad(cand_sel.float(), (0, C["MAX_PICK"] - Q))) > 0
            m = mask > 0
            m_pick = m[:, C["OFF_PICK"]:C["OFF_PICK"] + C["MAX_PICK"]] & ~undo
            m2 = torch.cat([m[:, :C["OFF_PICK"]], m_pick, m[:, C["OFF_PICK"] + C["MAX_PICK"]:]], 1)
            m = torch.where(m2.any(1, keepdim=True), m2, m)
        else:
            m = mask > 0
        logits = logits.masked_fill(~m, -1e9)

        if resources:
            ol, rn = self.outcome_logits(gctx), self.res_logits(gctx)
            if self.entity_goals:
                pk_l, rh_l = self._pot_keep_logits(pot_o, price_o, pot_keep), self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return logits, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l), ol, rn, pk_l, rh_l
            return logits, H.priced_value(ol, pl[:, 1], price=price, res_norm=rn), ol, rn
        if outcome:
            ol = self.outcome_logits(gctx)
            if self.entity_goals:
                rn = self.res_logits(gctx)
                pk_l, rh_l = self._pot_keep_logits(pot_o, price_o, pot_keep), self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return logits, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l), ol
            rn = self.res_logits(gctx) if price is not None else None
            return logits, H.priced_value(ol, pl[:, 1], price=price, res_norm=rn), ol
        if value and self.entity_goals:
            ol, rn = self.outcome_logits(gctx), self.res_logits(gctx)
            pk_l, rh_l = self._pot_keep_logits(pot_o, price_o, pot_keep), self._relic_hit_logits(sr_o, price_o, sr_bonus)
            return logits, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l)
        return logits, (self._value(gctx, obs, price=price) if value else None)

    def _pot_keep_logits(self, pot_o, price_o, pot_keep):
        ctx = torch.cat([pot_o, price_o.unsqueeze(1).expand(-1, pot_o.shape[1], -1), (pot_keep * 3.0).to(pot_o.dtype).unsqueeze(-1)], -1)
        return self.pot_keep_head(ctx).squeeze(-1).float()

    def _relic_hit_logits(self, sr_o, price_o, sr_bonus):
        ctx = torch.cat([sr_o, price_o.unsqueeze(1).expand(-1, sr_o.shape[1], -1), (sr_bonus / H.MAX_RELIC_BONUS).to(sr_o.dtype).unsqueeze(-1)], -1)
        return self.relic_hit_head(ctx).squeeze(-1).float()

    def outcome_logits(self, gctx):
        return self.outcome(gctx).float()

    def res_logits(self, gctx):
        return self.res_head(gctx).float()

    def _value(self, gctx, obs, price=None):
        if not self.heads:
            return self.value(gctx).squeeze(-1)
        ol = self.outcome_logits(gctx)
        rn = self.res_logits(gctx) if price is not None else None
        return H.priced_value(ol, obs[:, SEC_SL["player"]][:, 1], price=price, res_norm=rn)


class FastRollNet(nn.Module):
    """Slim distilled rollout policy (`d=96, L=1..2`) for FastSearch play-outs (~2.5-3x faster)."""

    def __init__(self, d: int = 96, e: int = 24, layers: int = 1, nhead: int = 4, ffn_mult: int = 2, entity_goals: bool = True):
        super().__init__()
        self.arch = "fast_roll"
        self.obs = 4
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.C, self.SEC = C, SEC
        self.heads = False
        self.entity_goals = bool(entity_goals)

        self.pp_player = PowerPool(C["N_POWERS"], e)
        self.pp_enemy = PowerPool(C["N_POWERS"], e)
        self.relic = Bag(C["N_RELICS"], e, 2)
        self.potion = nn.Embedding(C["N_POTIONS"] + 1, e, padding_idx=0)
        self.orb = nn.Embedding(C["N_ORBS"] + 2, 4, padding_idx=0)
        self.pile = Bag(C["N_CARDS"], e, 2)
        self.mon = nn.Embedding(C["N_MONSTERS"] + 1, e, padding_idx=0)
        self.kind = nn.Embedding(16, 8)
        self.card = CardEnc(d, e, nx=2, x4=0)
        self.dec_src = nn.Embedding(10, 8)

        n_player_in = 8 + 5 + 3 + 3 * e + C["MAX_ORBS"] * 4 + C["MAX_ORBS"] * 2 + 1 + 4
        self.player_enc = mlp(n_player_in, d, d)
        self.price_enc = mlp(H.HP_KNOTS + H.N_GLOBAL_W, d, d) if self.entity_goals else None
        self.enemy_enc = mlp(e + e + 7 + 3 * (8 + 3), d, d)
        self.potion_enc = mlp(e + (2 if self.entity_goals else 1), d, d)
        self.pile_enc = mlp(3 * e + 3, d, d)
        self.dec_enc = mlp(8 + 7, d, d)
        self.cand_sum = nn.Linear(d, d)
        self.tok_type = nn.Embedding(7, d)

        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)
        self.cand_cross = CrossBlock(d, nhead=nhead, ffn_mult=ffn_mult)

        self.u_card = mlp(d, d, d)
        self.v_tgt = mlp(d, d, d)
        self.v_none = nn.Parameter(torch.zeros(d))
        self.b_card = mlp(d, d, 1)
        self.x_tgt = nn.Linear(2, 1, bias=False)
        self.u_pot = mlp(d, d, d)
        self.b_pot = mlp(2 * d + 1, d, 1) if self.entity_goals else mlp(d, d, 1)
        self.disc_pot = mlp(2 * d + 1, d, 1) if self.entity_goals else mlp(d, d, 1)
        self.pick = mlp(2 * d, d, 1)
        self.confirm = mlp(2 * d, d, 1)
        self.end = mlp(2 * d, d, 1)

        if self.entity_goals:
            self.n_sr = len(sts2.SETUP_RELICS)
            self.register_buffer("default_hp_knots", torch.tensor(H.DEFAULT_HP_KNOTS.tolist()), persistent=False)
            self.register_buffer("default_global_w", torch.tensor(H.DEFAULT_GLOBAL_W.tolist()), persistent=False)
            self.register_buffer("global_scale", torch.tensor(H.GLOBAL_SCALE.tolist()), persistent=False)
        self.register_buffer("sc_div", torch.tensor([3.0, 1.0, 3.0, 1.0, 1.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("esc_div", torch.tensor([3.0, 1.0, 3.0, 3.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("inum_div", torch.tensor([2.0, 1.0]), persistent=False)
        for k in ("sc", "esc", "inum"):
            self.register_buffer(f"{k}_rec", getattr(self, f"{k}_div").reciprocal(), persistent=False)

    def forward(self, obs, mask, policy=True, value=False, goals=None, E=None, L=None, has_dec=None, rows=None, rows_w=None, **_kw):
        B = obs.shape[0]
        H_, Em, K, Q = C["MAX_HAND"], C["OBS_MAX_ENEMIES"], C["MAX_POTIONS"], C["OBS_MAX_CANDS"]
        P, PF, T = C["OBS_POWERS"], C["POWER_F"], C["MAX_CREATURES"]
        dev = obs.device
        _S = SEC_SL

        g, pl = obs[:, _S["global"]], obs[:, _S["player"]]
        relics = obs[:, _S["relics"]].view(B, -1, 2)
        potions = obs[:, _S["potions"]].view(B, K, 2)
        hand = obs[:, _S["hand"]].view(B, H_, C["CARD_F"])
        enemies = obs[:, _S["enemies"]].view(B, Em, C["ENEMY_F"])
        dec, regent, osty, orbs = obs[:, _S["decision"]], obs[:, _S["regent"]], obs[:, _S["osty"]], obs[:, _S["orbs"]]
        if E is None:
            E = max(1, int((enemies[..., 0] > 0.5).any(0).nonzero().max().item() + 1)) if (enemies[..., 0] > 0.5).any() else 1
        enemies = enemies[:, :E]
        sg, spl, senemies, sosty, sorbs, sregent = S(g), S(pl), S(enemies), S(osty), S(orbs), S(regent)

        gsc = torch.cat([sg[:, 0:2], sg[:, 6:9]], 1) / 2.0
        sc = scale(torch.cat([spl[:, 0:1], (pl[:, 0] / pl[:, 1].clamp(min=1)).unsqueeze(1), spl[:, 2:8]], 1), self.sc_div, self.sc_rec)
        ppow = self.pp_player(pl[:, 8:8 + PF * P].view(B, 1, P, PF), spl[:, 8:8 + PF * P].view(B, 1, P, PF))[:, 0]
        epow = self.pp_enemy(enemies[..., 8:8 + PF * P].reshape(B, E, P, PF), senemies[..., 8:8 + PF * P].reshape(B, E, P, PF))
        rid = relics[..., 0].long().clamp(0, C["N_RELICS"])
        rb = self.relic(rid, torch.stack([torch.ones_like(relics[..., 1]), S(relics[..., 1]) / 2.0], -1))
        pid = potions[..., 0].long().clamp(0, C["N_POTIONS"])
        pb = self.potion(pid).sum(1)
        orb_kind = orbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)
        orb_e = self.orb(orb_kind[..., 0].long().clamp(0, C["N_ORBS"] + 1)).flatten(1)
        orb_v = torch.cat([sorbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)[..., 1:3].flatten(1) / 2.0, sorbs[:, -1:]], 1)
        osty_f = torch.cat([osty[:, :2], sosty[:, 2:4] / 3.0], 1)
        player = self.player_enc(torch.cat([sc, gsc, g[:, 2:5], ppow, rb, pb, orb_e, orb_v, osty_f], 1))

        if self.entity_goals:
            if goals is None:
                hp_knots = self.default_hp_knots.to(device=dev, dtype=obs.dtype).expand(B, H.HP_KNOTS)
                global_w = self.default_global_w.to(device=dev, dtype=obs.dtype).expand(B, H.N_GLOBAL_W)
                pot_keep = torch.zeros(B, K, device=dev, dtype=obs.dtype)
            else:
                hp_knots = goals["hp_knots"].to(device=dev, dtype=obs.dtype)
                global_w = goals["global_w"].to(device=dev, dtype=obs.dtype)
                pot_keep = goals["pot_keep"].to(device=dev, dtype=obs.dtype)
            price_tok = self.price_enc(torch.cat([hp_knots, global_w * self.global_scale.to(device=dev, dtype=obs.dtype)], 1))
        else:
            price_tok = None

        ep = enemies[..., 0] > 0.5
        mon = self.mon(enemies[..., 2].long().clamp(0, C["N_MONSTERS"]))
        esc = scale(torch.cat([
            senemies[..., 3:4], (enemies[..., 3] / enemies[..., 4].clamp(min=1)).unsqueeze(-1),
            senemies[..., 5:6], senemies[..., 4:5], enemies[..., 6:8], ep.float().unsqueeze(-1),
        ], -1), self.esc_div, self.esc_rec)
        iv = enemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        siv = senemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        ie = self.kind(iv[..., 0].long().clamp(0, 15))
        inum = torch.cat([scale(siv[..., 1:3], self.inum_div, self.inum_rec), (S(iv[..., 1] * iv[..., 2]) / 3.0).unsqueeze(-1)], -1)
        enemy = self.enemy_enc(torch.cat([mon, epow, esc, torch.cat([ie, inum], -1).flatten(2)], -1))
        cid = enemies[..., 1].long().clamp(0, T - 1)

        hp_ = hand[..., 0] > 0
        alive = ep & (enemies[..., 6] > 0.5)
        tgt_raw = obs[:, _S["hand_tgt"]].view(B, H_, Em)[..., :E]
        big = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, -1e9)).amax(-1).clamp(min=0)
        small = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, 1e9)).amin(-1).clamp(max=1e6) * alive.any(-1, keepdim=True)
        tgt_f = torch.stack([S(big) / 2.0, S(small) / 2.0], -1)
        hand_t = self.card(
            hand, torch.stack([regent[:, :H_], osty[:, -H_:], torch.zeros_like(osty[:, -H_:])], -1),
            S(hand), torch.stack([sregent[:, :H_], sosty[:, -H_:]], -1), xin=tgt_f,
        )
        if self.entity_goals:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2], (pot_keep * 3.0).unsqueeze(-1)], -1))
        else:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2]], -1))
        pot_p = pid > 0

        if rows is None:
            if has_dec is None:
                rows = (dec[:, 0] > 0.5).nonzero().squeeze(1)
            else:
                rows = torch.arange(B, device=dev) if has_dec else torch.zeros(0, dtype=torch.long, device=dev)
        sdec_head = S(dec[:, :8])
        dec_t = self.dec_enc(torch.cat([self.dec_src(dec[:, 1].long().clamp(0, 9)), dec[:, 0:1], sdec_head[:, 2:5], dec[:, 5:7], sdec_head[:, 7:8]], 1))
        put = (
            (lambda base, x: base.index_copy(0, rows, x.to(base.dtype)))
            if rows_w is None
            else (lambda base, x: base.index_add(0, rows, (x * rows_w.view(-1, *[1] * (x.dim() - 1)).to(x.dtype)).to(base.dtype)))
        )
        if len(rows):
            cands = dec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
            rg = regent[rows, H_:H_ + Q]
            cand_t = self.card(
                cands[..., :C["CARD_F"]], torch.stack([rg, torch.zeros_like(rg), cands[..., C["CARD_F"]]], -1),
                S(cands[..., :C["CARD_F"]]), torch.stack([sregent[rows, H_:H_ + Q], torch.zeros_like(rg)], -1),
                xin=cands.new_zeros(len(rows), Q, 2),
            )
            cand_p = cands[..., 0] > 0
            dec_t = dec_t + put(torch.zeros_like(dec_t), self.cand_sum((cand_t * cand_p.unsqueeze(-1)).sum(1) / 4.0))

        sizes = S(obs[:, _S["pile_sizes"]]) / 3.0
        pv_list = [obs[:, _S["draw"]].view(B, -1, 2), obs[:, _S["discard"]].view(B, -1, 2), obs[:, _S["exhaust"]].view(B, -1, 2)]
        L_max = (max(L) if isinstance(L, (tuple, list)) else int(L)) if L is not None else 32
        pv_all = torch.cat([p[:, :L_max] for p in pv_list], dim=0)
        p_ids = pv_all[..., 0].long().clamp(0, C["N_CARDS"])
        p_up = (pv_all[..., 1] > 0).to(obs.dtype)
        p_sum = self.pile(p_ids, torch.stack([1.0 - p_up, p_up], -1) / 4.0).view(3, B, -1).permute(1, 0, 2).reshape(B, -1)
        pile_t = self.pile_enc(torch.cat([p_sum, sizes], 1))

        tw = self.tok_type.weight
        toks = [
            (player + tw[0]).unsqueeze(1),
            (pile_t + tw[1]).unsqueeze(1),
            (dec_t + tw[2]).unsqueeze(1),
            enemy + tw[3],
            hand_t + tw[4],
            pot_t + tw[5],
        ]
        n_fixed = 3
        if price_tok is not None:
            toks.insert(1, (price_tok + tw[6]).unsqueeze(1))
            n_fixed = 4
        x = torch.cat(toks, 1)
        valid = torch.cat([torch.ones(B, n_fixed, dtype=torch.bool, device=dev), ep, hp_, pot_p], 1)
        attn_mask = valid[:, None, None, :]
        for blk in self.blocks:
            x = blk(x, attn_mask)
        x = self.final_norm(x)
        player_o = x[:, 0]
        price_o = x[:, 1] if price_tok is not None else player_o
        dec_o = x[:, n_fixed - 1]
        enemy_o = x[:, n_fixed:n_fixed + E]
        hand_o = x[:, n_fixed + E:n_fixed + E + H_]
        pot_o = x[:, n_fixed + E + H_:n_fixed + E + H_ + K]
        gctx = torch.cat([player_o, dec_o], 1)

        v = self.v_tgt(enemy_o) * ep.unsqueeze(-1)
        V = torch.zeros(B, T + 1, self.d, device=dev, dtype=v.dtype)
        V[:, T] = self.v_none
        V = V.scatter_add(1, cid.unsqueeze(-1).expand(-1, E, self.d), v)
        inv_s = 1.0 / math.sqrt(self.d)
        play = torch.einsum("bhd,btd->bht", self.u_card(hand_o), V) * inv_s + self.b_card(hand_o)
        dt = self.x_tgt(torch.stack([S(tgt_raw) / 2.0, S(tgt_raw - hand[..., 6].unsqueeze(-1)) / 2.0], -1)).squeeze(-1) * alive.unsqueeze(1).to(play.dtype)
        play = play.scatter_add(2, cid.unsqueeze(1).expand(-1, play.shape[1], -1), dt.to(play.dtype))
        if self.entity_goals:
            pot_ctx = torch.cat([pot_o, price_o.unsqueeze(1).expand(-1, K, -1), (pot_keep * 3.0).unsqueeze(-1)], -1)
            pot_l = torch.einsum("bkd,btd->bkt", self.u_pot(pot_o), V) * inv_s + self.b_pot(pot_ctx)
            disc = self.disc_pot(pot_ctx).squeeze(-1)
        else:
            pot_l = torch.einsum("bkd,btd->bkt", self.u_pot(pot_o), V) * inv_s + self.b_pot(pot_o)
            disc = self.disc_pot(pot_o).squeeze(-1)
        pick = torch.zeros(B, C["MAX_PICK"], device=dev)
        if len(rows):
            cand_o = self.cand_cross(cand_t, x[rows], attn_mask[rows])
            dr = dec_o[rows].unsqueeze(1).expand(-1, Q, -1)
            pv_ = self.pick(torch.cat([cand_o, dr], -1)).squeeze(-1)
            pick = put(pick, F.pad(pv_, (0, C["MAX_PICK"] - Q)))
        logits = torch.cat([self.end(gctx), play.flatten(1), pot_l.flatten(1), disc, pick, self.confirm(gctx)], 1)
        if len(rows):
            cand_sel = cands[..., C["CARD_F"]] > 0.5
            if rows_w is None:
                undo = torch.zeros(B, C["MAX_PICK"], dtype=torch.bool, device=dev)
                undo[rows, :Q] = cand_sel
            else:
                undo = put(torch.zeros(B, C["MAX_PICK"], device=dev), F.pad(cand_sel.float(), (0, C["MAX_PICK"] - Q))) > 0
            m = mask > 0
            m_pick = m[:, C["OFF_PICK"]:C["OFF_PICK"] + C["MAX_PICK"]] & ~undo
            m2 = torch.cat([m[:, :C["OFF_PICK"]], m_pick, m[:, C["OFF_PICK"] + C["MAX_PICK"]:]], 1)
            m = torch.where(m2.any(1, keepdim=True), m2, m)
        else:
            m = mask > 0
        return logits.masked_fill(~m, -1e9), None


def load_combat(path: str, dev: torch.device = DEV) -> nn.Module:
    ck = torch.load(path, map_location="cpu", weights_only=False)
    args = ck.get("args", {})
    arch = args.get("arch", "transformer")
    state = ck["net"] if "net" in ck else ck
    if arch == "fast_roll":
        net = FastRollNet(
            d=int(args.get("d", 96)),
            e=int(args.get("e", 24)),
            layers=int(args.get("layers", 1)),
            nhead=int(args.get("nhead", 4)),
            ffn_mult=int(args.get("ffn_mult", 2)),
            entity_goals=bool(args.get("entity_goals", True)),
        )
        net.load_state_dict(state, strict=True)
    elif arch == "transformer":
        net = EntityTransformer(
            d=int(args.get("d", 192)),
            e=int(args.get("e", 48)),
            layers=int(args.get("layers", 6)),
            nhead=int(args.get("nhead", 6)),
            ffn_mult=int(args.get("ffn_mult", 2)),
            heads=bool(args.get("heads", True)),
            entity_goals=bool(args.get("entity_goals", True)),
        )
        missing, unexpected = net.load_state_dict(state, strict=False)
        missing = [k for k in missing if not k.startswith(("doom_v4.", "pile_mean_enc."))]
        if missing or unexpected:
            raise RuntimeError(f"checkpoint mismatch: {(list(missing) + list(unexpected))[:6]}")
    else:
        raise RuntimeError(f"unsupported legacy combat arch {arch!r}; only obs_v4 transformer/fast_roll are supported")
    return net.to(dev).eval()
