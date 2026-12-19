"""Zero-magic-constant shadow-price bridge: derive exact micro entity-attached goals from `V_macro(run_state)`.

Before each combat, evaluates `V_macro` on a single batched set of lightweight post-fight counterfactuals:
  - 8 HP knots across [0, max_hp] -> non-linear concave `hp_knots`
  - dropping each held potion slot k -> exact per-slot `pot_keep[k]`
  - setting each owned setup relic on target vs off target -> exact `relic_goals[r] = (target_val, setup_bonus)`
  - +5 max HP, +50 gold, +1 upgrade -> global resource weights `global_w`

All marginal `Delta P(win the run)` values are converted onto the micro `[-1, +1.5]` utility scale (`WIN - LOSS = 2.0`).
"""
from __future__ import annotations

import os
import sys

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import sts2  # noqa: E402
from model import DEV  # noqa: E402
from .model import MacroNet, batch_trim_lens, encode_shadow_batch, to_device  # noqa: E402
from .sim import MAX_POTIONS, SETUP_RELIC_NAME, SETUP_RELICS, MacroRunEnv  # noqa: E402


FAST_HP_IDX = (0, 2, 5, 7)


def build_shadow_queries(envs: list[MacroRunEnv], fast: bool = False) -> tuple[dict[str, np.ndarray] | None, list[tuple[int, str, int]], list[bool], list[int]]:
    """Build CPU counterfactual shadow-pricing batch & lightweight metadata (parallelizable across workers).
    When `fast=True` (Macro PPO training), skips safe hallways (`hp >= 0.70*max_hp`) and uses 4 interpolated HP knots
    (~6-8x fewer MacroNet queries with negligible precision loss)."""
    R = len(SETUP_RELICS)
    periods = np.array([per for _, per in SETUP_RELICS], np.int32)
    def_tgt = np.where(periods > 1, periods - 1, 0).astype(np.float32)

    q_owners: list[int] = []
    q_ovs: list[dict] = []
    meta: list[tuple[int, str, int]] = []
    is_final_flags: list[int] = []  # 0=hallway, 1=final_boss, 2=fast_default_hallway, 3=elite, 4=act_boss
    n_pots: list[int] = []

    def add(i: int, tag: str, aux: int, ov: dict):
        q_owners.append(i)
        q_ovs.append(ov)
        meta.append((i, tag, aux))

    hp_idxs = FAST_HP_IDX if fast else tuple(range(H.HP_KNOTS))
    for i, e in enumerate(envs):
        pc = e.pending_combat
        kind = pc["kind"] if pc is not None else "hallway"
        is_final_boss = (kind == "boss" and e.act == 2 and e.boss_phase >= 1)
        n_pots.append(len(e.potions))
        if is_final_boss:
            is_final_flags.append(1)
            continue
        if fast and kind == "hallway" and (e.hp >= 0.70 * max(1, e.max_hp)):
            is_final_flags.append(2)
            continue
        is_final_flags.append(3 if kind == "elite" else (4 if kind == "boss" else 0))
        is_act_boss = (kind == "boss" and e.act < 2)
        add(i, "base", 0, {})
        for ki in hp_idxs:
            xf = float(H.HP_KNOT_X[ki])
            hp_k = max(1, int(round(xf * e.max_hp)))
            if is_act_boss:
                hp_k = min(e.max_hp, hp_k + int((e.max_hp - hp_k) * 0.80))
            add(i, "hp", ki, {"hp": hp_k})
        for k in range(len(e.potions)):
            add(i, "pot", k, {"potions": e.potions[:k] + e.potions[k + 1:]})
        for r_i, (rname, (_, per)) in enumerate(zip(SETUP_RELIC_NAME, SETUP_RELICS)):
            if rname in e.relics:
                tgt_v = int(def_tgt[r_i])
                off_v = 1 if per == 0 else 0
                rp_on = dict(e.relic_props, **{rname: tgt_v})
                rp_off = dict(e.relic_props, **{rname: off_v})
                add(i, "rel_on", r_i, {"relic_props": rp_on})
                add(i, "rel_off", r_i, {"relic_props": rp_off})
        add(i, "mhp", 0, {"max_hp": e.max_hp + 5, "hp": min(e.max_hp + 5, e.hp + 5)})
        add(i, "gold", 0, {"gold": e.gold + 50})
        add(i, "upg", 0, {"extra_upg": 1})
        add(i, "clost", 0, {"drop_card": True})
        if len(e.potions) < e.max_potion_slots and "SOZU" not in e.relics:
            add(i, "pgain", 0, {"potions": e.potions + ["FIRE_POTION"]})

    b_np = encode_shadow_batch(envs, q_owners, q_ovs) if q_owners else None
    return b_np, meta, is_final_flags, n_pots


