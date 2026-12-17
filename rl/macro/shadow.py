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


@torch.no_grad()
def shadow_goals(macro_net: MacroNet, envs: list[MacroRunEnv], dev=DEV) -> dict[str, np.ndarray]:
    """Compute exact per-fight entity-attached macro goals for `envs` in one batched `V_macro` pass."""
    n = len(envs)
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

    # Build flat list of (owner_idx, override) queries + index maps
    q_owners: list[int] = []
    q_ovs: list[dict] = []
    meta: list[tuple[int, str, int]] = []

    def add(i: int, tag: str, aux: int, ov: dict):
        q_owners.append(i)
        q_ovs.append(ov)
        meta.append((i, tag, aux))

    for i, e in enumerate(envs):
        pc = e.pending_combat
        kind = pc["kind"] if pc is not None else "hallway"
        is_final_boss = (kind == "boss" and e.act == 2 and e.boss_phase >= 1)
        if is_final_boss:
            # Final A10 Boss: surviving at 1 HP wins the entire run! Spend every potion & HP to win!
            hp_knots[i] = 0.01 * H.HP_KNOT_X
            continue
        is_act_boss = (kind == "boss" and e.act < 2)
        # 1. Base state + 8 HP knots (for Act 1/2 Bosses, include the exact 80% missing-HP post-boss heal!)
        add(i, "base", 0, {})
        for ki, xf in enumerate(H.HP_KNOT_X):
            hp_k = max(1, int(round(xf * e.max_hp)))
            if is_act_boss:
                hp_k = min(e.max_hp, hp_k + int((e.max_hp - hp_k) * 0.80))
            add(i, "hp", ki, {"hp": hp_k})
        # 2. Drop each held potion slot
        for k in range(len(e.potions)):
            add(i, "pot", k, {"potions": e.potions[:k] + e.potions[k + 1:]})
        # 3. Owned setup relics: on-target vs off-target
        for r_i, (rname, (_, per)) in enumerate(zip(SETUP_RELIC_NAME, SETUP_RELICS)):
            if rname in e.relics:
                tgt_v = int(def_tgt[r_i])
                off_v = 1 if per == 0 else 0
                rp_on = dict(e.relic_props, **{rname: tgt_v})
                rp_off = dict(e.relic_props, **{rname: off_v})
                add(i, "rel_on", r_i, {"relic_props": rp_on})
                add(i, "rel_off", r_i, {"relic_props": rp_off})
        # 4. Scalar deltas: +5 max HP, +50 gold, +1 upgrade, -1 card, +1 average potion (if open slot)
        add(i, "mhp", 0, {"max_hp": e.max_hp + 5, "hp": min(e.max_hp + 5, e.hp + 5)})
        add(i, "gold", 0, {"gold": e.gold + 50})
        add(i, "upg", 0, {"extra_upg": 1})
        add(i, "clost", 0, {"drop_card": True})
        if len(e.potions) < e.max_potion_slots and "SOZU" not in e.relics:
            add(i, "pgain", 0, {"potions": e.potions + ["FIRE_POTION"]})

    if not q_owners:
        return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)

    # One batched GPU forward pass through screen-invariant V_macro(state) using fast base-once + patch encoding
    b_np = encode_shadow_batch(envs, q_owners, q_ovs)
    if hasattr(macro_net, "eval_state"):
        v_logits = macro_net.eval_state(b_np, dev=dev, amp=(dev.type == "cuda"))
    else:
        trim = batch_trim_lens(b_np)
        batch = to_device(b_np, dev=dev)
        with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=(dev.type == "cuda")):
            _, v_logits = macro_net(batch, policy=False, state_only=True, trim=trim)
    v_win = torch.sigmoid(v_logits.float()).cpu().numpy()

    # Unpack into per-env shadow prices scaled onto micro [-1, +1.5] currency
    v_base = np.zeros(n, np.float32)
    v_hp = np.zeros((n, H.HP_KNOTS), np.float32)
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

    for i, e in enumerate(envs):
        pc = e.pending_combat
        if pc is not None and pc["kind"] == "boss" and e.act == 2 and e.boss_phase >= 1:
            continue
        # Convert P(win) deltas to micro [-1, +1.5] scale: surviving at hp=1 beats dying by 2.0 utility units (= v_hp[0] P(win))
        scale = 2.0 / max(float(v_hp[i, 0]), 0.15)
        # Concave HP bonus relative to minimum surviving HP knot (clipped to realistic [0, 1.5])
        dhp = np.maximum(0.0, v_hp[i] - v_hp[i, 0]) * scale
        hp_knots[i] = np.clip(np.maximum.accumulate(dhp), 0.0, 1.5)
        # Per-slot potion keep value
        for k in range(len(e.potions)):
            pot_keep[i, k] = float(np.clip((v_base[i] - v_pot[i, k]) * scale, 0.0, 0.45))
        # Setup relic bonuses (capped at H.MAX_RELIC_BONUS so stalling never risks death)
        for r_i in range(R):
            if has_r[i, r_i]:
                relic_goals[i, r_i, 1] = float(np.clip((v_ron[i, r_i] - v_roff[i, r_i]) * scale, 0.0, H.MAX_RELIC_BONUS))
        # Global resource weights: [w_pots_gained, w_max_hp, w_gold, w_cards_lost, w_deck_gain, w_extra_rewards]
        global_w[i, 0] = float(np.clip((v_pgain[i] - v_base[i]) * scale, 0.0, 0.20)) if has_pgain[i] else 0.0
        global_w[i, 1] = float(np.clip((v_mhp[i] - v_base[i]) / 5.0 * scale, 0.0, 0.03))
        global_w[i, 2] = float(np.clip((v_gold[i] - v_base[i]) / 50.0 * scale, 0.0, 0.002))
        global_w[i, 3] = float(np.clip((v_clost[i] - v_base[i]) * scale, -0.30, 0.0))
        global_w[i, 4] = float(np.clip((v_upg[i] - v_base[i]) * scale, 0.0, 0.15))
        global_w[i, 5] = float(np.clip((v_upg[i] - v_base[i]) * scale * 1.2, 0.02, 0.20))

    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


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
