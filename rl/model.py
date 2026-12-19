import math
import os
import torch
import torch.nn as nn
import torch.nn.functional as F

import sts2
import heads as H

DEV = torch.device(os.environ.get("STS2_DEVICE", "cpu"))
LAY = sts2.layout()
C = LAY["consts"]
SEC = {n: (o, s) for n, o, s in LAY["sections"]}
SEC_SL = {n: slice(o, o + s) for n, (o, s) in SEC.items()}


def S(x):
    return torch.sign(x) * torch.log1p(x.abs())


def scale(x, div, rec):
    return x * rec if x.is_cuda else x / div


def sl(obs, name, sec=SEC):
    o, s = sec[name]
    return obs[:, o:o + s]


def mlp(i, h, o):
    return nn.Sequential(nn.Linear(i, h), nn.ReLU(), nn.Linear(h, o))


def zlin(i, o):
    """observation v3 side input: zero at init (a v3 network built from a v2 one computes the v2 outputs), trainable from the first step"""
    m = nn.Linear(i, o, bias=False)
    nn.init.zeros_(m.weight)
    return m


def mlp_x(m, x, side):
    """mlp m with a side input added before its activation"""
    return m[2](F.relu(m[0](x) + side))


def lethal_scale(d):
    """observation v3 derived block: numeric fields as log and as a difference clipped at +-20 (thresholds near 0 resolve); flags raw"""
    # Slice-cat instead of Python-list fancy indexing so eager CUDA graph capture never triggers H2D index copies.
    num = torch.cat([d[..., 0:1], d[..., 2:4], d[..., 6:9]], -1)
    flg = torch.cat([d[..., 1:2], d[..., 4:6], d[..., 9:10]], -1)
    return torch.cat([S(num) / 2.0, num.clamp(-20, 20) / 20.0, flg], -1)


DERIVED_FLAG = [1, 4, 5, 9]
DERIVED_NUM = [0, 2, 3, 6, 7, 8]
X_POW, X_PILE = 24, 40  # v3 extra widths of the power bags (24 -> 48) and the pile bag (24 -> 64)
X_PILEX, X_REL = 32, 16  # pile cards with counters / enchantments / afflictions; relic state
N_CTYPE, N_RARITY = 7, 11
DEATH_KINDS = 5
V4_TAIL = ("relic_status.", "pet_mon.", "x_v4.", "pilex_v4.", "card.x_v4.", "x_top.")
DEATH_NUM = [1, 2, 4, 7, 8, 9]  # HP back next, HP behind, pending damage, Str, block, gold: log-scaled; lives, turns, dying raw


class CtxMLP(nn.Module):
    def __init__(self, d, h, o):
        super().__init__()
        self.a = nn.Linear(d, h)
        self.b = nn.Linear(d, h, bias=False)
        self.o = nn.Linear(h, o)

    def forward(self, x, ctx):
        return self.o(F.relu(self.a(x) + self.b(ctx).unsqueeze(1)))


class Bag(nn.Module):
    def __init__(self, n, e, channels):
        super().__init__()
        self.n, self.k = n + 1, channels
        self.emb = nn.Embedding(self.k * self.n, e, padding_idx=0)
        self.register_buffer("offs", torch.arange(self.k).view(1, 1, -1) * self.n, persistent=False)

    def forward(self, ids, w):
        lead = ids.shape[:-1]
        L = ids.shape[-1]
        ids = ids.reshape(-1, L)
        w = w.reshape(-1, L, self.k)
        nz = ids > 0
        full = (ids.unsqueeze(-1) + self.offs * nz.unsqueeze(-1)).reshape(-1, L * self.k)
        psw = (w * nz.unsqueeze(-1)).reshape(-1, L * self.k)
        if L == 1:
            # Direct embedding lookup + weighted sum for L=1 bags (e.g. _v3_cards) avoids embedding_bag overhead!
            emb = F.embedding(full, self.emb.weight, padding_idx=0)
            out = (emb * psw.unsqueeze(-1)).sum(1)
            return out.view(*lead, self.emb.embedding_dim)
        # Unified sync-free path for both train and eval: avoids boolean `full[keep]` nonzero() GPU stream syncs
        # (~1,440 stalls/update in Combat PPO) while padding_idx=0 zeroes padding gradients cleanly on CUDA.
        out = F.embedding_bag(full, self.emb.weight, per_sample_weights=psw, mode="sum", padding_idx=0)
        return out.view(*lead, self.emb.embedding_dim)


class PowerPool(nn.Module):
    def __init__(self, n_powers, e):
        super().__init__()
        self.bag = Bag(n_powers, e, 4)

    def forward(self, pw, spw=None):
        pid = pw[..., 0].long().clamp(0, self.bag.n - 1)
        a = pw[..., 1]
        if spw is None:
            spw = S(pw)
        f = [torch.ones_like(a), spw[..., 1] / 2.0, a.clamp(-10, 10) / 10.0, spw[..., 2] / 2.0]
        return self.bag(pid, torch.stack(f, -1))


class CardEnc(nn.Module):
    def __init__(self, d, e, nx=0, x4=0):
        super().__init__()
        if nx:
            self.x = zlin(nx, 2 * d)
        self.x4 = x4  # v4: enchant status, a side input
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

    def forward(self, f, extra, sf=None, sextra=None, xin=None):
        cid = f[..., 0].long().clamp(0, self.card.num_embeddings - 1)
        kw = f[..., 4].long().unsqueeze(-1)
        bits = ((kw >> self.bit_idx) & 1).float()
        if sf is None:
            sf = S(f)
        if sextra is None:
            sextra = S(extra[..., :2])
        parts = [sf[..., 2:3], f[..., 3:4], sf[..., 6:11], (f[..., 0:1] > 0).float(), sextra, (f[..., 2:3] < 0).float(), torch.sign(f[..., 6:7]), extra[..., 2:3],
                 sf[..., 12:15]]
        num = scale(torch.cat(parts, -1), self.num_div, self.num_rec)
        x = torch.cat([self.card(cid), self.upg(f[..., 1].long().clamp(0, 3)), self.ench(f[..., 5].long().clamp(0, self.ench.num_embeddings - 1)),
                       self.aff(f[..., 11].long().clamp(0, self.aff.num_embeddings - 1)), bits, num], -1)
        if xin is None:
            return self.net(x)
        side = self.x(xin)
        if self.x4:
            side = side + self.x_v4(f[..., 15:15 + self.x4])
        return mlp_x(self.net, x, side)