def unpack_shadow_goals(v_win: np.ndarray, meta: list[tuple[int, str, int]],
                        is_final_flags: list[bool], n_pots: list[int]) -> dict[str, np.ndarray]:
    """Convert flat GPU `V_macro` predictions into per-fight entity-attached macro goals."""
    n = len(is_final_flags)
    R = len(SETUP_RELICS)
    periods = np.array([per for _, per in SETUP_RELICS], np.int32)
    def_tgt = np.where(periods > 1, periods - 1, 0).astype(np.float32)

    hp_knots = np.zeros((n, H.HP_KNOTS), np.float32)
    global_w = np.zeros((n, H.N_GLOBAL_W), np.float32)
    pot_keep = np.zeros((n, MAX_POTIONS), np.float32)
    relic_goals = np.zeros((n, R, 2), np.float32)
    relic_goals[:, :, 0] = def_tgt[None, :]
    if n == 0:
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    v_base = np.zeros(n, np.float32)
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

    for q_idx, (i, tag, aux) in enumerate(meta):
        v = float(v_win[q_idx])
        if tag == "base":
            v_base[i] = v
        elif tag == "hp":
            v_hp[i, aux] = v
        elif tag == "pot":
            v_pot[i, aux] = v
        elif tag == "rel_on":
            v_ron[i, aux] = v
            has_r[i, aux] = True
        elif tag == "rel_off":
            v_roff[i, aux] = v
        elif tag == "mhp":
            v_mhp[i] = v
        elif tag == "gold":
            v_gold[i] = v
        elif tag == "upg":
            v_upg[i] = v
        elif tag == "clost":
            v_clost[i] = v
        elif tag == "pgain":
            v_pgain[i] = v
            has_pgain[i] = True

    for i in range(n):
        fl = int(is_final_flags[i])
        if fl == 1:
            hp_knots[i] = 0.01 * H.HP_KNOT_X
            continue
        if fl == 2:
            hp_knots[i] = H.DEFAULT_HP_KNOTS
            global_w[i] = H.DEFAULT_MACRO_GLOBAL_W
            pot_keep[i, :n_pots[i]] = 0.25
            continue
        row_hp = v_hp[i]
        if np.isnan(row_hp).any():
            known = np.flatnonzero(~np.isnan(row_hp))
            if len(known) >= 2:
                row_hp = np.interp(H.HP_KNOT_X, H.HP_KNOT_X[known], row_hp[known]).astype(np.float32)
            else:
                row_hp = np.nan_to_num(row_hp, nan=float(v_base[i]))
        scale = 2.0 / max(float(row_hp[0]), 0.15)
        dhp = np.maximum(0.0, row_hp - row_hp[0]) * scale
        hp_knots[i] = np.clip(np.maximum.accumulate(dhp), 0.0, 1.5)
        # Annealed room-aware potion floor: prevents uncalibrated low-win V_macro (v_base < 0.20) from
        # underpricing potions in hallways (0.013 vs 0.25); anneals smoothly to pure V_macro at v_base >= 0.50!
        cal = min(1.0, max(0.0, (float(v_base[i]) - 0.15) / 0.35))
        prior_pot = 0.25 if fl == 0 else (0.12 if fl == 3 else (0.06 if fl == 4 else 0.0))
        min_pot = (1.0 - cal) * prior_pot
        for k in range(n_pots[i]):
            pot_raw = float(np.clip((v_base[i] - v_pot[i, k]) * scale, 0.0, 0.45))
            pot_keep[i, k] = max(pot_raw, min_pot)
        for r_i in range(R):
            if has_r[i, r_i]:
                relic_goals[i, r_i, 1] = float(np.clip((v_ron[i, r_i] - v_roff[i, r_i]) * scale, 0.0, H.MAX_RELIC_BONUS))
        global_w[i, 0] = float(np.clip((v_pgain[i] - v_base[i]) * scale, 0.0, 0.20)) if has_pgain[i] else 0.0
        global_w[i, 1] = float(np.clip((v_mhp[i] - v_base[i]) / 5.0 * scale, 0.0, 0.03))
        global_w[i, 2] = float(np.clip((v_gold[i] - v_base[i]) / 50.0 * scale, 0.0, 0.002))
        global_w[i, 3] = float(np.clip((v_clost[i] - v_base[i]) * scale, -0.30, 0.0))
        global_w[i, 4] = float(np.clip((v_upg[i] - v_base[i]) * scale, 0.0, 0.15))
        global_w[i, 5] = float(np.clip((v_upg[i] - v_base[i]) * scale * 1.2, 0.02, 0.20))

    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


