"""Multi-worker parallel CPU simulator & zero-copy pinned shared-memory encoder for Stage 6 Macro PPO.

Each worker process owns `N_w = N // W` `MacroRunEnv` instances permanently so `MacroRunEnv` objects
never cross IPC pipes. Across `W` CPU cores (e.g. 16 on 32-vCPU RunPod pods), workers parallelize:
  - `MacroRunEnv.step()` + `gen_act_map()`
  - Compact `encode_run_batch()` writing DIRECTLY into pinned shared-memory:
      * contiguous `(T, N, ...)` rollout `buf` slab (1 single `cudaMemcpyAsync` per update!)
      * per-group contiguous `(N_g, ...)` `pol` slabs (1 single `cudaMemcpyAsync` + CUDA graph per policy step!)
  - Direct shared-memory `rew` & `done` writes (zero per-step `recs` tuple IPC!)
  - When `pred_lite=True`: direct shared-memory `PredLite` combat & PBRS encoding (ZERO scenario dicts over `mp.Pipe`!)
  - `build_shadow_queries()` (`encode_shadow_batch()`)
  - `PredictorBackend.apply_predicted_one()` + episode auto-reset
"""
from __future__ import annotations

import atexit
import ctypes
import multiprocessing as mp
from multiprocessing import shared_memory
import os
import sys
from typing import Any

import numpy as np


def _align64(n: int) -> int:
    return (n + 63) & ~63


def _alloc_block(off: int, items: list[tuple[str, tuple[int, ...], str]]):
    """Allocate a contiguous 64-byte-aligned sub-slab; returns `(start, end, spec, rel_spec)`."""
    start = _align64(off)
    cur = start
    spec: list[tuple[str, tuple[int, ...], str, int]] = []
    rel_spec: list[tuple[str, tuple[int, ...], str, int, int]] = []
    for k, shape, dt_str in items:
        dt = np.dtype(dt_str)
        nbytes = int(np.prod(shape)) * dt.itemsize
        spec.append((k, shape, dt_str, cur))
        rel_spec.append((k, shape, dt_str, cur - start, nbytes))
        cur = _align64(cur + nbytes)
    return start, cur, spec, rel_spec


def _attach_views(shm: shared_memory.SharedMemory, spec: list[tuple[str, tuple[int, ...], str, int]]) -> dict[str, np.ndarray]:
    views: dict[str, np.ndarray] = {}
    for k, shape, dt_str, off in spec:
        views[k] = np.ndarray(shape, dtype=np.dtype(dt_str), buffer=shm.buf, offset=off)
    return views


def _trim_of(b_np: dict[str, np.ndarray]) -> tuple[int, int, int]:
    d_occ = (b_np["deck_cid"] > 0).any(0)
    md = int(np.flatnonzero(d_occ)[-1]) + 1 if d_occ.any() else 1
    r_occ = (b_np["rel_id"] > 0).any(0)
    mr = int(np.flatnonzero(r_occ)[-1]) + 1 if r_occ.any() else 1
    m_occ = b_np["map_tok_mask"].any(0)
    mm = int(np.flatnonzero(m_occ)[-1]) + 1 if m_occ.any() else 1
    return md, mr, mm