class Net(nn.Module):
    def __init__(self, d=64, e=24, rounds=2, heads=False, obs=2):
        super().__init__()
        self.d = d
        self.C, self.SEC = C, SEC
        self.heads = heads
        self.rounds = rounds
        self.obs = obs
        if obs > C["OBS_VERSION"]:
            raise RuntimeError(f"an observation-v{obs} network needs the sts2 module built with --features obs_v{obs}")
        if obs == 2:
            self.pp = PowerPool(C["N_POWERS"], e)
        else:
            # one table per side: the same power id means different things on the player, an enemy, Osty
            self.pp_player, self.pp_enemy, self.pp_osty = (PowerPool(C["N_POWERS"], e) for _ in range(3))
            # v3 tail: the powers again with the hidden second number and an unsaturated amount, per side; derived threats; a stored card
            self.px_player, self.px_enemy, self.px_osty = (Bag(C["N_POWERS"], X_POW, 4) for _ in range(3))
            cx = X_POW + 2 * len(DERIVED_NUM) + len(DERIVED_FLAG) + e + 1
            self.relic_x = Bag(C["N_RELICS"], X_REL, 2)
            self.x_player = zlin(2 * cx + X_REL, 2 * d)
            self.x_enemy = zlin(cx, d)
            self.x_tgt = zlin(2, 1)
            self.pile_x = Bag(C["N_CARDS"], X_PILE, 2)
            self.pilex = nn.Linear(e + 8 + 8 + 6, X_PILEX)
            self.x_pile = nn.ModuleList([zlin(X_PILE + X_PILEX, d) for _ in range(3)])
        if obs >= 4:
            self.death_kind = nn.Embedding(DEATH_KINDS, 4)
            self.x_death = zlin(4 + len(DEATH_NUM) + 3 + 2, d)
            # v4 player block, arrows, non-Osty pets, relic status
            self.relic_status = Bag(C["N_RELICS"], X_REL, 2)
            self.pet_mon = nn.Embedding(C["N_MONSTERS"] + 1, e, padding_idx=0)
            self.x_v4 = zlin(C["PLAYERX_F"] + 2 + e + 3 + e + X_REL, 2 * d)
            self.pilex_v4 = zlin(12, X_PILEX)
            self.x_top = zlin(C["KNOWN_TOP_MAX"] * (e + 2), 2 * d)
        self.card = CardEnc(d, e, nx=0 if obs == 2 else N_CTYPE + N_RARITY + 2 * (e + 3 + 2) + 2, x4=C["CARD_F"] - 15 if obs >= 4 else 0)
        self.mon = nn.Embedding(C["N_MONSTERS"] + 1, e, padding_idx=0)
        self.kind = nn.Embedding(16, 8)
        self.node = nn.Embedding(C["LOOK_NODES"] + 8, 8, padding_idx=0)
        n_enemy_in = e + e + 7 + 3 * (8 + 3) + 4 * 8 + C["LOOK_H"] * (C["LOOK_NODES"] + 1) + C["MOVE_STATE_F"] * 8
        self.enemy = mlp(n_enemy_in, d, d)
        self.relic = Bag(C["N_RELICS"], e, 2)
        self.potion = nn.Embedding(C["N_POTIONS"] + 1, e, padding_idx=0)
        self.potion_enc = mlp(e + 1, d, d)
        self.orb = nn.Embedding(C["N_ORBS"] + 2, 4, padding_idx=0)
        self.pile = Bag(C["N_CARDS"], e, 2)
        self.pile_enc = nn.ModuleList([mlp(e + 1, d, d) for _ in range(3)])
        n_player_in = 8 + 5 + 3 + 3 * e + C["MAX_ORBS"] * 4 + C["MAX_ORBS"] * 2 + 1 + 4 + e
        self.player = mlp(n_player_in, 2 * d, d)
        self.dec_src = nn.Embedding(10, 8)
        base = [0, 0, C["N_CARDS"], C["N_CARDS"] + C["N_POTIONS"], C["N_CARDS"] + C["N_POTIONS"] + C["N_RELICS"]]
        self.register_buffer("src_base", torch.tensor(base), persistent=False)
        self.src_id = nn.Embedding(base[-1] + C["N_MONSTERS"] + 1, 8, padding_idx=0)
        self.played = nn.Linear(d, d)
        self.dec = mlp(8 + 7 + 8, d, d)
        self.ctx = nn.ModuleList([mlp(d * 9, d, d) for _ in range(rounds)])
        self.upd = nn.ModuleList([nn.ModuleDict({k: CtxMLP(d, d, d) for k in ("player", "enemy", "hand", "potion", "cand")}) for _ in range(rounds)])
        self.u_card = mlp(d, d, d)
        self.v_tgt = mlp(d, d, d)
        self.v_none = nn.Parameter(torch.zeros(d))
        self.b_card = mlp(d, d, 1)
        self.u_pot = mlp(d, d, d)
        self.b_pot = mlp(d, d, 1)
        self.disc_pot = mlp(d, d, 1)
        self.pick = mlp(2 * d, d, 1)
        self.confirm = mlp(2 * d, d, 1)
        self.end = mlp(2 * d, d, 1)
        self.value = mlp(2 * d, 2 * d, 1)
        if heads:
            self.outcome = mlp(2 * d, 2 * d, H.NC)
        # trained checkpoints carry non-zero ucond weights: ucond(lin_feats) is a constant input
        self.ucond = nn.Linear(8, d)
        nn.init.zeros_(self.ucond.weight)
        nn.init.zeros_(self.ucond.bias)
        self.register_buffer("lin_feats", torch.tensor([0.12, 0.25, 0.37, 0.50, 0.62, 0.75, 0.87, 1.00]), persistent=False)
        self.register_buffer("sc_div", torch.tensor([3.0, 1.0, 3.0, 1.0, 1.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("esc_div", torch.tensor([3.0, 1.0, 3.0, 3.0, 1.0, 1.0, 1.0]), persistent=False)
        self.register_buffer("inum_div", torch.tensor([2.0, 1.0]), persistent=False)
        for k in ("sc", "esc", "inum"):
            self.register_buffer(f"{k}_rec", getattr(self, f"{k}_div").reciprocal(), persistent=False)
        self._pile_fused_w = None
        self._pile_fused_ver = None

    def train(self, mode: bool = True):
        # Keep `_pile_fused_w` allocated at a stable address so eval CUDA graphs never dangle after train();
        # only invalidate `_pile_fused_ver` so `sync_eval_caches()` refreshes it in-place on next eval().
        self._pile_fused_ver = None
        return super().train(mode)

    def encode(self, obs, E=None, L=None, has_dec=None, rows=None, rows_w=None):
        B = obs.shape[0]
        C, SEC = self.C, self.SEC
        sl = lambda o, name: o[:, SEC[name][0]:SEC[name][0] + SEC[name][1]]  # noqa: E731
        H, E, K, Q = C["MAX_HAND"], C["OBS_MAX_ENEMIES"], C["MAX_POTIONS"], C["OBS_MAX_CANDS"]
        P, PF = C["OBS_POWERS"], C["POWER_F"]
        dev = obs.device
        So = S(obs)
        g = sl(obs, "global")
        pl = sl(obs, "player")
        relics = sl(obs, "relics").view(B, -1, 2)
        potions = sl(obs, "potions").view(B, K, 2)
        hand = sl(obs, "hand").view(B, H, C["CARD_F"])
        enemies = sl(obs, "enemies").view(B, E, C["ENEMY_F"])
        dec = sl(obs, "decision")
        regent = sl(obs, "regent")
        osty = sl(obs, "osty")
        orbs = sl(obs, "orbs")
        look = sl(obs, "look").view(B, E, C["LOOK_H"], C["LOOK_NODES"] + 1)
        moves = sl(obs, "enemy_moves").view(B, E, C["MOVE_STATE_F"])
        if E is None:
            E = max(1, int((enemies[..., 0] > 0.5).any(0).nonzero().max().item() + 1)) if (enemies[..., 0] > 0.5).any() else 1
        enemies, look, moves = enemies[:, :E], look[:, :E], moves[:, :E]
        stage = g[:, 2:5]
        sg, spl, senemies, sosty, sorbs = sl(So, "global"), sl(So, "player"), sl(So, "enemies").view(B, -1, C["ENEMY_F"])[:, :E], sl(So, "osty"), sl(So, "orbs")
        gsc = torch.cat([sg[:, 0:2], sg[:, 6:9]], 1) / 2.0
        sc = scale(torch.cat([spl[:, 0:1], (pl[:, 0] / pl[:, 1].clamp(min=1)).unsqueeze(1), spl[:, 2:8]], 1), self.sc_div, self.sc_rec)
        pw = torch.cat([pl[:, 8:8 + PF * P].view(B, 1, P, PF), enemies[..., 8:8 + PF * P].reshape(B, E, P, PF), osty[:, 4:4 + PF * P].view(B, 1, P, PF)], 1)
        spw = torch.cat([spl[:, 8:8 + PF * P].view(B, 1, P, PF), senemies[..., 8:8 + PF * P].reshape(B, E, P, PF), sosty[:, 4:4 + PF * P].view(B, 1, P, PF)], 1)
        if self.obs == 2:
            pv = self.pp(pw, spw)
            ppow, epow, opow = pv[:, 0], pv[:, 1:1 + E], pv[:, -1]
        else:
            ppow = self.pp_player(pw[:, :1], spw[:, :1])[:, 0]
            epow = self.pp_enemy(pw[:, 1:1 + E], spw[:, 1:1 + E])
            opow = self.pp_osty(pw[:, -1:], spw[:, -1:])[:, 0]
            xs = self.v3_creatures(obs, pw, E)
        rid = relics[..., 0].long().clamp(0, C["N_RELICS"])
        rb = self.relic(rid, torch.stack([torch.ones_like(relics[..., 1]), sl(So, "relics").view(B, -1, 2)[..., 1] / 2.0], -1))
        pid = potions[..., 0].long().clamp(0, C["N_POTIONS"])
        pb = self.potion(pid).sum(1)
        orb_kind = orbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)
        orb_e = self.orb(orb_kind[..., 0].long().clamp(0, C["N_ORBS"] + 1)).flatten(1)
        orb_v = torch.cat([sorbs[:, :C["MAX_ORBS"] * 3].view(B, C["MAX_ORBS"], 3)[..., 1:3].flatten(1) / 2.0, sorbs[:, -1:]], 1)
        osty_f = torch.cat([osty[:, :2], sosty[:, 2:4] / 3.0, opow], 1)
        player_in = torch.cat([sc, gsc, stage, ppow, rb, pb, orb_e, orb_v, osty_f], 1)
        if self.obs == 2:
            player = self.player(player_in)
        else:
            rx = sl(obs, "relic_x").view(B, -1, 2)
            rxb = self.relic_x(rid, S(rx) / 2.0)
            side = self.x_player(torch.cat([xs["player"], rxb], -1))
            if self.obs >= 4:
                side = side + self.x_v4(self.v4_player(obs, rid)) + self.x_top(self.known_top(obs))
            player = mlp_x(self.player, player_in, side)
        ep = enemies[..., 0] > 0.5
        mon = self.mon(enemies[..., 2].long().clamp(0, C["N_MONSTERS"]))
        esc = scale(torch.cat([senemies[..., 3:4], (enemies[..., 3] / enemies[..., 4].clamp(min=1)).unsqueeze(-1), senemies[..., 5:6], senemies[..., 4:5],
                         enemies[..., 6:8], ep.float().unsqueeze(-1)], -1), self.esc_div, self.esc_rec)
        iv = enemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        siv = senemies[..., 8 + PF * P:8 + PF * P + 9].reshape(B, E, 3, 3)
        ie = self.kind(iv[..., 0].long().clamp(0, 15))
        inum = torch.cat([scale(siv[..., 1:3], self.inum_div, self.inum_rec), (S(iv[..., 1] * iv[..., 2]) / 3.0).unsqueeze(-1)], -1)
        perf = enemies[..., 8 + PF * P + 9:8 + PF * P + 13].long().clamp(0, C["LOOK_NODES"] + 7)
        pe = self.node(perf).flatten(2)
        slook = sl(So, "look").view(B, C["OBS_MAX_ENEMIES"], C["LOOK_H"], C["LOOK_NODES"] + 1)[:, :E]
        lk = torch.cat([look[..., :-1], slook[..., -1:] / 3.0], -1).flatten(2)
        me = self.node(moves.long().clamp(0, C["LOOK_NODES"] + 7)).flatten(2)
        enemy_in = torch.cat([mon, epow, esc, torch.cat([ie, inum], -1).flatten(2), pe, lk, me], -1)
        if self.obs == 2:
            enemy = self.enemy(enemy_in)
        else:
            side = self.x_enemy(xs["enemy"])
            if self.obs >= 4:
                side = side + self.x_death(self.v4_death(obs, pl, E))
            enemy = mlp_x(self.enemy, enemy_in, side)
        cid = enemies[..., 1].long().clamp(0, C["MAX_CREATURES"] - 1)
        hp_ = hand[..., 0] > 0
        sregent = sl(So, "regent")
        tgt = None
        if self.obs >= 3:
            alive = ep & (enemies[..., 6] > 0.5)
            tgt = sl(obs, "hand_tgt").view(B, H, C["OBS_MAX_ENEMIES"])[..., :E]
            big = torch.where(alive.unsqueeze(1), tgt, torch.full_like(tgt, -1e9)).amax(-1).clamp(min=0)
            small = torch.where(alive.unsqueeze(1), tgt, torch.full_like(tgt, 1e9)).amin(-1).clamp(max=1e6) * alive.any(-1, keepdim=True)
            tgt_f = torch.stack([S(big) / 2.0, S(small) / 2.0], -1)
            tgt = (tgt, hand[..., 6], alive)
        hand_t = self.card(hand, torch.stack([regent[:, :H], osty[:, -H:], torch.zeros_like(osty[:, -H:])], -1), sl(So, "hand").view(B, H, C["CARD_F"]),
                           torch.stack([sregent[:, :H], sosty[:, -H:]], -1), xin=None if self.obs == 2 else self.v3_cards(sl(obs, "hand_x").view(B, H, C["CARDX_F"]), tgt_f))
        if self.entity_goals:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2], (pot_keep * 3.0).unsqueeze(-1)], -1))
        else:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2]], -1))
        pot_p = pid > 0
        if rows is not None:
            pass
        elif has_dec is None:
            rows = (dec[:, 0] > 0.5).nonzero().squeeze(1)
        else:
            rows = torch.arange(B, device=dev) if has_dec else torch.zeros(0, dtype=torch.long, device=dev)
        cands = dec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
        rg = regent[rows, H:H + Q]
        sdec = sl(So, "decision")
        scands = sdec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
        srg = sregent[rows, H:H + Q]
        cand_t = self.card(cands[..., :C["CARD_F"]], torch.stack([rg, torch.zeros_like(rg), cands[..., C["CARD_F"]]], -1), scands[..., :C["CARD_F"]],
                           torch.stack([srg, torch.zeros_like(srg)], -1),
                           xin=None if self.obs == 2 else self.v3_cards(sl(obs, "cand_x")[rows].view(len(rows), Q, C["CARDX_F"])))
        cand_p = cands[..., 0] > 0
        src = sl(obs, "dec_source")
        kind = src[:, 0].long().clamp(0, 4)
        dh = [self.dec_src(dec[:, 1].long().clamp(0, 9)), dec[:, 0:1], sdec[:, 2:5], dec[:, 5:7], sdec[:, 7:8],
              self.src_id(((self.src_base[kind] + src[:, 1].long()) * (kind > 0)).clamp(0, self.src_id.num_embeddings - 1))]
        dec_t = self.dec(torch.cat(dh, 1))
        pc = sl(obs, "played")
        spc = sl(So, "played")
        CF = C["CARD_F"]
        pt = self.card(pc[:, None, :CF], torch.stack([pc[:, CF], pc[:, CF + 1], torch.zeros_like(pc[:, CF])], -1)[:, None], spc[:, None, :CF],
                       spc[:, None, CF:CF + 2], xin=None if self.obs == 2 else self.v3_cards(sl(obs, "played_x")[:, None])).squeeze(1)
        dec_t = dec_t + self.played(pt) * (pc[:, :1] > 0).to(pt.dtype)
        sizes = sl(So, "pile_sizes") / 3.0
        piles = []
        for k, nm in enumerate(["draw", "discard", "exhaust"]):
            pv_ = sl(obs, nm).view(B, -1, 2)
            Lk = (L[k] if isinstance(L, (tuple, list)) else L) if L is not None else max(1, int((pv_[..., 0] > 0).sum(1).max().item()))
            pv_ = pv_[:, :Lk]
            ids = pv_[..., 0].long().clamp(0, C["N_CARDS"])
            up = (pv_[..., 1] > 0).float()
            w = torch.stack([1.0 - up, up], -1) / 4.0
            pile_in = torch.cat([self.pile(ids, w), sizes[:, k:k + 1]], 1)
            if self.obs == 2:
                piles.append(self.pile_enc[k](pile_in))
            else:
                piles.append(mlp_x(self.pile_enc[k], pile_in, self.x_pile[k](torch.cat([self.pile_x(ids, w), self.v3_pile_extras(sl(obs, nm + "_x"))], -1))))
        return dict(player=player, enemy=enemy, hand=hand_t, potion=pot_t, cand=cand_t, piles=piles, dec=dec_t, ep=ep, hp=hp_, pot_p=pot_p,
                    cand_p=cand_p, cid=cid, rows=rows, rows_w=rows_w, cand_sel=cands[..., C["CARD_F"]] > 0.5, tgt=tgt)

    def v3_creatures(self, obs, pw, E):
        """v3 tail per creature: side-specific bag of (power, unsaturated amount, hidden second number), derived threats, stored card"""
        B, P = obs.shape[0], self.C["OBS_POWERS"]
        cx = sl(obs, "creature_x", self.SEC).view(B, self.C["OBS_CREATURES"], self.C["CX_F"])
        cx = torch.cat([cx[:, :1 + E], cx[:, -1:]], 1)
        a, x2 = pw[..., 1], cx[..., :P]
        ch = torch.stack([torch.ones_like(a), a.clamp(-50, 50) / 50.0, S(x2) / 2.0, x2.clamp(-50, 50) / 50.0], -1)
        pid = pw[..., 0].long().clamp(0, self.C["N_POWERS"])
        xp = self.px_player(pid[:, :1], ch[:, :1])
        xe = self.px_enemy(pid[:, 1:1 + E], ch[:, 1:1 + E])
        xo = self.px_osty(pid[:, -1:], ch[:, -1:])
        dv = lethal_scale(cx[..., P + 2:])
        cr = self.card.card(cx[..., P].long().clamp(0, self.C["N_CARDS"]))
        per = torch.cat([torch.cat([xp, xe, xo], 1), dv, cr, cx[..., P + 1:P + 2]], -1)
        return dict(player=torch.cat([per[:, 0], per[:, -1]], -1), enemy=per[:, 1:1 + E])

    def v4_death(self, obs, pl, E):
        """v4 tail per enemy: what its death does (kind, HP that comes back, pending blast, turns), plus the blast against the player's HP + block"""
        x = sl(obs, "enemy_death_x", self.SEC).view(obs.shape[0], self.C["OBS_MAX_ENEMIES"], self.C["DEATH_F"])[:, :E]
        margin = (x[..., 4] - (pl[:, 0] + pl[:, 2]).unsqueeze(1)) * (x[..., 4] > 0).to(x.dtype)
        dnum = torch.cat([x[..., 1:3], x[..., 4:5], x[..., 7:10]], -1)
        dflg = torch.cat([x[..., 3:4], x[..., 5:7]], -1)
        return torch.cat([self.death_kind(x[..., 0].long().clamp(0, DEATH_KINDS - 1)), S(dnum) / 3.0, dflg,
                          (S(margin) / 3.0).unsqueeze(-1), (margin.clamp(-20, 20) / 20.0).unsqueeze(-1)], -1)

    def v4_player(self, obs, rid):
        """v4 tail: gold, melody, marked pile rows, history counters (log-scaled); arrows retrieved / away; pets summed; relic status bag"""
        B, P, PF = obs.shape[0], self.C["OBS_POWERS"], self.C["POWER_F"]
        px = S(sl(obs, "player_x", self.SEC)) / 2.0
        ar = sl(obs, "arrows", self.SEC)
        arrows = torch.stack([(ar == 1).sum(1), (ar == 2).sum(1)], -1).to(obs.dtype) / 4.0
        pets = sl(obs, "pets", self.SEC).view(B, self.C["OBS_PETS"], self.C["PET_F"])
        present = (pets[..., 0] > 0).to(obs.dtype).unsqueeze(-1)
        pet = torch.cat([self.pet_mon(pets[..., 0].long().clamp(0, self.C["N_MONSTERS"])), S(pets[..., 1:4]) / 3.0,
                         self.pp_osty(pets[..., 4:4 + P * PF].reshape(B, -1, P, PF))], -1)
        st = sl(obs, "relic_status", self.SEC)
        rs = self.relic_status(rid, torch.stack([(st == 1).to(obs.dtype), (st == 2).to(obs.dtype)], -1))
        return torch.cat([px, arrows, (pet * present).sum(1), rs], -1)

    def known_top(self, obs):
        """the known top draw-pile cards, by position: card embedding, upgrade, present"""
        x = sl(obs, "known_top", self.SEC).view(obs.shape[0], self.C["KNOWN_TOP_MAX"], self.C["CARD_F"])
        present = (x[..., :1] > 0).to(obs.dtype)
        f = torch.cat([self.card.card(x[..., 0].long().clamp(0, self.C["N_CARDS"])), x[..., 1:2], present], -1) * present
        return f.flatten(1)

    def v3_pile_extras(self, px):
        """pile cards with counters / enchantment / affliction / damage bonus (v4: shown cost, keywords, replay, enchant status): a summed per-card encoding"""
        PX = self.C["PILEX_F"]
        px = px.view(px.shape[0], -1, PX)
        ce = self.card
        f = torch.cat([ce.card(px[..., 0].long().clamp(0, self.C["N_CARDS"])), ce.ench(px[..., 2].long().clamp(0, ce.ench.num_embeddings - 1)),
                       ce.aff(px[..., 4].long().clamp(0, ce.aff.num_embeddings - 1)), px[..., 1:2], S(torch.cat([px[..., 3:4], px[..., 5:9]], -1)) / 2.0], -1)
        h = self.pilex(f)
        if self.obs >= 4:
            bits = ((px[..., 10].long().unsqueeze(-1) >> ce.bit_idx) & 1).to(px.dtype)
            h = h + self.pilex_v4(torch.cat([px[..., 9:10] / 3.0, (px[..., 9:10] < 0).to(px.dtype), bits, px[..., 11:13]], -1))
        return (F.relu(h) * (px[..., :1] > 0).to(f.dtype)).sum(1)

    def v3_cards(self, xc, tgt_f=None):
        """v3 card tail: type, rarity, and per applied power its embedding in the target side's table, the target and the amount"""
        oh = lambda x, n: F.one_hot(x.long().clamp(0, n - 1), n).to(xc.dtype)  # noqa: E731
        parts = [oh(xc[..., 0], N_CTYPE), oh(xc[..., 1], N_RARITY)]
        for j in (0, 1):
            p, am, tg = xc[..., 2 + 3 * j], xc[..., 3 + 3 * j], xc[..., 4 + 3 * j]
            ids = p.long().clamp(0, self.C["N_POWERS"]).unsqueeze(-1)
            w = torch.stack([(p > 0).to(xc.dtype), S(am) / 2.0, am.clamp(-10, 10) / 10.0, torch.zeros_like(am)], -1).unsqueeze(-2)
            emb = torch.where((tg == 1).unsqueeze(-1), self.pp_player.bag(ids, w), self.pp_enemy.bag(ids, w))
            parts += [emb, oh(tg, 4)[..., 1:], S(am).unsqueeze(-1) / 2.0, (am.clamp(-10, 10) / 10.0).unsqueeze(-1)]
        parts.append(tgt_f if tgt_f is not None else xc.new_zeros(*xc.shape[:-1], 2))
        return torch.cat(parts, -1)

    def heads_out(self, obs, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads=True, **shape)

    def forward(self, obs, mask, policy=True, value=True, outcome=False, _heads=False, **shape):
        B = obs.shape[0]
        d = self.d
        C = self.C
        want = C["OBS_SIZE_V2"] if self.obs == 2 else C["OBS_SIZE"]
        if obs.shape[1] != want:
            if self.obs == 2 and obs.shape[1] == C["OBS_SIZE"]:
                obs = obs[:, :want]  # a v3 row starts with the v2 row
            else:
                raise ValueError(f"observation rows of {obs.shape[1]} floats, want {want} (network obs v{self.obs}, module v{C['OBS_VERSION']})")
        E, Q = C["OBS_MAX_ENEMIES"], C["OBS_MAX_CANDS"]
        T = C["MAX_CREATURES"]
        z = self.encode(obs, **shape)
        player, enemy, hand, pot, cand = z["player"], z["enemy"], z["hand"], z["potion"], z["cand"]
        player = player + self.ucond(self.lin_feats.to(player.dtype).expand(B, 8))
        ep, hp_, pot_p, cand_p = z["ep"].unsqueeze(-1), z["hp"].unsqueeze(-1), z["pot_p"].unsqueeze(-1), z["cand_p"].unsqueeze(-1)
        rows, rw = z["rows"], z["rows_w"]
        if rw is None:
            put = lambda base, x: base.index_copy(0, rows, x.to(base.dtype))  # noqa: E731
        else:
            # fixed-size row list padded with weight-0 entries (graphs): the padding adds exact zeros
            put = lambda base, x: base.index_add(0, rows, (x * rw.view(-1, *[1] * (x.dim() - 1)).to(x.dtype)).to(base.dtype))  # noqa: E731
        E = enemy.shape[1]
        zeros_c = torch.zeros(B, d, device=obs.device, dtype=player.dtype)
        pile_cat = torch.cat(z["piles"], 1)
        dec = z["dec"]
        for r in range(self.rounds):
            ctx = self.ctx[r](torch.cat([player, (enemy * ep).sum(1), (hand * hp_).sum(1), (pot * pot_p).sum(1), put(zeros_c, (cand * cand_p).sum(1) / 4.0),
                                         pile_cat[:, :d], pile_cat[:, d:2 * d], pile_cat[:, 2 * d:], dec], 1))
            u = self.upd[r]
            player = player + u["player"](player.unsqueeze(1), ctx).squeeze(1)
            enemy = enemy + u["enemy"](enemy, ctx)
            hand = hand + u["hand"](hand, ctx)
            pot = pot + u["potion"](pot, ctx)
            if len(rows):
                cand = cand + u["cand"](cand, ctx[rows])
        gctx = torch.cat([player, ctx], 1)
        if _heads:
            return self.outcome_logits(gctx)
        if not policy:
            return None, self._value(gctx, obs)
        v = self.v_tgt(enemy) * ep
        V = torch.zeros(B, T + 1, d, device=obs.device, dtype=v.dtype)
        V[:, T] = self.v_none
        V = V.scatter_add(1, z["cid"].unsqueeze(-1).expand(-1, E, d), v)
        scale = 1.0 / math.sqrt(d)
        play = torch.einsum("bhd,btd->bht", self.u_card(hand), V) * scale + self.b_card(hand)
        if z["tgt"] is not None:
            tg, pre, alive = z["tgt"]
            dt = self.x_tgt(torch.stack([S(tg) / 2.0, S(tg - pre.unsqueeze(-1)) / 2.0], -1)).squeeze(-1) * alive.unsqueeze(1).to(play.dtype)
            play = play.scatter_add(2, z["cid"].unsqueeze(1).expand(-1, play.shape[1], -1), dt.to(play.dtype))
        pot_l = torch.einsum("bkd,btd->bkt", self.u_pot(pot), V) * scale + self.b_pot(pot)
        disc = self.disc_pot(pot).squeeze(-1)
        pick = torch.zeros(B, C["MAX_PICK"], device=obs.device)
        if len(rows):
            pv_ = self.pick(torch.cat([cand, dec[rows].unsqueeze(1).expand(-1, Q, -1)], -1)).squeeze(-1)
            pick = put(pick, F.pad(pv_, (0, C["MAX_PICK"] - Q)))
        confirm = self.confirm(torch.cat([dec, player], 1))
        end = self.end(gctx)
        logits = torch.cat([end, play.flatten(1), pot_l.flatten(1), disc, pick, confirm], 1)
        if len(rows):
            if rw is None:
                undo = torch.zeros(B, C["MAX_PICK"], dtype=torch.bool, device=obs.device)
                undo[rows, :Q] = z["cand_sel"]
            else:
                undo = put(torch.zeros(B, C["MAX_PICK"], device=obs.device), F.pad(z["cand_sel"].float(), (0, C["MAX_PICK"] - Q))) > 0
            m = (mask > 0)
            m_pick = m[:, C["OFF_PICK"]:C["OFF_PICK"] + C["MAX_PICK"]] & ~undo
            m2 = torch.cat([m[:, :C["OFF_PICK"]], m_pick, m[:, C["OFF_PICK"] + C["MAX_PICK"]:]], 1)
            m = torch.where(m2.any(1, keepdim=True), m2, m)
        else:
            m = mask > 0
        logits = logits.masked_fill(~m, -1e9)
        if outcome:
            ol = self.outcome_logits(gctx)
            return logits, H.value(ol, sl(obs, "player", self.SEC)[:, 1]), ol
        return logits, (self._value(gctx, obs) if value else None)

    def outcome_logits(self, gctx):
        return self.outcome(gctx).float()

    def _value(self, gctx, obs):
        if not self.heads:
            return self.value(gctx).squeeze(-1)
        return H.value(self.outcome_logits(gctx), sl(obs, "player", self.SEC)[:, 1])


