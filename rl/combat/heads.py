"""Distributional combat outcome heads, entity-attached macro goals, and Rust `Worth` conversion."""

from __future__ import annotations

import numpy as np
import torch

import sts2

TURN_CAP = 99
BIN = 2
NB = 75
NC = NB + 1
WIN, LOSS, HP_BONUS = 1.0, -1.0, 0.5

WORTH_POT = sts2.names()["worth_pot"]
WORTH_EXTRA = sts2.names().get("worth_extra", 0)
WORTH_W = 1 + NC * (1 + WORTH_POT)

_DEV_CENTERS: dict[torch.device, torch.Tensor] = {}
_DEV_RES_SCALE: dict[torch.device, torch.Tensor] = {}
_DEV_GLOBAL_SCALE: dict[torch.device, torch.Tensor] = {}


def end_class(won, hp_end) -> np.ndarray:
    b = np.clip(np.ceil(np.asarray(hp_end, np.float64) / BIN), 1, NB).astype(np.int64)
    return np.where(np.asarray(won, bool), b, 0)


def hl_gauss_bins(cls: torch.Tensor, sigma: float = 0.75) -> torch.Tensor:
    """HL-Gauss target distribution over the 76 outcome bins (bin 0 = loss, 1..75 = win HP bins)."""
    t = torch.zeros(len(cls), NC, device=cls.device, dtype=torch.float32)
    win = cls > 0
    t[~win, 0] = 1.0
    if win.any():
        b = torch.arange(1, NC, device=cls.device, dtype=torch.float32)
        g = torch.exp(-0.5 * ((b.unsqueeze(0) - cls[win].float().unsqueeze(1)) / sigma) ** 2)
        t[win, 1:] = g / g.sum(1, keepdim=True)
    return t


def centers(device=None) -> torch.Tensor:
    dev = torch.device(device) if device is not None else torch.device("cpu")
    t = _DEV_CENTERS.get(dev)
    if t is None:
        t = torch.arange(1, NB + 1, dtype=torch.float32, device=dev) * BIN - (BIN - 1) / 2.0
        _DEV_CENTERS[dev] = t
    return t


CENTERS = centers().numpy()
CENTERS0 = np.concatenate([[0.0], CENTERS])
CENTERS.flags.writeable = CENTERS0.flags.writeable = False


def utility(max_hp: torch.Tensor, win: float = WIN, loss: float = LOSS, hp_bonus: float = HP_BONUS) -> torch.Tensor:
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    u_win = win + hp_bonus * (centers(max_hp.device).unsqueeze(0) / mx).clamp(max=1.0)
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


def value(logits: torch.Tensor, max_hp: torch.Tensor) -> torch.Tensor:
    return (torch.softmax(logits.float(), 1) * utility(max_hp)).sum(1)


# ---- Legacy 9-d macro price vector (kept for non-entity_goals compatibility) ----
N_RES = 8
PRICE_DIM = 1 + N_RES
RES_SCALE = np.array([1.0, 1.0, 10.0, 50.0, 1.0, 2.0, 1.0, 1.0], np.float32)
PRICE_SCALE = np.array([1.0, 1.0, 1.0, 10.0, 50.0, 1.0, 2.0, 1.0, 1.0], np.float32)
DEFAULT_LINEAR_PRICE = np.array([HP_BONUS, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], np.float32)
DEFAULT_MACRO_PRICE = np.array([HP_BONUS, -0.06, 0.05, 0.008, 0.0005, -0.10, 0.03, 0.08, -0.15], np.float32)
RES_SCALE.flags.writeable = PRICE_SCALE.flags.writeable = False
DEFAULT_LINEAR_PRICE.flags.writeable = DEFAULT_MACRO_PRICE.flags.writeable = False
_RES_SCALE_T = torch.tensor(RES_SCALE.tolist(), dtype=torch.float32)


def utility_priced(max_hp: torch.Tensor, hp_bonus, win: float = WIN, loss: float = LOSS) -> torch.Tensor:
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    hb = hp_bonus.float().unsqueeze(1) if torch.is_tensor(hp_bonus) else float(hp_bonus)
    u_win = win + hb * (centers(max_hp.device).unsqueeze(0) / mx).clamp(max=1.0)
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


