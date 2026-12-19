import numpy as np
import torch

TURN_CAP = 99
BIN = 2
NB = 75
NC = NB + 1
WIN, LOSS, HP_BONUS = 1.0, -1.0, 0.5


def end_class(won, hp_end):
    b = np.clip(np.ceil(np.asarray(hp_end, np.float64) / BIN), 1, NB).astype(np.int64)
    return np.where(np.asarray(won, bool), b, 0)


_DEV_CENTERS = {}
_DEV_RES_SCALE = {}
_DEV_GLOBAL_SCALE = {}


def centers(device=None):
    dev = torch.device(device) if device is not None else torch.device("cpu")
    t = _DEV_CENTERS.get(dev)
    if t is None:
        t = (torch.arange(1, NB + 1, dtype=torch.float32, device=dev) * BIN - (BIN - 1) / 2.0)
        _DEV_CENTERS[dev] = t
    return t


def utility(max_hp, win=WIN, loss=LOSS, hp_bonus=HP_BONUS):
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    u_win = win + hp_bonus * (centers(max_hp.device).unsqueeze(0) / mx).clamp(max=1.0)
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


def value(logits, max_hp):
    p = torch.softmax(logits.float(), 1)
    return (p * utility(max_hp)).sum(1)


CENTERS = centers().numpy()
CENTERS0 = np.concatenate([[0.0], CENTERS])
CENTERS.flags.writeable = CENTERS0.flags.writeable = False

# Macro price vector: [hp_bonus, w_pots_spent, w_pots_gained, w_max_hp_delta, w_gold_delta, w_cards_lost, w_deck_gain, w_extra_rewards, w_lizard_used]
N_RES = 8
PRICE_DIM = 1 + N_RES
RES_SCALE = np.array([1.0, 1.0, 10.0, 50.0, 1.0, 2.0, 1.0, 1.0], np.float32)
PRICE_SCALE = np.array([1.0, 1.0, 1.0, 10.0, 50.0, 1.0, 2.0, 1.0, 1.0], np.float32)
DEFAULT_LINEAR_PRICE = np.array([HP_BONUS, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], np.float32)
DEFAULT_MACRO_PRICE = np.array([HP_BONUS, -0.06, 0.05, 0.008, 0.0005, -0.10, 0.03, 0.08, -0.15], np.float32)
RES_SCALE.flags.writeable = PRICE_SCALE.flags.writeable = False
DEFAULT_LINEAR_PRICE.flags.writeable = DEFAULT_MACRO_PRICE.flags.writeable = False


def utility_priced(max_hp, hp_bonus, win=WIN, loss=LOSS):
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    hb = hp_bonus.float().unsqueeze(1) if torch.is_tensor(hp_bonus) else float(hp_bonus)
    u_win = win + hb * (centers(max_hp.device).unsqueeze(0) / mx).clamp(max=1.0)
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


_RES_SCALE_T = torch.tensor(RES_SCALE.tolist(), dtype=torch.float32)


def priced_value(outcome_logits, max_hp, price=None, res_norm=None):
    p = torch.softmax(outcome_logits.float(), 1)
    if price is None:
        v = (p * utility(max_hp)).sum(1)
    else:
        v = (p * utility_priced(max_hp, price[:, 0])).sum(1)
        if res_norm is not None:
            dev = res_norm.device
            sc = _DEV_RES_SCALE.get(dev)
            if sc is None:
                sc = _RES_SCALE_T.to(device=dev, dtype=torch.float32)
                _DEV_RES_SCALE[dev] = sc
            v = v + (res_norm.float() * sc * price[:, 1:].float()).sum(1)
    return v


def terminal_reward(outcome, hp_end_abs, max_hp_end, resources, price):
    """Exact terminal reward per finished env under per-env macro price vector `(N, 9)`."""
    oc = np.asarray(outcome)
    hp_frac = np.clip(np.asarray(hp_end_abs, np.float32) / np.maximum(np.asarray(max_hp_end, np.float32), 1.0), 0.0, 1.0)
    res_val = (np.asarray(resources, np.float32) * price[:, 1:]).sum(1)
    r = np.zeros(len(oc), np.float32)
    win = oc == 1
    tout = oc == 5
    loss = oc == -1
    r[win] = WIN + price[win, 0] * hp_frac[win] + res_val[win]
    r[tout] = price[tout, 0] * hp_frac[tout] + res_val[tout]
    r[loss] = LOSS
    return r


