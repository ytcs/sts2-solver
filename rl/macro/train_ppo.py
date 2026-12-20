"""Clean Macro PPO over Rust `sts2.BatchMacroEnv` (zero multiprocessing, zero GPU syncs).

Uses `branchless_group_norm` per-character advantage normalization, real or oracle combat backends,
`CombatOracle` 10-d micro features, forward-KL anchoring, and EMA evaluation.

Usage:
  python -m rl.macro.train_ppo --init models/macro_v7_bc_clean.pt --combat models/exit_v14.pt --out models/macro_ppo.pt --amp
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np
import torch
import torch.nn.functional as F

import sts2
from rl.combat.models import load_combat
from rl.common.ckpt import save_ckpt
from rl.common.device import DEV, amp_ctx, configure_cuda, to_device
from rl.common.ema import EMA
from rl.common.losses import branchless_group_norm, cosine_lr, kl_anchor_loss, masked_logp, ppo_clip_loss, z_loss
from .backends import OracleCombatBackend, RealCombatBackend
from .eval import eval_macro, format_macro_report
from .models import CHARACTERS, CompiledMacroRunner, MAX_POTIONS, load_macro, load_pred_lite, snap_k_pack
from .oracle import CombatOracle
from .shadow import compute_shadow_goals


def train(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    net = load_macro(a.init, DEV).train()
    if a.init_logit_scale != 1.0:
        with torch.no_grad():
            net.opt_head[-1].weight.mul_(a.init_logit_scale)
            net.opt_head[-1].bias.mul_(a.init_logit_scale)
    ref = load_macro(a.init, DEV).eval() if a.kl_coef > 0 else None
    if ref is not None and a.init_logit_scale != 1.0:
        with torch.no_grad():
            ref.opt_head[-1].weight.mul_(a.init_logit_scale)
            ref.opt_head[-1].bias.mul_(a.init_logit_scale)
    m_args = dict(
        d=net.d, e=net.e, layers=net.layers, nhead=net.nhead, ffn_mult=net.ffn_mult,
        static_feats=net.static_feats, map_ctx=net.map_ctx, glob_dim=net.glob_dim,
        opt_enc_feat=net.opt_enc_feat, n_events=net.n_events,
    )
    ema = EMA(net, decay=a.ema) if a.ema > 0 else None
    val_params, base_params = [], []
    for nm, p in net.named_parameters():
        if "val_head" in nm:
            val_params.append(p)
        else:
            base_params.append(p)
    opt = torch.optim.AdamW(
        [{"params": base_params, "lr": a.lr}, {"params": val_params, "lr": a.lr * 5.0}],
        weight_decay=1e-3,
        fused=(DEV.type == "cuda"),
    )
    tr_runner = CompiledMacroRunner(net, dev=DEV, amp=use_amp, enable_compile=bool(a.compile))
    ref_fn = (torch.compile(lambda b_: ref(b_, policy=True, k_pack=128)[0], dynamic=False) if (ref is not None and a.compile and DEV.type == "cuda") else None)

    oracle = CombatOracle(load_pred_lite(a.oracle, DEV), DEV) if a.oracle else None
    if a.combat_mode == "oracle":
        assert oracle is not None, "--oracle required for oracle combat mode"
        backend = OracleCombatBackend(oracle, seed=a.seed)
        eval_backend = backend
    else:
        cnet = load_combat(a.combat, DEV)
        rnet = load_combat(a.roll_ckpt, DEV) if a.roll_ckpt else None
        backend = RealCombatBackend(
            cnet, mode=a.combat_mode, roll_net=rnet, M=a.M, K=a.K, roots=a.roots,
            cover=a.cover, futures=a.futures, exact_turn=a.exact_turn, conf_skip=a.conf_skip, sh=a.sh,
            leaf_turns=a.leaf_turns, boss_leaf_turns=a.boss_leaf_turns, boss_futures=a.boss_futures,
            boss_exact_turn=a.boss_exact_turn, boss_conf_skip=a.boss_conf_skip,
            boss_use_roll_net=a.boss_use_roll_net, compile_net=a.compile_net, force_potions=True, dev=DEV,
        )
        eval_backend = RealCombatBackend(
            cnet, mode=a.combat_mode, roll_net=(None if a.strong_eval else rnet), M=a.M, K=a.K, roots=a.roots,
            cover=(True if a.strong_eval else a.cover),
            futures=(max(a.futures, 64) if a.strong_eval else a.futures),
            exact_turn=(True if a.strong_eval else a.exact_turn),
            conf_skip=(1.0 if a.strong_eval else a.conf_skip), sh=False,
            leaf_turns=(2 if a.strong_eval else a.leaf_turns),
            boss_leaf_turns=(2 if a.strong_eval else a.boss_leaf_turns),
            boss_futures=(max(a.boss_futures, 64) if a.strong_eval else a.boss_futures),
            boss_exact_turn=(True if a.strong_eval else a.boss_exact_turn),
            boss_conf_skip=(1.0 if a.strong_eval else a.boss_conf_skip),
            boss_use_roll_net=(False if a.strong_eval else a.boss_use_roll_net),
            compile_net=a.compile_net, force_potions=True, dev=DEV,
        )
        if backend.fs is not None and eval_backend.fs is not None:
            eval_backend.fs._graphs = backend.fs._graphs
            eval_backend.fs._pool = backend.fs._pool
            if eval_backend.boss_fs is not None:
                eval_backend.boss_fs._graphs = backend.fs._graphs
                eval_backend.boss_fs._pool = backend.fs._pool

    snaps = json.load(open(a.backplay)) if a.backplay else None
    if snaps is not None and a.act is not None:
        snaps = [s for s in snaps if int(s.get("act", -1)) == a.act]
    val_snaps = json.load(open(a.val_backplay)) if a.val_backplay else snaps
    if val_snaps is not None and a.act is not None and a.val_backplay:
        val_snaps = [s for s in val_snaps if int(s.get("act", -1)) == a.act]
    mix_a2_snaps = json.load(open(a.mix_a2)) if a.mix_a2 else None
    mix_a3_snaps = json.load(open(a.mix_a3)) if a.mix_a3 else None

    N, T = a.envs, a.horizon
    menv = sts2.BatchMacroEnv(N, seed=a.seed, single_boss=a.single_boss)
    seed_ctr = a.seed + 10_000

    # Assign per-slot starting act & balanced character (exact 1/6 per character across F1, A2, A3 — fixes 48% Ironclad / 5% Fool skew!)
    n_a2 = int(round(N * a.mix_frac_a2)) if mix_a2_snaps else 0
    n_a3 = int(round(N * a.mix_frac_a3)) if mix_a3_snaps else 0
    n_f1 = max(0, N - n_a2 - n_a3)
    mixed_mode = (n_a2 > 0 or n_a3 > 0)
    slot_start_act = np.zeros(N, dtype=np.int64)
    slot_char = np.arange(N, dtype=np.int64) % len(CHARACTERS)
    if mixed_mode:
        slot_start_act[n_f1:n_f1 + n_a2] = 1
        slot_start_act[n_f1 + n_a2:] = 2
        slot_char[:n_f1] = np.arange(n_f1, dtype=np.int64) % len(CHARACTERS)
        slot_char[n_f1:n_f1 + n_a2] = np.arange(n_a2, dtype=np.int64) % len(CHARACTERS)
        slot_char[n_f1 + n_a2:] = np.arange(N - n_f1 - n_a2, dtype=np.int64) % len(CHARACTERS)
    elif a.act is not None:
        slot_start_act[:] = int(a.act)

    def _group_by_char(s_list: list[dict] | None) -> list[list[str]]:
        if not s_list:
            return []
        by_c: list[list[str]] = [[] for _ in range(len(CHARACTERS))]
        c_idx = {c: i for i, c in enumerate(CHARACTERS)}
        all_j = []
        for s in s_list:
            js = json.dumps(s)
            all_j.append(js)
            ci = c_idx.get(str(s.get("character", "")).upper(), -1)
            if 0 <= ci < len(CHARACTERS):
                by_c[ci].append(js)
        for ci in range(len(CHARACTERS)):
            if not by_c[ci]:
                by_c[ci] = all_j
        return by_c

    snaps_by_c = _group_by_char(snaps)
    a2_by_c = _group_by_char(mix_a2_snaps)
    a3_by_c = _group_by_char(mix_a3_snaps)

    def _pick_snaps(idxs: list[int], by_c: list[list[str]]) -> list[str]:
        out = []
        for ei in idxs:
            pool = by_c[int(slot_char[ei])]
            out.append(pool[int(rng.integers(0, len(pool)))])
        return out

    def _reset_envs(idxs: list[int]) -> None:
        nonlocal seed_ctr
        if not idxs:
            return
        if mixed_mode:
            f1_i = [ei for ei in idxs if slot_start_act[ei] == 0]
            a2_i = [ei for ei in idxs if slot_start_act[ei] == 1]
            a3_i = [ei for ei in idxs if slot_start_act[ei] == 2]
            if f1_i:
                seeds = [seed_ctr + i for i in range(len(f1_i))]
                seed_ctr += len(f1_i)
                menv.reset_indices(f1_i, seeds, [int(slot_char[ei]) for ei in f1_i])
            if a2_i:
                seeds = [seed_ctr + i for i in range(len(a2_i))]
                seed_ctr += len(a2_i)
                menv.reset_from_snapshots(a2_i, _pick_snaps(a2_i, a2_by_c), seeds)
            if a3_i:
                seeds = [seed_ctr + i for i in range(len(a3_i))]
                seed_ctr += len(a3_i)
                menv.reset_from_snapshots(a3_i, _pick_snaps(a3_i, a3_by_c), seeds)
            return
        seeds = [seed_ctr + i for i in range(len(idxs))]
        seed_ctr += len(idxs)
        if snaps_by_c:
            menv.reset_from_snapshots(idxs, _pick_snaps(idxs, snaps_by_c), seeds)
        else:
            menv.reset_indices(idxs, seeds, [int(slot_char[ei]) for ei in idxs])

    _reset_envs(list(range(N)))

    use_stream = bool(getattr(backend, "supports_streaming", False))
    in_flight: set[int] = set()
    if use_stream:
        backend.stream_open()

    # Optional zero-JSON real-combat oracle logger (--log-oracle-npz)
    orac_pending: dict[int, dict[str, np.ndarray]] = {}
    orac_pl_rows: list[dict[str, np.ndarray]] = []
    orac_oc_rows: list[np.ndarray] = []
    orac_hp_rows: list[np.ndarray] = []
    orac_pk_rows: list[np.ndarray] = []
    _off_pot = 16 + len(sts2.SETUP_RELICS)

    def _record_oracle_done(done_eis: list[int], ocs: np.ndarray, hps: np.ndarray, det: np.ndarray) -> None:
        if not a.log_oracle_npz:
            return
        for k, ei in enumerate(done_eis):
            row_pl = orac_pending.pop(ei, None)
            if row_pl is None:
                continue
            orac_pl_rows.append(row_pl)
            orac_oc_rows.append(np.array([int(ocs[k])], dtype=np.int8))
            orac_hp_rows.append(np.array([int(hps[k])], dtype=np.int32))
            # Determine which input potion slots survived (multiset match against det[k, _off_pot:_off_pot+MAX_POTIONS])
            end_pids = [int(round(float(det[k, _off_pot + j]))) for j in range(MAX_POTIONS)]
            end_pids = [p for p in end_pids if p >= 0]
            pk = np.zeros((1, MAX_POTIONS), dtype=np.float32)
            in_pids = row_pl["pot_id"][0]
            for j in range(MAX_POTIONS):
                pid = int(in_pids[j]) - 1
                if pid >= 0 and pid in end_pids:
                    pk[0, j] = 1.0
                    end_pids.remove(pid)
            orac_pk_rows.append(pk)

    # Persistent per-env episode buffers for --episodic (complete-episode MC credit assignment, zero horizon truncation)
    ep_buf: list[list[tuple[dict[str, np.ndarray], int, float, bool, int, int]]] = [[] for _ in range(N)]

    best_win = -1.0
    best_score = -1.0
    no_imp = 0
    for upd in range(1, a.updates + 1):
        t0 = time.time()
        net.eval()

        # Combat-barrier rollout collection: step all Decision envs first so ALL N envs hit Combat simultaneously
        # (batches 64-128 fights into ONE full-GPU FastSearch call instead of 32 tiny 4-fight calls -> 5-8x speedup!)
        target_steps = N * T
        chunks_obs: list[dict[str, np.ndarray]] = []
        chunks_act: list[np.ndarray] = []
        chunks_lp: list[np.ndarray] = []
        chunks_val: list[np.ndarray] = []
        chunks_valid: list[np.ndarray] = []
        chunks_cid: list[np.ndarray] = []
        chunks_sact: list[np.ndarray] = []
        done_ep_ret: list[np.ndarray] = []
        env_gidx: list[list[int]] = [[] for _ in range(N)]
        env_rew: list[list[float]] = [[] for _ in range(N)]
        env_done: list[list[float]] = [[] for _ in range(N)]
        env_val: list[list[float]] = [[] for _ in range(N)]
        n_steps = 0
        ep_wins = ep_tot = 0
        ep_by_act = [[0, 0, 0, 0] for _ in range(3)]  # [tot, win, reach_a2, reach_a3]

        def _handle_done(done_idxs: list[int]) -> None:
            nonlocal ep_wins, ep_tot, n_steps
            s = menv.summary()
            for ei in done_idxs:
                ep_tot += 1
                w = bool(s["won"][ei])
                ac = int(s["act"][ei])
                bp = int(s["boss_phase"][ei])
                fl = int(s["floor"][ei])
                sa = int(slot_start_act[ei])
                ep_wins += int(w)
                ep_by_act[sa][0] += 1
                ep_by_act[sa][1] += int(w)
                ep_by_act[sa][2] += int(ac >= 1 or w)
                ep_by_act[sa][3] += int(ac >= 2 or w)
                if w:
                    r_term = 1.0
                elif a.prog_rew > 0.0:
                    if a.prog_mode == "scaling":
                        # Un-hackable scaling reward: ZERO credit for cowardly Act-1/Act-2 floor survival.
                        # Only genuine scaling milestones pay: reaching Act 3 (beating Act 2 Boss) or beating A3 Boss #1.
                        if sa == 2:
                            r_term = a.prog_rew * (0.60 * min(bp, 1))
                        elif sa == 1:
                            r_term = a.prog_rew * (0.35 * int(ac >= 2) + 0.50 * min(bp, 1))
                        else:
                            r_term = a.prog_rew * (0.45 * int(ac >= 2) + 0.45 * min(bp, 1))
                    else:
                        if sa == 2:
                            r_term = a.prog_rew * (0.75 * min(bp, 1) + 0.25 * min(1.0, max(0.0, (fl - 33) / 14.0)))
                        elif sa == 1:
                            r_term = a.prog_rew * (0.45 * max(0, ac - 1) + 0.35 * min(bp, 1) + 0.20 * min(1.0, max(0.0, (fl - 17) / 31.0)))
                        else:
                            r_term = a.prog_rew * (0.30 * ac + 0.25 * min(bp, 1) + 0.15 * min(1.0, max(0.0, fl / 48.0)))
                else:
                    r_term = 0.0
                if a.episodic:
                    buf = ep_buf[ei]
                    ep_buf[ei] = []
                    if buf:
                        L = len(buf)
                        ep_obs_cat = {k: np.concatenate([st[0][k] for st in buf], axis=0) for k in buf[0][0].keys()}
                        chunks_obs.append(ep_obs_cat)
                        chunks_act.append(np.array([st[1] for st in buf], dtype=np.int64))
                        chunks_lp.append(np.array([st[2] for st in buf], dtype=np.float32))
                        chunks_valid.append(np.array([st[3] for st in buf], dtype=np.bool_))
                        chunks_cid.append(np.array([st[4] for st in buf], dtype=np.int64))
                        chunks_sact.append(np.array([st[5] for st in buf], dtype=np.int64))
                        # Exact discounted Monte-Carlo terminal return for EVERY step from Floor 1 to terminal!
                        pows = (a.gamma ** np.arange(L - 1, -1, -1, dtype=np.float32))
                        done_ep_ret.append((pows * float(r_term)).astype(np.float32))
                        n_steps += L
                elif env_rew[ei]:
                    env_rew[ei][-1] += r_term
                    env_done[ei][-1] = 1.0
            _reset_envs(done_idxs)

        while n_steps < target_steps:
            mac, com, done = menv.stages()
            if done:
                _handle_done(done)
                continue
            if mac:
                if oracle is not None:
                    oracle.attach(menv, mac)
                obs = menv.encode_indices(mac)
                with torch.no_grad(), amp_ctx(use_amp, DEV):
                    bt = to_device(obs, DEV)
                    lg, vl = net(bt, policy=True, k_pack=snap_k_pack(obs))
                lp = masked_logp(lg, bt["opt_mask"])
                probs = lp.exp().clamp(min=0)
                act = torch.multinomial(probs, 1).squeeze(1)
                act_np = act.cpu().numpy().astype(np.int64)
                lp_np = lp.gather(1, act.unsqueeze(1)).squeeze(1).cpu().numpy().astype(np.float32)
                val_np = torch.sigmoid(vl.float()).cpu().numpy().astype(np.float32)
                valid_np = (obs["opt_mask"].sum(axis=1) >= 2).astype(np.bool_)
                cid_np = obs["char_id"].astype(np.int64)

                if a.episodic:
                    for row_k, ei in enumerate(mac):
                        obs_row = {k: v[row_k:row_k + 1] for k, v in obs.items()}
                        ep_buf[ei].append((
                            obs_row,
                            int(act_np[row_k]),
                            float(lp_np[row_k]),
                            bool(valid_np[row_k]),
                            int(cid_np[row_k]),
                            int(slot_start_act[ei]),
                        ))
                else:
                    base_off = n_steps
                    chunks_obs.append(obs)
                    chunks_act.append(act_np)
                    chunks_lp.append(lp_np)
                    chunks_val.append(val_np)
                    chunks_valid.append(valid_np)
                    chunks_cid.append(cid_np)
                    chunks_sact.append(slot_start_act[mac])
                    for row_k, ei in enumerate(mac):
                        env_gidx[ei].append(base_off + row_k)
                        env_rew[ei].append(0.0)
                        env_done[ei].append(0.0)
                        env_val[ei].append(float(val_np[row_k]))
                    n_steps += len(mac)
                menv.step_indices(mac, act_np.astype(np.int32))
            elif com:
                if use_stream:
                    new_com = [ei for ei in com if ei not in in_flight]
                    if new_com:
                        if a.log_oracle_npz:
                            pl_c = menv.encode_pending_combats(new_com)
                            for rk, ei in enumerate(new_com):
                                orac_pending[ei] = {k: v[rk:rk + 1] for k, v in pl_c.items()}
                        goals = compute_shadow_goals(menv, new_com, net if a.use_shadow else None, fast=True, dev=DEV, amp=use_amp)
                        backend.stream_enqueue(menv, new_com, goals=goals)
                        in_flight.update(new_com)
                    if not in_flight:
                        break
                    done_eis, ocs, hps, det = backend.stream_step_until_done(min_done=max(1, min(16, len(in_flight) // 4)))
                    if done_eis:
                        _record_oracle_done(done_eis, ocs, hps, det)
                        menv.apply_combat_rows(done_eis, ocs, hps, det)
                        in_flight.difference_update(done_eis)
                else:
                    goals = compute_shadow_goals(menv, com, net if a.use_shadow else None, fast=True, dev=DEV, amp=use_amp)
                    backend.resolve(menv, com, goals=goals)
            else:
                break

        # Finalize any newly-done envs before bootstrapping
        _, _, done = menv.stages()
        if done:
            _handle_done(done)

        # Bootstrap final value & compute exact per-env GAE (or exact full-episode MC in --episodic mode)
        M = n_steps
        flat_obs = {k: np.concatenate([c[k] for c in chunks_obs], axis=0) for k in chunks_obs[0].keys()}
        act_np_all = np.concatenate(chunks_act, axis=0)
        lp_np_all = np.concatenate(chunks_lp, axis=0)
        valid_np_all = np.concatenate(chunks_valid, axis=0)
        cid_np_all = np.concatenate(chunks_cid, axis=0)
        sact_np_all = np.concatenate(chunks_sact, axis=0)

        with torch.no_grad():
            if a.episodic:
                ret_np = np.clip(np.concatenate(done_ep_ret, axis=0), 0.0, 1.0).astype(np.float32)
                # Fresh critic baseline V(s_t) under current weights (zero staleness, zero truncation bias)
                val_curr = np.empty(M, np.float32)
                for b0 in range(0, M, a.mb):
                    b1 = min(M, b0 + a.mb)
                    bt_v = to_device({k: v[b0:b1] for k, v in flat_obs.items()}, DEV)
                    with amp_ctx(use_amp, DEV):
                        _, vl_c = net(bt_v, policy=False, state_only=True)
                    val_curr[b0:b1] = torch.sigmoid(vl_c.float()).cpu().numpy()
                adv_np = (ret_np - val_curr).astype(np.float32)
            else:
                val_np_all = np.concatenate(chunks_val, axis=0)
                all_idx = list(range(N))
                if oracle is not None:
                    oracle.attach(menv, all_idx)
                last_obs = menv.encode_indices(all_idx)
                with amp_ctx(use_amp, DEV):
                    _, last_vl = net(to_device(last_obs, DEV), policy=False, state_only=True)
                last_v = torch.sigmoid(last_vl.float()).cpu().numpy()

                adv_np = np.zeros(M, np.float32)
                for ei in range(N):
                    gidxs = env_gidx[ei]
                    if not gidxs:
                        continue
                    gae = 0.0
                    nv = float(last_v[ei])
                    rews = env_rew[ei]
                    dones = env_done[ei]
                    vals = env_val[ei]
                    for k in range(len(gidxs) - 1, -1, -1):
                        nt = 1.0 - dones[k]
                        delta = rews[k] + a.gamma * nv * nt - vals[k]
                        gae = delta + a.gamma * a.gae_lam * nt * gae
                        adv_np[gidxs[k]] = gae
                        nv = vals[k]
                ret_np = np.clip(adv_np + val_np_all, 0.0, 1.0).astype(np.float32)

            adv_t = torch.from_numpy(adv_np).to(DEV)
            ret_f = torch.from_numpy(ret_np).to(DEV)
            valid_f = torch.from_numpy(valid_np_all).to(DEV)
            if mixed_mode:
                grp_f = torch.from_numpy(cid_np_all * 3 + sact_np_all).to(DEV)
                adv_norm = branchless_group_norm(adv_t, grp_f, valid_f, n_groups=len(CHARACTERS) * 3, min_count=24, std_floor=0.08)
            else:
                cid_f = torch.from_numpy(cid_np_all).to(DEV)
                adv_norm = branchless_group_norm(adv_t, cid_f, valid_f, n_groups=len(CHARACTERS), min_count=16, std_floor=0.08)

        act_f = torch.from_numpy(act_np_all).to(DEV)
        old_lp_f = torch.from_numpy(lp_np_all).to(DEV)

        net.train()
        lr = cosine_lr(upd - 1, a.updates, a.lr, 0.1)
        opt.param_groups[0]["lr"] = lr
        opt.param_groups[1]["lr"] = lr * 5.0

        pl_acc = vl_acc = kl_acc = vstd_acc = 0.0
        nb = 0
        for _ in range(a.epochs):
            perm = rng.permutation(M)
            for b0 in range(0, M, a.mb):
                ib = perm[b0:b0 + a.mb]
                ibt = torch.from_numpy(ib).to(DEV, non_blocking=True)
                bt = to_device({k: v[ib] for k, v in flat_obs.items()}, DEV)
                vm = valid_f[ibt]
                with amp_ctx(use_amp, DEV):
                    lg, vl_opt, vl_st = tr_runner.train_both(bt, mb=a.mb)
                lp = masked_logp(lg, bt["opt_mask"])
                new_lp = lp.gather(1, act_f[ibt].unsqueeze(1)).squeeze(1)
                p_loss, _, _ = ppo_clip_loss(adv_norm[ibt], new_lp, old_lp_f[ibt], a.clip, weight=vm)
                v_loss = 0.5 * (F.binary_cross_entropy_with_logits(vl_opt, ret_f[ibt]) + F.binary_cross_entropy_with_logits(vl_st, ret_f[ibt]))
                ent = (-(lp.exp() * lp.clamp(min=-30.0) * bt["opt_mask"].float()).sum(1) * vm.float()).sum() / vm.float().sum().clamp(min=1.0)
                loss = p_loss + a.vf_coef * v_loss - a.ent_coef * ent + 1e-3 * z_loss(lg, bt["opt_mask"])
                if ref is not None:
                    with torch.no_grad(), amp_ctx(use_amp, DEV):
                        ref_lg = ref_fn(bt) if (ref_fn is not None and int(bt["glob"].shape[0]) == a.mb) else ref(bt, policy=True)[0]
                    kl_r = kl_anchor_loss(lp, masked_logp(ref_lg, bt["opt_mask"]), bt["opt_mask"], mode="forward", weight=vm)
                    loss = loss + a.kl_coef * kl_r
                    kl_acc += float(kl_r.item())
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
                if ema is not None:
                    ema.update(net)
                with torch.no_grad():
                    vstd_acc += float(torch.sigmoid(vl_st.float()).std().item())
                pl_acc += float(p_loss.item())
                vl_acc += float(v_loss.item())
                nb += 1

        wr = ep_wins / max(1, ep_tot)
        mix_str = ""
        if mixed_mode:
            parts = []
            for sa, lbl in ((0, "F1"), (1, "A2"), (2, "A3")):
                tot_a, win_a, r2_a, r3_a = ep_by_act[sa]
                if tot_a > 0:
                    if sa == 0:
                        parts.append(f"{lbl}:{win_a}/{tot_a}(A2={100*r2_a/tot_a:.0f}%,A3={100*r3_a/tot_a:.0f}%)")
                    else:
                        parts.append(f"{lbl}:{win_a}/{tot_a}({100*win_a/tot_a:.0f}%)")
            mix_str = " [" + " ".join(parts) + "]"
        print(f"upd {upd}/{a.updates} eps={ep_tot} win={wr * 100:.1f}%{mix_str} pl={pl_acc / nb:.4f} vl={vl_acc / nb:.4f} vstd={vstd_acc / nb:.3f} kl={kl_acc / max(1, nb):.4f} lr={lr:.2e} ({time.time() - t0:.2f}s)", flush=True)

        if upd % a.eval_every == 0 or upd == a.updates:
            ev_net = ema.module if ema is not None else net
            ev = eval_macro(
                ev_net, eval_backend, oracle=oracle, n_runs=a.eval_runs, seed=a.seed + 55555,
                backplay_snaps=val_snaps, decision_mode=("afterstate" if a.eval_afterstate else "policy"),
                use_shadow=a.use_shadow, dev=DEV, amp=use_amp,
            )
            print("  EVAL " + format_macro_report(ev), flush=True)
            if a.eval_afterstate_too and (vstd_acc / max(1, nb)) >= 0.10:
                ev_as = eval_macro(
                    ev_net, eval_backend, oracle=oracle, n_runs=a.eval_runs, seed=a.seed + 55555,
                    backplay_snaps=val_snaps, decision_mode="afterstate",
                    use_shadow=a.use_shadow, dev=DEV, amp=use_amp,
                )
                print("  AS   " + format_macro_report(ev_as), flush=True)
            score = ev["win"] + 0.05 * ev["reach_a3b2"] + 0.01 * ev["reach_a3"]
            if ev["win"] > best_win or (ev["win"] == best_win and score > best_score):
                best_win = ev["win"]
                best_score = score
                no_imp = 0
                save_ckpt(a.out, ev_net, args=m_args, extra={"upd": upd, "eval": ev})
            else:
                no_imp += 1
            save_ckpt(a.out.replace(".pt", "_last.pt"), ev_net, args=m_args, extra={"upd": upd, "eval": ev})
            if a.patience > 0 and no_imp >= a.patience:
                print(f"EARLY STOP at upd {upd}: no eval improvement for {no_imp} consecutive evals (best_win={best_win * 100:.1f}%)", flush=True)
                break

    if a.log_oracle_npz and orac_pl_rows:
        out_d = {k: np.concatenate([r[k] for r in orac_pl_rows], axis=0) for k in orac_pl_rows[0].keys()}
        out_d["oc"] = np.concatenate(orac_oc_rows, axis=0)
        out_d["hp_end"] = np.concatenate(orac_hp_rows, axis=0)
        out_d["pot_kept"] = np.concatenate(orac_pk_rows, axis=0)
        np.savez_compressed(a.log_oracle_npz, **out_d)
        print(f"logged {len(out_d['oc'])} real combats -> {a.log_oracle_npz}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", required=True)
    ap.add_argument("--combat", default=None)
    ap.add_argument("--roll-ckpt", default=None)
    ap.add_argument("--oracle", default=None)
    ap.add_argument("--backplay", default=None)
    ap.add_argument("--val-backplay", default=None)
    ap.add_argument("--mix-a2", default=None, help="Act-2 backplay JSON to mix into Floor-1 PPO")
    ap.add_argument("--mix-a3", default=None, help="Act-3 backplay JSON to mix into Floor-1 PPO")
    ap.add_argument("--mix-frac-a2", type=float, default=0.0, help="Fraction of envs running --mix-a2")
    ap.add_argument("--mix-frac-a3", type=float, default=0.0, help="Fraction of envs running --mix-a3")
    ap.add_argument("--prog-mode", choices=["legacy", "scaling"], default="legacy", help="Progress reward shape on losses ('scaling' gives 0 for Act-1/Act-2 survival)")
    ap.add_argument("--episodic", action="store_true", help="Buffer complete episodes across updates and train on exact MC terminal returns (zero horizon truncation)")
    ap.add_argument("--log-oracle-npz", default=None, help="Log real searched combats directly to zero-JSON .npz for PredLite calibration")
    ap.add_argument("--act", type=int, default=None)
    ap.add_argument("--single-boss", action="store_true")
    ap.add_argument("--out", required=True)
    ap.add_argument("--envs", type=int, default=128)
    ap.add_argument("--horizon", type=int, default=32)
    ap.add_argument("--updates", type=int, default=50)
    ap.add_argument("--eval-runs", type=int, default=30)
    ap.add_argument("--eval-every", type=int, default=5)
    ap.add_argument("--epochs", type=int, default=2)
    ap.add_argument("--mb", type=int, default=512)
    ap.add_argument("--lr", type=float, default=5e-5)
    ap.add_argument("--clip", type=float, default=0.15)
    ap.add_argument("--gamma", type=float, default=0.995)
    ap.add_argument("--gae-lam", type=float, default=0.95)
    ap.add_argument("--vf-coef", type=float, default=0.5)
    ap.add_argument("--ent-coef", type=float, default=0.005)
    ap.add_argument("--kl-coef", type=float, default=0.05)
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--combat-mode", choices=["greedy", "adaptive", "search", "oracle"], default="greedy")
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--roots", type=int, default=256)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--futures", type=int, default=32)
    ap.add_argument("--boss-futures", type=int, default=0, help="Dedicated deep boss_fs futures during PPO (0=use fast search engine)")
    ap.add_argument("--boss-leaf-turns", type=int, default=2, help="leaf_turns for boss_fs (Bosses + Act 3 Elites)")
    ap.add_argument("--boss-exact-turn", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--boss-conf-skip", type=float, default=1.0)
    ap.add_argument("--boss-use-roll-net", action="store_true")
    ap.add_argument("--conf-skip", type=float, default=1.0)
    ap.add_argument("--leaf-turns", type=int, default=2)
    ap.add_argument("--compile-net", action="store_true")
    ap.add_argument("--init-logit-scale", type=float, default=1.0, help="Sharpen label-smoothed BC logits on init (>1.0 cuts rollout blunders)")
    ap.add_argument("--strong-eval", action="store_true", help="Evaluate with full exact_turn leaf_turns=2 boss_fs even when train uses fast search")
    ap.add_argument("--eval-afterstate-too", action="store_true", help="Also report Afterstate eval once V_macro vstd >= 0.10")
    ap.add_argument("--patience", type=int, default=0, help="Early stop after N consecutive non-improving evals (0=off)")
    ap.add_argument("--prog-rew", type=float, default=0.0, help="Dense real-combat progress reward ceiling in [0, 0.5] on losses (0=pure binary win)")
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--sh", action="store_true")
    ap.add_argument("--eval-afterstate", action="store_true")
    ap.add_argument("--use-shadow", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--compile", action=argparse.BooleanOptionalAction, default=True)
    train(ap.parse_args())


if __name__ == "__main__":
    main()