def priced_value(outcome_logits: torch.Tensor, max_hp: torch.Tensor, price=None, res_norm=None) -> torch.Tensor:
    p = torch.softmax(outcome_logits.float(), 1)
    if price is None:
        return (p * utility(max_hp)).sum(1)
    v = (p * utility_priced(max_hp, price[:, 0])).sum(1)
    if res_norm is not None:
        dev = res_norm.device
        sc = _DEV_RES_SCALE.get(dev)
        if sc is None:
            sc = _RES_SCALE_T.to(device=dev, dtype=torch.float32)
            _DEV_RES_SCALE[dev] = sc
        v = v + (res_norm.float() * sc * price[:, 1:].float()).sum(1)
    return v


# ---- Entity-attached macro goals ----
# Global objective: 8 concave HP utility knots on [0, 1] + 6 global resource weights:
# [w_pots_gained, w_max_hp_delta, w_gold_delta, w_cards_lost, w_deck_gain, w_extra_rewards]
HP_KNOTS = 8
HP_KNOT_X = np.linspace(0.0, 1.0, HP_KNOTS, dtype=np.float32)
GLOBAL_RES_IDX = (1, 2, 3, 4, 5, 6)
N_GLOBAL_W = len(GLOBAL_RES_IDX)
GLOBAL_SCALE = np.array([1.0, 10.0, 50.0, 1.0, 2.0, 1.0], np.float32)
DEFAULT_HP_KNOTS = (HP_BONUS * HP_KNOT_X).astype(np.float32)
DEFAULT_GLOBAL_W = np.zeros(N_GLOBAL_W, np.float32)
DEFAULT_MACRO_GLOBAL_W = np.array([0.05, 0.008, 0.0005, -0.10, 0.03, 0.08], np.float32)
MAX_RELIC_BONUS = 0.15
HP_KNOT_X.flags.writeable = GLOBAL_SCALE.flags.writeable = False
DEFAULT_HP_KNOTS.flags.writeable = DEFAULT_GLOBAL_W.flags.writeable = DEFAULT_MACRO_GLOBAL_W.flags.writeable = False
_GLOBAL_SCALE_T = torch.tensor(GLOBAL_SCALE.tolist(), dtype=torch.float32)


def _hp_interp_np(hp_frac: np.ndarray, hp_knots: np.ndarray) -> np.ndarray:
    x = np.clip(np.asarray(hp_frac, np.float32), 0.0, 1.0) * (HP_KNOTS - 1)
    lo = np.minimum(x.astype(np.int64), HP_KNOTS - 2)
    t = x - lo
    idx = np.arange(len(x))
    return (1.0 - t) * hp_knots[idx, lo] + t * hp_knots[idx, lo + 1]


def utility_knots(max_hp: torch.Tensor, hp_knots: torch.Tensor, win: float = WIN, loss: float = LOSS) -> torch.Tensor:
    dev = max_hp.device
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    frac = (centers(dev).unsqueeze(0) / mx).clamp(0.0, 1.0)
    pos = frac * (HP_KNOTS - 1)
    lo = pos.long().clamp(max=HP_KNOTS - 2)
    t = pos - lo.float()
    kn = hp_knots.float()
    u_win = win + (1.0 - t) * kn.gather(1, lo) + t * kn.gather(1, lo + 1)
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


def goals_value(
    outcome_logits: torch.Tensor,
    max_hp: torch.Tensor,
    hp_knots: torch.Tensor,
    global_w: torch.Tensor,
    res_global_norm: torch.Tensor,
    pot_keep: torch.Tensor,
    pot_p: torch.Tensor,
    pot_keep_logits: torch.Tensor,
    relic_bonus: torch.Tensor,
    has_sr: torch.Tensor,
    relic_hit_logits: torch.Tensor,
) -> torch.Tensor:
    p = torch.softmax(outcome_logits.float(), 1)
    p_surv = 1.0 - p[:, 0]
    v = (p * utility_knots(max_hp, hp_knots)).sum(1)
    dev = outcome_logits.device
    sc = _DEV_GLOBAL_SCALE.get(dev)
    if sc is None:
        sc = _GLOBAL_SCALE_T.to(device=dev, dtype=torch.float32)
        _DEV_GLOBAL_SCALE[dev] = sc
    v = v + (res_global_norm.float() * sc * global_w.float()).sum(1)
    v = v + p_surv * (pot_p.float() * pot_keep.float() * torch.sigmoid(pot_keep_logits.float())).sum(1)
    v = v + p_surv * (has_sr.float() * relic_bonus.float() * torch.sigmoid(relic_hit_logits.float())).sum(1)
    return v


