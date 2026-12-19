#!/usr/bin/env python3
"""Vectorized Stage 6 Macro PPO trainer (Dyna surrogate loop) + Real A10 full-run evaluator.

Trains `MacroNet` (`V_macro` + `pi_macro`) on pure `P(win the A10 run)` inside `VecMacroEnv` using `PredictorBackend`
(one batched GPU forward pass per combat), then evaluates true A10 win rate with `RealCombatBackend` (`sts2sim` combats).

Usage:
  python rl/macro/ppo.py --combat-ckpt models/ppo_v115_d128_p2_ema.pt --out models/macro_v1.pt --envs 128 --updates 400
  python rl/macro/ppo.py --eval-real --macro-ckpt models/macro_v1.pt --combat-ckpt models/ppo_v115_d128_p2_ema.pt --eval-runs 64
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.model import MacroNet, StaticMacroRunner, batch_trim_lens, encode_run_batch, load_macro, pick_greedy_action, to_device  # noqa: E402
from rl.macro.mp_env import ParallelMacroPool  # noqa: E402
from rl.macro.shadow import shadow_goals, unpack_shadow_goals  # noqa: E402
from rl.macro.sim import CHARACTERS, HeuristicBackend, PredictorBackend, RealCombatBackend, VecMacroEnv  # noqa: E402


def _stack_batches(batches: list[dict[str, np.ndarray]]) -> dict[str, np.ndarray]:
    keys = batches[0].keys()
    return {k: np.concatenate([b[k] for b in batches], axis=0) for k in keys}


def _load_backplay_snaps(path: str | None, act: int = -1, character: str | None = None) -> dict[str, list[dict]] | None:
    if not path:
        return None
    with open(path, "r") as f:
        raw = json.load(f)
    by_ch: dict[str, list[dict]] = {}
    for s in raw:
        if act >= 0 and int(s.get("act", -1)) != act:
            continue
        ch = s.get("character")
        if character is not None and ch != character:
            continue
        if ch in CHARACTERS:
            by_ch.setdefault(ch, []).append(s)
    return by_ch if by_ch else None


@torch.no_grad()
def evaluate_runs(macro_net: MacroNet, backend, n_runs: int = 64, seed: int = 7777, character: str | None = None,
                  use_shadow: bool = False, dev=DEV, single_boss: bool = False, record_scens: list[dict] | None = None,
                  backplay_snaps: dict[str, list[dict]] | None = None, mf_ext=None):
    """Run `n_runs` complete A10 runs (or balanced backplay runs) greedily and report true win rate, act reached, and floors."""
    was_train = macro_net.training
    macro_net.eval()
    if mf_ext is None:
        from rl.macro.micro_feats import make_micro_extractor
        mf_ext = make_micro_extractor(macro_net, backend=backend, dev=dev)
    vec = VecMacroEnv(n_runs, backend, seed=seed, character=character, single_boss=single_boss)
    if backplay_snaps:
        bp_chars = [c for c in CHARACTERS if backplay_snaps.get(c)]
        if bp_chars:
            bp_rng = np.random.default_rng(seed + 1337)
            for idx, e in enumerate(vec.envs):
                ch = bp_chars[idx % len(bp_chars)]
                snaps = backplay_snaps[ch]
                e.reset_from_snapshot(snaps[int(bp_rng.integers(0, len(snaps)))], seed=int(bp_rng.integers(0, 1 << 31)))
    shadow_fn = (lambda c_envs: shadow_goals(macro_net, c_envs, dev=dev)) if use_shadow else None
    done_mask = np.zeros(n_runs, bool)
    wins, acts, floors, chars = [], [], [], []
    a2_clears, a3b1_clears, decks, basics, upgs = [], [], [], [], []
    heals, smiths, shop_rems, card_takes, card_skips = 0, 0, 0, 0, 0
    t0 = time.time()
    for _ in range(400):
        if done_mask.all():
            break
        active = np.flatnonzero(~done_mask)
        a_envs = [vec.envs[i] for i in active]
        if mf_ext is not None:
            mf_ext.update_envs(a_envs)
        b_np = encode_run_batch(a_envs)
        with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=(dev.type == "cuda")):
            lg, _ = macro_net(to_device(b_np, dev=dev), policy=True, trim=batch_trim_lens(b_np))
        lg_np = lg.float().cpu().numpy()
        a_act = np.array([pick_greedy_action(lg_np[pos], vec.envs[i]) for pos, i in enumerate(active)], dtype=np.int32)
        actions = np.zeros(n_runs, np.int32)
        actions[active] = a_act
        # Step only active envs cleanly
        combat_idx = []
        for i in active:
            e = vec.envs[i]
            ai = int(actions[i])
            if 0 <= ai < len(e.options):
                k = e.options[ai].kind
                if e.screen == "REST":
                    if k == "HEAL":
                        heals += 1
                    elif k == "UPGRADE":
                        smiths += 1
                elif e.screen == "SHOP" and k == "REMOVE":
                    shop_rems += 1
                elif e.screen == "CARD_REWARD":
                    if k == "CARD":
                        card_takes += 1
                    elif k == "SKIP":
                        card_skips += 1
            e.step(ai)
            if e.done:
                done_mask[i] = True
                wins.append(1.0 if e.won else 0.0)
                acts.append(e.act)
                floors.append(e.floor)
                chars.append(e.character)
                a2_clears.append(1.0 if (e.won or e.act >= 2) else 0.0)
                a3b1_clears.append(1.0 if (e.won or (e.act >= 2 and e.boss_phase >= 1)) else 0.0)
                decks.append(len(e.deck))
                basics.append(sum(1 for c in e.deck if c.cid.startswith(("STRIKE_", "DEFEND_"))))
                upgs.append(sum(1 for c in e.deck if c.upgrade > 0))
            elif e.stage == "combat":
                combat_idx.append(i)
        # Drain chained combats (e.g. Act 3 Boss #1 -> Boss #2)
        while combat_idx:
            c_envs = [vec.envs[i] for i in combat_idx]
            if record_scens is not None:
                for ce in c_envs:
                    if ce.pending_combat and not ce.pending_combat.get("fur_coat"):
                        record_scens.append(ce.pending_combat["scenario"])
            g = shadow_fn(c_envs) if shadow_fn is not None else None
            backend.resolve_batch(c_envs, goals_list=g, rng=vec.rng)
            next_c = []
            for i in combat_idx:
                e = vec.envs[i]
                if e.done:
                    done_mask[i] = True
                    wins.append(1.0 if e.won else 0.0)
                    acts.append(e.act)
                    floors.append(e.floor)
                    chars.append(e.character)
                    a2_clears.append(1.0 if (e.won or e.act >= 2) else 0.0)
                    a3b1_clears.append(1.0 if (e.won or (e.act >= 2 and e.boss_phase >= 1)) else 0.0)
                    decks.append(len(e.deck))
                    basics.append(sum(1 for c in e.deck if c.cid.startswith(("STRIKE_", "DEFEND_"))))
                    upgs.append(sum(1 for c in e.deck if c.upgrade > 0))
                elif e.stage == "combat":
                    next_c.append(i)
            combat_idx = next_c
    if was_train:
        macro_net.train()
    dt = time.time() - t0
    by_char = {}
    by_char_fl = {}
    for ch in sorted(set(chars)):
        cw = [w for w, c in zip(wins, chars) if c == ch]
        cf = [f for f, c in zip(floors, chars) if c == ch]
        by_char[ch] = float(np.mean(cw)) if cw else 0.0
        by_char_fl[ch] = float(np.mean(cf)) if cf else 0.0
    return dict(
        n=len(wins), dt=dt,
        win=float(np.mean(wins)) if wins else 0.0,
        act=float(np.mean(acts)) if acts else 0.0,
        floor=float(np.mean(floors)) if floors else 0.0,
        a2_clear=float(np.mean(a2_clears)) if a2_clears else 0.0,
        a3b1_clear=float(np.mean(a3b1_clears)) if a3b1_clears else 0.0,
        deck=float(np.mean(decks)) if decks else 0.0,
        basics=float(np.mean(basics)) if basics else 0.0,
        upgs=float(np.mean(upgs)) if upgs else 0.0,
        heals=heals,
        smiths=smiths,
        shop_rems=shop_rems,
        card_takes=card_takes,
        card_skips=card_skips,
        by_char=by_char,
        by_char_floor=by_char_fl,
    )


def save_macro(path: str, net: MacroNet, net_args: dict, step: int):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    torch.save({"net": {k: v.detach().cpu() for k, v in net.state_dict().items()}, "args": net_args, "step": step}, tmp)
    os.replace(tmp, path)


def train(a):
    torch.manual_seed(a.seed)
    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    rng = np.random.default_rng(a.seed)
    use_compile = (not a.no_compile) and (DEV.type == "cuda")
    teacher_be = None
    pl_net = None
    pl_opt = None
    pl_buf: list[tuple[dict[str, np.ndarray], np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = []
    if a.backend == "heuristic":
        backend = HeuristicBackend()
    elif a.backend == "pred_lite":
        from rl.macro.pred_lite import PredLiteBackend, encode_scenarios_lite, load_pred_lite
        pl_net = load_pred_lite(a.combat_ckpt, dev=DEV)
        backend = PredLiteBackend(pl_net, device=DEV, compile_net=use_compile)
        if a.teacher_ckpt:
            t_cnet = load_combat(a.teacher_ckpt)
            teacher_be = PredictorBackend(t_cnet, device=DEV, shuffles=2, compile_net=use_compile)
            pl_opt = torch.optim.AdamW(pl_net.parameters(), lr=6e-4, weight_decay=2e-4, fused=(DEV.type == "cuda"))
    else:
        cnet = load_combat(a.combat_ckpt)
        rnet_pred = None
        if a.res_ckpt:
            from rl.macro.pred_lite import load_pred_lite
            rnet_pred = load_pred_lite(a.res_ckpt, dev=DEV)
        backend = (
            PredictorBackend(cnet, device=DEV, shuffles=a.shuffles, compile_net=use_compile, res_net=rnet_pred)
            if a.backend == "predictor"
            else RealCombatBackend(
                cnet, device=DEV, batch=1024,
                boss_search=a.boss_search, boss_K=a.boss_K, boss_M=a.boss_M,
                boss_futures=a.boss_futures, boss_conf_skip=a.boss_conf_skip, boss_min_act=a.boss_min_act,
                boss_cover=a.boss_cover, boss_exact=a.boss_exact,
                all_search=a.all_search, hall_M=a.hall_M, hall_K=a.hall_K, hall_conf_skip=a.hall_conf_skip,
            )
        )

    def _refresh_pred_lite(scens_new: list[dict], seed_tag: int):
        """Online trust-region distillation: keep PredLite locked onto calibrated pred_fs on-policy fights (~2-3s)."""
        import heads as H_mod
        if not scens_new or pl_net is None or teacher_be is None or pl_opt is None:
            return
        t_rf = time.time()
        # Add counterfactual deck perturbations on up to 60 Act 1/2 Bosses to preserve causal deck-tightening slope
        aug_sc = []
        boss_sc = [s for s in scens_new if "BOSS" in s.get("encounter", "") and int(s.get("act", 0)) >= 1]
        for s0 in boss_sc[:60]:
            dk = list(s0.get("deck", []))
            basics = [j for j, c in enumerate(dk) if (c["id"] if isinstance(c, dict) else str(c)).startswith(("STRIKE_", "DEFEND_"))]
            if len(basics) >= 2:
                drop = set(basics[:2])
                aug_sc.append(dict(s0, deck=[c for j, c in enumerate(dk) if j not in drop]))
            if len(dk) <= 40:
                aug_sc.append(dict(s0, deck=dk + dk))
            ch_s = s0.get("character", "IRONCLAD")
            aug_sc.append(dict(s0, deck=(dk + [{"id": f"STRIKE_{ch_s}", "upgrade": 0}] * 3 + [{"id": f"DEFEND_{ch_s}", "upgrade": 0}] * 3)[:80]))
        sc_all = scens_new + aug_sc
        P_t, PK_t, SR_t, R_t = teacher_be.predict_raw(sc_all, fixed_seed=seed_tag, shuffles_override=2)
        R_tn = (R_t / H_mod.GLOBAL_SCALE[None, :]).astype(np.float32)
        enc_n = encode_scenarios_lite(sc_all)
        wt_n = np.array([2.5 if "BOSS" in s.get("encounter", "") else (1.8 if "ELITE" in s.get("encounter", "") else 1.0) for s in sc_all], np.float32)
        # Measure PredLite vs pred_fs gap BEFORE refresh on newly visited fights
        P_pre, _, _, _ = backend.predict_encoded({k: v[:len(scens_new)] for k, v in enc_n.items()})
        mae_pre = float(np.mean(np.abs((1.0 - P_pre[:, 0]) - (1.0 - P_t[:len(scens_new), 0]))))
        bias_pre = float(np.mean((1.0 - P_pre[:, 0]) - (1.0 - P_t[:len(scens_new), 0])))
        pl_buf.append((enc_n, P_t.astype(np.float32), PK_t.astype(np.float32), SR_t.astype(np.float32), R_tn, wt_n))
        # Trim rolling buffer to `a.teacher_buf_max` (keep oldest anchor chunk + most recent chunks)
        tot_rows = sum(len(x[1]) for x in pl_buf)
        while len(pl_buf) > 2 and tot_rows > a.teacher_buf_max:
            tot_rows -= len(pl_buf[1][1])
            pl_buf.pop(1)
        # Stack and train in-place on GPU (~1s for 12 epochs!)
        cat_enc = {k: torch.from_numpy(np.concatenate([x[0][k] for x in pl_buf], axis=0)).to(DEV) for k in enc_n}
        cat_P = torch.from_numpy(np.concatenate([x[1] for x in pl_buf], axis=0)).to(DEV)
        cat_PK = torch.from_numpy(np.concatenate([x[2] for x in pl_buf], axis=0)).to(DEV)
        cat_SR = torch.from_numpy(np.concatenate([x[3] for x in pl_buf], axis=0)).to(DEV)
        cat_R = torch.from_numpy(np.concatenate([x[4] for x in pl_buf], axis=0)).to(DEV)
        cat_w = torch.from_numpy(np.concatenate([x[5] for x in pl_buf], axis=0)).to(DEV)
        cat_w = cat_w / cat_w.mean().clamp(min=1e-6)
        n_buf = int(cat_P.shape[0])
        pl_net.train()
        for _ep in range(a.teacher_refresh_epochs):
            perm_g = torch.randperm(n_buf, device=DEV)
            for s0 in range(0, n_buf, 512):
                ib = perm_g[s0:s0 + 512]
                bt_p = {k: v[ib] for k, v in cat_enc.items()}
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=(DEV.type == "cuda")):
                    ol, rn, pkl, srl = pl_net(bt_p, goals=None)
                lp_p = F.log_softmax(ol.float(), 1)
                lo = (-(cat_P[ib] * lp_p).sum(1) * cat_w[ib]).mean()
                lr_ = F.huber_loss(rn.float(), cat_R[ib], delta=1.0)
                lpk = F.binary_cross_entropy_with_logits(pkl.float(), cat_PK[ib])
                lsr = F.binary_cross_entropy_with_logits(srl.float(), cat_SR[ib])
                loss_p = lo + 0.25 * lr_ + 0.25 * lpk + 0.25 * lsr
                pl_opt.zero_grad(set_to_none=True)
                loss_p.backward()
                torch.nn.utils.clip_grad_norm_(pl_net.parameters(), 1.0)
                pl_opt.step()
        pl_net.eval()
        P_post, _, _, _ = backend.predict_encoded({k: v[:len(scens_new)] for k, v in enc_n.items()})
        mae_post = float(np.mean(np.abs((1.0 - P_post[:, 0]) - (1.0 - P_t[:len(scens_new), 0]))))
        bias_post = float(np.mean((1.0 - P_post[:, 0]) - (1.0 - P_t[:len(scens_new), 0])))
        print(f"  [PredLite refresh] +{len(scens_new)} (+{len(aug_sc)} cf) fights (buf={n_buf}): "
              f"mae {mae_pre:.4f}->{mae_post:.4f} bias {bias_pre:+.4f}->{bias_post:+.4f} ({time.time() - t_rf:.1f}s)", flush=True)

    if a.init:
        net = load_macro(a.init, dev=DEV, force_map_ctx=a.map_ctx).train()
        ck = torch.load(a.init, map_location="cpu", weights_only=False)
        net_args = dict(ck.get("args", {}))
        if a.map_ctx:
            net_args["map_ctx"] = True
        if a.reset_remove:
            from rl.macro.sim import OPT_IDX
            with torch.no_grad():
                net.opt_kind_emb.weight[OPT_IDX["REMOVE"]].copy_(net.opt_kind_emb.weight[OPT_IDX["CARD"]])
            print("Reset opt_kind_emb[REMOVE] <- opt_kind_emb[CARD] to re-enable SHOP REMOVE exploration", flush=True)
    else:
        from rl.macro.model import GLOBAL_DIM
        net = MacroNet(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            static_feats=a.static_feats, map_ctx=a.map_ctx,
            glob_dim=GLOBAL_DIM, opt_enc_feat=True,
        ).to(DEV)
        net_args = dict(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
                        static_feats=a.static_feats, map_ctx=a.map_ctx,
                        glob_dim=GLOBAL_DIM, opt_enc_feat=True)
        if a.init_emb_from_combat and a.combat_ckpt:
            net.init_from_combat(a.combat_ckpt)
            print(f"Initialized MacroNet embeddings from combat checkpoint: {a.combat_ckpt}", flush=True)

    ema_net = copy.deepcopy(net).eval() if a.ema > 0 else None
    if ema_net is not None:
        for p in ema_net.parameters():
            p.requires_grad_(False)
    ref_net = None
    ref_scr_mask_gpu = None
    if a.ref_ckpt and a.ref_kl_coef > 0.0:
        ref_net = load_macro(a.ref_ckpt, dev=DEV).eval()
        for p in ref_net.parameters():
            p.requires_grad_(False)
        ref_ck = torch.load(a.ref_ckpt, map_location="cpu", weights_only=False)
        bc_scrs = ref_ck.get("args", {}).get("bc_screens")
        if bc_scrs:
            from rl.macro.sim import SCREEN_IDX, SCREENS
            m_scr = torch.zeros(len(SCREENS), dtype=torch.float32, device=DEV)
            for snm in bc_scrs:
                if snm in SCREEN_IDX:
                    m_scr[SCREEN_IDX[snm]] = 1.0
            ref_scr_mask_gpu = m_scr
        print(f"Loaded frozen KL reference anchor: {a.ref_ckpt} (coef={a.ref_kl_coef:.4f}, zero_win={a.ref_kl_zero_win:.2f}, bc_screens={bc_scrs or 'ALL'})", flush=True)
    net_params = list(net.parameters())
    ema_params = list(ema_net.parameters()) if ema_net is not None else []
    N, T = a.envs, a.horizon
    auto_w = min(16, max(4, (os.cpu_count() or 8) // 2))
    is_pred_be = a.backend in ("predictor", "pred_lite")
    is_real_be = (a.backend == "real")
    is_pl_be = (a.backend == "pred_lite")
    auto_real_w = min(8, max(4, (os.cpu_count() or 8) // 4))
    if a.workers >= 0:
        n_workers = a.workers if (is_pred_be or is_real_be) else 0
    elif is_pred_be and N >= 64:
        n_workers = auto_w
    elif is_real_be and N >= 64:
        n_workers = auto_real_w
    else:
        n_workers = 0
    if is_pred_be and a.pbrs_coef > 0.0 and n_workers == 0:
        n_workers = 1
    backplay_snaps = _load_backplay_snaps(a.backplay_file, act=a.backplay_act, character=a.character) if a.backplay_frac > 0.0 else None
    if backplay_snaps:
        bp_tot = sum(len(v) for v in backplay_snaps.values())
        bp_by = " ".join(f"{k[:3]}={len(v)}" for k, v in sorted(backplay_snaps.items()))
        print(f"Loaded Reverse-Act Backplay: {bp_tot} snaps (act={a.backplay_act}, frac={a.backplay_frac:.2f}) | {bp_by}", flush=True)
    from rl.macro.micro_feats import make_micro_extractor
    mf_ext = make_micro_extractor(net, backend=backend, combat_ckpt=a.combat_ckpt, dev=DEV, shuffles=2)
    n_groups = (a.groups if a.groups >= 1 else (1 if is_real_be else (2 if n_workers >= 2 else 1))) if n_workers > 0 else 1
    mp_pool = ParallelMacroPool(
        N, T, n_workers, seed=a.seed, character=a.character, progress_mode=a.progress_mode,
        is_eg=backend.is_eg, single_boss=a.single_boss,
        n_groups=n_groups, pred_lite=is_pl_be, pin_cuda=(DEV.type == "cuda"),
        real_combat=is_real_be, real_boss_probe=(is_real_be and a.real_boss_probe),
        backplay_snaps=backplay_snaps, backplay_frac=a.backplay_frac,
        micro_feats=(mf_ext is not None),
    ) if n_workers > 0 else None
    vec = VecMacroEnv(N, backend, seed=a.seed, character=a.character, single_boss=a.single_boss) if mp_pool is None else None
    if vec is not None and backplay_snaps and a.backplay_frac > 0.0:
        bp_chars_v = [c for c in CHARACTERS if backplay_snaps.get(c)]
        for e in vec.envs:
            if float(vec.rng.random()) < a.backplay_frac:
                ch = bp_chars_v[int(vec.rng.integers(0, len(bp_chars_v)))]
                snaps = backplay_snaps[ch]
                e.reset_from_snapshot(snaps[int(vec.rng.integers(0, len(snaps)))], seed=vec._next_seed())
    groups_spec = mp_pool.group_slices() if mp_pool is not None else []
    pol_b = max((e1 - e0 for _, e0, e1 in groups_spec), default=N)
    run_net = StaticMacroRunner(net, compile_cuda=use_compile, train_b=a.mb, pol_b=pol_b, state_b=1024)
    run_ema = StaticMacroRunner(ema_net, compile_cuda=use_compile, train_b=a.mb, pol_b=pol_b, state_b=1024) if ema_net is not None else None
    run_ref = StaticMacroRunner(ref_net, compile_cuda=use_compile, train_b=a.mb, pol_b=2048, state_b=1024) if ref_net is not None else None

    opt = torch.optim.AdamW(net_params, lr=a.lr, weight_decay=a.wd, eps=1e-5, fused=(DEV.type == "cuda"))
    amp = a.amp and DEV.type == "cuda"
    n_params = sum(p.numel() for p in net_params)
    print(f"Macro PPO start: backend={a.backend} ({n_params:,} params, glob={net.glob_dim}, micro_feats={mf_ext is not None}), dev={DEV}, amp={amp}, compile={run_net.enabled}, workers={n_workers}, groups={n_groups}, envs={N}, T={T}, updates={a.updates}, shadow={a.use_shadow}(min_w={a.shadow_min_win:.2f}), single_boss={a.single_boss}, pbrs={a.pbrs_coef:.2f}(p={a.pbrs_probes}), pl_shm={is_pl_be and mp_pool is not None}", flush=True)

    def _flush_mf(jobs: list):
        if mf_ext is not None and jobs and mp_pool is not None:
            mp_pool.apply_micro_feats(mf_ext.eval_worker_jobs(jobs))

    total_steps = 0
    ep_wins, ep_floors = [], []
    ep_char_wins = {ch: [] for ch in CHARACTERS}
    best_eval_s = -1e9
    best_eval_win = -1.0
    no_imp_evals = 0
    collapse_evals = 0
    t_start = time.time()
    buf_gpu_slab = None
    if mp_pool is not None:
        buf = mp_pool.buf
        b_rew = mp_pool.rew
        b_done = mp_pool.done
        init_enc = mp_pool.encode_all(need_phi=False)  # populate all N slots of shared `mp_pool.pol_groups` for zero-gather eval_policy!
        init_mf = [j for _, _, _, mj in init_enc if mj for j in mj]
        _flush_mf(init_mf)
        if DEV.type == "cuda":
            buf_gpu_slab = torch.empty_like(mp_pool.buf_slab_t, device=DEV)
    else:
        tmpl = encode_run_batch(vec.envs[:1])
        buf = {k: np.empty((T, N) + v.shape[1:], dtype=v.dtype) for k, v in tmpl.items()}
        b_rew = np.empty((T, N), np.float32)
        b_done = np.empty((T, N), np.float32)
    b_act = np.empty((T, N), np.int64)
    b_logp = np.empty((T, N), np.float32)
    b_val = np.empty((T, N), np.float32)
    use_pbrs = (a.pbrs_coef > 0.0) and (a.backend in ("predictor", "pred_lite"))
    b_phi = np.zeros((T, N), np.float32)
    b_phi_id = np.full((T, N), -1, np.int32)
    deck_phi_cache = np.zeros(N, np.float32)
    if a.pbrs_probes == 1:
        PBRS_PROBES = ((2, 50, "AEONGLASS_BOSS", 1.0),)
    elif a.pbrs_probes == 2:
        PBRS_PROBES = (
            (1, 33, "KNOWLEDGE_DEMON_BOSS", 0.45),
            (2, 50, "AEONGLASS_BOSS", 0.55),
        )
    elif a.pbrs_probes == 3:
        PBRS_PROBES = (
            (1, 33, "KNOWLEDGE_DEMON_BOSS", 0.35),
            (2, 50, "AEONGLASS_BOSS", 0.30),
            (2, 50, "TEST_SUBJECT_BOSS", 0.35),
        )
    else:
        PBRS_PROBES = (
            (0, 16, "VANTOM_BOSS", 0.20),
            (1, 33, "KNOWLEDGE_DEMON_BOSS", 0.30),
            (2, 50, "AEONGLASS_BOSS", 0.25),
            (2, 50, "TEST_SUBJECT_BOSS", 0.25),
        )

    def _eval_pbrs_batch(base_scens: list[dict]) -> np.ndarray:
        """One-shot batched GPU evaluation of all unique permanent deck mutations in the rollout (25x faster than inline)."""
        if not base_scens:
            return np.zeros(0, np.float32)
        probe_scens = []
        for base in base_scens:
            for act_p, fl_p, enc_p, _ in PBRS_PROBES:
                sc = dict(base)
                sc["act"] = act_p
                sc["total_floor"] = fl_p
                sc["encounter"] = enc_p
                probe_scens.append(sc)
        P_pr, _, _, _ = backend.predict_raw(probe_scens, sub_goals=None, fixed_seed=101, shuffles_override=1)
        pw = (1.0 - P_pr[:, 0]).reshape(len(base_scens), len(PBRS_PROBES))
        wts = np.array([w_p for _, _, _, w_p in PBRS_PROBES], np.float32)
        return (pw * wts[None, :]).sum(1).astype(np.float32)

    def _char_probs():
        if a.character is None and a.balance_chars and all(len(ep_char_wins[c]) >= 20 for c in CHARACTERS):
            w_c = np.array([1.05 - float(np.mean(ep_char_wins[c][-100:])) for c in CHARACTERS], np.float64)
            w_c = np.clip(w_c, 0.10, 1.05)
            w_c = np.clip(w_c / w_c.mean(), 0.5, 2.5)
            return w_c / w_c.sum()
        return None

    def _sample_char():
        if a.character is not None:
            return a.character
        cp = _char_probs()
        if cp is not None:
            return CHARACTERS[int(vec.rng.choice(len(CHARACTERS), p=cp))]
        return None

    def _reset_vec_env(e):
        if backplay_snaps and a.backplay_frac > 0.0 and float(vec.rng.random()) < a.backplay_frac:
            bp_chars_v = [c for c in CHARACTERS if backplay_snaps.get(c)]
            ch_bp = _sample_char()
            if ch_bp is None or ch_bp not in backplay_snaps or not backplay_snaps[ch_bp]:
                ch_bp = bp_chars_v[int(vec.rng.integers(0, len(bp_chars_v)))]
            snaps = backplay_snaps[ch_bp]
            e.reset_from_snapshot(snaps[int(vec.rng.integers(0, len(snaps)))], seed=vec._next_seed())
        else:
            e.reset(seed=vec._next_seed(), character=_sample_char())

    def _shape_done(e, prog_w: float) -> float:
        r = 1.0 if e.won else 0.0
        if prog_w > 0.0 and r < 0.5:
            if a.progress_mode == "convex":
                pf = min(1.0, max(0.0, e.floor / 50.0))
                ps = 0.08 * (pf ** 3) + (0.22 if e.act >= 2 else 0.0) + (0.70 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            elif a.progress_mode == "staircase":
                pf = min(1.0, max(0.0, e.floor / 50.0))
                ps = 0.15 * (pf ** 1.5) + (0.15 if e.act >= 1 else 0.0) + (0.25 if e.act >= 2 else 0.0) + (0.45 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            elif a.progress_mode == "boss_only":
                ps = (0.06 if e.act >= 1 else 0.0) + (0.24 if e.act >= 2 else 0.0) + (0.70 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            else:
                ps = min(1.0, (e.floor / 52.0 + 0.15 * e.act) / 1.30)
            return prog_w * ps
        return r

    for upd in range(1, a.updates + 1):
        t0 = time.time()
        frac = (upd - 1) / max(1, a.updates)
        lr_now = a.lr * max(a.lr_floor, 0.5 * (1.0 + math.cos(math.pi * frac)))
        ent_now = a.ent_end + (a.ent_coef - a.ent_end) * max(0.0, 1.0 - frac)
        for pg in opt.param_groups:
            pg["lr"] = lr_now

        net.eval()
        recent_win = float(np.mean(ep_wins[-500:])) if ep_wins else 0.0
        use_pbrs_now = use_pbrs and (recent_win < 0.40)
        prog_w = a.progress_coef * max(0.0, 1.0 - recent_win / max(a.progress_zero_win, 1e-6)) if a.progress_coef > 0 else 0.0
        s_net = run_ema if run_ema is not None else run_net
        use_sh_now = a.use_shadow and (upd > a.shadow_warmup) and (recent_win >= a.shadow_min_win)
        shadow_fn = (lambda c_envs: shadow_goals(s_net, c_envs, dev=DEV)) if use_sh_now else None

        # Async double-buffered (`groups=2`) majority-scheduled rollout (pinned slabs + direct shm PredLite/rew/done)
        t_pbrs = 0.0
        if mp_pool is not None:
            w_state: list[Any] = [None] * n_workers
            pbrs_scens: list[dict] = []
            cur_sig_id = np.full(N, -1, np.int32)
            prev_phi_val = deck_phi_cache.copy()
            if use_pbrs_now and not is_pl_be:
                b_phi_id.fill(-1)

            def _record_eps(ep_stats: list):
                for ep_w, fl, ch_i in ep_stats:
                    ep_wins.append(ep_w)
                    ep_floors.append(fl)
                    ep_char_wins[CHARACTERS[ch_i]].append(ep_w)

            # Persistent streaming real-combat rollout (`StreamingCombatQueue`, zero wave-barrier tail drains!)
            if is_real_be and n_groups == 1 and hasattr(backend, "stream_reset"):
                ws, e0, e1 = groups_spec[0]
                g_n = e1 - e0
                # Map global env idx -> (worker_id, local_idx) once
                env_to_w = np.empty(N, np.int32)
                env_to_li = np.empty(N, np.int32)
                for w_id in ws:
                    ow = mp_pool.offsets[w_id]
                    cw = mp_pool.counts[w_id]
                    env_to_w[ow:ow + cw] = w_id
                    env_to_li[ow:ow + cw] = np.arange(cw, dtype=np.int32)
                backend.stream_reset(N)
                mp_pool.begin_rollout_send(ws, T, need_phi=False)
                mf_batch = []
                for w, st_w in mp_pool.recv_ws(ws).items():
                    w_state[w] = st_w[:5]
                    if st_w[5]:
                        mf_batch.extend(st_w[5])
                _flush_mf(mf_batch)
                dec_thresh = max(128, int(0.35 * N))
                while True:
                    n_wait = sum(w_state[w][3] for w in ws)
                    if n_wait > 0:
                        prep_ws = [w for w in ws if w_state[w][3] > 0]
                        mp_pool.combat_prep_send(prep_ws, use_sh_now, stream=True)
                        res_map = mp_pool.recv_ws(prep_ws)
                        all_jids, all_scens, all_rmeta = [], [], []
                        sh_b_parts, sh_q_counts, sh_metas = [], [], []
                        for w_id in prep_ws:
                            active_c, _fur_done, scens_w, sh_pack, rmeta_w = res_map[w_id]
                            ow = mp_pool.offsets[w_id]
                            if active_c:
                                all_jids.extend(ow + li for li in active_c)
                                all_scens.extend(scens_w)
                                all_rmeta.extend(rmeta_w)
                            if use_sh_now and sh_pack is not None:
                                sh_b_w, meta_w, fin_w, npots_w = sh_pack
                                sh_metas.append((len(active_c), meta_w, fin_w, npots_w))
                                if sh_b_w is not None:
                                    sh_b_parts.append(sh_b_w)
                                    sh_q_counts.append(sh_b_w["glob"].shape[0])
                                else:
                                    sh_q_counts.append(0)
                            else:
                                sh_metas.append(None)
                                sh_q_counts.append(0)
                            sw = w_state[w_id]
                            w_state[w_id] = (sw[0], sw[1], sw[2], 0, sw[4])
                        if all_scens:
                            goals_all = None
                            if use_sh_now:
                                if sh_b_parts:
                                    sh_keys = sh_b_parts[0].keys()
                                    sh_b_all = {k: np.concatenate([p[k] for p in sh_b_parts], axis=0) for k in sh_keys}
                                    with torch.no_grad():
                                        v_win_all = torch.sigmoid(s_net.eval_state(sh_b_all, dev=DEV, amp=amp).float()).cpu().numpy()
                                else:
                                    v_win_all = np.empty(0, np.float32)
                                g_parts = []
                                q_off = 0
                                for w_m, q_cnt in zip(sh_metas, sh_q_counts):
                                    if w_m is not None:
                                        _, meta_w, fin_w, npots_w = w_m
                                        g_parts.append(unpack_shadow_goals(v_win_all[q_off:q_off + q_cnt], meta_w, fin_w, npots_w))
                                        q_off += q_cnt
                                if g_parts:
                                    goals_all = {k: np.concatenate([g[k] for g in g_parts], axis=0) for k in g_parts[0]}
                            j_arr = np.asarray(all_jids, np.int32)
                            sd_arr = rng.integers(0, 1 << 31, size=len(all_jids), dtype=np.uint64)
                            backend.stream_enqueue(j_arr, all_scens, all_rmeta, goals_all, sd_arr)
                        continue
                    n_dec = sum(len(w_state[w][0]) for w in ws)
                    n_inf = backend.stream_active()
                    if n_dec == 0 and n_inf == 0:
                        break
                    if n_dec > 0 and (n_inf == 0 or n_dec >= dec_thresh):
                        active_ws = [w for w in ws if w_state[w][0]]
                        t_arr = np.concatenate([w_state[w][1] for w in active_ws], axis=0)
                        idx_arr = np.concatenate([np.asarray(w_state[w][0], np.int64) + mp_pool.offsets[w] for w in active_ws], axis=0)
                        local_idx = idx_arr - e0
                        g_trim = (
                            max(w_state[w][4][0] for w in ws),
                            max(w_state[w][4][1] for w in ws),
                            max(w_state[w][4][2] for w in ws),
                        )
                        slab_t, slab_spec = mp_pool.pol_slab(0)
                        with torch.no_grad():
                            lg_all, vl_all = run_net.eval_policy_slab(slab_t, slab_spec, g_trim, dev=DEV, amp=amp)
                            if len(local_idx) == g_n:
                                lg, vl = lg_all, vl_all
                            else:
                                idx_t = torch.from_numpy(local_idx).to(DEV, non_blocking=True)
                                lg, vl = lg_all[idx_t], vl_all[idx_t]
                            lp = F.log_softmax(lg.float(), dim=-1)
                            act = torch.multinomial(lp.exp(), 1).squeeze(1)
                            logp = lp.gather(1, act.unsqueeze(1)).squeeze(1)
                            v_p = torch.sigmoid(vl.float())
                            pack_np = torch.stack([act.float(), logp, v_p], dim=0).cpu().numpy()
                        act_np = pack_np[0].astype(np.int64)
                        b_act[t_arr, idx_arr] = act_np
                        b_logp[t_arr, idx_arr] = pack_np[1]
                        b_val[t_arr, idx_arr] = pack_np[2]
                        dec_lists = {w: w_state[w][0] for w in active_ws}
                        acts_by_w = {}
                        pos = 0
                        for w in active_ws:
                            k_w = len(dec_lists[w])
                            acts_by_w[w] = act_np[pos:pos + k_w]
                            pos += k_w
                        sent_ws = mp_pool.dec_step_send(ws, dec_lists, acts_by_w, prog_w, _char_probs(), need_phi=False)
                        mf_batch = []
                        for w, (ep_stats, next_dec, next_t, next_phi, next_nc, next_trim, next_mf) in mp_pool.recv_ws(sent_ws).items():
                            if ep_stats:
                                _record_eps(ep_stats)
                            w_state[w] = (next_dec, next_t, next_phi, next_nc, next_trim)
                            if next_mf:
                                mf_batch.extend(next_mf)
                        _flush_mf(mf_batch)
                    else:
                        min_d = max(128, int(0.35 * n_inf)) if (n_dec + n_inf) >= 160 else 1
                        j_done, oc_done, hp_done, det_done = backend.stream_step_until(min_done=min_d, max_iters=24)
                        if len(j_done) == 0:
                            continue
                        by_w: dict[int, list[int]] = {}
                        for pos_d, jid in enumerate(j_done):
                            by_w.setdefault(int(env_to_w[jid]), []).append(pos_d)
                        done_ws = list(by_w.keys())
                        payloads = []
                        for w_id in done_ws:
                            ps = by_w[w_id]
                            ps_arr = np.asarray(ps, np.int64)
                            ac_w = [int(env_to_li[j_done[p]]) for p in ps]
                            payloads.append((ac_w, [], (oc_done[ps_arr], hp_done[ps_arr], det_done[ps_arr])))
                        mp_pool.combat_apply_real_send(done_ws, payloads, prog_w, _char_probs(), need_phi=False, stream=True)
                        mf_batch = []
                        for w, (ep_stats, _still_c, next_dec, next_t, next_phi, next_nc, next_trim, next_mf) in mp_pool.recv_ws(done_ws).items():
                            if ep_stats:
                                _record_eps(ep_stats)
                            w_state[w] = (next_dec, next_t, next_phi, next_nc, next_trim)
                            if next_mf:
                                mf_batch.extend(next_mf)
                        _flush_mf(mf_batch)
                g_inflight = []
            else:
                # Kick off all groups concurrently on CPU
                g_inflight: list[tuple[str, list[int]] | None] = []
                for ws, _e0, _e1 in groups_spec:
                    mp_pool.begin_rollout_send(ws, T, need_phi=use_pbrs_now)
                    g_inflight.append(("begin", ws))

            while any(st is not None for st in g_inflight):
                for g_i, (ws, e0, e1) in enumerate(groups_spec):
                    inf = g_inflight[g_i]
                    if inf is None:
                        continue
                    kind, wait_ws = inf
                    res_map = mp_pool.recv_ws(wait_ws)
                    if kind == "begin":
                        mf_batch = []
                        for w, st_w in res_map.items():
                            w_state[w] = st_w[:5]
                            if st_w[5]:
                                mf_batch.extend(st_w[5])
                        _flush_mf(mf_batch)
                    elif kind == "dec":
                        mf_batch = []
                        for w, (ep_stats, next_dec, next_t, next_phi, next_nc, next_trim, next_mf) in res_map.items():
                            if ep_stats:
                                _record_eps(ep_stats)
                            w_state[w] = (next_dec, next_t, next_phi, next_nc, next_trim)
                            if next_mf:
                                mf_batch.extend(next_mf)
                        _flush_mf(mf_batch)
                    elif kind == "combat_apply":
                        any_still_c = False
                        mf_batch = []
                        for w, (ep_stats, still_c, next_dec, next_t, next_phi, next_nc, next_trim, next_mf) in res_map.items():
                            if ep_stats:
                                _record_eps(ep_stats)
                            if still_c:
                                any_still_c = True
                                w_state[w] = ([], None, w_state[w][2], next_nc, (1, 1, 1))
                            else:
                                prev_ch = w_state[w][2]
                                merged_ch = (prev_ch + next_phi) if (prev_ch and next_phi) else (next_phi or prev_ch)
                                w_state[w] = (next_dec, next_t, merged_ch, next_nc, next_trim)
                                if next_mf:
                                    mf_batch.extend(next_mf)
                        _flush_mf(mf_batch)
                        if any_still_c:
                            mp_pool.combat_prep_send(ws, use_sh_now)
                            g_inflight[g_i] = ("combat_prep", ws)
                            continue
                    elif kind == "combat_prep":
                        preps = [res_map[w] for w in ws]
                        all_scens = []
                        all_rmeta = []
                        all_gidx = []
                        counts_c = []
                        sh_b_parts = []
                        sh_q_counts = []
                        sh_metas = []
                        for w_id, (active_c, fur_done, scens_w, sh_pack, rmeta_w) in zip(ws, preps):
                            counts_c.append(len(active_c))
                            if is_pl_be:
                                if active_c:
                                    off_w = mp_pool.offsets[w_id]
                                    all_gidx.extend(off_w + li for li in active_c)
                            elif scens_w:
                                all_scens.extend(scens_w)
                                if rmeta_w:
                                    all_rmeta.extend(rmeta_w)
                            if use_sh_now and sh_pack is not None:
                                sh_b_w, meta_w, fin_w, npots_w = sh_pack
                                sh_metas.append((len(active_c), meta_w, fin_w, npots_w))
                                if sh_b_w is not None:
                                    sh_b_parts.append(sh_b_w)
                                    sh_q_counts.append(sh_b_w["glob"].shape[0])
                                else:
                                    sh_q_counts.append(0)
                            else:
                                sh_metas.append(None)
                                sh_q_counts.append(0)
                        n_active_tot = len(all_gidx) if is_pl_be else len(all_scens)
                        if n_active_tot == 0 and not any(p[1] for p in preps):
                            g_inflight[g_i] = None
                            continue
                        goals_all = None
                        if use_sh_now and n_active_tot > 0:
                            if sh_b_parts:
                                sh_keys = sh_b_parts[0].keys()
                                sh_b_all = {k: np.concatenate([p[k] for p in sh_b_parts], axis=0) for k in sh_keys}
                                with torch.no_grad():
                                    v_logits = s_net.eval_state(sh_b_all, dev=DEV, amp=amp)
                                    v_win_all = torch.sigmoid(v_logits.float()).cpu().numpy()
                            else:
                                v_win_all = np.empty(0, np.float32)
                            g_parts = []
                            q_off = 0
                            for w_m, q_cnt in zip(sh_metas, sh_q_counts):
                                if w_m is not None:
                                    _, meta_w, fin_w, npots_w = w_m
                                    g_parts.append(unpack_shadow_goals(v_win_all[q_off:q_off + q_cnt], meta_w, fin_w, npots_w))
                                    q_off += q_cnt
                            if g_parts:
                                goals_all = {k: np.concatenate([g[k] for g in g_parts], axis=0) for k in g_parts[0]}
                        if is_real_be:
                            if n_active_tot > 0:
                                ocs_all, hps_all, det_all = backend.resolve_scens_raw(
                                    all_scens, all_rmeta, sub_goals=goals_all, seed=int(rng.integers(0, 1 << 31))
                                )
                            else:
                                ocs_all = hps_all = det_all = None
                            payloads = []
                            c_off = 0
                            for idx_w, (active_c, fur_done, _, _, _) in enumerate(preps):
                                k_c = counts_c[idx_w]
                                res_w = (ocs_all[c_off:c_off + k_c], hps_all[c_off:c_off + k_c], det_all[c_off:c_off + k_c]) if k_c > 0 else None
                                payloads.append((active_c, fur_done, res_w))
                                c_off += k_c
                            mp_pool.combat_apply_real_send(ws, payloads, prog_w, _char_probs(), need_phi=use_pbrs_now)
                            g_inflight[g_i] = ("combat_apply", ws)
                            continue
                        if n_active_tot > 0:
                            if is_pl_be:
                                P_all, PK_all, SR_all, R_all = backend.predict_shm_rows(
                                    mp_pool.pl_comb, np.asarray(all_gidx, np.int64), sub_goals=goals_all
                                )
                            else:
                                P_all, PK_all, SR_all, R_all = backend.predict_raw(all_scens, sub_goals=goals_all, rng=rng)
                        else:
                            P_all = PK_all = SR_all = R_all = None
                        payloads = []
                        c_off = 0
                        for idx_w, (active_c, fur_done, _, _, _) in enumerate(preps):
                            k_c = counts_c[idx_w]
                            if k_c > 0:
                                rt_w = goals_all["relic_goals"][c_off:c_off + k_c, :, 0] if goals_all is not None else None
                                payloads.append((active_c, fur_done, P_all[c_off:c_off + k_c], PK_all[c_off:c_off + k_c], SR_all[c_off:c_off + k_c], R_all[c_off:c_off + k_c], rt_w))
                                c_off += k_c
                            else:
                                payloads.append((active_c, fur_done, None, None, None, None, None))
                        mp_pool.combat_apply_send(ws, payloads, prog_w, _char_probs(), need_phi=use_pbrs_now)
                        g_inflight[g_i] = ("combat_apply", ws)
                        continue

                    # Decide next op for group `g_i` (majority scheduling: dec >= comb -> GPU policy; else combat prep)
                    n_dec = sum(len(w_state[w][0]) for w in ws)
                    n_comb = sum(w_state[w][3] for w in ws)
                    if n_dec == 0 and n_comb == 0:
                        g_inflight[g_i] = None
                        continue
                    if n_dec > 0 and ((n_dec >= max(24, int(0.06 * (n_dec + n_comb))) if is_real_be else n_dec >= n_comb) or n_comb == 0):
                        active_ws = [w for w in ws if w_state[w][0]]
                        t_arr = np.concatenate([w_state[w][1] for w in active_ws], axis=0)
                        idx_arr = np.concatenate([np.asarray(w_state[w][0], np.int64) + mp_pool.offsets[w] for w in active_ws], axis=0)
                        if use_pbrs_now and not is_pl_be:
                            for w in active_ws:
                                ch = w_state[w][2]
                                if ch:
                                    off = mp_pool.offsets[w]
                                    for _, li, base in ch:
                                        pbrs_scens.append(base)
                                        cur_sig_id[off + li] = len(pbrs_scens) - 1
                            b_phi_id[t_arr, idx_arr] = cur_sig_id[idx_arr]
                        g_n = e1 - e0
                        local_idx = idx_arr - e0
                        g_trim = (
                            max(w_state[w][4][0] for w in ws),
                            max(w_state[w][4][1] for w in ws),
                            max(w_state[w][4][2] for w in ws),
                        )
                        slab_t, slab_spec = mp_pool.pol_slab(g_i)
                        with torch.no_grad():
                            lg_all, vl_all = run_net.eval_policy_slab(slab_t, slab_spec, g_trim, dev=DEV, amp=amp)
                            if len(local_idx) == g_n:
                                lg, vl = lg_all, vl_all
                            else:
                                idx_t = torch.from_numpy(local_idx).to(DEV, non_blocking=True)
                                lg, vl = lg_all[idx_t], vl_all[idx_t]
                            lp = F.log_softmax(lg.float(), dim=-1)
                            act = torch.multinomial(lp.exp(), 1).squeeze(1)
                            logp = lp.gather(1, act.unsqueeze(1)).squeeze(1)
                            v_p = torch.sigmoid(vl.float())
                            # Single packed D2H sync for [act, logp, v_p]
                            pack_np = torch.stack([act.float(), logp, v_p], dim=0).cpu().numpy()
                        act_np = pack_np[0].astype(np.int64)
                        b_act[t_arr, idx_arr] = act_np
                        b_logp[t_arr, idx_arr] = pack_np[1]
                        b_val[t_arr, idx_arr] = pack_np[2]

                        dec_lists = {w: w_state[w][0] for w in active_ws}
                        acts_by_w = {}
                        pos = 0
                        for w in active_ws:
                            k_w = len(dec_lists[w])
                            acts_by_w[w] = act_np[pos:pos + k_w]
                            pos += k_w
                        sent_ws = mp_pool.dec_step_send(ws, dec_lists, acts_by_w, prog_w, _char_probs(), need_phi=use_pbrs_now)
                        g_inflight[g_i] = ("dec", sent_ws)
                    else:
                        mp_pool.combat_prep_send(ws, use_sh_now)
                        g_inflight[g_i] = ("combat_prep", ws)

            t_pbrs0 = time.time()
            with torch.no_grad():
                enc_res = mp_pool.encode_all(need_phi=use_pbrs_now)
                _flush_mf([j for _, _, _, mj in enc_res if mj for j in mj])
                if is_real_be and a.real_boss_probe and prog_w > 0.0 and hasattr(backend, "eval_boss_probe"):
                    mp_dead_probes = []
                    for _phi_w, _tr, dp_w, _mj in enc_res:
                        if dp_w:
                            mp_dead_probes.extend(dp_w)
                    if mp_dead_probes:
                        p_scores = backend.eval_boss_probe([x[2] for x in mp_dead_probes], seed=a.seed + upd * 997)
                        for (ti, gi, _sc, act_k, bp_k), sc_v in zip(mp_dead_probes, p_scores):
                            boss_b = 1.0 if (act_k >= 2 and bp_k >= 1) else (0.45 if act_k >= 2 else 0.0)
                            b_rew[ti, gi] = prog_w * (0.65 * float(sc_v) + 0.35 * boss_b)
                if use_pbrs_now:
                    if is_pl_be:
                        parts = []
                        per_e = mp_pool.pbrs_per_env
                        for w, (cnt_w, _tr, _dp, _mj) in enumerate(enc_res):
                            if cnt_w > 0:
                                b0 = mp_pool.offsets[w] * per_e
                                parts.append(np.arange(b0, b0 + cnt_w, dtype=np.int64))
                        if parts:
                            used_slots = np.concatenate(parts)
                            new_vals = backend.predict_pbrs_shm(mp_pool.pl_pbrs, used_slots, PBRS_PROBES)
                            slot_vals = np.zeros(N * per_e, np.float32)
                            slot_vals[used_slots] = new_vals
                            pid_m = mp_pool.phi_id
                            cpid = mp_pool.cur_phi_id
                            b_phi[:] = np.where(pid_m >= 0, slot_vals[np.maximum(pid_m, 0)], prev_phi_val[None, :])
                            deck_phi_cache[:] = np.where(cpid >= 0, slot_vals[np.maximum(cpid, 0)], prev_phi_val)
                        else:
                            b_phi[:] = prev_phi_val[None, :]
                        last_phi = deck_phi_cache.copy()
                    else:
                        for w, (ch, _tr, _dp, _mj) in enumerate(enc_res):
                            if ch:
                                off = mp_pool.offsets[w]
                                for _, li, base in ch:
                                    pbrs_scens.append(base)
                                    cur_sig_id[off + li] = len(pbrs_scens) - 1
                        new_vals = _eval_pbrs_batch(pbrs_scens)
                        if len(new_vals) > 0:
                            b_phi[:] = np.where(b_phi_id >= 0, new_vals[np.maximum(b_phi_id, 0)], prev_phi_val[None, :])
                            deck_phi_cache[:] = np.where(cur_sig_id >= 0, new_vals[np.maximum(cur_sig_id, 0)], prev_phi_val)
                        else:
                            b_phi[:] = prev_phi_val[None, :]
                        last_phi = deck_phi_cache.copy()
                else:
                    last_phi = np.zeros(N, np.float32)
                last_vls = []
                for g_i, (ws, _e0, _e1) in enumerate(groups_spec):
                    g_trim = (
                        max(enc_res[w][1][0] for w in ws),
                        max(enc_res[w][1][1] for w in ws),
                        max(enc_res[w][1][2] for w in ws),
                    )
                    slab_t, slab_spec = mp_pool.pol_slab(g_i)
                    _, g_vl = run_net.eval_policy_slab(slab_t, slab_spec, g_trim, dev=DEV, amp=amp)
                    last_vls.append(g_vl.clone())
                last_vl = torch.cat(last_vls, dim=0) if len(last_vls) > 1 else last_vls[0]
                last_val = torch.sigmoid(last_vl.float()).cpu().numpy()
            t_pbrs = time.time() - t_pbrs0
        else:
            env_t = np.zeros(N, np.int32)
            pending_combat = np.zeros(N, np.bool_)
            REAL_PROBES = ((2, 42, "AEONGLASS_BOSS"), (2, 42, "QUEEN_BOSS"), (2, 42, "TEST_SUBJECT_BOSS"))
            dead_probes: list[tuple[int, int, dict, int, int]] = []
            probe_ctr = upd * 10000
            while True:
                dec_idx = [i for i in range(N) if env_t[i] < T and not pending_combat[i]]
                if dec_idx:
                    d_envs = [vec.envs[i] for i in dec_idx]
                    if mf_ext is not None:
                        mf_ext.update_envs(d_envs)
                    b_np = encode_run_batch(d_envs)
                    t_arr = env_t[dec_idx]
                    idx_arr = np.asarray(dec_idx, np.int64)
                    for k, v in b_np.items():
                        buf[k][t_arr, idx_arr] = v
                    with torch.no_grad():
                        lg, vl = run_net.eval_policy(b_np, dev=DEV, amp=amp)
                        lp = F.log_softmax(lg.float(), dim=-1)
                        act = torch.multinomial(lp.exp(), 1).squeeze(1)
                        logp = lp.gather(1, act.unsqueeze(1)).squeeze(1)
                        v_p = torch.sigmoid(vl.float())
                    act_np = act.cpu().numpy()
                    b_act[t_arr, idx_arr] = act_np
                    b_logp[t_arr, idx_arr] = logp.cpu().numpy()
                    b_val[t_arr, idx_arr] = v_p.cpu().numpy()

                    for pos, i in enumerate(dec_idx):
                        e = vec.envs[i]
                        ti = int(env_t[i])
                        e.step(int(act_np[pos]))
                        if e.done:
                            if (not e.won) and a.real_boss_probe and prog_w > 0.0 and hasattr(backend, "eval_boss_probe"):
                                act_p, fl_p, enc_p = REAL_PROBES[probe_ctr % len(REAL_PROBES)]
                                dead_probes.append((ti, i, e.make_probe_scenario(enc_p, act=act_p, floor=fl_p, hp_frac=0.85, seed_tag=probe_ctr), e.act, e.boss_phase))
                                probe_ctr += 1
                                b_rew[ti, i] = 0.0
                            else:
                                b_rew[ti, i] = _shape_done(e, prog_w)
                            b_done[ti, i] = 1.0
                            w = 1.0 if e.won else 0.0
                            ep_wins.append(w)
                            ep_floors.append(e.floor)
                            if e.character in ep_char_wins:
                                ep_char_wins[e.character].append(w)
                            _reset_vec_env(e)
                            env_t[i] = ti + 1
                        elif e.stage == "combat":
                            pending_combat[i] = True
                        else:
                            b_rew[ti, i] = 0.0
                            b_done[ti, i] = 0.0
                            env_t[i] = ti + 1
                    continue

                c_idx = [i for i in range(N) if pending_combat[i]]
                if not c_idx:
                    break
                active_c = c_idx
                while active_c:
                    c_envs = [vec.envs[i] for i in active_c]
                    goals = shadow_fn(c_envs) if shadow_fn is not None else None
                    backend.resolve_batch(c_envs, goals_list=goals, rng=vec.rng)
                    next_c = []
                    for i in active_c:
                        e = vec.envs[i]
                        if e.stage == "combat" and not e.done:
                            next_c.append(i)
                        else:
                            ti = int(env_t[i])
                            if e.done:
                                if (not e.won) and a.real_boss_probe and prog_w > 0.0 and hasattr(backend, "eval_boss_probe"):
                                    act_p, fl_p, enc_p = REAL_PROBES[probe_ctr % len(REAL_PROBES)]
                                    dead_probes.append((ti, i, e.make_probe_scenario(enc_p, act=act_p, floor=fl_p, hp_frac=0.85, seed_tag=probe_ctr), e.act, e.boss_phase))
                                    probe_ctr += 1
                                    b_rew[ti, i] = 0.0
                                else:
                                    b_rew[ti, i] = _shape_done(e, prog_w)
                                b_done[ti, i] = 1.0
                                w = 1.0 if e.won else 0.0
                                ep_wins.append(w)
                                ep_floors.append(e.floor)
                                if e.character in ep_char_wins:
                                    ep_char_wins[e.character].append(w)
                                _reset_vec_env(e)
                            else:
                                b_rew[ti, i] = 0.0
                                b_done[ti, i] = 0.0
                            pending_combat[i] = False
                            env_t[i] = ti + 1
                    active_c = next_c

            if dead_probes:
                t_pr0 = time.time()
                p_scores = backend.eval_boss_probe([x[2] for x in dead_probes], seed=a.seed + upd * 997)
                for (ti, i, _sc, act_k, bp_k), sc_v in zip(dead_probes, p_scores):
                    boss_b = 1.0 if (act_k >= 2 and bp_k >= 1) else (0.45 if act_k >= 2 else 0.0)
                    b_rew[ti, i] = prog_w * (0.65 * float(sc_v) + 0.35 * boss_b)
                t_pbrs = time.time() - t_pr0

            with torch.no_grad():
                if mf_ext is not None:
                    mf_ext.update_envs(vec.envs)
                last_np = encode_run_batch(vec.envs)
                if N <= pol_b:
                    _, last_vl = run_net.eval_policy(last_np, dev=DEV, amp=amp)
                else:
                    last_vl = torch.cat([
                        run_net.eval_policy({k: v[s0:s0 + pol_b] for k, v in last_np.items()}, dev=DEV, amp=amp)[1]
                        for s0 in range(0, N, pol_b)
                    ], dim=0)
                last_val = torch.sigmoid(last_vl.float()).cpu().numpy()
                last_phi = np.zeros(N, np.float32)

        # Undiscounted GAE (gamma=1.0 for pure P(win the run)):
        # - `ret` trains V_net(s) on pure uncorrupted return (preserving exact V_macro calibration)
        # - `adv` optionally adds annealed non-terminal permanent deck-power deltas `pbrs_w * nonterm * (D(s') - D(s))`
        #   (zero HP/gold/potion bias, zero terminal death penalty, anneals to 0 at recent_win >= 0.40)
        adv_true = np.empty((T, N), np.float32)
        adv_pol = np.empty((T, N), np.float32)
        gae_t = np.zeros(N, np.float32)
        gae_p = np.zeros(N, np.float32)
        pbrs_w = a.pbrs_coef * max(0.0, 1.0 - recent_win / 0.40) if use_pbrs_now else 0.0
        for t in range(T - 1, -1, -1):
            nonterm = 1.0 - b_done[t]
            next_v = last_val if t == T - 1 else b_val[t + 1]
            delta_t = b_rew[t] + a.gamma * next_v * nonterm - b_val[t]
            gae_t = delta_t + a.gamma * a.gae_lam * nonterm * gae_t
            adv_true[t] = gae_t
            if pbrs_w > 0.0:
                next_phi = last_phi if t == T - 1 else b_phi[t + 1]
                delta_p = delta_t + pbrs_w * nonterm * (next_phi - b_phi[t])
                gae_p = delta_p + a.gamma * a.gae_lam * nonterm * gae_p
                adv_pol[t] = gae_p
            else:
                adv_pol[t] = gae_t
        ret = np.clip(adv_true + b_val, 0.0, 1.0)
        adv = adv_pol

        t_roll = time.time() - t0 - t_pbrs
        t_upd0 = time.time()
        B_tot = T * N
        flat_b = {k: v.reshape((B_tot,) + v.shape[2:]) for k, v in buf.items()}
        f_choice = (flat_b["opt_mask"].sum(1) > 1).astype(np.float32)
        # Move entire pinned rollout buffer slab in ONE single `cudaMemcpyAsync` (~105 MB / ~4ms!)
        if buf_gpu_slab is not None:
            buf_gpu_slab.copy_(mp_pool.buf_slab_t, non_blocking=True)
            flat_gpu = StaticMacroRunner._unpack_slab_gpu(buf_gpu_slab, mp_pool.buf_flat_gpu_spec)
        else:
            flat_gpu = {k: torch.from_numpy(v).to(DEV, non_blocking=True) for k, v in flat_b.items()}
        act_gpu = torch.from_numpy(b_act.reshape(B_tot)).to(DEV, non_blocking=True)
        logp_gpu = torch.from_numpy(b_logp.reshape(B_tot)).to(DEV, non_blocking=True)
        adv_gpu = torch.from_numpy(adv.reshape(B_tot)).to(DEV, non_blocking=True)
        ret_gpu = torch.from_numpy(ret.reshape(B_tot)).to(DEV, non_blocking=True)
        ch_gpu = torch.from_numpy(f_choice).to(DEV, non_blocking=True)

        # Precompute per-row active token lengths on CPU once per update (zero GPU sync during minibatch trimming!)
        d_lens = (flat_b["deck_cid"] > 0).sum(1)
        r_lens = (flat_b["rel_id"] > 0).sum(1)
        m_lens = flat_b["map_tok_mask"].sum(1)
        o_lens = flat_b["opt_mask"].sum(1)
        ent_lens = (
            1 + (flat_b["boss_id"] > 0).sum(1) + (flat_b["rem_elite_id"] > 0).sum(1)
            + d_lens + r_lens + (flat_b["pot_id"] > 0).sum(1) + m_lens
        )

        # Precompute frozen reference log-probs ONCE per update ONLY on choice rows (`f_choice > 0.5`)
        ref_kl_now = a.ref_kl_coef * max(0.0, 1.0 - recent_win / max(a.ref_kl_zero_win, 1e-6)) if (ref_net is not None and a.ref_kl_coef > 0.0) else 0.0
        ref_lp_gpu = None
        if ref_net is not None and ref_kl_now > 0.0:
            ref_lp_gpu = torch.zeros((B_tot, flat_gpu["opt_mask"].shape[1]), dtype=torch.float16, device=DEV)
            ch_idx_np = np.flatnonzero(f_choice > 0.5)
            if len(ch_idx_np) > 0:
                ch_idx_t = torch.from_numpy(ch_idx_np).to(DEV, non_blocking=True)
                with torch.no_grad(), torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    for r0 in range(0, len(ch_idx_np), 2048):
                        r1 = min(r0 + 2048, len(ch_idx_np))
                        sub_i = ch_idx_t[r0:r1]
                        sub_np = ch_idx_np[r0:r1]
                        r_trim = (max(1, int(d_lens[sub_np].max())), max(1, int(r_lens[sub_np].max())), max(1, int(m_lens[sub_np].max())))
                        r_ent = int(ent_lens[sub_np].max())
                        r_opt = max(1, int(o_lens[sub_np].max()))
                        rb = {k: v[sub_i] for k, v in flat_gpu.items()}
                        rlg = run_ref.eval_policy_gpu(rb, r_trim, max_ent=r_ent, max_opt=r_opt)[0]
                        ref_lp_gpu[sub_i] = F.log_softmax(rlg.float(), dim=-1).to(torch.float16)

        net.train()
        st_gpu = torch.zeros(6, device=DEV, dtype=torch.float64)
        nb = 0
        vl_st_stride = max(1, int(round(1.0 / max(a.vl_st_frac, 1e-3)))) if a.vl_st_ep0 else 1
        opt_step = (upd - 1) * a.epochs * ((B_tot + a.mb - 1) // a.mb)
        for _ep in range(a.epochs):
            # Epoch-level GPU shuffle once per epoch -> zero-copy contiguous minibatch slices
            perm_np = rng.permutation(B_tot)
            perm_t = torch.from_numpy(perm_np).to(DEV, non_blocking=True)
            ep_gpu = {k: v[perm_t] for k, v in flat_gpu.items()}
            ep_act = act_gpu[perm_t]
            ep_logp = logp_gpu[perm_t]
            ep_adv = adv_gpu[perm_t]
            ep_ret = ret_gpu[perm_t]
            ep_ch = ch_gpu[perm_t]
            ep_ref_lp = ref_lp_gpu[perm_t] if ref_lp_gpu is not None else None
            d_l_ep = d_lens[perm_np]
            r_l_ep = r_lens[perm_np]
            m_l_ep = m_lens[perm_np]
            e_l_ep = ent_lens[perm_np]
            o_l_ep = o_lens[perm_np]
            for mb_i, s0 in enumerate(range(0, B_tot, a.mb)):
                s1 = min(s0 + a.mb, B_tot)
                mb_trim = (
                    max(1, int(d_l_ep[s0:s1].max())),
                    max(1, int(r_l_ep[s0:s1].max())),
                    max(1, int(m_l_ep[s0:s1].max())),
                )
                mb_ent = int(e_l_ep[s0:s1].max())
                mb_opt = max(1, int(o_l_ep[s0:s1].max()))
                bt = {k: v[s0:s1] for k, v in ep_gpu.items()}
                at = ep_act[s0:s1]
                old_lp = ep_logp[s0:s1]
                adv_t = ep_adv[s0:s1]
                ret_t = ep_ret[s0:s1]
                ch_t = ep_ch[s0:s1]
                # Per-character choice-only advantage normalization (prevents strong chars from crushing weaker chars + excludes forced steps!)
                adv_norm = torch.zeros_like(adv_t)
                ch_bool = ch_t > 0.5
                if ch_bool.any():
                    g_vals = adv_t[ch_bool]
                    g_mean = g_vals.mean()
                    g_std = g_vals.std(unbiased=False) + 1e-8
                    cids = bt["char_id"].long()
                    for ci in range(len(CHARACTERS)):
                        cm = ch_bool & (cids == ci)
                        if int(cm.sum().item()) >= 16:
                            cv = adv_t[cm]
                            adv_norm[cm] = (cv - cv.mean()) / (cv.std(unbiased=False) + 1e-8)
                        elif cm.any():
                            adv_norm[cm] = (adv_t[cm] - g_mean) / g_std
                adv_t = adv_norm

                train_st_now = (not a.vl_st_ep0) or (_ep == 0 and (mb_i % vl_st_stride == 0))
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if train_st_now:
                        lg, vl, vl_state = run_net.train_both(bt, mb_trim, max_ent=mb_ent, max_opt=mb_opt)
                    else:
                        lg, vl = run_net.train_pol(bt, mb_trim, max_ent=mb_ent, max_opt=mb_opt)
                        vl_state = None

                lp = F.log_softmax(lg.float(), dim=-1)
                new_lp = lp.gather(1, at.unsqueeze(1)).squeeze(1)
                ratio = (new_lp - old_lp).exp()
                ch_sum = ch_t.sum().clamp(min=1.0)
                pg_loss = (torch.maximum(-adv_t * ratio, -adv_t * ratio.clamp(1.0 - a.clip, 1.0 + a.clip)) * ch_t).sum() / ch_sum
                ent = -(lp.exp() * lp.clamp(min=-30.0)).sum(1)
                ent_loss = (ent * ch_t).sum() / ch_sum

                # Unbiased BCE value loss on GAE returns (avoids right-censoring bias against long winning runs!)
                vf_opt = F.binary_cross_entropy_with_logits(vl.float(), ret_t)
                if vl_state is not None:
                    vf_st = F.binary_cross_entropy_with_logits(vl_state.float(), ret_t)
                    vf_loss = 0.5 * vf_opt + 0.5 * vf_st
                else:
                    vf_loss = vf_opt

                loss = pg_loss + a.vf_coef * vf_loss - ent_now * ent_loss
                if ep_ref_lp is not None and ref_kl_now > 0.0:
                    om_f = bt["opt_mask"].float()
                    ref_lp = ep_ref_lp[s0:s1].float()
                    if a.ref_kl_mode == "forward":
                        kl_ref = ((ref_lp.exp() * om_f) * (ref_lp - lp).clamp(-20.0, 20.0)).sum(1)
                    elif a.ref_kl_mode == "sym":
                        kl_rev = ((lp.exp() * om_f) * (lp - ref_lp).clamp(-20.0, 20.0)).sum(1)
                        kl_fwd = ((ref_lp.exp() * om_f) * (ref_lp - lp).clamp(-20.0, 20.0)).sum(1)
                        kl_ref = 0.5 * (kl_rev + kl_fwd)
                    else:
                        kl_ref = ((lp.exp() * om_f) * (lp - ref_lp).clamp(-20.0, 20.0)).sum(1)
                    kl_w = ch_t
                    if ref_scr_mask_gpu is not None:
                        n_scr = int(ref_scr_mask_gpu.shape[0])
                        scr_idx = (bt["glob"][:, 13] * (n_scr - 1)).round().long().clamp(0, n_scr - 1)
                        kl_w = ch_t * ref_scr_mask_gpu[scr_idx]
                    loss = loss + ref_kl_now * ((kl_ref * kl_w).sum() / kl_w.sum().clamp(min=1.0))
                if a.z_loss > 0.0:
                    om_f = bt["opt_mask"].float()
                    lg_m = lg.float().masked_fill(~bt["opt_mask"], 0.0)
                    loss = loss + a.z_loss * ((lg_m * lg_m).sum() / om_f.sum().clamp(min=1.0))
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net_params, 1.0)
                opt.step()

                if ema_net is not None:
                    opt_step += 1
                    decay = min(a.ema, (1.0 + opt_step) / (10.0 + opt_step))
                    with torch.no_grad():
                        torch._foreach_mul_(ema_params, decay)
                        torch._foreach_add_(ema_params, net_params, alpha=1.0 - decay)

                with torch.no_grad():
                    kl = ((old_lp - new_lp) * ch_t).sum() / ch_sum
                    clipfrac = (((ratio - 1.0).abs() > a.clip).float() * ch_t).sum() / ch_sum
                    st_gpu[0] += pg_loss.detach()
                    st_gpu[1] += vf_loss.detach()
                    st_gpu[2] += ent_loss.detach()
                    st_gpu[3] += kl
                    st_gpu[4] += clipfrac
                    st_gpu[5] += torch.sigmoid(vl.detach().float()).mean()
                nb += 1

        st = st_gpu.cpu().numpy()
        t_upd = time.time() - t_upd0
        total_steps += B_tot
        dt = time.time() - t0
        if upd == 1 or upd % a.log_every == 0 or upd == a.updates:
            st /= max(nb, 1)
            w_m = float(np.mean(ep_wins[-400:])) if ep_wins else 0.0
            f_m = float(np.mean(ep_floors[-400:])) if ep_floors else 0.0
            print(f"upd {upd}/{a.updates} steps {total_steps:,} ({B_tot / max(dt, 1e-6):,.0f}/s, {dt:.2f}s [r={t_roll:.2f} p={t_pbrs:.2f} u={t_upd:.2f}]) | "
                  f"runs={len(ep_wins)} win={w_m:.3f} floor={f_m:.1f} pw={prog_w:.2f} v={st[5]:.3f} | "
                  f"pg={st[0]:+.4f} vf={st[1]:.4f} ent={st[2]:.3f} kl={st[3]:.4f} clip={st[4]:.2f} lr={lr_now:.2e}", flush=True)

        stop_early = False
        if a.eval_every > 0 and (upd % a.eval_every == 0 or upd == a.updates):
            ev_net = ema_net if ema_net is not None else net
            if teacher_be is not None:
                rec_sc: list[dict] = []
                ev = evaluate_runs(ev_net, teacher_be, n_runs=a.eval_runs, seed=9100 + upd, character=a.character, use_shadow=a.use_shadow, dev=DEV, single_boss=a.single_boss, record_scens=rec_sc, mf_ext=mf_ext)
                bc_t = " ".join(f"{k[:3]}={v:.2f}(f{ev['by_char_floor'][k]:.0f})" for k, v in ev["by_char"].items())
                print(f"  eval(pred_fs, n={ev['n']}, {ev['dt']:.1f}s): win={ev['win']:.3f} act={ev['act']:.2f} floor={ev['floor']:.1f} "
                      f"a2={ev['a2_clear']:.2f} a3b1={ev['a3b1_clear']:.2f} deck={ev['deck']:.1f}(b{ev['basics']:.1f}/u{ev['upgs']:.1f}) "
                      f"h/s={ev['heals']}/{ev['smiths']} rem={ev['shop_rems']} sk={ev['card_skips']}/{ev['card_takes']+ev['card_skips']} | {bc_t}", flush=True)
                _refresh_pred_lite(rec_sc, seed_tag=7000 + upd)
            else:
                ev_bp = backplay_snaps if (backplay_snaps and a.backplay_frac >= 0.5) else None
                ev = evaluate_runs(ev_net, backend, n_runs=a.eval_runs, seed=9100, character=a.character, use_shadow=a.use_shadow, dev=DEV, single_boss=a.single_boss, backplay_snaps=ev_bp, mf_ext=mf_ext)
                ev_tag = f"{a.backend},bp_a{a.backplay_act}" if ev_bp else a.backend
                bc = " ".join(f"{k[:3]}={v:.2f}(f{ev['by_char_floor'][k]:.0f})" for k, v in ev["by_char"].items())
                print(f"  eval({ev_tag}, n={ev['n']}, {ev['dt']:.1f}s): win={ev['win']:.3f} act={ev['act']:.2f} floor={ev['floor']:.1f} "
                      f"a2={ev['a2_clear']:.2f} a3b1={ev['a3b1_clear']:.2f} deck={ev['deck']:.1f}(b{ev['basics']:.1f}/u{ev['upgs']:.1f}) "
                      f"h/s={ev['heals']}/{ev['smiths']} rem={ev['shop_rems']} sk={ev['card_skips']}/{ev['card_takes']+ev['card_skips']} | {bc}", flush=True)
            ev_s = float(ev["win"]) + 0.15 * float(ev["a3b1_clear"]) + 0.05 * float(ev["a2_clear"]) + 0.05 * (float(ev["floor"]) / 52.0)
            if ev_s > best_eval_s:
                imp = ev_s - best_eval_s
                first_eval = best_eval_s < 0.0
                best_eval_s = ev_s
                best_eval_win = max(best_eval_win, float(ev["win"]))
                no_imp_evals = 0 if (first_eval or imp > 0.002) else (no_imp_evals + 1)
                collapse_evals = 0
                stem, ext = os.path.splitext(a.out)
                save_macro(f"{stem}_best_ema{ext}", ev_net, net_args, total_steps)
                print(f"  [best_ema] saved {stem}_best_ema{ext} (S={ev_s:.4f})", flush=True)
            else:
                no_imp_evals += 1
                if best_eval_win >= 0.15 and float(ev["win"]) < best_eval_win - 0.10:
                    collapse_evals += 1
                else:
                    collapse_evals = 0
            if a.patience > 0 and upd >= max(16, int(0.35 * a.updates)):
                if collapse_evals >= 2:
                    print(f"  [early stop] eval win collapsed ({ev['win']:.3f} vs best {best_eval_win:.3f}); best saved at _best_ema.pt", flush=True)
                    stop_early = True
                elif no_imp_evals >= a.patience:
                    print(f"  [early stop] plateau for {no_imp_evals} evals (best_S={best_eval_s:.3f}); best saved at _best_ema.pt", flush=True)
                    stop_early = True
        elif teacher_be is not None and a.teacher_refresh_every > 0 and upd % a.teacher_refresh_every == 0:
            ev_net = ema_net if ema_net is not None else net
            rec_sc = []
            evaluate_runs(ev_net, teacher_be, n_runs=min(a.eval_runs, 96), seed=9500 + upd, character=a.character, use_shadow=False, dev=DEV, single_boss=a.single_boss, record_scens=rec_sc, mf_ext=mf_ext)
            _refresh_pred_lite(rec_sc, seed_tag=7000 + upd)

        if a.save_every > 0 and (upd % a.save_every == 0 or upd == a.updates or stop_early):
            save_macro(a.out, net, net_args, total_steps)
            if ema_net is not None:
                stem, ext = os.path.splitext(a.out)
                save_macro(f"{stem}_ema{ext}", ema_net, net_args, total_steps)
            if pl_net is not None and teacher_be is not None:
                stem, ext = os.path.splitext(a.out)
                torch.save({"net": {k: v.detach().cpu() for k, v in pl_net.state_dict().items()}, "args": dict(d=pl_net.d, e=pl_net.e, n_blocks=pl_net.n_blocks, version=getattr(pl_net, "version", 1), dropout=getattr(pl_net, "dropout", 0.0))}, f"{stem}_pred_lite{ext}")
        if stop_early:
            break

    if mp_pool is not None:
        mp_pool.close()
    print(f"done in {(time.time() - t_start) / 60:.1f} min -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["predictor", "pred_lite", "real", "heuristic"], default="predictor")
    ap.add_argument("--combat-ckpt", default=None)
    ap.add_argument("--res-ckpt", default=None, help="optional PredLiteNet residual checkpoint (res_cap>0) fused on top of --backend predictor")
    ap.add_argument("--init", default=None)
    ap.add_argument("--out", default="models/macro_v1.pt")
    ap.add_argument("--character", default=None)
    ap.add_argument("--balance-chars", action="store_true", help="oversample lagging characters proportional to (1.05 - recent_win_rate)")
    ap.add_argument("--d", type=int, default=128)
    ap.add_argument("--e", type=int, default=32)
    ap.add_argument("--layers", type=int, default=4)
    ap.add_argument("--nhead", type=int, default=4)
    ap.add_argument("--ffn-mult", type=int, default=2)
    ap.add_argument("--static-feats", action="store_true", help="include static catalog card/relic features in MacroNet")
    ap.add_argument("--map-ctx", action="store_true", help="condition MapDAGEncoder on run state (HP/gold/relics/deck/boss)")
    ap.add_argument("--init-emb-from-combat", action="store_true", help="initialize MacroNet card/relic/potion embeddings from --combat-ckpt")
    ap.add_argument("--envs", type=int, default=128)
    ap.add_argument("--horizon", type=int, default=64)
    ap.add_argument("--updates", type=int, default=400)
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--mb", type=int, default=1024)
    ap.add_argument("--lr", type=float, default=3e-4)
    ap.add_argument("--lr-floor", type=float, default=0.1)
    ap.add_argument("--wd", type=float, default=1e-4)
    ap.add_argument("--gamma", type=float, default=1.0)
    ap.add_argument("--gae-lam", type=float, default=0.985)
    ap.add_argument("--clip", type=float, default=0.2)
    ap.add_argument("--vf-coef", type=float, default=0.5)
    ap.add_argument("--ent-coef", type=float, default=0.015)
    ap.add_argument("--ent-end", type=float, default=0.002)
    ap.add_argument("--z-loss", type=float, default=0.0, help="logit L2 z-loss on legal options to prevent logit blowup / softmax death (e.g. 2e-4)")
    ap.add_argument("--ref-ckpt", default=None, help="frozen reference checkpoint (e.g. human BC) for annealed KL anchor")
    ap.add_argument("--ref-kl-coef", type=float, default=0.0, help="weight on KL anchor (anneals linearly to 0 at --ref-kl-zero-win)")
    ap.add_argument("--ref-kl-mode", choices=["reverse", "forward", "sym"], default="reverse", help="reverse=KL(pi||ref), forward=KL(ref||pi) mass-covering anti-mode-collapse, sym=0.5*(rev+fwd)")
    ap.add_argument("--ref-kl-zero-win", type=float, default=0.60, help="recent_win rate at which ref_kl_coef reaches 0.0")
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--shuffles", type=int, default=2)
    ap.add_argument("--use-shadow", action="store_true", help="derive entity goals from V_macro shadow prices before each combat")
    ap.add_argument("--shadow-warmup", type=int, default=0, help="updates to warm up V_macro before activating shadow_goals")
    ap.add_argument("--shadow-min-win", type=float, default=0.20, help="skip expensive shadow_goals during Macro PPO rollout until recent_win reaches this threshold")
    ap.add_argument("--progress-coef", type=float, default=0.40, help="cold-start floor/act progress weight (anneals to 0 as win_rate rises)")
    ap.add_argument("--progress-mode", choices=["linear", "convex", "staircase", "boss_only"], default="convex", help="staircase rewards Act 1/2/3 Boss clears smoothly; convex rewards Act 2/3 Boss kills; boss_only gives zero reward below Act 2")
    ap.add_argument("--progress-zero-win", type=float, default=0.25, help="win rate at which progress_coef reaches 0.0 (pure P(win) thereafter)")
    ap.add_argument("--pbrs-coef", type=float, default=0.0, help="annealed permanent deck-power shaping weight (zero HP/gold bias, zero death penalty)")
    ap.add_argument("--pbrs-probes", type=int, choices=[1, 2, 3, 4], default=2, help="number of boss probes per unique deck mutation (2 = Act1+Act2, 3 = +TEST_SUBJECT, 4 = +Act0)")
    ap.add_argument("--single-boss", action="store_true", help="Option B curriculum bridge: win on Act 3 Boss #1 before flipping to full A10 double-boss")
    ap.add_argument("--backplay-file", default=None, help="JSON file of human Act 2/3 start snapshots for Reverse-Act Backplay curriculum")
    ap.add_argument("--backplay-act", type=int, default=-1, help="0-indexed act filter for --backplay-file (-1 = all acts, 1 = Act 2 start, 2 = Act 3 start)")
    ap.add_argument("--backplay-frac", type=float, default=0.0, help="probability of resetting an episode from --backplay-file (anneal to 0.0 for full runs)")
    ap.add_argument("--boss-search", action="store_true", help="for --backend real: run shallow batched FastSearch on Boss fights during Macro PPO rollouts to break greedy-combat scaling bias")
    ap.add_argument("--boss-K", type=int, default=4)
    ap.add_argument("--boss-M", type=int, default=3)
    ap.add_argument("--boss-futures", type=int, default=0)
    ap.add_argument("--boss-conf-skip", type=float, default=0.85)
    ap.add_argument("--boss-min-act", type=int, default=1, help="0-indexed minimum act for --boss-search (0 = Act 1/2/3 Bosses, 1 = Act 2/3 Bosses)")
    ap.add_argument("--boss-cover", action="store_true")
    ap.add_argument("--boss-exact", action="store_true")
    ap.add_argument("--all-search", action="store_true", help="eliminate greedy combat completely: run Adaptive Micro-Search on 100%% of fights (Hallways M=2/K=4/cs=0.80, Elites/Bosses M=3/K=4/cs=0.85)")
    ap.add_argument("--hall-M", type=int, default=2)
    ap.add_argument("--hall-K", type=int, default=4)
    ap.add_argument("--hall-conf-skip", type=float, default=0.80)
    ap.add_argument("--real-boss-probe", action="store_true", help="for --backend real: evaluate every dead run's final deck in a real sts2sim Act 1/2 Boss fight for dense, un-Goodhartable terminal credit")
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--no-compile", action="store_true", help="disable static-bucket torch.compile on CUDA")
    ap.add_argument("--workers", type=int, default=-1, help="parallel CPU env/encoder workers (-1 = auto for predictor N>=64, 0 = single-process)")
    ap.add_argument("--groups", type=int, default=-1, help="async double-buffered rollout groups (-1 = auto 2 when workers>=2, 1 = synchronous)")
    ap.add_argument("--vl-st-ep0", action=argparse.BooleanOptionalAction, default=True, help="compute auxiliary V_state pass on epoch 0 only")
    ap.add_argument("--vl-st-frac", type=float, default=0.25, help="fraction of epoch-0 minibatches computing auxiliary V_state pass")
    ap.add_argument("--reset-remove", action="store_true", help="reset opt_kind_emb[REMOVE] <- CARD when resuming from a collapsed-REMOVE checkpoint")
    ap.add_argument("--teacher-ckpt", default=None, help="calibrated pred_fs teacher for live eval(pred_fs) + online PredLite trust-region refresh")
    ap.add_argument("--teacher-refresh-every", type=int, default=20, help="updates between online PredLite teacher refreshes")
    ap.add_argument("--teacher-refresh-epochs", type=int, default=12, help="in-place GPU epochs per PredLite refresh")
    ap.add_argument("--teacher-buf-max", type=int, default=20000, help="rolling replay buffer size for online PredLite refresh")
    ap.add_argument("--log-every", type=int, default=5)
    ap.add_argument("--eval-every", type=int, default=25)
    ap.add_argument("--eval-runs", type=int, default=64)
    ap.add_argument("--patience", type=int, default=0, help="early-stop after N evals without composite score improvement (0 = disabled; always saves _best_ema.pt)")
    ap.add_argument("--save-every", type=int, default=50)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--eval-real", action="store_true", help="skip training and evaluate --macro-ckpt on real sts2sim A10 runs")
    ap.add_argument("--macro-ckpt", default=None)
    a = ap.parse_args()
    if a.eval_real:
        mnet = load_macro(a.macro_ckpt, dev=DEV)
        cnet = load_combat(a.combat_ckpt)
        ev = evaluate_runs(mnet, RealCombatBackend(cnet, device=DEV, batch=1024), n_runs=a.eval_runs, seed=a.seed, character=a.character, use_shadow=a.use_shadow, dev=DEV)
        bc = " ".join(f"{k[:3]}={v:.2f}" for k, v in ev["by_char"].items())
        print(f"REAL A10 EVAL (n={ev['n']}, {ev['dt']:.1f}s): win={ev['win']:.3f} act={ev['act']:.2f} floor={ev['floor']:.1f} | {bc}", flush=True)
        return
    train(a)


if __name__ == "__main__":
    main()