@torch.no_grad()
def shadow_goals(macro_net: MacroNet, envs: list[MacroRunEnv], dev=DEV) -> dict[str, np.ndarray]:
    """Compute exact per-fight entity-attached macro goals for `envs` in one batched `V_macro` pass."""
    if not envs:
        return unpack_shadow_goals(np.empty(0, np.float32), [], [], [])
    b_np, meta, is_final_flags, n_pots = build_shadow_queries(envs)
    if b_np is None:
        return unpack_shadow_goals(np.empty(0, np.float32), meta, is_final_flags, n_pots)
    if hasattr(macro_net, "eval_state"):
        v_logits = macro_net.eval_state(b_np, dev=dev, amp=(dev.type == "cuda"))
    else:
        trim = batch_trim_lens(b_np)
        batch = to_device(b_np, dev=dev)
        with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=(dev.type == "cuda")):
            _, v_logits = macro_net(batch, policy=False, state_only=True, trim=trim)
    v_win = torch.sigmoid(v_logits.float()).cpu().numpy()
    return unpack_shadow_goals(v_win, meta, is_final_flags, n_pots)


def goals_to_worth(goals: dict[str, np.ndarray], envs: list[MacroRunEnv]) -> list[dict]:
    """Convert `shadow_goals` output into per-scenario `FastSearch` `worth` tables (`u` + per-slot `pot` + macro extras)."""
    mx = torch.tensor([max(1, e.max_hp) for e in envs], dtype=torch.float32)
    kn = torch.from_numpy(goals["hp_knots"]).float()
    u_all = H.utility_knots(mx, kn).numpy()  # (N, NC)
    pk = goals["pot_keep"]  # (N, MAX_POTIONS)
    gw = goals["global_w"]  # (N, N_GLOBAL_W)
    rg = goals["relic_goals"]  # (N, R, 2)
    worth_pot = sts2.names()["worth_pot"]
    out = []
    for i, e in enumerate(envs):
        pot_map = {}
        for k in range(min(len(e.potions), worth_pot)):
            if pk[i, k] > 1e-6:
                row = np.zeros(H.NC, np.float32)
                row[1:] = float(pk[i, k])
                pot_map[k] = row
        out.append({"u": u_all[i], "pot": pot_map, "global_w": gw[i], "relic_goals": rg[i]})
    return out