def _worker_loop(conn, wid: int, offset_w: int, lg_off: int, n_local: int, seed: int, character: str | None,
                 progress_mode: str, is_eg: bool, single_boss: bool, pred_lite: bool, pbrs_per_env: int,
                 shm_name: str, buf_spec: list, pol_g_spec: list, aux_spec: list,
                 pl_comb_spec: list | None, pl_pbrs_spec: list | None,
                 real_combat: bool = False, real_boss_probe: bool = False,
                 backplay_snaps: dict[str, list[dict]] | None = None, backplay_frac: float = 0.0,
                 micro_feats: bool = False):
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    rl_dir = os.path.join(root, "rl")
    if rl_dir not in sys.path:
        sys.path.insert(0, rl_dir)
    os.environ["STS2_DEVICE"] = "cpu"
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"

    import sts2 as _sts2_w
    from rl.macro.model import encode_run_batch
    from rl.macro.shadow import build_shadow_queries
    from rl.macro.sim import CHARACTERS, MAX_POTIONS, SETUP_RELICS, MacroRunEnv, PredictorBackend
    _n_sr = len(SETUP_RELICS)
    _off_pot = 16 + _n_sr
    _off_lost = _off_pot + MAX_POTIONS
    if pred_lite:
        from rl.macro.pred_lite import encode_env_lite_into
    if micro_feats:
        from rl.macro.micro_feats import _state_sig as _mf_state_sig, build_mf_probes

    char_to_i = {c: i for i, c in enumerate(CHARACTERS)}

    shm = shared_memory.SharedMemory(name=shm_name)
    shm_buf = _attach_views(shm, buf_spec)
    shm_pol = _attach_views(shm, pol_g_spec)
    shm_aux = _attach_views(shm, aux_spec)
    shm_rew = shm_aux["rew"]
    shm_done = shm_aux["done"]
    shm_phi_id = shm_aux.get("phi_id")
    shm_cur_phi = shm_aux.get("cur_phi_id")
    shm_cur_micro = shm_aux.get("cur_micro")
    pl_comb = _attach_views(shm, pl_comb_spec) if pl_comb_spec is not None else None
    pl_pbrs = _attach_views(shm, pl_pbrs_spec) if pl_pbrs_spec is not None else None
    rng = np.random.default_rng(seed + wid * 1000003)

    pbrs_base = offset_w * pbrs_per_env
    pbrs_cap = n_local * pbrs_per_env
    pbrs_cur = 0

    def _next_seed() -> int:
        return int(rng.integers(0, 1 << 31))

    def _sample_char(char_probs):
        if character is not None:
            return character
        if char_probs is not None:
            return CHARACTERS[int(rng.choice(len(CHARACTERS), p=char_probs))]
        return None

    def _shape_done(e: MacroRunEnv, prog_w: float) -> float:
        r = 1.0 if e.won else 0.0
        if prog_w > 0.0 and r < 0.5:
            if progress_mode == "convex":
                pf = min(1.0, max(0.0, e.floor / 50.0))
                ps = 0.08 * (pf ** 3) + (0.22 if e.act >= 2 else 0.0) + (0.70 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            elif progress_mode == "staircase":
                pf = min(1.0, max(0.0, e.floor / 50.0))
                ps = 0.15 * (pf ** 1.5) + (0.15 if e.act >= 1 else 0.0) + (0.25 if e.act >= 2 else 0.0) + (0.45 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            elif progress_mode == "boss_only":
                ps = (0.06 if e.act >= 1 else 0.0) + (0.24 if e.act >= 2 else 0.0) + (0.70 if (e.act >= 2 and e.boss_phase >= 1) else 0.0)
            else:
                ps = min(1.0, (e.floor / 52.0 + 0.15 * e.act) / 1.30)
            return prog_w * ps
        return r

    bp_chars = [c for c in CHARACTERS if backplay_snaps and backplay_snaps.get(c)]

    def _reset_env(e: MacroRunEnv, char_probs):
        if backplay_snaps and bp_chars and backplay_frac > 0.0 and float(rng.random()) < backplay_frac:
            ch = _sample_char(char_probs)
            if ch is None or ch not in backplay_snaps or not backplay_snaps[ch]:
                ch = bp_chars[int(rng.integers(0, len(bp_chars)))]
            snaps = backplay_snaps[ch]
            e.reset_from_snapshot(snaps[int(rng.integers(0, len(snaps)))], seed=_next_seed())
        else:
            e.reset(seed=_next_seed(), character=_sample_char(char_probs))

    envs = []
    for _ in range(n_local):
        e = MacroRunEnv(seed=_next_seed(), character=character, single_boss=single_boss)
        if backplay_snaps and bp_chars and backplay_frac > 0.0:
            _reset_env(e, None)
        envs.append(e)
    env_t = np.zeros(n_local, np.int32)
    pending_combat = np.zeros(n_local, np.bool_)
    in_flight_combat = np.zeros(n_local, np.bool_)
    T = 0
    last_phi_sig: list[Any] = [None] * n_local
    last_mf_sig: list[Any] = [None] * n_local
    REAL_PROBES = ((2, 42, "AEONGLASS_BOSS"), (2, 42, "QUEEN_BOSS"), (2, 42, "TEST_SUBJECT_BOSS"))
    probe_ctr = wid * 1000000
    dead_probes: list[tuple[int, int, dict, int, int]] = []

    def _finish_done(e: MacroRunEnv, ti: int, gi: int, prog_w: float, char_probs, ep_stats: list):
        nonlocal probe_ctr
        if (not e.won) and real_boss_probe and prog_w > 0.0:
            act_p, fl_p, enc_p = REAL_PROBES[probe_ctr % len(REAL_PROBES)]
            dead_probes.append((ti, gi, e.make_probe_scenario(enc_p, act=act_p, floor=fl_p, hp_frac=0.85, seed_tag=probe_ctr), e.act, e.boss_phase))
            probe_ctr += 1
            shm_rew[ti, gi] = 0.0
        else:
            shm_rew[ti, gi] = _shape_done(e, prog_w)
        shm_done[ti, gi] = 1.0
        ep_stats.append((1.0 if e.won else 0.0, int(e.floor), char_to_i.get(e.character, 0)))
        _reset_env(e, char_probs)

    def _phi_sig(e: MacroRunEnv):
        return (
            e.character,
            tuple((c.cid, c.upgrade, c.enchant, c.growth) for c in e.deck),
            tuple(e.relics),
            e.max_energy,
            e.max_hp,
        )

    def _phi_update_for(idxs: list[int], need_phi: bool, write_step: bool = True):
        nonlocal pbrs_cur
        if not need_phi or not idxs:
            return None
        if pred_lite and pl_pbrs is not None and shm_cur_phi is not None:
            for i in idxs:
                e = envs[i]
                gi = offset_w + i
                sig = _phi_sig(e)
                if sig != last_phi_sig[i]:
                    last_phi_sig[i] = sig
                    if pbrs_cur < pbrs_cap:
                        slot = pbrs_base + pbrs_cur
                        pbrs_cur += 1
                        encode_env_lite_into(e, pl_pbrs, slot, pbrs=True)
                        shm_cur_phi[gi] = slot
                if write_step and shm_phi_id is not None:
                    shm_phi_id[env_t[i], gi] = shm_cur_phi[gi]
            return None
        changed = []
        for pos, i in enumerate(idxs):
            e = envs[i]
            sig = _phi_sig(e)
            if sig != last_phi_sig[i]:
                last_phi_sig[i] = sig
                hp_ref = max(1, int(round(0.85 * e.max_hp)))
                base = {
                    "name": "phi", "ascension": 10, "character": e.character,
                    "hp": hp_ref, "max_hp": int(e.max_hp),
                    "max_energy": int(e.max_energy), "base_orb_slots": int(e.base_orb_slots),
                    "max_potion_slots": int(e.max_potion_slots), "gold": 0,
                    "seed": "phi-0", "total_floor": 33, "act": 1,
                    "deck": [c.to_scenario() for c in e.deck[:56]],
                    "relics": list(e.relics[:40]),
                    "potions": [],
                }
                changed.append((pos, i, base))
        return changed

    def _collect_mf_jobs(idxs: list[int], t_arr: np.ndarray | None):
        if not micro_feats or not idxs:
            return None
        jobs = []
        for pos, i in enumerate(idxs):
            e = envs[i]
            sig = _mf_state_sig(e)
            if sig != last_mf_sig[i]:
                last_mf_sig[i] = sig
                pr_e, hp_e, mhp_e, meta_e = build_mf_probes(e)
                ti = int(t_arr[pos]) if t_arr is not None else -1
                jobs.append((offset_w + i, ti, lg_off + i, sig, pr_e, hp_e, mhp_e, meta_e))
        return jobs or None

    def _encode_dec(need_phi: bool = False):
        dec_idx = [i for i in range(n_local) if env_t[i] < T and not pending_combat[i] and not in_flight_combat[i]]
        n_comb = int(pending_combat.sum())
        if not dec_idx:
            return dec_idx, None, None, n_comb, (1, 1, 1), None
        if micro_feats and shm_cur_micro is not None:
            for i in dec_idx:
                envs[i]._micro_glob[:] = shm_cur_micro[offset_w + i]
        b_np = encode_run_batch([envs[i] for i in dec_idx])
        trim = _trim_of(b_np)
        t_arr = env_t[dec_idx].copy()
        idx_l = np.asarray(dec_idx, np.int64)
        g_arr = idx_l + offset_w
        lg_arr = idx_l + lg_off
        for k, v in b_np.items():
            shm_buf[k][t_arr, g_arr] = v
            shm_pol[k][lg_arr] = v
        phi_meta = _phi_update_for(dec_idx, need_phi, write_step=True)
        mf_jobs = _collect_mf_jobs(dec_idx, t_arr)
        return dec_idx, t_arr, phi_meta, n_comb, trim, mf_jobs

    try:
        while True:
            cmd = conn.recv()
            op = cmd[0]
            if op == "CLOSE":
                break
            elif op == "BEGIN_ROLLOUT":
                T = int(cmd[1])
                need_phi = bool(cmd[2]) if len(cmd) > 2 else False
                env_t.fill(0)
                pending_combat.fill(False)
                in_flight_combat.fill(False)
                pbrs_cur = 0
                dead_probes = []
                if pred_lite and shm_cur_phi is not None:
                    shm_cur_phi[offset_w:offset_w + n_local] = -1
                    if need_phi and shm_phi_id is not None:
                        shm_phi_id[:T, offset_w:offset_w + n_local] = -1
                conn.send(_encode_dec(need_phi))
            elif op == "DEC_STEP":
                _, dec_idx, acts_np, prog_w, char_probs, need_phi = cmd
                ep_stats = []  # ONLY completed episodes: (win_f, floor, char_i)
                for pos, i in enumerate(dec_idx):
                    e = envs[i]
                    ti = int(env_t[i])
                    gi = offset_w + i
                    e.step(int(acts_np[pos]))
                    if real_combat:
                        while e.stage == "combat" and not e.done and e.pending_combat and e.pending_combat.get("fur_coat"):
                            e.apply_combat_result(won=True, hp_end=e.hp, pots_kept_mask=(1 << len(e.potions)) - 1)
                    if e.done:
                        _finish_done(e, ti, gi, prog_w, char_probs, ep_stats)
                        env_t[i] = ti + 1
                    elif e.stage == "combat":
                        pending_combat[i] = True
                    else:
                        shm_rew[ti, gi] = 0.0
                        shm_done[ti, gi] = 0.0
                        env_t[i] = ti + 1
                next_dec, next_t, next_phi, next_nc, next_trim, next_mf = _encode_dec(need_phi)
                conn.send((ep_stats, next_dec, next_t, next_phi, next_nc, next_trim, next_mf))
            elif op == "COMBAT_PREP":
                need_shadow = bool(cmd[1])
                stream_mode = bool(cmd[2]) if len(cmd) > 2 else False
                c_idx = [i for i in range(n_local) if pending_combat[i]]
                active_c = []
                fur_done = []
                for i in c_idx:
                    e = envs[i]
                    if e.pending_combat and e.pending_combat.get("fur_coat"):
                        e.apply_combat_result(won=True, hp_end=e.hp, pots_kept_mask=(1 << len(e.potions)) - 1)
                        if e.stage != "combat" or e.done:
                            fur_done.append(i)
                        else:
                            active_c.append(i)
                    else:
                        active_c.append(i)
                if stream_mode:
                    for i in active_c:
                        pending_combat[i] = False
                        in_flight_combat[i] = True
                c_envs = [envs[i] for i in active_c]
                if micro_feats and shm_cur_micro is not None and need_shadow and c_envs:
                    for i, e in zip(active_c, c_envs):
                        e._micro_glob[:] = shm_cur_micro[offset_w + i]
                if pred_lite and pl_comb is not None:
                    for i, e in zip(active_c, c_envs):
                        encode_env_lite_into(e, pl_comb, offset_w + i, pbrs=False)
                    scens = None
                elif real_combat:
                    scens = [_sts2_w._ENC.encode(e.pending_combat["scenario"]) for e in c_envs]
                else:
                    scens = [e.pending_combat["scenario"] for e in c_envs]
                room_meta = [(e.pending_combat["kind"], e.act, e.boss_phase) for e in c_envs] if real_combat else None
                sh_pack = build_shadow_queries(c_envs, fast=True) if (need_shadow and c_envs) else None
                conn.send((active_c, fur_done, scens, sh_pack, room_meta))
            elif op == "COMBAT_APPLY_REAL":
                active_c, fur_done, res_pack, prog_w, char_probs, need_phi = cmd[1:7]
                stream_mode = bool(cmd[7]) if len(cmd) > 7 else False
                ep_stats = []
                still_c = False
                for i in fur_done:
                    e = envs[i]
                    ti = int(env_t[i])
                    gi = offset_w + i
                    if e.done:
                        _finish_done(e, ti, gi, prog_w, char_probs, ep_stats)
                    else:
                        shm_rew[ti, gi] = 0.0
                        shm_done[ti, gi] = 0.0
                    pending_combat[i] = False
                    in_flight_combat[i] = False
                    env_t[i] = ti + 1
                if active_c:
                    ocs_w, hps_w, det_w = res_pack
                    has_pots = det_w.shape[1] >= _off_lost
                    has_lost = det_w.shape[1] >= _off_lost + 4
                for j, i in enumerate(active_c):
                    e = envs[i]
                    in_flight_combat[i] = False
                    oc = int(ocs_w[j])
                    d = det_w[j]
                    e.apply_combat_result(
                        won=(oc == 1), timed_out=(oc == 5), hp_end=int(hps_w[j]),
                        pots_kept_mask=int(d[15]), pots_gained=int(d[1]), max_hp_delta=int(d[2]),
                        gold_delta=int(d[3]), cards_lost=int(d[4]), upgrades=int(d[5]),
                        growth=int(d[6]), enchant_inc=int(d[7]), hunt=int(d[8]), grimoire=int(d[9]),
                        dummy=int(d[10]), lava_lamp_clean=bool(d[11] > 0.5), pet_hp=int(d[12]),
                        relic_end_vals=d[16:_off_pot].copy(),
                        pots_end_ids=d[_off_pot:_off_lost].copy() if has_pots else None,
                        lost_chunks=d[_off_lost:_off_lost + 4].copy() if has_lost else None,
                    )
                    if e.stage == "combat" and not e.done:
                        pending_combat[i] = True
                        if not stream_mode:
                            still_c = True
                    else:
                        ti = int(env_t[i])
                        gi = offset_w + i
                        if e.done:
                            _finish_done(e, ti, gi, prog_w, char_probs, ep_stats)
                        else:
                            shm_rew[ti, gi] = 0.0
                            shm_done[ti, gi] = 0.0
                        pending_combat[i] = False
                        env_t[i] = ti + 1
                if still_c:
                    conn.send((ep_stats, True, [], None, None, int(pending_combat.sum()), (1, 1, 1), None))
                else:
                    next_dec, next_t, next_phi, next_nc, next_trim, next_mf = _encode_dec(need_phi)
                    conn.send((ep_stats, False, next_dec, next_t, next_phi, next_nc, next_trim, next_mf))
            elif op == "COMBAT_APPLY":
                _, active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w, prog_w, char_probs, need_phi = cmd
                ep_stats = []
                still_c = False
                for i in fur_done:
                    e = envs[i]
                    ti = int(env_t[i])
                    gi = offset_w + i
                    if e.done:
                        _finish_done(e, ti, gi, prog_w, char_probs, ep_stats)
                    else:
                        shm_rew[ti, gi] = 0.0
                        shm_done[ti, gi] = 0.0
                    pending_combat[i] = False
                    env_t[i] = ti + 1
                for j, i in enumerate(active_c):
                    e = envs[i]
                    rt_j = rt_w[j] if rt_w is not None else None
                    PredictorBackend.apply_predicted_one(e, P_w[j], PK_w[j], SR_w[j], R_w[j], is_eg, rt_j, rng)
                    if e.stage == "combat" and not e.done:
                        still_c = True
                    else:
                        ti = int(env_t[i])
                        gi = offset_w + i
                        if e.done:
                            _finish_done(e, ti, gi, prog_w, char_probs, ep_stats)
                        else:
                            shm_rew[ti, gi] = 0.0
                            shm_done[ti, gi] = 0.0
                        pending_combat[i] = False
                        env_t[i] = ti + 1
                if still_c:
                    conn.send((ep_stats, True, [], None, None, int(pending_combat.sum()), (1, 1, 1), None))
                else:
                    next_dec, next_t, next_phi, next_nc, next_trim, next_mf = _encode_dec(need_phi)
                    conn.send((ep_stats, False, next_dec, next_t, next_phi, next_nc, next_trim, next_mf))
            elif op == "ENCODE_ALL":
                need_phi = bool(cmd[1]) if len(cmd) > 1 else False
                if micro_feats and shm_cur_micro is not None:
                    for i in range(n_local):
                        envs[i]._micro_glob[:] = shm_cur_micro[offset_w + i]
                b_all = encode_run_batch(envs)
                trim = _trim_of(b_all)
                for k, v in b_all.items():
                    shm_pol[k][lg_off:lg_off + n_local] = v
                phi_meta = _phi_update_for(list(range(n_local)), need_phi, write_step=False)
                mf_jobs = _collect_mf_jobs(list(range(n_local)), None)
                dp_out = dead_probes
                dead_probes = []
                if pred_lite:
                    conn.send((pbrs_cur, trim, dp_out, mf_jobs))
                else:
                    conn.send((phi_meta, trim, dp_out, mf_jobs))
    finally:
        shm.close()


class ParallelMacroPool:
    """Manages `W` spawned CPU worker processes with pinned contiguous shared-memory rollout/policy/PredLite slabs."""

    def __init__(self, n_envs: int, horizon: int, n_workers: int, seed: int, character: str | None,
                 progress_mode: str, is_eg: bool, single_boss: bool = False,
                 n_groups: int = 1, pred_lite: bool = False, pin_cuda: bool = False,
                 real_combat: bool = False, real_boss_probe: bool = False,
                 backplay_snaps: dict[str, list[dict]] | None = None, backplay_frac: float = 0.0,
                 micro_feats: bool = False):
        assert n_workers >= 1 and n_envs >= n_workers
        import torch
        from rl.macro.model import MICRO_GLOB_DIM, encode_run_batch
        from rl.macro.sim import MacroRunEnv

        self.n_envs = n_envs
        self.horizon = horizon
        self.n_workers = n_workers
        self.pred_lite = bool(pred_lite)
        self.real_combat = bool(real_combat)
        self.real_boss_probe = bool(real_boss_probe)
        self.micro_feats = bool(micro_feats)
        self.pbrs_per_env = horizon + 2

        base, rem = divmod(n_envs, n_workers)
        self.counts = [base + (1 if w < rem else 0) for w in range(n_workers)]
        self.offsets = [sum(self.counts[:w]) for w in range(n_workers)]

        # Partition workers into contiguous env-range groups
        ng = max(1, min(int(n_groups), n_workers))
        self.n_groups = ng
        self._groups_spec: list[tuple[list[int], int, int]] = []
        w_group = [0] * n_workers
        w_lg_off = [0] * n_workers
        gb, gr = divmod(n_workers, ng)
        w0 = 0
        for g in range(ng):
            cnt = gb + (1 if g < gr else 0)
            ws = list(range(w0, w0 + cnt))
            e0 = self.offsets[ws[0]]
            e1 = self.offsets[ws[-1]] + self.counts[ws[-1]]
            self._groups_spec.append((ws, e0, e1))
            for w in ws:
                w_group[w] = g
                w_lg_off[w] = self.offsets[w] - e0
            w0 += cnt
        self.env_group = np.empty(n_envs, np.int32)
        for g_i, (_ws, e0, e1) in enumerate(self._groups_spec):
            self.env_group[e0:e1] = g_i

        tmpl = encode_run_batch([MacroRunEnv(seed=seed, character=character)])
        off = 0
        # 1. Contiguous rollout buffer slab `(T, N, ...)`
        buf_items = [(k, (horizon, n_envs) + v.shape[1:], np.dtype(v.dtype).str) for k, v in tmpl.items()]
        self._buf_start, self._buf_end, buf_spec, buf_rel = _alloc_block(off, buf_items)
        off = self._buf_end

        # 2. Per-group contiguous policy slabs `(n_g, ...)`
        self._pol_ranges: list[tuple[int, int]] = []
        pol_specs: list[list] = []
        pol_rels: list[list] = []
        for _, e0, e1 in self._groups_spec:
            n_g = e1 - e0
            p_items = [(k, (n_g,) + v.shape[1:], np.dtype(v.dtype).str) for k, v in tmpl.items()]
            p0, p1, p_spec, p_rel = _alloc_block(off, p_items)
            self._pol_ranges.append((p0, p1))
            pol_specs.append(p_spec)
            pol_rels.append(p_rel)
            off = p1

        # 3. Auxiliary shm arrays: `rew`, `done` (+ `phi_id`, `cur_phi_id` when pred_lite)
        aux_items = [
            ("rew", (horizon, n_envs), "<f4"),
            ("done", (horizon, n_envs), "<f4"),
        ]
        if self.pred_lite:
            aux_items.append(("phi_id", (horizon, n_envs), "<i4"))
            aux_items.append(("cur_phi_id", (n_envs,), "<i4"))
        if self.micro_feats:
            aux_items.append(("cur_micro", (n_envs, MICRO_GLOB_DIM), "<f4"))
        _, off, aux_spec, _ = _alloc_block(off, aux_items)

        # 4. Compact PredLite combat & PBRS shm buffers (zero dicts over Pipe!)
        pl_comb_spec = None
        pl_pbrs_spec = None
        if self.pred_lite:
            from rl.macro.pred_lite import PRED_LITE_SPEC
            comb_items = [(k, (n_envs,) + sh, dt) for k, sh, dt in PRED_LITE_SPEC]
            _, off, pl_comb_spec, _ = _alloc_block(off, comb_items)
            pbrs_items = [(k, (n_envs * self.pbrs_per_env,) + sh, dt) for k, sh, dt in PRED_LITE_SPEC]
            _, off, pl_pbrs_spec, _ = _alloc_block(off, pbrs_items)

        total_bytes = _align64(off)
        self._shm = shared_memory.SharedMemory(create=True, size=total_bytes)
        self._shm_closed = False
        self._shm_u8 = np.ndarray((total_bytes,), dtype=np.uint8, buffer=self._shm.buf)
        self._pinned_ptr = 0
        if pin_cuda and torch.cuda.is_available():
            ptr = int(self._shm_u8.ctypes.data)
            err = torch.cuda.cudart().cudaHostRegister(ptr, total_bytes, 0)
            if int(err) == 0:
                self._pinned_ptr = ptr

        self.buf = _attach_views(self._shm, buf_spec)
        self.pol_groups = [_attach_views(self._shm, ps) for ps in pol_specs]
        self.aux = _attach_views(self._shm, aux_spec)
        self.rew = self.aux["rew"]
        self.done = self.aux["done"]
        self.phi_id = self.aux.get("phi_id")
        self.cur_phi_id = self.aux.get("cur_phi_id")
        self.cur_micro = self.aux.get("cur_micro")
        if self.cur_micro is not None:
            self.cur_micro.fill(0.0)
        self.pl_comb = _attach_views(self._shm, pl_comb_spec) if pl_comb_spec is not None else None
        self.pl_pbrs = _attach_views(self._shm, pl_pbrs_spec) if pl_pbrs_spec is not None else None

        # Prebuilt pinned torch.uint8 slab views + GPU unpack specs (1 single H2D memcpy!)
        _dt_map = {
            "<f4": torch.float32,
            "<i2": torch.int16,
            "|u1": torch.uint8,
            "|b1": torch.bool,
            "<i4": torch.int32,
            "<i8": torch.int64,
        }
        self._shm_t = torch.from_numpy(self._shm_u8)
        self.buf_slab_t = self._shm_t[self._buf_start:self._buf_end]
        B_tot = horizon * n_envs
        self.buf_flat_gpu_spec = [
            (k, (B_tot,) + sh[2:], _dt_map[dt], rel_off, nb) for k, sh, dt, rel_off, nb in buf_rel
        ]
        self._pol_slab_ts = [self._shm_t[p0:p1] for p0, p1 in self._pol_ranges]
        self._pol_gpu_specs = [
            [(k, sh, _dt_map[dt], rel_off, nb) for k, sh, dt, rel_off, nb in prel] for prel in pol_rels
        ]

        atexit.register(self._cleanup_shm)

        ctx = mp.get_context("spawn")
        self.conns = []
        self.procs = []
        for w in range(n_workers):
            parent_c, child_c = ctx.Pipe()
            g = w_group[w]
            p = ctx.Process(
                target=_worker_loop,
                args=(child_c, w, self.offsets[w], w_lg_off[w], self.counts[w], seed, character,
                      progress_mode, is_eg, bool(single_boss), self.pred_lite, self.pbrs_per_env,
                      self._shm.name, buf_spec, pol_specs[g], aux_spec, pl_comb_spec, pl_pbrs_spec,
                      self.real_combat, self.real_boss_probe, backplay_snaps, float(backplay_frac),
                      self.micro_feats),
                daemon=True,
            )
            p.start()
            child_c.close()
            self.conns.append(parent_c)
            self.procs.append(p)

    def _cleanup_shm(self):
        if not self._shm_closed:
            self._shm_closed = True
            if self._pinned_ptr:
                try:
                    import torch
                    torch.cuda.cudart().cudaHostUnregister(self._pinned_ptr)
                except Exception:
                    pass
                self._pinned_ptr = 0
            for attr in ("_shm_t", "buf_slab_t", "_pol_slab_ts", "buf", "pol_groups", "aux", "rew", "done",
                         "phi_id", "cur_phi_id", "cur_micro", "pl_comb", "pl_pbrs", "_shm_u8"):
                if hasattr(self, attr):
                    setattr(self, attr, None)
            try:
                self._shm.close()
            except Exception:
                pass
            try:
                self._shm.unlink()
            except Exception:
                pass

    def group_slices(self, n_groups: int | None = None) -> list[tuple[list[int], int, int]]:
        return list(self._groups_spec)

    def pol_slab(self, g_i: int):
        return self._pol_slab_ts[g_i], self._pol_gpu_specs[g_i]

    def apply_micro_feats(self, results: list[tuple[int, int, int, np.ndarray]]):
        """Write GPU-evaluated 10-d micro readiness vectors into shared `cur_micro`, `pol_groups`, and `buf`."""
        if not results or self.cur_micro is None:
            return
        from rl.macro.model import BASE_GLOBAL_DIM, GLOBAL_DIM
        buf_g = self.buf["glob"]
        cm = self.cur_micro
        eg = self.env_group
        pg = self.pol_groups
        for gi, ti, lg_i, vec in results:
            cm[gi] = vec
            pg[int(eg[gi])]["glob"][lg_i, BASE_GLOBAL_DIM:GLOBAL_DIM] = vec
            if ti >= 0:
                buf_g[ti, gi, BASE_GLOBAL_DIM:GLOBAL_DIM] = vec

    def encode_all(self, need_phi: bool = False):
        for c in self.conns:
            c.send(("ENCODE_ALL", need_phi))
        return [c.recv() for c in self.conns]

    def begin_rollout_send(self, ws: list[int], T: int, need_phi: bool = False):
        for w in ws:
            self.conns[w].send(("BEGIN_ROLLOUT", T, need_phi))

    def dec_step_send(self, ws: list[int], dec_lists: dict[int, list[int]], acts_by_w: dict[int, np.ndarray],
                      prog_w: float, char_probs, need_phi: bool = False) -> list[int]:
        active = []
        for w in ws:
            dl = dec_lists.get(w)
            if dl:
                self.conns[w].send(("DEC_STEP", dl, acts_by_w[w], prog_w, char_probs, need_phi))
                active.append(w)
        return active

    def combat_prep_send(self, ws: list[int], need_shadow: bool, stream: bool = False):
        for w in ws:
            self.conns[w].send(("COMBAT_PREP", need_shadow, stream))

    def combat_apply_send(self, ws: list[int], payloads: list[tuple], prog_w: float, char_probs, need_phi: bool = False):
        for w, (active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w) in zip(ws, payloads):
            self.conns[w].send(("COMBAT_APPLY", active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w, prog_w, char_probs, need_phi))

    def combat_apply_real_send(self, ws: list[int], payloads: list[tuple], prog_w: float, char_probs, need_phi: bool = False, stream: bool = False):
        for w, (active_c, fur_done, rows_w) in zip(ws, payloads):
            self.conns[w].send(("COMBAT_APPLY_REAL", active_c, fur_done, rows_w, prog_w, char_probs, need_phi, stream))

    def recv_ws(self, ws: list[int]) -> dict[int, Any]:
        return {w: self.conns[w].recv() for w in ws}

    def close(self):
        for c in self.conns:
            try:
                c.send(("CLOSE",))
                c.close()
            except Exception:
                pass
        for p in self.procs:
            p.join(timeout=2.0)
        self._cleanup_shm()