def sample_prices(rng, n, mode="mix"):
    """Sample `(n, PRICE_DIM)` macro price vectors for price-conditioned combat RL."""
    out = np.empty((n, PRICE_DIM), np.float32)
    if mode == "linear":
        out[:] = DEFAULT_LINEAR_PRICE
        return out
    if mode == "macro":
        out[:] = DEFAULT_MACRO_PRICE
        return out
    u = rng.random(n)
    m_lin = u < 0.25
    m_mac = (u >= 0.25) & (u < 0.50)
    m_boss = (u >= 0.50) & (u < 0.65)
    m_rand = u >= 0.65
    out[m_lin] = DEFAULT_LINEAR_PRICE
    out[m_mac] = DEFAULT_MACRO_PRICE
    if m_boss.any():
        out[m_boss] = 0.0
        out[m_boss, 0] = 0.01
    k = int(m_rand.sum())
    if k:
        p = np.zeros((k, PRICE_DIM), np.float32)
        p[:, 0] = rng.uniform(0.05, 1.2, k)
        p[:, 1] = -rng.uniform(0.0, 0.30, k)
        p[:, 2] = rng.uniform(0.0, 0.20, k)
        p[:, 3] = rng.uniform(0.0, 0.025, k)
        p[:, 4] = rng.uniform(0.0, 0.0015, k)
        p[:, 5] = -rng.uniform(0.0, 0.25, k)
        p[:, 6] = rng.uniform(0.0, 0.12, k)
        p[:, 7] = rng.uniform(0.0, 0.25, k)
        p[:, 8] = -rng.uniform(0.0, 0.40, k)
        out[m_rand] = p
    return out


# ---- Phase B: Entity-attached macro goals ----
# Global objective: 8 concave HP utility knots on [0, 1] + 6 global resource weights:
# [w_pots_gained, w_max_hp_delta, w_gold_delta, w_cards_lost, w_deck_gain, w_extra_rewards]
# (pots_spent moves to per-slot pot_keep[0..K-1]; lizard_used moves to SETUP_RELICS).
HP_KNOTS = 8
HP_KNOT_X = np.linspace(0.0, 1.0, HP_KNOTS, dtype=np.float32)
GLOBAL_RES_IDX = (1, 2, 3, 4, 5, 6)  # indices into BatchEnv episode_resources (8 floats)
N_GLOBAL_W = len(GLOBAL_RES_IDX)
GLOBAL_SCALE = np.array([1.0, 10.0, 50.0, 1.0, 2.0, 1.0], np.float32)
DEFAULT_HP_KNOTS = (HP_BONUS * HP_KNOT_X).astype(np.float32)
DEFAULT_GLOBAL_W = np.zeros(N_GLOBAL_W, np.float32)
DEFAULT_MACRO_GLOBAL_W = np.array([0.05, 0.008, 0.0005, -0.10, 0.03, 0.08], np.float32)
MAX_RELIC_BONUS = 0.15
HP_KNOT_X.flags.writeable = GLOBAL_SCALE.flags.writeable = False
DEFAULT_HP_KNOTS.flags.writeable = DEFAULT_GLOBAL_W.flags.writeable = DEFAULT_MACRO_GLOBAL_W.flags.writeable = False

_GLOBAL_SCALE_T = torch.tensor(GLOBAL_SCALE.tolist(), dtype=torch.float32)


def _hp_interp_np(hp_frac, hp_knots):
    """Piecewise-linear interpolation of hp_knots `(N, HP_KNOTS)` at `hp_frac` `(N,)` in [0, 1]."""
    x = np.clip(np.asarray(hp_frac, np.float32), 0.0, 1.0) * (HP_KNOTS - 1)
    lo = np.minimum(x.astype(np.int64), HP_KNOTS - 2)
    t = x - lo
    idx = np.arange(len(x))
    return (1.0 - t) * hp_knots[idx, lo] + t * hp_knots[idx, lo + 1]


def utility_knots(max_hp, hp_knots, win=WIN, loss=LOSS):
    """`(B, NC)` outcome utility from per-row concave HP knots `(B, HP_KNOTS)`."""
    dev = max_hp.device
    mx = max_hp.float().clamp(min=1).unsqueeze(1)
    frac = (centers(dev).unsqueeze(0) / mx).clamp(0.0, 1.0)  # (B, NB)
    pos = frac * (HP_KNOTS - 1)
    lo = pos.long().clamp(max=HP_KNOTS - 2)
    t = pos - lo.float()
    kn = hp_knots.float()
    v0 = kn.gather(1, lo)
    v1 = kn.gather(1, lo + 1)
    u_win = win + (1.0 - t) * v0 + t * v1
    return torch.cat([torch.full_like(mx, loss), u_win], 1)


