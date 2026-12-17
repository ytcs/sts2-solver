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


def centers(device=None):
    return (torch.arange(1, NB + 1, dtype=torch.float32, device=device) * BIN - (BIN - 1) / 2.0)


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
            sc = _RES_SCALE_T.to(device=res_norm.device, dtype=torch.float32)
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