class TxBlock(nn.Module):
    """Pre-norm self-attention block using PyTorch SDPA (fused Flash/MemEff on CUDA, fast on CPU)."""

    def __init__(self, d, nhead=4, ffn_mult=2):
        super().__init__()
        assert d % nhead == 0, (d, nhead)
        self.d, self.nhead, self.hd = d, nhead, d // nhead
        self.n1 = nn.LayerNorm(d)
        self.qkv = nn.Linear(d, 3 * d, bias=False)
        self.proj = nn.Linear(d, d, bias=False)
        self.n2 = nn.LayerNorm(d)
        self.ffn = nn.Sequential(nn.Linear(d, d * ffn_mult), nn.GELU(), nn.Linear(d * ffn_mult, d))

    def forward(self, x, attn_mask):
        B, S_, D = x.shape
        h = self.n1(x)
        qkv = self.qkv(h).view(B, S_, 3, self.nhead, self.hd)
        q, k, v = qkv.unbind(2)
        q, k, v = q.transpose(1, 2), k.transpose(1, 2), v.transpose(1, 2)
        y = F.scaled_dot_product_attention(q, k, v, attn_mask=attn_mask)
        x = x + self.proj(y.transpose(1, 2).reshape(B, S_, D))
        return x + self.ffn(self.n2(x))

    def forward_jagged(self, x_nj):
        h = self.n1(x_nj)
        q, k, v = self.qkv(h).chunk(3, dim=-1)
        q = q.unflatten(-1, (self.nhead, self.hd)).transpose(1, 2)
        k = k.unflatten(-1, (self.nhead, self.hd)).transpose(1, 2)
        v = v.unflatten(-1, (self.nhead, self.hd)).transpose(1, 2)
        y = F.scaled_dot_product_attention(q, k, v)
        x_nj = x_nj + self.proj(y.transpose(1, 2).flatten(-2))
        return x_nj + self.ffn(self.n2(x_nj))