def goals_value(outcome_logits, max_hp, hp_knots, global_w, res_global_norm, pot_keep, pot_p, pot_keep_logits, relic_bonus, has_sr, relic_hit_logits):
    """Expected priced fight value `V(s, goals)` composed from distributional HP + global resources + per-slot potions + setup relics."""
    p = torch.softmax(outcome_logits.float(), 1)
    p_surv = 1.0 - p[:, 0]
    v = (p * utility_knots(max_hp, hp_knots)).sum(1)
    dev = outcome_logits.device
    sc = _DEV_GLOBAL_SCALE.get(dev)
    if sc is None:
        sc = _GLOBAL_SCALE_T.to(device=dev, dtype=torch.float32)
        _DEV_GLOBAL_SCALE[dev] = sc
    v = v + (res_global_norm.float() * sc * global_w.float()).sum(1)
    # Markovian expected bonus for keeping currently held root potions to survival:
    # drinking/discarding a potion flips pot_p 1->0, giving immediate exact negative TD advantage!
    p_keep = torch.sigmoid(pot_keep_logits.float())
    v = v + p_surv * (pot_p.float() * pot_keep.float() * p_keep).sum(1)
    # Expected bonus for finishing owned setup relics on target_val
    p_hit = torch.sigmoid(relic_hit_logits.float())
    v = v + p_surv * (has_sr.float() * relic_bonus.float() * p_hit).sum(1)
    return v


def terminal_reward_goals(outcome, hp_end_abs, max_hp_end, resources, ep_goals, hp_knots, global_w, pot_keep, relic_goals):
    """Exact Markovian terminal reward under entity-attached goals (matches `goals_value` & Rust `Worth`).

    `ep_goals`: `(N, 2 + R)` from `VecEnv.episode_goals()` = `[pots_root_mask, pots_kept_mask, relic_end_val_0..R-1]`.
    """
    oc = np.asarray(outcome)
    n = len(oc)
    hp_frac = np.clip(np.asarray(hp_end_abs, np.float32) / np.maximum(np.asarray(max_hp_end, np.float32), 1.0), 0.0, 1.0)
    hp_val = _hp_interp_np(hp_frac, hp_knots)
    g_res = np.asarray(resources, np.float32)[:, GLOBAL_RES_IDX]
    g_val = (g_res * global_w).sum(1)
    # Per-slot root potion survival bonus (Markovian: matches Worth.pot & goals_value)
    p_root = ep_goals[:, 0].astype(np.int64)
    p_kept = ep_goals[:, 1].astype(np.int64)
    kept_mask = p_root & p_kept
    K = pot_keep.shape[1]
    bits = ((kept_mask[:, None] >> np.arange(K, dtype=np.int64)[None, :]) & 1).astype(np.float32)
    pot_bon = (bits * pot_keep).sum(1)
    # Setup relic hit bonus
    r_end = ep_goals[:, 2:]  # (N, R), -1 if not owned
    r_owned = r_end >= 0
    r_hit = r_owned & (np.abs(r_end - relic_goals[:, :, 0]) < 0.5)
    rel_val = (r_hit.astype(np.float32) * relic_goals[:, :, 1]).sum(1)
    r = np.zeros(n, np.float32)
    win = oc == 1
    tout = oc == 5
    loss = oc == -1
    r[win] = WIN + hp_val[win] + g_val[win] + pot_bon[win] + rel_val[win]
    r[tout] = hp_val[tout] + g_val[tout] + pot_bon[tout] + rel_val[tout]
    r[loss] = LOSS
    return r


def sample_goals(rng, n, setup_relics, max_potions=9, mode="mix"):
    """Sample entity-attached macro goals dict `(hp_knots, global_w, pot_keep, relic_goals)` for `n` envs."""
    R = len(setup_relics)
    periods = np.array([p for _, p in setup_relics], np.int32)
    hp_knots = np.empty((n, HP_KNOTS), np.float32)
    global_w = np.zeros((n, N_GLOBAL_W), np.float32)
    pot_keep = np.zeros((n, max_potions), np.float32)
    relic_goals = np.zeros((n, R, 2), np.float32)
    # Default target_val: period - 1 for cyclic relics, 0 for binary flag (Lizard Tail unused)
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
        # Concave HP curves: h_max * (1 - (1 - x)^p), p in [1.0, 2.8]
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
        # Independent per-slot potion keep values (mix of 0 and [0.02, 0.55] for crisp conservation separation)
        pk = rng.uniform(0.0, 0.55, (k, max_potions)).astype(np.float32)
        pk *= (rng.random((k, max_potions)) < 0.75).astype(np.float32)
        pot_keep[m_rand] = pk
        # Stateful relic targets & bonuses (sampled up to 0.25 during training; shadow_goals caps live at MAX_RELIC_BONUS)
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
