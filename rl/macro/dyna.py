#!/usr/bin/env python3
"""Stage 6 Dyna Outer-Loop evaluator & real-combat trajectory collector across all 6 A10 characters.

Evaluates a trained `MacroNet` + Stage 4 combat net on balanced real `sts2sim` A10 runs across all 6 characters
(pure policy or FastSearch, with V_macro shadow prices), reports exact per-character win rates toward the
90% / 99% / 99.9% milestones, and optionally saves all real-run combat scenarios + shadow goals for Dyna
retraining of the combat & predictor networks.

Usage:
  python rl/macro/dyna.py --macro-ckpt models/macro_r1_ema.pt --combat-ckpt models/ppo_v115_d192_eg_ema.pt \
      --runs-per-char 20 --use-shadow --save-combats target/dyna_r1_combats.json
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import sys
import time
from collections import Counter

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.model import batch_trim_lens, encode_run_batch, load_macro, pick_greedy_action, rest_group_logp, to_device  # noqa: E402
from rl.macro.shadow import shadow_goals  # noqa: E402
from rl.macro.sim import CHARACTERS, MacroRunEnv, RealCombatBackend  # noqa: E402


@torch.no_grad()
def _choose_macro_batch(macro_net, envs: list[MacroRunEnv], lookahead_w: float = 0.0) -> list[int]:
    """Choose macro action for `envs`: pure `pi_macro` when `lookahead_w <= 0`, or zero-leak
    1-step `log pi_macro(a|s) + lookahead_w * logit(V_macro(s_next))` hybrid lookahead
    (expanding deterministic `DECK_PICK` sub-screens so SHOP->REMOVE / REST->COOK / EVENT->upgrade
    are scored on their post-pick deck rather than the un-applied sub-screen)."""
    b_np = encode_run_batch(envs)
    with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=(DEV.type == "cuda")):
        lg, _ = macro_net(to_device(b_np, dev=DEV), policy=True, trim=batch_trim_lens(b_np))
    lg_np = lg.float().cpu().numpy()
    acts = [pick_greedy_action(lg_np[pos], e) for pos, e in enumerate(envs)]
    if lookahead_w <= 0.0:
        return acts

    logp_list = [rest_group_logp(lg_np[pos], e) for pos, e in enumerate(envs)]
    cands: list[MacroRunEnv] = []
    owners: list[tuple[int, int]] = []
    for pos, e in enumerate(envs):
        if len(e.options) <= 1 or e.screen == "MAP":
            continue
        # Step all options on zero-leak dummy RNG copies first; bail out if any option triggers an immediate combat
        # (since V_macro(pre_combat) would ignore expected combat damage) or stochastic reroll/dig.
        pos_cands: list[tuple[int, MacroRunEnv]] = []
        skip_pos = False
        for i, opt in enumerate(e.options):
            if opt.kind == "REROLL" or (opt.kind == "REST_SPECIAL" and opt.payload == "DIG"):
                skip_pos = True
                break
            # Strict zero-leak: lightweight shallow clone with fresh independent dummy RNG never peeks e.rng!
            ce = e.clone_light((e.floor * 1009 + i * 37 + len(e.deck) * 13) ^ 0x5A5A5A5A)
            ce.step(i)
            if ce.stage == "combat" and e.screen == "EVENT":
                skip_pos = True
                break
            if ce.stage == "decision" and ce.screen == "DECK_PICK" and e.screen != "DECK_PICK":
                # Expand deterministic DECK_PICK sub-screen over all unique card specs (excluding SKIP when real picks exist)
                pick_idxs = []
                seen_keys = set()
                for j, o in enumerate(ce.options):
                    if o.kind == "SKIP":
                        continue
                    key = (o.kind, o.card_id, o.upgrade, getattr(o, "price", 0))
                    if isinstance(o.payload, tuple) and len(o.payload) >= 2 and isinstance(o.payload[1], int) and 0 <= o.payload[1] < len(ce.deck):
                        dc = ce.deck[o.payload[1]]
                        key = (o.kind, dc.cid, dc.upgrade, dc.enchant, dc.enchant_amt, dc.growth)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        pick_idxs.append(j)
                if not pick_idxs:
                    pick_idxs = list(range(len(ce.options)))
                for j in pick_idxs:
                    ce2 = ce.clone_light((e.floor * 1009 + i * 37 + j * 131 + len(e.deck) * 13) ^ 0x3C3C3C3C)
                    ce2.step(j)
                    pos_cands.append((i, ce2))
            else:
                pos_cands.append((i, ce))
        if skip_pos:
            continue
        for opt_i, ce in pos_cands:
            cands.append(ce)
            owners.append((pos, opt_i))
    if not cands:
        return acts

    # Batched screen-invariant V_macro(s_next)
    v_logits = np.empty(len(cands), np.float32)
    for s0 in range(0, len(cands), 512):
        sub = cands[s0:s0 + 512]
        sb = encode_run_batch(sub)
        bt = to_device(sb, dev=DEV)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=(DEV.type == "cuda")):
            _, vl = macro_net(bt, policy=False, state_only=True, trim=batch_trim_lens(sb))
        v_logits[s0:s0 + len(sub)] = vl.float().cpu().numpy()

    # For options expanded through DECK_PICK, take max_j V_macro(s_after_pick)
    opt_v: dict[tuple[int, int], float] = {}
    for idx_c, (pos, opt_i) in enumerate(owners):
        ce = cands[idx_c]
        v = (10.0 if ce.won else -10.0) if ce.stage == "done" else float(v_logits[idx_c])
        key = (pos, opt_i)
        if key not in opt_v or v > opt_v[key]:
            opt_v[key] = v

    best: dict[int, tuple[float, int]] = {}
    for (pos, opt_i), v in opt_v.items():
        sc = float(logp_list[pos][opt_i]) + lookahead_w * v
        if pos not in best or sc > best[pos][0]:
            best[pos] = (sc, opt_i)
    for pos, (_, opt_i) in best.items():
        acts[pos] = opt_i
    return acts


@torch.no_grad()
def eval_all_chars(macro_net, combat_net, runs_per_char: int = 20, seed: int = 50000,
                   use_shadow: bool = True, use_search: bool = False, M: int = 3, K: int = 8,
                   cover: bool = False, exact_turn: bool = False, record: bool = False,
                   macro_lookahead: float = 0.0, adaptive_search: bool = False, deep_K: int = 32, futures: int = 0,
                   roll_net=None, conf_skip: float = 1.0, pred_net=None, record_exit: bool = False, sh: bool = False,
                   character: str | None = None):
    backend = RealCombatBackend(
        combat_net, device=DEV, use_search=use_search, M=M, K=K, cover=cover, exact_turn=exact_turn,
        record=record, adaptive_search=adaptive_search, deep_K=deep_K, futures=futures,
        roll_net=roll_net, conf_skip=conf_skip, pred_net=pred_net, record_exit=record_exit, sh=sh,
    )
    rng = np.random.default_rng(seed)
    chars_eval = [character] if character else list(CHARACTERS)
    envs: list[MacroRunEnv] = []
    for ci, ch in enumerate(chars_eval):
        for ri in range(runs_per_char):
            envs.append(MacroRunEnv(seed=seed + ci * 10000 + ri, character=ch))
    n = len(envs)
    done = np.zeros(n, bool)
    death_enc = Counter()
    t0 = time.time()

    wave = 0
    for _ in range(700):
        if done.all():
            break
        # Combat-barrier batching: advance all non-combat decision envs until every active env is waiting at a combat
        # so RealCombatBackend / FastSearch resolves one large ~120-combat GPU wave instead of tiny 5-15 fight trickles!
        for _inner in range(40):
            dec_idx = [i for i in range(n) if not done[i] and envs[i].stage != "combat"]
            if not dec_idx:
                break
            acts = _choose_macro_batch(macro_net, [envs[i] for i in dec_idx], lookahead_w=macro_lookahead)
            for pos, i in enumerate(dec_idx):
                act_i = int(acts[pos])
                if _inner >= 20 and envs[i].options and envs[i].options[0].kind == "SKIP":
                    act_i = 0
                envs[i].step(act_i)
                if envs[i].done:
                    done[i] = True
                    if not envs[i].won:
                        death_enc["EVENT_OR_NONCOMBAT"] += 1
        c_idx = [i for i in range(n) if not done[i] and envs[i].stage == "combat"]
        if not c_idx:
            continue
        wave += 1
        c_envs = [envs[i] for i in c_idx]
        encs = [e.pending_combat["encounter"] for e in c_envs]
        goals = shadow_goals(macro_net, c_envs, dev=DEV) if use_shadow else None
        backend.resolve_batch(c_envs, goals_list=goals, rng=rng)
        for pos, i in enumerate(c_idx):
            if envs[i].done:
                done[i] = True
                if not envs[i].won:
                    death_enc[encs[pos]] += 1
        if use_search and (wave % 3 == 0 or done.all()):
            alive_n = int((~done).sum())
            won_n = sum(int(e.won) for e in envs)
            print(f"  [dyna search] wave {wave:2d}: batch={len(c_idx):3d} alive={alive_n:3d} won={won_n:2d} ({time.time()-t0:.1f}s)", flush=True)

    dt = time.time() - t0
    by_char = {}
    for ch in chars_eval:
        ce = [e for e in envs if e.character == ch]
        w = float(np.mean([1.0 if e.won else 0.0 for e in ce]))
        act = float(np.mean([e.act for e in ce]))
        fl = float(np.mean([e.floor for e in ce]))
        by_char[ch] = dict(win=w, wins=sum(int(e.won) for e in ce), n=len(ce), act=act, floor=fl)
    overall = float(np.mean([1.0 if e.won else 0.0 for e in envs]))
    min_char = min(v["win"] for v in by_char.values())
    return dict(
        overall=overall, min_char=min_char, n=n, dt=dt, by_char=by_char,
        top_deaths=death_enc.most_common(10), recorded=backend.recorded_scenarios,
        exit_pack=(backend.exit_scen, backend.exit_F, backend.exit_D) if record_exit else None,
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--macro-ckpt", required=True)
    ap.add_argument("--combat-ckpt", required=True)
    ap.add_argument("--runs-per-char", type=int, default=20)
    ap.add_argument("--character", default=None, help="optional single character filter (e.g. DEFECT)")
    ap.add_argument("--seed", type=int, default=50000)
    ap.add_argument("--use-shadow", action="store_true")
    ap.add_argument("--use-search", action="store_true")
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--adaptive-search", action="store_true", help="route trivial hallways to fast K<=8 search and Boss/Elite/hard fights to cover+deep_K+exact_turn")
    ap.add_argument("--deep-K", type=int, default=32)
    ap.add_argument("--futures", type=int, default=0, help="total futures cap per decision (e.g. 128 -> ~2.5x faster with cover)")
    ap.add_argument("--roll-ckpt", default=None, help="optional lightweight rollout policy checkpoint for FastSearch roll_net")
    ap.add_argument("--conf-skip", type=float, default=1.0, help="skip root search when top-1 policy prob >= conf_skip (1.0 = disabled)")
    ap.add_argument("--sh", action="store_true", help="enable 2-stage Sequential Halving CRN racing in FastSearch")
    ap.add_argument("--pred-ckpt", default=None, help="optional pred_fs checkpoint for difficulty-routed adaptive search")
    ap.add_argument("--macro-lookahead", type=float, default=0.0, help="weight on zero-leak 1-step V_macro(s_next) lookahead")
    ap.add_argument("--save-combats", default=None)
    ap.add_argument("--save-exit", default=None, help="also harvest deep_i FastSearch Boss/Elite trees directly into an exit.py train .npz")
    a = ap.parse_args()

    mnet = load_macro(a.macro_ckpt, dev=DEV)
    cnet = load_combat(a.combat_ckpt).to(DEV).eval()
    rnet = load_combat(a.roll_ckpt).to(DEV).eval() if a.roll_ckpt else None
    pnet = load_combat(a.pred_ckpt).to(DEV).eval() if a.pred_ckpt else None
    res = eval_all_chars(
        mnet, cnet, runs_per_char=a.runs_per_char, seed=a.seed,
        use_shadow=a.use_shadow, use_search=a.use_search, M=a.M, K=a.K,
        cover=a.cover, exact_turn=a.exact_turn, record=bool(a.save_combats),
        macro_lookahead=a.macro_lookahead, adaptive_search=a.adaptive_search, deep_K=a.deep_K, futures=a.futures,
        roll_net=rnet, conf_skip=a.conf_skip, pred_net=pnet, record_exit=bool(a.save_exit), sh=a.sh,
        character=a.character,
    )
    print(f"=== REAL A10 FULL-RUN BENCHMARK (n={res['n']} = {a.runs_per_char}/char, {res['dt']:.1f}s, "
          f"shadow={a.use_shadow}, search={a.use_search}) ===", flush=True)
    print(f"  OVERALL WIN: {100*res['overall']:.2f}% | MIN CHAR WIN: {100*res['min_char']:.2f}%", flush=True)
    for ch, s in res["by_char"].items():
        print(f"    {ch:12s}: {100*s['win']:5.1f}% ({s['wins']:2d}/{s['n']}) | act={s['act']:.2f} floor={s['floor']:.1f}", flush=True)
    print("  Top killers:", ", ".join(f"{k}:{v}" for k, v in res["top_deaths"]), flush=True)
    if a.save_combats:
        os.makedirs(os.path.dirname(os.path.abspath(a.save_combats)), exist_ok=True)
        # Strip internal keys for standard sts2 scenario JSON compatibility (keep clean list)
        clean = [{k: v for k, v in sc.items() if not k.startswith("_")} for sc in res["recorded"]]
        json.dump(clean, open(a.save_combats, "w"))
        # Save sidecar calibration labels (realized outcomes, EpisodeDetails, and V_macro shadow goals) for Stage 5 calibration!
        meta_rows = [sc for sc in res["recorded"] if "_result" in sc]
        if meta_rows:
            stem = a.save_combats[:-5] if a.save_combats.endswith(".json") else a.save_combats
            meta_path = f"{stem}_meta.npz"
            idx_m = np.array([i for i, sc in enumerate(res["recorded"]) if "_result" in sc], np.int32)
            oc_a = np.array([sc["_result"]["oc"] for sc in meta_rows], np.int8)
            hp_a = np.array([sc["_result"]["hp_end"] for sc in meta_rows], np.int32)
            seed_a = np.array([sc["_result"]["seed"] for sc in meta_rows], np.uint64)
            det_a = np.array([sc["_result"]["details"] for sc in meta_rows], np.float32)
            kw = dict(idx=idx_m, oc=oc_a, hp_end=hp_a, seed=seed_a, details=det_a)
            if all("_goals" in sc for sc in meta_rows):
                for gk in ("hp_knots", "global_w", "pot_keep", "relic_goals"):
                    kw[gk] = np.array([sc["_goals"][gk] for sc in meta_rows], np.float32)
            np.savez_compressed(meta_path, **kw)
            print(f"  Saved {len(clean)} real-run combat scenarios -> {a.save_combats} (+ {len(meta_rows)} calibration rows -> {meta_path})", flush=True)
        else:
            print(f"  Saved {len(clean)} real-run combat scenarios -> {a.save_combats}", flush=True)
    if a.save_exit and res.get("exit_pack") is not None:
        ex_sc, ex_F, ex_D = res["exit_pack"]
        if ex_D["fight"]:
            os.makedirs(os.path.dirname(os.path.abspath(a.save_exit)), exist_ok=True)
            np.savez_compressed(
                a.save_exit,
                scenarios=np.array(json.dumps(ex_sc)),
                f_scen=np.array(ex_F["scen"], np.int32), f_seed=np.array(ex_F["seed"], np.uint64),
                f_cls=np.array(ex_F["cls"], np.int16), f_off=np.array(ex_F["off"], np.int64),
                acts=np.array(ex_F["acts"], np.int16),
                d_fight=np.array(ex_D["fight"], np.int32), d_step=np.array(ex_D["step"], np.int32),
                d_opts=np.array(ex_D["opts"], np.int16), d_q=np.array(ex_D["q"], np.float32),
                cover=np.array(1),
            )
            print(f"  Harvested {len(ex_F['scen'])} Boss/Elite ExIt fights ({len(ex_D['fight'])} decisions) -> {a.save_exit}", flush=True)


if __name__ == "__main__":
    main()