class CrossBlock(nn.Module):
    """Pre-norm cross-attention block for choice candidates attending to transformed combat entities."""

    def __init__(self, d, nhead=4, ffn_mult=2):
        super().__init__()
        self.d, self.nhead, self.hd = d, nhead, d // nhead
        self.nq = nn.LayerNorm(d)
        self.nkv = nn.LayerNorm(d)
        self.q = nn.Linear(d, d, bias=False)
        self.kv = nn.Linear(d, 2 * d, bias=False)
        self.proj = nn.Linear(d, d, bias=False)
        self.n2 = nn.LayerNorm(d)
        self.ffn = nn.Sequential(nn.Linear(d, d * ffn_mult), nn.GELU(), nn.Linear(d * ffn_mult, d))

    def forward(self, qx, kvx, attn_mask):
        B, Q_, D = qx.shape
        S_ = kvx.shape[1]
        q = self.q(self.nq(qx)).view(B, Q_, self.nhead, self.hd).transpose(1, 2)
        k, v = self.kv(self.nkv(kvx)).view(B, S_, 2, self.nhead, self.hd).unbind(2)
        k, v = k.transpose(1, 2), v.transpose(1, 2)
        y = F.scaled_dot_product_attention(q, k, v, attn_mask=attn_mask)
        qx = qx + self.proj(y.transpose(1, 2).reshape(B, Q_, D))
        return qx + self.ffn(self.n2(qx))


