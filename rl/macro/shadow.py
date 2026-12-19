"""Fixed `V_macro` shadow-price bridge over Rust `BatchMacroEnv.encode_shadow`.

Derives per-fight entity-attached macro goals (`hp_knots`, `global_w`, `pot_keep`, `relic_goals`)
directly from `V_macro` counterfactual deltas, fixing the legacy `13x` `row_hp[0]` blowup via
clean normalized scaling `2.0 / max(0.25, v_base)` and hard per-fight-kind potion caps.
"""

from __future__ import annotations

import numpy as np
import torch

import sts2
from rl.combat import heads as H
from rl.common.device import DEV, amp_ctx, to_device
from .models import MAX_POTIONS, CompiledMacroRunner, MacroNet

# Rust `build_shadow_specs` tags:
# 0=base, 1=hp, 2=pot, 3=rel_on, 4=rel_off, 5=mhp, 6=gold, 7=upg, 8=clost, 9=pgain
# flags: 0=hallway, 1=final_boss, 2=fast_safe_hallway, 3=elite, 4=act_boss


@torch.no_grad()
def compute_shadow_goals(
    menv: sts2.BatchMacroEnv,
    idxs: list[int],
    macro_net: MacroNet | None,
    fast: bool = False,
    dev: torch.device = DEV,
    amp: bool = True,
    batch: int = 1024,
    runner: CompiledMacroRunner | None = None,
) -> dict[str, np.ndarray]:
    """Compute per-fight entity-attached combat goals for `idxs` directly from Rust `encode_shadow`."""
    n = len(idxs)
    R = len(sts2.SETUP_RELICS)
    periods = np.array([per for _, per in sts2.SETUP_RELICS], np.int32)
    def_tgt = np.where(periods > 1, periods - 1, 0).astype(np.float32)

    hp_knots = np.zeros((n, H.HP_KNOTS), np.float32)
    global_w = np.zeros((n, H.N_GLOBAL_W), np.float32)
    pot_keep = np.zeros((n, MAX_POTIONS), np.float32)
    relic_goals = np.zeros((n, R, 2), np.float32)
    relic_goals[:, :, 0] = def_tgt[None, :]
    if n == 0:
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    # Clean fallback when no MacroNet is provided: boss-aware defaults
    if macro_net is None:
        meta_c = {ei: (k, act, bp) for ei, k, act, bp in menv.pending_combat_meta(idxs)}
        for i, ei in enumerate(idxs):
            k, act, bp = meta_c.get(ei, (0, 0, 0))
            if k == 2 and act >= 2 and bp >= 1:
                hp_knots[i] = 0.01 * H.HP_KNOT_X
            elif k == 2:
                hp_knots[i] = 0.25 * H.HP_KNOT_X
                pot_keep[i] = 0.05 if act >= 2 else 0.08
            elif k == 1:
                hp_knots[i] = H.DEFAULT_HP_KNOTS
                pot_keep[i] = 0.08
            else:
                hp_knots[i] = H.DEFAULT_HP_KNOTS
                global_w[i] = H.DEFAULT_MACRO_GLOBAL_W
                pot_keep[i] = 0.14
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    obs_dict, meta, flags, n_pots = menv.encode_shadow(idxs, bool(fast))
    if obs_dict is None or not meta:
        for i, fl in enumerate(flags):
            if fl == 1:
                hp_knots[i] = 0.01 * H.HP_KNOT_X
            else:
                hp_knots[i] = H.DEFAULT_HP_KNOTS
                global_w[i] = H.DEFAULT_MACRO_GLOBAL_W
                pot_keep[i, :int(n_pots[i])] = 0.14
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    # Batched GPU V_macro(state_only=True) over all counterfactuals (uses compiled runner when provided)
    if runner is not None:
        v_win = runner.eval_state(obs_dict, batch=batch)
    else:
        nq = int(obs_dict["glob"].shape[0])
        v_win = np.empty(nq, np.float32)
        use_amp = bool(amp and dev.type == "cuda")
        for s0 in range(0, nq, batch):
            s1 = min(s0 + batch, nq)
            bt = to_device({k: v[s0:s1] for k, v in obs_dict.items()}, dev)
            with amp_ctx(use_amp, dev):
                _, vl = macro_net(bt, policy=False, state_only=True)
            v_win[s0:s1] = torch.sigmoid(vl.float()).cpu().numpy()

    v_base = np.full(n, 0.5, np.float32)
    v_hp = np.full((n, H.HP_KNOTS), np.nan, np.float32)
    v_pot = np.zeros((n, MAX_POTIONS), np.float32)
    v_ron = np.zeros((n, R), np.float32)
    v_roff = np.zeros((n, R), np.float32)
    has_r = np.zeros((n, R), np.bool_)
    v_mhp = np.zeros(n, np.float32)
    v_gold = np.zeros(n, np.float32)
    v_upg = np.zeros(n, np.float32)
    v_clost = np.zeros(n, np.float32)
    v_pgain = np.zeros(n, np.float32)
    has_pgain = np.zeros(n, np.bool_)

    for q_i, (ei_loc, tag, aux) in enumerate(meta):
        v = float(v_win[q_i])
        if tag == 0:
            v_base[ei_loc] = v
        elif tag == 1:
            v_hp[ei_loc, aux] = v
        elif tag == 2:
            v_pot[ei_loc, aux] = v
        elif tag == 3:
            v_ron[ei_loc, aux] = v
            has_r[ei_loc, aux] = True
        elif tag == 4:
            v_roff[ei_loc, aux] = v
        elif tag == 5:
            v_mhp[ei_loc] = v
        elif tag == 6:
            v_gold[ei_loc] = v
        elif tag == 7:
            v_upg[ei_loc] = v
        elif tag == 8:
            v_clost[ei_loc] = v
        elif tag == 9:
            v_pgain[ei_loc] = v
            has_pgain[ei_loc] = True

    for i in range(n):
        fl = int(flags[i])
        if fl == 1:
            # Final Act 3 Boss: zero potion preservation, pure survival!
            hp_knots[i] = 0.01 * H.HP_KNOT_X
            continue
        if fl == 2:
            # Fast-path safe hallway
            hp_knots[i] = H.DEFAULT_HP_KNOTS
            global_w[i] = H.DEFAULT_MACRO_GLOBAL_W
            pot_keep[i, :int(n_pots[i])] = 0.14
            continue

        # Interpolate missing HP knots if fast=True
        row = v_hp[i]
        ok = np.isfinite(row)
        if ok.sum() >= 2 and not ok.all():
            row = np.interp(H.HP_KNOT_X, H.HP_KNOT_X[ok], row[ok]).astype(np.float32)
        elif not ok.any():
            row = np.linspace(0.0, float(v_base[i]), H.HP_KNOTS, dtype=np.float32)
        # Monotonic non-decreasing HP value curve, bounded scale (NO 13x blowup when v_hp[0] is tiny!)
        row = np.maximum.accumulate(row)
        scale = 2.0 / max(0.25, float(v_base[i]))
        hp_knots[i] = np.clip((row - row[0]) * scale, 0.0, 1.2)

        # Fight-kind-aware potion keep cap: never hoard potions to death on Elites/Bosses!
        pot_cap = 0.12 if fl == 4 else (0.16 if fl == 3 else 0.30)
        vb = float(v_base[i])
        for k in range(int(n_pots[i])):
            dv = max(0.0, vb - float(v_pot[i, k])) * scale
            pot_keep[i, k] = float(np.clip(dv, 0.0, pot_cap))

        for r_i in range(R):
            if has_r[i, r_i]:
                dv = max(0.0, float(v_ron[i, r_i]) - float(v_roff[i, r_i])) * scale
                relic_goals[i, r_i, 1] = float(np.clip(dv, 0.0, H.MAX_RELIC_BONUS))

        global_w[i, 0] = float(np.clip(max(0.0, float(v_pgain[i]) - vb) * scale, 0.0, 0.20)) if has_pgain[i] else 0.0
        global_w[i, 1] = float(np.clip(max(0.0, float(v_mhp[i]) - vb) * scale / 5.0, 0.0, 0.025))
        global_w[i, 2] = float(np.clip(max(0.0, float(v_gold[i]) - vb) * scale / 50.0, 0.0, 0.0015))
        global_w[i, 3] = float(-np.clip(max(0.0, vb - float(v_clost[i])) * scale, 0.0, 0.25))
        global_w[i, 4] = float(np.clip(max(0.0, float(v_upg[i]) - vb) * scale, 0.0, 0.12))
        global_w[i, 5] = 0.06

    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)
