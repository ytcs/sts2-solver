#!/usr/bin/env python3
"""Zero-leak Multi-Encounter Combat-Value Lookahead Macro Policy + Dyna/BC Collector.

Evaluates legal macro choices (Card Reward, Rest, Shop, Ancient, Event, Potion Swap, Deck Pick)
by rolling each candidate forward under an independent dummy RNG (NEVER peeking `env.rng`) and
scoring the resulting state with the Stage 4 combat value head against visible Act Boss(es),
remaining Act Elites, and deterministic Act Hallways, paired with Combat-Informed Act Map-DAG DP.

Usage:
  # Benchmark on real sts2sim A10 runs + harvest combats & calibration sidecar
  python rl/macro/lookahead.py --combat-ckpt models/ppo_v115_d192_eg_v3f_ema.pt \
      --runs-per-char 10 --use-search --M 3 --K 8 --exact-turn \
      --save-combats target/dyna/la_r1_fs.json

  # Collect BC trajectories for MacroNet v2 warm-start
  python rl/macro/lookahead.py --combat-ckpt models/ppo_v115_d192_eg_v3f_ema.pt \
      --backend predictor --runs-per-char 80 --collect-bc target/dyna/bc_la_r1.npz
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import random
import sys
import time
from collections import Counter

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import pools as P  # noqa: E402
import sts2  # noqa: E402
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.model import encode_run_batch  # noqa: E402
from rl.macro.sim import (  # noqa: E402
    CHARACTERS,
    COMBAT_RELIC_PROPS,
    MAX_POTIONS,
    SETUP_RELICS,
    MacroRunEnv,
    PredictorBackend,
    RealCombatBackend,
)

CENTERS = np.array(H.CENTERS0, dtype=np.float32)
ACT_HALLWAYS = {act: P.pool(act, "regular")[:2] for act in P.ACTS}
NEXT_ACT_BOSS = {
    "Overgrowth": P.pool("Hive", "boss")[0],
    "Underdocks": P.pool("Hive", "boss")[0],
    "Hive": P.pool("Glory", "boss")[0],
    "Glory": P.pool("Glory", "boss")[0],
}
CURSE_IDS = frozenset({
    "ASCENDERS_BANE", "INJURY", "CLUMSY", "DOUBT", "REGRET", "SHAME",
    "DECAY", "WRITHE", "PARASITE", "NORMALITY", "PAIN", "GUILTY",
})
CNAMES = sts2.names()["card"]
R_SR = len(SETUP_RELICS)
PERIODS = np.array([p for _, p in SETUP_RELICS], np.int32)
DEF_TGT = np.where(PERIODS > 1, PERIODS - 1, 0).astype(np.float32)


def make_scenario(e: MacroRunEnv, enc: str, hp: int | None = None, act: int | None = None, total_floor: int | None = None) -> dict:
    rels = []
    for r in e.relics:
        if r == "WUPPY" and e.wuppy_max_hp > 0:
            rels.append({"id": "WUPPY", "props": {"CurrentHp": max(0, int(e.wuppy_hp)), "MaxHp": int(e.wuppy_max_hp)}})
        elif r in COMBAT_RELIC_PROPS and r in e.relic_props:
            pname, is_b = COMBAT_RELIC_PROPS[r]
            rels.append({"id": r, "props": {pname: bool(e.relic_props[r]) if is_b else int(e.relic_props[r])}})
        else:
            rels.append(r)
    act_v = int(e.act if act is None else act)
    fl_v = int(e.floor if total_floor is None else total_floor)
    return {
        "name": "la", "ascension": 10, "encounter": enc, "character": e.character,
        "hp": max(1, int(e.hp if hp is None else hp)), "max_hp": int(e.max_hp),
        "max_energy": int(e.max_energy), "base_orb_slots": int(e.base_orb_slots),
        "max_potion_slots": int(e.max_potion_slots), "gold": int(e.gold),
        "seed": "la-0", "total_floor": fl_v, "act": act_v,
        "deck": [c.to_scenario() for c in e.deck[:56]],
        "relics": rels[:40],
        "potions": [{"id": p, "slot": i} for i, p in enumerate(e.potions)],
    }


def room_goals(c_envs: list[MacroRunEnv]) -> dict[str, np.ndarray]:
    """Room-aware entity goals (concavity + hallway potion hoarding + setup relic targets)."""
    n = len(c_envs)
    hp_knots = np.zeros((n, H.HP_KNOTS), np.float32)
    global_w = np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (n, H.N_GLOBAL_W)).copy()
    pot_keep = np.zeros((n, MAX_POTIONS), np.float32)
    relic_goals = np.zeros((n, R_SR, 2), np.float32)
    relic_goals[:, :, 0] = DEF_TGT[None, :]
    for i, e in enumerate(c_envs):
        kind = e.pending_combat["kind"]
        is_final_boss = (kind == "boss" and e.act == 2 and e.boss_phase >= 1)
        hp_frac = e.hp / max(1.0, float(e.max_hp))
        belt_full = len(e.potions) >= e.max_potion_slots
        # Scale down potion hoarding when belt is full (opportunity cost of wasted drops) or HP is low
        pk_mult = (0.55 if belt_full else 1.0) * (0.45 if hp_frac < 0.45 else (0.75 if hp_frac < 0.65 else 1.0))
        if is_final_boss:
            hp_knots[i] = 0.02 * H.HP_KNOT_X
            pot_keep[i] = 0.0
            global_w[i] = 0.0
        elif kind == "boss":
            hp_knots[i] = 0.25 * H.HP_KNOT_X
            pot_keep[i] = 0.02 * pk_mult
            relic_goals[i, :, 1] = np.where(PERIODS > 1, 0.03, 0.12)
        elif kind == "elite":
            hp_knots[i] = 0.90 * (1.0 - (1.0 - H.HP_KNOT_X) ** 1.9)
            pot_keep[i] = 0.07 * pk_mult
            relic_goals[i, :, 1] = np.where(PERIODS > 1, 0.05, 0.14)
        else:
            hp_knots[i] = 1.00 * (1.0 - (1.0 - H.HP_KNOT_X) ** 2.1)
            pot_keep[i] = 0.13 * pk_mult
            relic_goals[i, :, 1] = np.where(PERIODS > 1, 0.05, 0.15)
    return dict(hp_knots=hp_knots, global_w=global_w, pot_keep=pot_keep, relic_goals=relic_goals)


class LookaheadMacro:
    """Zero-leak batched multi-encounter combat-value lookahead macro policy (Option A warm-start)."""

    def __init__(self, combat_net, dev=DEV, shuffles: int = 1, batch: int = 1024):
        self.cnet = combat_net.to(dev).eval()
        self.dev = dev
        self.shuffles = shuffles
        self.batch = batch
        self.pred = PredictorBackend(self.cnet, device=dev, shuffles=shuffles, batch=batch, compile_net=False)

    @torch.no_grad()
    def eval_scenarios(self, scens: list[dict], shuffles: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        sh = self.shuffles if shuffles is None else shuffles
        P, _, _, _ = self.pred.predict_raw(scens, sub_goals=None, fixed_seed=101, shuffles_override=sh)
        p_win = 1.0 - P[:, 0]
        e_hp = (P * CENTERS[None, :]).sum(axis=1)
        return p_win, e_hp

    def score_states(self, envs: list[MacroRunEnv]) -> np.ndarray:
        """Multi-floor survival valuation separating permanent deck/relic power (x remaining fights)
        from temporary current-HP survival (concave curve, flat above 75% HP, steep below 50%)."""
        if not envs:
            return np.zeros(0, np.float32)
        scens = []
        n = len(envs)
        for e in envs:
            boss = e.bosses[min(e.boss_phase, len(e.bosses) - 1)]
            rems = e.remaining_elites()
            elite = rems[0] if rems else boss
            hall = ACT_HALLWAYS[e.act_name][0]
            # Strict zero-leak: never peek unseen Act 3 Boss #2 while boss_phase == 0
            next_b = NEXT_ACT_BOSS[e.act_name]
            next_act = min(2, e.act + 1)
            next_fl = 33 if next_act == 1 else 50
            hp_ref = max(1, int(round(0.85 * e.max_hp)))
            # 4 fixed-HP permanent deck-power probes (independent of temporary HP!)
            scens.append(make_scenario(e, boss, hp=hp_ref))
            scens.append(make_scenario(e, elite, hp=hp_ref))
            scens.append(make_scenario(e, hall, hp=hp_ref))
            scens.append(make_scenario(e, next_b, hp=hp_ref, act=next_act, total_floor=next_fl))
            # 1 immediate survival probe at actual current HP
            floors_to_boss = max(1, e.map["rows"] - 1 - e.row)
            imm_enc = boss if floors_to_boss <= 3 else elite
            scens.append(make_scenario(e, imm_enc, hp=e.hp))
        p_win, e_hp = self.eval_scenarios(scens)
        p_win = p_win.reshape(n, 5)
        e_hp = e_hp.reshape(n, 5)
        out = np.zeros(n, np.float32)
        for i, e in enumerate(envs):
            if e.stage == "done":
                out[i] = 100.0 if e.won else -100.0
                continue
            mhp = max(1.0, float(e.max_hp))
            hp_ref = max(1.0, round(0.85 * e.max_hp))
            hp_frac = e.hp / mhp
            floors_left_run = max(3.0, 50.0 - e.floor)
            # Effective remaining fight multiplier for permanent deck/relic/upgrade gains
            k_eff = float(np.clip(floors_left_run / 4.0, 3.0, 12.0))

            loss_b = max(0.0, (hp_ref - e_hp[i, 0]) / mhp)
            loss_e = max(0.0, (hp_ref - e_hp[i, 1]) / mhp)
            loss_h = max(0.0, (hp_ref - e_hp[i, 2]) / mhp)
            deck_v = (
                0.40 * (p_win[i, 0] + 0.45 * math.log(float(p_win[i, 0]) + 0.08) - 0.55 * loss_b)
                + 0.25 * (p_win[i, 1] + 0.35 * math.log(float(p_win[i, 1]) + 0.08) - 0.65 * loss_e)
                + 0.20 * (p_win[i, 2] + 0.25 * math.log(float(p_win[i, 2]) + 0.08) - 0.90 * loss_h)
                + 0.15 * (p_win[i, 3] + 0.35 * math.log(float(p_win[i, 3]) + 0.08))
            ) * k_eff

            # Temporary HP survival curve: nearly flat above 75% HP, steep below 58% HP
            floors_to_boss = max(1, e.map["rows"] - 1 - e.row)
            imm_w = 1.8 if floors_to_boss <= 3 else 0.90
            hp_shortfall = max(0.0, 0.80 - hp_frac)
            hp_term = -5.0 * (hp_shortfall ** 1.75) + 0.35 * hp_frac + imm_w * math.log(float(p_win[i, 4]) + 0.12)

            ev_comb_pen = -0.50 if e.stage == "combat" else 0.0
            n_basics = sum(1 for c in e.deck if c.cid.startswith(("STRIKE_", "DEFEND_")) and c.upgrade == 0)
            n_curses = sum(1 for c in e.deck if c.cid in CURSE_IDS)
            sub_m = e.map["sub"].get((e.row, e.col), (0, 0, 1, 0, 0, 0, 0))
            gold_w = 0.0 if (e.act == 2 and sub_m[2] == 0) else 0.0014
            res = (
                gold_w * e.gold
                + 0.018 * e.max_hp
                + 0.25 * len(e.potions)
                + 0.24 * len(e.relics)
                - 0.12 * n_basics
                - 0.28 * n_curses
                - 0.030 * max(0, len(e.deck) - 18)
                + ev_comb_pen
            )
            out[i] = deck_v + hp_term + res
        return out

    def pick_map_batch(self, m_envs: list[MacroRunEnv]) -> list[int]:
        scens = []
        for e in m_envs:
            rems = e.remaining_elites()
            boss = e.bosses[min(e.boss_phase, len(e.bosses) - 1)]
            elite = rems[0] if rems else boss
            scens.append(make_scenario(e, elite, hp=e.hp))
            scens.append(make_scenario(e, boss, hp=e.hp))
        p_w, _ = self.eval_scenarios(scens, shuffles=min(4, self.shuffles))
        p_w = p_w.reshape(len(m_envs), 2)
        acts = []
        for idx, e in enumerate(m_envs):
            elite_pw, boss_pw = float(p_w[idx, 0]), float(p_w[idx, 1])
            hp_frac = e.hp / max(1.0, float(e.max_hp))
            rmap = e.map
            rows = rmap["rows"]
            val: dict[tuple[int, int], float] = {}
            for r in range(rows - 1, 0, -1):
                for c in rmap["active"][r]:
                    rt = rmap["rtype"][(r, c)]
                    dist = r - e.row
                    if rt == "R":
                        rv = 0.80 if (hp_frac < 0.65 and dist <= 4) else 0.50
                    elif rt == "E":
                        if dist <= 3:
                            rv = 0.62 if (elite_pw > 0.90 and hp_frac > 0.65) else (0.05 if (elite_pw > 0.78 and hp_frac > 0.55) else -1.10)
                        else:
                            rv = 0.45 if (elite_pw > 0.82 and hp_frac > 0.60) else -0.10
                    elif rt == "S":
                        rv = 0.50 if e.gold >= 200 else (0.25 if e.gold >= 100 else -0.05)
                    elif rt == "T":
                        rv = 0.55
                    elif rt == "?":
                        rv = 0.22
                    else:
                        rv = 0.30 if (len(e.deck) < 18 or boss_pw < 0.80) else 0.12
                    kids = rmap["edges"][r][c]
                    val[(r, c)] = rv + (max(val[(r + 1, nc)] for nc in kids) if kids else 0.0)
            best_a, best_v = 0, -1e9
            for i, o in enumerate(e.options):
                if o.kind == "MAP" and o.payload is not None:
                    rc = (int(o.payload[0]), int(o.payload[1]))
                    if rc in val and val[rc] > best_v:
                        best_v, best_a = val[rc], i
            acts.append(best_a)
        return acts

    def choose_batch(self, envs: list[MacroRunEnv]) -> list[int]:
        """Choose macro action index for every decision-stage env in `envs` (strictly zero-RNG-leak).
        Expands DECK_PICK sub-choices (e.g. REST Smith / SHOP Remove) over unique card types so
        Smith/Remove are valued at their TRUE best target card."""
        acts = [0] * len(envs)
        map_idx, map_envs = [], []
        batch_cands: list[MacroRunEnv] = []
        # Map each candidate back to (env_pos, top_action_idx) so max over expanded sub-picks yields best top action!
        cand_owner: list[tuple[int, int]] = []
        active_env_pos: set[int] = set()
        for idx, e in enumerate(envs):
            if len(e.options) <= 1:
                acts[idx] = 0
                continue
            if e.screen == "MAP":
                map_idx.append(idx)
                map_envs.append(e)
                continue
            active_env_pos.add(idx)
            # Deduplicate identical cards on DECK_PICK screens; skip SKIP on DECK_PICK when real choices exist
            # (prevents SHOP -> REMOVE -> DECK_PICK -> SKIP -> SHOP ping-pong infinite loops!)
            seen_deck_opt: set[tuple] = set()
            for i, opt in enumerate(e.options):
                if e.screen == "DECK_PICK":
                    if opt.kind == "SKIP" and len(e.options) > 1:
                        continue
                    key = (opt.kind, opt.card_id, opt.upgrade)
                    if key in seen_deck_opt:
                        continue
                    seen_deck_opt.add(key)
                # Strict zero-leak: lightweight shallow clone with fresh independent dummy RNG never touches e.rng!
                ce = e.clone_light((e.floor * 1009 + i * 37 + len(e.deck) * 13) ^ 0x5A5A5A5A)
                ce.step(i)
                if ce.stage == "decision" and ce.screen == "DECK_PICK" and len(ce.options) > 0:
                    # Expand over up to 8 unique non-SKIP card targets for true Smith/Remove/Duplicate/Enchant value!
                    seen_sub: set[tuple] = set()
                    expanded = 0
                    for j, sub_o in enumerate(ce.options):
                        if sub_o.kind == "SKIP" and len(ce.options) > 1:
                            continue
                        skey = (sub_o.kind, sub_o.card_id, sub_o.upgrade)
                        if skey in seen_sub:
                            continue
                        seen_sub.add(skey)
                        ce2 = ce.clone_light((e.floor * 1009 + i * 37 + j * 17) ^ 0xA5A5A5A5)
                        ce2.step(j)
                        batch_cands.append(ce2)
                        cand_owner.append((idx, i))
                        expanded += 1
                        if expanded >= 8:
                            break
                    if expanded == 0:
                        batch_cands.append(ce)
                        cand_owner.append((idx, i))
                else:
                    batch_cands.append(ce)
                    cand_owner.append((idx, i))
        if map_envs:
            for idx, a in zip(map_idx, self.pick_map_batch(map_envs)):
                acts[idx] = a
        if batch_cands:
            sc = self.score_states(batch_cands)
            best_score: dict[int, float] = {}
            for pos, (idx, top_a) in enumerate(cand_owner):
                v = float(sc[pos])
                if idx not in best_score or v > best_score[idx]:
                    best_score[idx] = v
                    acts[idx] = top_a
        return acts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--combat-ckpt", required=True)
    ap.add_argument("--pred-ckpt", default=None, help="optional calibrated predictor checkpoint for --backend predictor")
    ap.add_argument("--backend", choices=["real", "predictor"], default="real")
    ap.add_argument("--runs-per-char", type=int, default=10)
    ap.add_argument("--seed", type=int, default=60000)
    ap.add_argument("--shuffles", type=int, default=1)
    ap.add_argument("--single-boss", action="store_true", help="win on Act 3 Boss #1")
    ap.add_argument("--min-floor", type=int, default=0, help="only save BC trajectories reaching at least this floor (or winning)")
    ap.add_argument("--wins-only", action="store_true", help="only save BC trajectories from winning runs")
    ap.add_argument("--use-search", action="store_true")
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--adaptive-search", action="store_true", help="escalate Boss/Elite/low-HP fights to cover+deep_K+exact_turn")
    ap.add_argument("--deep-K", type=int, default=32)
    ap.add_argument("--save-combats", default=None)
    ap.add_argument("--collect-bc", default=None)
    a = ap.parse_args()

    cnet = load_combat(a.combat_ckpt).to(DEV).eval()
    pnet = load_combat(a.pred_ckpt).to(DEV).eval() if a.pred_ckpt else cnet
    policy = LookaheadMacro(pnet, dev=DEV, shuffles=a.shuffles)
    if a.backend == "predictor":
        backend = PredictorBackend(pnet, device=DEV, shuffles=2)
    else:
        backend = RealCombatBackend(
            cnet, device=DEV, use_search=a.use_search, M=a.M, K=a.K,
            cover=a.cover, exact_turn=a.exact_turn, record=bool(a.save_combats),
            adaptive_search=a.adaptive_search, deep_K=a.deep_K,
        )

    rng = np.random.default_rng(a.seed)
    envs = [MacroRunEnv(seed=a.seed + ci * 10000 + ri, character=ch, single_boss=a.single_boss) for ci, ch in enumerate(CHARACTERS) for ri in range(a.runs_per_char)]
    n = len(envs)
    done = np.zeros(n, bool)
    deaths = Counter()
    heals = smiths = shop_rems = card_takes = card_skips = 0
    bc_obs_list: list[dict[str, np.ndarray]] = []
    bc_act_list: list[np.ndarray] = []
    bc_env_idx: list[np.ndarray] = []

    t0 = time.time()
    wave = 0
    for _ in range(700):
        if done.all():
            break
        for _inner in range(40):
            dec_idx = [i for i in range(n) if not done[i] and envs[i].stage != "combat"]
            if not dec_idx:
                break
            dec_envs = [envs[i] for i in dec_idx]
            acts = policy.choose_batch(dec_envs)
            if a.collect_bc:
                # Only record genuine multi-option decisions (or all decisions) for BC
                multi = [p for p, e in enumerate(dec_envs) if len(e.options) > 1]
                if multi:
                    bc_obs_list.append(encode_run_batch([dec_envs[p] for p in multi]))
                    bc_act_list.append(np.array([acts[p] for p in multi], np.int64))
                    bc_env_idx.append(np.array([dec_idx[p] for p in multi], np.int32))
            for pos, i in enumerate(dec_idx):
                act_i = int(acts[pos])
                # Safety fuse against any multi-step screen ping-pong
                if _inner >= 20 and envs[i].options and envs[i].options[0].kind == "SKIP":
                    act_i = 0
                e_i = envs[i]
                if 0 <= act_i < len(e_i.options):
                    ok = e_i.options[act_i].kind
                    if e_i.screen == "REST":
                        if ok == "HEAL":
                            heals += 1
                        elif ok == "UPGRADE":
                            smiths += 1
                    elif e_i.screen == "SHOP" and ok == "REMOVE":
                        shop_rems += 1
                    elif e_i.screen == "CARD_REWARD":
                        if ok == "CARD":
                            card_takes += 1
                        elif ok == "SKIP":
                            card_skips += 1
                e_i.step(act_i)
                if envs[i].done:
                    done[i] = True
                    if not envs[i].won:
                        deaths["EVENT_OR_NONCOMBAT"] += 1
        c_idx = [i for i in range(n) if not done[i] and envs[i].stage == "combat"]
        if not c_idx:
            continue
        wave += 1
        c_envs = [envs[i] for i in c_idx]
        encs = [e.pending_combat["encounter"] for e in c_envs]
        g = room_goals(c_envs)
        backend.resolve_batch(c_envs, goals_list=g, rng=rng)
        for pos, i in enumerate(c_idx):
            if envs[i].done:
                done[i] = True
                if not envs[i].won:
                    deaths[encs[pos]] += 1
        if a.use_search and (wave % 4 == 0 or done.all()):
            print(f"  [lookahead] wave {wave:2d}: batch={len(c_idx):3d} alive={int((~done).sum()):3d} won={sum(int(e.won) for e in envs):3d} ({time.time()-t0:.1f}s)", flush=True)

    dt = time.time() - t0
    tot_w = sum(int(e.won) for e in envs)
    a2_c = np.mean([1.0 if (e.won or e.act >= 2) else 0.0 for e in envs])
    a3b1_c = np.mean([1.0 if (e.won or (e.act >= 2 and e.boss_phase >= 1)) else 0.0 for e in envs])
    b_mean = np.mean([sum(1 for c in e.deck if c.cid.startswith(("STRIKE_", "DEFEND_"))) for e in envs])
    print(f"=== LOOKAHEAD MACRO ({a.backend}, search={a.use_search}, single_boss={a.single_boss}, n={n}, {dt:.1f}s) ===", flush=True)
    print(f"  OVERALL WIN: {tot_w}/{n} ({100*tot_w/n:.2f}%) | a2={a2_c:.2f} a3b1={a3b1_c:.2f} | floor={np.mean([e.floor for e in envs]):.1f} | act={np.mean([e.act+int(e.won) for e in envs]):.2f} | deck={np.mean([len(e.deck) for e in envs]):.1f}(b{b_mean:.1f}) h/s={heals}/{smiths} rem={shop_rems} sk={card_skips}/{card_takes+card_skips}", flush=True)
    for ch in CHARACTERS:
        es = [e for e in envs if e.character == ch]
        w = sum(int(e.won) for e in es)
        print(f"    {ch:12s}: {100*w/len(es):5.1f}% ({w:2d}/{len(es)}) | floor={np.mean([e.floor for e in es]):4.1f} | act={np.mean([e.act+int(e.won) for e in es]):.2f} | deck={np.mean([len(e.deck) for e in es]):4.1f} upg={np.mean([sum(c.upgrade>0 for c in e.deck) for e in es]):3.1f}", flush=True)
    print("  Top killers:", ", ".join(f"{k}:{v}" for k, v in deaths.most_common(10)), flush=True)

    if a.save_combats and hasattr(backend, "recorded_scenarios"):
        os.makedirs(os.path.dirname(os.path.abspath(a.save_combats)), exist_ok=True)
        recs = backend.recorded_scenarios
        clean = [{k: v for k, v in sc.items() if not k.startswith("_")} for sc in recs]
        json.dump(clean, open(a.save_combats, "w"))
        meta_rows = [sc for sc in recs if "_result" in sc]
        if meta_rows:
            stem = a.save_combats[:-5] if a.save_combats.endswith(".json") else a.save_combats
            meta_path = f"{stem}_meta.npz"
            idx_m = np.array([i for i, sc in enumerate(recs) if "_result" in sc], np.int32)
            oc_a = np.array([sc["_result"]["oc"] for sc in meta_rows], np.int8)
            hp_a = np.array([sc["_result"]["hp_end"] for sc in meta_rows], np.int32)
            seed_a = np.array([sc["_result"]["seed"] for sc in meta_rows], np.uint64)
            det_a = np.array([sc["_result"]["details"] for sc in meta_rows], np.float32)
            kw = dict(idx=idx_m, oc=oc_a, hp_end=hp_a, seed=seed_a, details=det_a)
            if all("_goals" in sc for sc in meta_rows):
                for gk in ("hp_knots", "global_w", "pot_keep", "relic_goals"):
                    kw[gk] = np.array([sc["_goals"][gk] for sc in meta_rows], np.float32)
            np.savez_compressed(meta_path, **kw)
            print(f"  Saved {len(clean)} combats -> {a.save_combats} (+ {len(meta_rows)} cal rows -> {meta_path})", flush=True)

    if a.collect_bc and bc_obs_list:
        os.makedirs(os.path.dirname(os.path.abspath(a.collect_bc)), exist_ok=True)
        keys = bc_obs_list[0].keys()
        out_npz = {k: np.concatenate([b[k] for b in bc_obs_list], axis=0) for k in keys}
        env_i = np.concatenate(bc_env_idx, axis=0)
        run_won = np.array([1.0 if e.won else 0.0 for e in envs], np.float32)
        run_fl = np.array([float(e.floor) for e in envs], np.float32)
        run_act = np.array([float(e.act + int(e.won)) for e in envs], np.float32)
        out_npz["action"] = np.concatenate(bc_act_list, axis=0)
        out_npz["won"] = run_won[env_i]
        out_npz["floor"] = run_fl[env_i]
        out_npz["act_end"] = run_act[env_i]
        if a.wins_only or a.min_floor > 0:
            keep = (out_npz["won"] > 0.5) if a.wins_only else ((out_npz["won"] > 0.5) | (out_npz["floor"] >= a.min_floor))
            if keep.any():
                out_npz = {k: v[keep] for k, v in out_npz.items()}
            print(f"  Filtered BC decisions: {int(keep.sum()):,}/{len(keep):,} (wins_only={a.wins_only}, min_floor={a.min_floor})", flush=True)
        np.savez_compressed(a.collect_bc, **out_npz)
        print(f"  Saved {len(out_npz['action']):,} BC decisions -> {a.collect_bc}", flush=True)


if __name__ == "__main__":
    main()