class EntityTransformer(nn.Module):
    """Character-agnostic entity-token transformer over obs_v4, conditioned on the 9-float macro price vector.

    Drop-in compatible with FastSearch (CUDA graphs via E/L/has_dec/rows/rows_w), Predictor, Solver, death_gate,
    power_coverage, and blind combat PPO (returns outcome_logits + normalized resource deltas when resources=True).
    """

    def __init__(self, d=128, e=32, layers=4, nhead=4, ffn_mult=2, heads=True, obs=4, entity_goals=False):
        super().__init__()
        if obs < 4 or obs > C["OBS_VERSION"]:
            raise RuntimeError(f"EntityTransformer needs obs_v4 (requested obs={obs}, module OBS_VERSION={C['OBS_VERSION']})")
        self.arch = "transformer"
        self.entity_goals = bool(entity_goals)
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.C, self.SEC = C, SEC
        self.heads = heads
        self.obs = obs
        # Side-specific power pools and v3/v4 creature extras (reused layout from obs_v4)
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
        # Zero-init draw-density (1/N normalized) pile residual so predictors & combat value separate
        # card quality density from raw deck size (fixing unnormalized SUM-pooling bloat bias!).
        self.pile_mean_enc = nn.ModuleList([zlin(e + X_PILE + 2, d) for _ in range(3)])
        n_player_in = (8 + 5 + 3 + 3 * e + C["MAX_ORBS"] * 4 + C["MAX_ORBS"] * 2 + 1 + 4 + e
                       + 2 * cx + X_REL + C["PLAYERX_F"] + 2 + e + 3 + e + X_REL + C["KNOWN_TOP_MAX"] * (e + 2))
        self.player_enc = mlp(n_player_in, 2 * d, d)
        n_enemy_in = e + e + 7 + 3 * (8 + 3) + 4 * 8 + C["LOOK_H"] * (C["LOOK_NODES"] + 1) + C["MOVE_STATE_F"] * 8 + cx + 4 + len(DEATH_NUM) + 3 + 2
        self.enemy_enc = mlp(n_enemy_in, 2 * d, d)
        # Zero-init Doom lethal/margin side projection (fixes end-turn doom = hp vs hp-1 sign gate cleanly)
        self.doom_v4 = zlin(3, d)
        self._doom_pid = (sts2.names()["power"].index("DOOM_POWER") + 1) if "DOOM_POWER" in sts2.names()["power"] else -1
        self.price_enc = mlp((H.HP_KNOTS + H.N_GLOBAL_W) if self.entity_goals else H.PRICE_DIM, d, d)
        self.dec_src = nn.Embedding(10, 8)
        base = [0, 0, C["N_CARDS"], C["N_CARDS"] + C["N_POTIONS"], C["N_CARDS"] + C["N_POTIONS"] + C["N_RELICS"]]
        self.register_buffer("src_base", torch.tensor(base), persistent=False)
        self.src_id = nn.Embedding(base[-1] + C["N_MONSTERS"] + 1, 8, padding_idx=0)
        self.played = nn.Linear(d, d)
        self.cand_sum = nn.Linear(d, d)
        self.dec_enc = mlp(8 + 7 + 8, d, d)
        # Token types: 0 player, 1 price, 2 draw, 3 discard, 4 exhaust, 5 dec, 6 enemy, 7 hand, 8 potion [, 9 setup_relic]
        self.tok_type = nn.Embedding(10 if self.entity_goals else 9, d)
        self.blocks = nn.ModuleList([TxBlock(d, nhead=nhead, ffn_mult=ffn_mult) for _ in range(layers)])
        self.final_norm = nn.LayerNorm(d)
        self.cand_cross = CrossBlock(d, nhead=nhead, ffn_mult=ffn_mult)
        # Action pointer heads (identical action space to Net)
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
        # Distributional outcome + resource heads
        self.value = mlp(3 * d, 2 * d, 1)
        if heads:
            self.outcome = mlp(3 * d, 2 * d, H.NC)
        self.res_head = mlp(3 * d, d, H.N_GLOBAL_W if self.entity_goals else H.N_RES)
        if self.entity_goals:
            sr_list = sts2.names()["setup_relics"]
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
        # Normalisation constants (fixed buffers)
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
        # Keep `_pile_fused_w` allocated at a stable address so eval CUDA graphs never dangle after train();
        # only invalidate `_pile_fused_ver` so `sync_eval_caches()` refreshes it in-place on next eval().
        self._pile_fused_ver = None
        return super().train(mode)

    def _v3_creatures(self, obs, pw, E):
        B, P = obs.shape[0], self.C["OBS_POWERS"]
        cx = sl(obs, "creature_x", self.SEC).view(B, self.C["OBS_CREATURES"], self.C["CX_F"])
        cx = torch.cat([cx[:, :1 + E], cx[:, -1:]], 1)
        a, x2 = pw[..., 1], cx[..., :P]
        ch = torch.stack([torch.ones_like(a), a.clamp(-50, 50) / 50.0, S(x2) / 2.0, x2.clamp(-50, 50) / 50.0], -1)
        pid = pw[..., 0].long().clamp(0, self.C["N_POWERS"])
        xp = self.px_player(pid[:, :1], ch[:, :1])
        xe = self.px_enemy(pid[:, 1:1 + E], ch[:, 1:1 + E])
        xo = self.px_osty(pid[:, -1:], ch[:, -1:])
        dv = lethal_scale(cx[..., P + 2:])
        cr = self.card.card(cx[..., P].long().clamp(0, self.C["N_CARDS"]))
        per = torch.cat([torch.cat([xp, xe, xo], 1), dv, cr, cx[..., P + 1:P + 2]], -1)
        return torch.cat([per[:, 0], per[:, -1]], -1), per[:, 1:1 + E]

    def _v4_death(self, obs, pl, E):
        x = sl(obs, "enemy_death_x", self.SEC).view(obs.shape[0], self.C["OBS_MAX_ENEMIES"], self.C["DEATH_F"])[:, :E]
        margin = (x[..., 4] - (pl[:, 0] + pl[:, 2]).unsqueeze(1)) * (x[..., 4] > 0).to(x.dtype)
        dnum = torch.cat([x[..., 1:3], x[..., 4:5], x[..., 7:10]], -1)
        dflg = torch.cat([x[..., 3:4], x[..., 5:7]], -1)
        return torch.cat([self.death_kind(x[..., 0].long().clamp(0, DEATH_KINDS - 1)), S(dnum) / 3.0, dflg,
                          (S(margin) / 3.0).unsqueeze(-1), (margin.clamp(-20, 20) / 20.0).unsqueeze(-1)], -1)

    def _v4_player(self, obs, rid):
        B, P, PF = obs.shape[0], self.C["OBS_POWERS"], self.C["POWER_F"]
        px = S(sl(obs, "player_x", self.SEC)) / 2.0
        ar = sl(obs, "arrows", self.SEC)
        arrows = torch.stack([(ar == 1).sum(1), (ar == 2).sum(1)], -1).to(obs.dtype) / 4.0
        pets = sl(obs, "pets", self.SEC).view(B, self.C["OBS_PETS"], self.C["PET_F"])
        present = (pets[..., 0] > 0).to(obs.dtype).unsqueeze(-1)
        pet = torch.cat([self.pet_mon(pets[..., 0].long().clamp(0, self.C["N_MONSTERS"])), S(pets[..., 1:4]) / 3.0,
                         self.pp_osty(pets[..., 4:4 + P * PF].reshape(B, -1, P, PF))], -1)
        st = sl(obs, "relic_status", self.SEC)
        rs = self.relic_status(rid, torch.stack([(st == 1).to(obs.dtype), (st == 2).to(obs.dtype)], -1))
        return torch.cat([px, arrows, (pet * present).sum(1), rs], -1)

    def _known_top(self, obs):
        x = sl(obs, "known_top", self.SEC).view(obs.shape[0], self.C["KNOWN_TOP_MAX"], self.C["CARD_F"])
        present = (x[..., :1] > 0).to(obs.dtype)
        f = torch.cat([self.card.card(x[..., 0].long().clamp(0, self.C["N_CARDS"])), x[..., 1:2], present], -1) * present
        return f.flatten(1)

    def _pile_extras(self, px):
        PX = self.C["PILEX_F"]
        px = px.view(px.shape[0], -1, PX)
        ce = self.card
        f = torch.cat([ce.card(px[..., 0].long().clamp(0, self.C["N_CARDS"])), ce.ench(px[..., 2].long().clamp(0, ce.ench.num_embeddings - 1)),
                       ce.aff(px[..., 4].long().clamp(0, ce.aff.num_embeddings - 1)), px[..., 1:2], S(torch.cat([px[..., 3:4], px[..., 5:9]], -1)) / 2.0], -1)
        bits = ((px[..., 10].long().unsqueeze(-1) >> ce.bit_idx) & 1).to(px.dtype)
        h = self.pilex(f) + self.pilex_v4(torch.cat([px[..., 9:10] / 3.0, (px[..., 9:10] < 0).to(px.dtype), bits, px[..., 11:13]], -1))
        return (F.relu(h) * (px[..., :1] > 0).to(f.dtype)).sum(1)

    def _v3_cards(self, xc, tgt_f=None):
        oh = lambda x, n: F.one_hot(x.long().clamp(0, n - 1), n).to(xc.dtype)  # noqa: E731
        parts = [oh(xc[..., 0], N_CTYPE), oh(xc[..., 1], N_RARITY)]
        for j in (0, 1):
            p, am, tg = xc[..., 2 + 3 * j], xc[..., 3 + 3 * j], xc[..., 4 + 3 * j]
            ids = p.long().clamp(0, self.C["N_POWERS"]).unsqueeze(-1)
            w = torch.stack([(p > 0).to(xc.dtype), S(am) / 2.0, am.clamp(-10, 10) / 10.0, torch.zeros_like(am)], -1).unsqueeze(-2)
            emb = torch.where((tg == 1).unsqueeze(-1), self.pp_player.bag(ids, w), self.pp_enemy.bag(ids, w))
            parts += [emb, oh(tg, 4)[..., 1:], S(am).unsqueeze(-1) / 2.0, (am.clamp(-10, 10) / 10.0).unsqueeze(-1)]
        parts.append(tgt_f if tgt_f is not None else xc.new_zeros(*xc.shape[:-1], 2))
        return torch.cat(parts, -1)

    def heads_out(self, obs, price=None, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads=True, price=price, goals=goals, **shape)

    def leaf_out(self, obs, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads="leaf", goals=goals, **shape)

    def heads_out_goals(self, obs, goals=None, **shape):
        return self.forward(obs, None, policy=False, value=False, _heads="goals", goals=goals, **shape)

    def _unpack_goals(self, goals, B, K, dev, dt):
        if goals is None:
            hp_knots = self.default_hp_knots.to(device=dev, dtype=dt).expand(B, H.HP_KNOTS)
            global_w = self.default_global_w.to(device=dev, dtype=dt).expand(B, H.N_GLOBAL_W)
            pot_keep = torch.zeros(B, K, device=dev, dtype=dt)
            relic_goals = torch.zeros(B, self.n_sr, 2, device=dev, dtype=dt)
        else:
            hp_knots = goals["hp_knots"].to(device=dev, dtype=dt)
            global_w = goals["global_w"].to(device=dev, dtype=dt)
            pot_keep = goals["pot_keep"].to(device=dev, dtype=dt)
            relic_goals = goals["relic_goals"].to(device=dev, dtype=dt)
        return hp_knots, global_w, pot_keep, relic_goals

    def sync_eval_caches(self):
        """Refresh eval-only derived weight buffers in-place (CUDA-graph safe across optimizer steps)."""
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

    def forward(self, obs, mask, policy=True, value=True, outcome=False, _heads=False, price=None, goals=None, resources=False,
                E=None, L=None, has_dec=None, rows=None, rows_w=None):
        B = obs.shape[0]
        C, SEC = self.C, self.SEC
        want = C["OBS_SIZE"]
        if obs.shape[1] != want:
            raise ValueError(f"observation rows of {obs.shape[1]} floats, want {want} (EntityTransformer obs v{self.obs})")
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
        # Compute S(x)=sign(x)*log1p(|x|) ONLY on used slices (~900 floats vs ~5,000+ full obs -> -80% dead bandwidth!)
        sg, spl = S(g), S(pl)
        senemies = S(enemies)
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
        player = self.player_enc(torch.cat([sc, gsc, g[:, 2:5], ppow, rb, pb, orb_e, orb_v, osty_f,
                                            xp_cr, rxb, self._v4_player(obs, rid), self._known_top(obs)], 1))
        # Macro price / goals token (+ per-slot potion keep & stateful relic tokens when entity_goals=True)
        if self.entity_goals:
            hp_knots, global_w, pot_keep, relic_goals = self._unpack_goals(goals, B, K, dev, obs.dtype)
            price_tok = self.price_enc(torch.cat([hp_knots, global_w * self.global_scale.to(device=dev, dtype=obs.dtype)], 1))
            sr_match = rid.unsqueeze(1) == self.setup_rid[None, :, None]  # (B, R, 40)
            has_sr = sr_match.any(-1)  # (B, R)
            sr_cnt = sr_match.sum(-1).clamp(min=1).to(obs.dtype)
            cur_val = (sr_match.to(obs.dtype) * rx_raw[..., 0].unsqueeze(1)).sum(-1) / sr_cnt
            per = self.setup_period.to(device=dev, dtype=obs.dtype)
            cyc = per > 1.5
            per_safe = per.clamp(min=1.0)
            cur_mod = torch.where(cyc, torch.remainder(cur_val, per_safe), cur_val.clamp(0.0, 1.0))
            sr_tgt = relic_goals[..., 0]
            sr_bonus = relic_goals[..., 1]
            sr_dist = torch.where(cyc, torch.remainder(sr_tgt - cur_mod, per_safe) / per_safe, (cur_mod - sr_tgt).abs())
            sr_at = ((cur_mod - sr_tgt).abs() < 0.5).to(obs.dtype)
            sr_feats = torch.stack([cur_mod / per_safe, sr_tgt / per_safe, sr_dist, sr_at, sr_bonus / H.MAX_RELIC_BONUS, (sr_bonus > 0).to(obs.dtype)], -1)
            sr_t = self.sr_enc(torch.cat([self.sr_emb.weight.unsqueeze(0).expand(B, -1, -1), sr_feats], -1))
        else:
            pr = self.default_price.to(device=dev, dtype=obs.dtype).expand(B, H.PRICE_DIM) if price is None else price.to(device=dev, dtype=obs.dtype)
            price_tok = self.price_enc(pr * self.price_scale.to(device=dev, dtype=obs.dtype))
        # Enemies
        ep = enemies[..., 0] > 0.5
        mon = self.mon(enemies[..., 2].long().clamp(0, C["N_MONSTERS"]))
        esc = scale(torch.cat([senemies[..., 3:4], (enemies[..., 3] / enemies[..., 4].clamp(min=1)).unsqueeze(-1), senemies[..., 5:6], senemies[..., 4:5],
                               enemies[..., 6:8], ep.float().unsqueeze(-1)], -1), self.esc_div, self.esc_rec)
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
            doom_f = torch.stack([d_lethal, d_margin.clamp(-20.0, 20.0) / 20.0, S(d_margin) / 3.0], -1)
            enemy = enemy + self.doom_v4(doom_f)
        cid = enemies[..., 1].long().clamp(0, T - 1)
        # Hand & potions
        hp_ = hand[..., 0] > 0
        alive = ep & (enemies[..., 6] > 0.5)
        tgt_raw = obs[:, _S["hand_tgt"]].view(B, H_, Em)[..., :E]
        big = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, -1e9)).amax(-1).clamp(min=0)
        small = torch.where(alive.unsqueeze(1), tgt_raw, torch.full_like(tgt_raw, 1e9)).amin(-1).clamp(max=1e6) * alive.any(-1, keepdim=True)
        tgt_f = torch.stack([S(big) / 2.0, S(small) / 2.0], -1)
        hand_t = self.card(hand, torch.stack([regent[:, :H_], osty[:, -H_:], torch.zeros_like(osty[:, -H_:])], -1),
                           S(hand), torch.stack([sregent[:, :H_], sosty[:, -H_:]], -1),
                           xin=self._v3_cards(obs[:, _S["hand_x"]].view(B, H_, C["CARDX_F"]), tgt_f))
        if self.entity_goals:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2], (pot_keep * 3.0).unsqueeze(-1)], -1))
        else:
            pot_t = self.potion_enc(torch.cat([self.potion(pid), potions[..., 1:2]], -1))
        pot_p = pid > 0
        # Decision rows & candidates (skip ~25 zero-row CardEnc kernels when len(rows) == 0, ~95% of FastSearch!)
        if rows is None:
            if has_dec is None:
                rows = (dec[:, 0] > 0.5).nonzero().squeeze(1)
            else:
                rows = torch.arange(B, device=dev) if has_dec else torch.zeros(0, dtype=torch.long, device=dev)
        sdec_head = S(dec[:, :8])
        if len(rows):
            cands = dec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
            rg = regent[rows, H_:H_ + Q]
            scands = S(cands[..., :C["CARD_F"]])
            srg = sregent[rows, H_:H_ + Q]
            cand_t = self.card(cands[..., :C["CARD_F"]], torch.stack([rg, torch.zeros_like(rg), cands[..., C["CARD_F"]]], -1),
                               scands, torch.stack([srg, torch.zeros_like(srg)], -1),
                               xin=self._v3_cards(obs[:, _S["cand_x"]][rows].view(len(rows), Q, C["CARDX_F"])))
            cand_p = cands[..., 0] > 0
        else:
            cand_t = None
            cand_p = None
        src = obs[:, _S["dec_source"]]
        kind = src[:, 0].long().clamp(0, 4)
        dh = [self.dec_src(dec[:, 1].long().clamp(0, 9)), dec[:, 0:1], sdec_head[:, 2:5], dec[:, 5:7], sdec_head[:, 7:8],
              self.src_id(((self.src_base[kind] + src[:, 1].long()) * (kind > 0)).clamp(0, self.src_id.num_embeddings - 1))]
        dec_t = self.dec_enc(torch.cat(dh, 1))
        if len(rows):
            pc = obs[:, _S["played"]]
            spc = S(pc)
            CF = C["CARD_F"]
            pt = self.card(pc[:, None, :CF], torch.stack([pc[:, CF], pc[:, CF + 1], torch.zeros_like(pc[:, CF])], -1)[:, None],
                           spc[:, None, :CF], spc[:, None, CF:CF + 2], xin=self._v3_cards(obs[:, _S["played_x"]][:, None])).squeeze(1)
            dec_t = dec_t + self.played(pt) * (pc[:, :1] > 0).to(pt.dtype)
        if rows_w is None:
            put = lambda base, x: base.index_copy(0, rows, x.to(base.dtype))  # noqa: E731
        else:
            put = lambda base, x: base.index_add(0, rows, (x * rows_w.view(-1, *[1] * (x.dim() - 1)).to(x.dtype)).to(base.dtype))  # noqa: E731
        if len(rows):
            dec_t = dec_t + put(torch.zeros_like(dec_t), self.cand_sum((cand_t * cand_p.unsqueeze(-1)).sum(1) / 4.0))
        # Piles: batched 3-pile encoding + eval-time (pile, pile_x) weight-concat fusion (6 embedding_bags -> 1!)
        sizes = S(obs[:, _S["pile_sizes"]]) / 3.0
        pv_list = [obs[:, _S["draw"]].view(B, -1, 2), obs[:, _S["discard"]].view(B, -1, 2), obs[:, _S["exhaust"]].view(B, -1, 2)]
        if L is not None:
            L_max = max(L) if isinstance(L, (tuple, list)) else int(L)
        else:
            L_max = max(1, max(int((p[..., 0] > 0).sum(1).max().item()) for p in pv_list))
        pv_all = torch.cat([p[:, :L_max] for p in pv_list], dim=0)  # (3*B, L_max, 2)
        p_ids = pv_all[..., 0].long().clamp(0, C["N_CARDS"])
        p_up = (pv_all[..., 1] > 0).to(obs.dtype)
        p_w = torch.stack([1.0 - p_up, p_up], -1) / 4.0
        if not self.training:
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
        piles = []
        for k in range(3):
            sl_k = slice(k * B, (k + 1) * B)
            piles.append(
                self.pile_enc[k](torch.cat([p_sum_all[sl_k], sizes[:, k:k + 1], px_sum_all[sl_k], p_ex_all[sl_k]], 1))
                + self.pile_mean_enc[k](m_in_all[sl_k])
            )
        # Assemble entity sequence: [player, price, draw, discard, exhaust, dec, enemies(E), hand(H_), potions(K), (setup_relics(R))]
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
            ol = self.outcome_logits(gctx)
            rn = self.res_logits(gctx)
            if self.entity_goals:
                pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
                rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return ol, rn, pk_l, rh_l, pot_p, has_sr
            return ol, rn, ol.new_zeros(B, K), ol.new_zeros(B, self.n_sr), pot_p, torch.zeros(B, self.n_sr, dtype=torch.bool, device=dev)
        if _heads == "leaf":
            ol = self.outcome_logits(gctx)
            p = torch.softmax(ol.float(), 1)
            if not self.entity_goals:
                return torch.cat([p, p.new_zeros(B, 1)], 1)
            p_surv = 1.0 - p[:, 0]
            rn = self.res_logits(gctx).float()
            sc = self.global_scale.float()
            extra = (rn * sc * global_w.float()).sum(1)
            pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
            p_spent = 1.0 - torch.sigmoid(pk_l.float())
            extra = extra - p_surv * (pot_p.float() * pot_keep.float() * p_spent).sum(1)
            rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
            p_hit = torch.sigmoid(rh_l.float())
            extra = extra + p_surv * (has_sr.float() * sr_bonus.float() * p_hit).sum(1)
            return torch.cat([p, extra.unsqueeze(1)], 1)
        if _heads:
            return self.outcome_logits(gctx)
        if not policy:
            if self.entity_goals:
                ol = self.outcome_logits(gctx)
                rn = self.res_logits(gctx)
                pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
                rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return None, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l)
            return None, self._value(gctx, obs, price=price)
        # Pointer policy head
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
        confirm = self.confirm(gctx)
        end = self.end(gctx)
        logits = torch.cat([end, play.flatten(1), pot_l.flatten(1), disc, pick, confirm], 1)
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
            ol = self.outcome_logits(gctx)
            rn = self.res_logits(gctx)
            if self.entity_goals:
                pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
                rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
                val = H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l)
                return logits, val, ol, rn, pk_l, rh_l
            val = H.priced_value(ol, pl[:, 1], price=price, res_norm=rn)
            return logits, val, ol, rn
        if outcome:
            ol = self.outcome_logits(gctx)
            if self.entity_goals:
                rn = self.res_logits(gctx)
                pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
                rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
                return logits, H.goals_value(ol, pl[:, 1], hp_knots, global_w, rn, pot_keep, pot_p, pk_l, sr_bonus, has_sr, rh_l), ol
            rn = self.res_logits(gctx) if price is not None else None
            return logits, H.priced_value(ol, pl[:, 1], price=price, res_norm=rn), ol
        if value and self.entity_goals:
            ol = self.outcome_logits(gctx)
            rn = self.res_logits(gctx)
            pk_l = self._pot_keep_logits(pot_o, price_o, pot_keep)
            rh_l = self._relic_hit_logits(sr_o, price_o, sr_bonus)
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
        return H.priced_value(ol, sl(obs, "player", self.SEC)[:, 1], price=price, res_norm=rn)