def terminal_reward_goals(outcome, hp_end_abs, max_hp_end, resources, ep_goals, hp_knots, global_w, pot_keep, relic_goals) -> np.ndarray:
    oc = np.asarray(outcome)
    hp_frac = np.clip(np.asarray(hp_end_abs, np.float32) / np.maximum(np.asarray(max_hp_end, np.float32), 1.0), 0.0, 1.0)
    hp_val = _hp_interp_np(hp_frac, hp_knots)
    g_val = (np.asarray(resources, np.float32)[:, GLOBAL_RES_IDX] * global_w).sum(1)
    kept_mask = ep_goals[:, 0].astype(np.int64) & ep_goals[:, 1].astype(np.int64)
    K = pot_keep.shape[1]
    bits = ((kept_mask[:, None] >> np.arange(K, dtype=np.int64)[None, :]) & 1).astype(np.float32)
    pot_bon = (bits * pot_keep).sum(1)
    r_end = ep_goals[:, 2:]
    r_hit = (r_end >= 0) & (np.abs(r_end - relic_goals[:, :, 0]) < 0.5)
    rel_val = (r_hit.astype(np.float32) * relic_goals[:, :, 1]).sum(1)
    r = np.zeros(len(oc), np.float32)
    win = oc == 1
    tout = oc == 5
    loss = oc == -1
    r[win] = WIN + hp_val[win] + g_val[win] + pot_bon[win] + rel_val[win]
    r[tout] = hp_val[tout] + g_val[tout] + pot_bon[tout] + rel_val[tout]
    r[loss] = LOSS
    return r


def sample_goals(rng: np.random.Generator, n: int, setup_relics=None, max_potions: int = 9, mode: str = "mix") -> dict[str, np.ndarray]:
    if setup_relics is None:
        setup_relics = sts2.SETUP_RELICS
    R = len(setup_relics)
    periods = np.array([p for _, p in setup_relics], np.int32)
    hp_knots = np.empty((n, HP_KNOTS), np.float32)
    global_w = np.zeros((n, N_GLOBAL_W), np.float32)
    pot_keep = np.zeros((n, max_potions), np.float32)
    relic_goals = np.zeros((n, R, 2), np.float32)
    def_tgt = np.where(periods > 1, periods - 1, 0).astype(np.float32)
    relic_goals[:, :, 0] = def_tgt[None, :]

    if mode == "linear":
        hp_knots[:] = DEFAULT_HP_KNOTS
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)
    if mode == "macro":
        hp_knots[:] = DEFAULT_HP_KNOTS
        global_w[:] = DEFAULT_MACRO_GLOBAL_W
        pot_keep[:] = 0.06
        relic_goals[:, :, 1] = np.where(periods > 1, 0.04, 0.12).astype(np.float32)[None, :]
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)
    if mode == "hoard":
        hp_knots[:] = DEFAULT_HP_KNOTS
        global_w[:] = DEFAULT_MACRO_GLOBAL_W
        pot_keep[:] = 0.35
        relic_goals[:, :, 1] = MAX_RELIC_BONUS
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)
    if mode == "boss":
        hp_knots[:] = (0.01 * HP_KNOT_X).astype(np.float32)
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    u = rng.random(n)
    m_lin = u < 0.20
    m_mac = (u >= 0.20) & (u < 0.40)
    m_boss = (u >= 0.40) & (u < 0.55)
    m_rand = u >= 0.55

    hp_knots[m_lin] = DEFAULT_HP_KNOTS
    hp_knots[m_mac] = DEFAULT_HP_KNOTS
    global_w[m_mac] = DEFAULT_MACRO_GLOBAL_W
    pot_keep[m_mac] = 0.06
    relic_goals[m_mac, :, 1] = np.where(periods > 1, 0.04, 0.12).astype(np.float32)[None, :]
    if m_boss.any():
        hp_knots[m_boss] = (0.01 * HP_KNOT_X).astype(np.float32)

    k = int(m_rand.sum())
    if k:
        h_max = rng.uniform(0.10, 1.20, (k, 1)).astype(np.float32)
        p_exp = rng.uniform(1.0, 2.8, (k, 1)).astype(np.float32)
        hp_knots[m_rand] = h_max * (1.0 - (1.0 - HP_KNOT_X[None, :]) ** p_exp)
        gw = np.zeros((k, N_GLOBAL_W), np.float32)
        gw[:, 0] = rng.uniform(0.0, 0.20, k)
        gw[:, 1] = rng.uniform(0.0, 0.025, k)
        gw[:, 2] = rng.uniform(0.0, 0.0015, k)
        gw[:, 3] = -rng.uniform(0.0, 0.25, k)
        gw[:, 4] = rng.uniform(0.0, 0.12, k)
        gw[:, 5] = rng.uniform(0.0, 0.25, k)
        global_w[m_rand] = gw
        pk = rng.uniform(0.0, 0.55, (k, max_potions)).astype(np.float32)
        pk *= (rng.random((k, max_potions)) < 0.75).astype(np.float32)
        pot_keep[m_rand] = pk
        rg = np.zeros((k, R, 2), np.float32)
        rg[:, :, 0] = def_tgt[None, :]
        for r_i, per in enumerate(periods):
            if per > 1:
                alt = rng.random(k) < 0.25
                if alt.any():
                    rg[alt, r_i, 0] = rng.integers(0, per, int(alt.sum())).astype(np.float32)
        on = (rng.random((k, R)) < 0.65).astype(np.float32)
        rg[:, :, 1] = on * rng.uniform(0.03, 0.25, (k, R)).astype(np.float32)
        relic_goals[m_rand] = rg
    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