class FastRollNet(nn.Module):
    """Slim distilled rollout policy (`d=96, L=1..2`) for FastSearch play-outs (~85-90% of search rows).

    Reads only core combat slices (player, enemies, hand+targets, potions, pile_sizes+pile_bag, decision,
    and optional entity goals) — skipping heavy v3/v4 tail bags (`px_*`, `pile_x`, `pile_extras`, `relic_x`,
    `relic_status`, `pets`, `arrows`, `known_top`, `look`, `enemy_death_x`) for ~2.5-3x faster CUDA graph replay!
    """

    def __init__(self, d=96, e=24, layers=1, nhead=4, ffn_mult=2, obs=4, entity_goals=True):
        super().__init__()
        self.d, self.e, self.layers, self.nhead, self.ffn_mult = d, e, layers, nhead, ffn_mult
        self.C, self.SEC = C, SEC
        self.heads = False
        self.obs = obs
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
        n_enemy_in = e + e + 7 + 3 * (8 + 3)
        self.enemy_enc = mlp(n_enemy_in, d, d)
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
            self.n_sr = len(sts2.names()["setup_relics"])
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
        C, SEC = self.C, self.SEC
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
        esc = scale(torch.cat([senemies[..., 3:4], (enemies[..., 3] / enemies[..., 4].clamp(min=1)).unsqueeze(-1), senemies[..., 5:6], senemies[..., 4:5],
                               enemies[..., 6:8], ep.float().unsqueeze(-1)], -1), self.esc_div, self.esc_rec)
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
        hand_t = self.card(hand, torch.stack([regent[:, :H_], osty[:, -H_:], torch.zeros_like(osty[:, -H_:])], -1),
                           S(hand), torch.stack([sregent[:, :H_], sosty[:, -H_:]], -1), xin=tgt_f)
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
        if rows_w is None:
            put = lambda base, x: base.index_copy(0, rows, x.to(base.dtype))  # noqa: E731
        else:
            put = lambda base, x: base.index_add(0, rows, (x * rows_w.view(-1, *[1] * (x.dim() - 1)).to(x.dtype)).to(base.dtype))  # noqa: E731
        if len(rows):
            cands = dec[rows, 8:].view(len(rows), Q, C["CARD_F"] + 1)
            rg = regent[rows, H_:H_ + Q]
            cand_t = self.card(cands[..., :C["CARD_F"]], torch.stack([rg, torch.zeros_like(rg), cands[..., C["CARD_F"]]], -1),
                               S(cands[..., :C["CARD_F"]]), torch.stack([sregent[rows, H_:H_ + Q], torch.zeros_like(rg)], -1),
                               xin=cands.new_zeros(len(rows), Q, 2))
            cand_p = cands[..., 0] > 0
            dec_t = dec_t + put(torch.zeros_like(dec_t), self.cand_sum((cand_t * cand_p.unsqueeze(-1)).sum(1) / 4.0))

        # Single combined pile summary token (1 batched embedding_bag for all 3 piles!)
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
        confirm = self.confirm(gctx)
        end = self.end(gctx)
        logits = torch.cat([end, play.flatten(1), pot_l.flatten(1), disc, pick, confirm], 1)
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
        return logits, None


def load(path):
    ck = torch.load(path, map_location="cpu", weights_only=False)
    args = ck.get("args", {})
    arch = args.get("arch", "mlp")
    if arch == "fast_roll":
        net = FastRollNet(
            d=int(args.get("d", 96)),
            e=int(args.get("e", 24)),
            layers=int(args.get("layers", 1)),
            nhead=int(args.get("nhead", 4)),
            ffn_mult=int(args.get("ffn_mult", 2)),
            obs=int(args.get("obs_version", 4)),
            entity_goals=bool(args.get("entity_goals", True)),
        )
        missing, unexpected = net.load_state_dict(ck["net"] if "net" in ck else ck, strict=True)
    elif arch == "transformer":
        net = EntityTransformer(
            d=int(args.get("d", 128)),
            e=int(args.get("e", 32)),
            layers=int(args.get("layers", 4)),
            nhead=int(args.get("nhead", 4)),
            ffn_mult=int(args.get("ffn_mult", 2)),
            heads=bool(args.get("heads", True)),
            obs=int(args.get("obs_version", 4)),
            entity_goals=bool(args.get("entity_goals", False)),
        )
        missing, unexpected = net.load_state_dict(ck["net"] if "net" in ck else ck, strict=False)
        # Allow zero-init side projections (doom_v4, pile_mean_enc) when loading earlier EntityTransformer checkpoints
        missing = [k for k in missing if not k.startswith(("doom_v4.", "pile_mean_enc."))]
    else:
        net = Net(d=args.get("d", 64), rounds=args.get("rounds", 2), heads=bool(args.get("heads", False)), obs=int(args.get("obs_version", 2)))
        missing, unexpected = net.load_state_dict(ck["net"] if "net" in ck else ck, strict=False)
        # a checkpoint from before the v4 tail: those inputs enter through zero-initialised projections, so the net computes as trained
        missing = [k for k in missing if not k.startswith(V4_TAIL)]
    if missing or unexpected:
        raise RuntimeError(f"checkpoint does not match the network: {(list(missing) + list(unexpected))[:6]}")
    return net.to(DEV).eval()