def goals_to_worth(goals: dict[str, np.ndarray], max_hps: np.ndarray | list[float]) -> list[dict]:
    """Convert per-fight entity goals into Rust FastSearch `worth` dicts (always wired when goals are passed)."""
    hp_knots = np.asarray(goals["hp_knots"], np.float32)
    global_w = np.asarray(goals["global_w"], np.float32)
    pot_keep = np.asarray(goals["pot_keep"], np.float32)
    relic_goals = np.asarray(goals["relic_goals"], np.float32)
    n = len(hp_knots)
    mx = np.maximum(np.asarray(max_hps, np.float32).reshape(n), 1.0)
    out = []
    for i in range(n):
        frac = np.clip(CENTERS / mx[i], 0.0, 1.0)
        x = frac * (HP_KNOTS - 1)
        lo = np.minimum(x.astype(np.int64), HP_KNOTS - 2)
        t = x - lo
        u_win = WIN + (1.0 - t) * hp_knots[i, lo] + t * hp_knots[i, lo + 1]
        u = np.empty(NC, np.float32)
        u[0] = LOSS
        u[1:] = u_win
        pot = {}
        pk = pot_keep[i]
        for slot in range(min(WORTH_POT, len(pk))):
            if pk[slot] > 1e-6:
                row = np.zeros(NC, np.float32)
                row[1:] = float(pk[slot])
                pot[slot] = row
        out.append({
            "u": u,
            "pot": pot,
            "global_w": global_w[i],
            "relic_goals": relic_goals[i],
        })
    return out


def worth_row(w: dict | None, with_extra: bool = False) -> np.ndarray:
    r = np.zeros(WORTH_W + (WORTH_EXTRA if with_extra else 0), np.float32)
    if w is None:
        return r
    u = np.asarray(w["u"], np.float32)
    assert u.shape == (NC,), u.shape
    r[0] = 1.0
    r[1:1 + NC] = u
    for slot, row in (w.get("pot") or {}).items():
        r[1 + NC * (1 + int(slot)):1 + NC * (2 + int(slot))] = np.asarray(row, np.float32)
    if with_extra and WORTH_EXTRA:
        off = WORTH_W
        gw = w.get("global_w")
        if gw is not None:
            gw_a = np.asarray(gw, np.float32)
            r[off:off + len(gw_a)] = gw_a
        rg = w.get("relic_goals")
        if rg is not None:
            rg_a = np.asarray(rg, np.float32)
            nr = rg_a.shape[0]
            r[off + 6:off + 6 + nr] = rg_a[:, 0]
            r[off + 6 + nr:off + 6 + 2 * nr] = rg_a[:, 1]
    return r
