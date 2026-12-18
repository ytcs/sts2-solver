"""Multi-worker parallel CPU simulator & zero-copy shared-memory encoder for Stage 6 Macro PPO (`PredictorBackend`).

Each worker process owns `N_w = N // W` `MacroRunEnv` instances permanently so `MacroRunEnv` objects
never cross IPC pipes. Across `W` CPU cores (e.g. 6–8 on 32-vCPU RunPod pods), workers parallelize:
  - `MacroRunEnv.step()` + `gen_act_map()`
  - `encode_run_batch()` writing DIRECTLY into shared-memory `(T, N, ...)` rollout buffer & `(N, ...)` policy scratch
    (zero IPC array pickling, zero `np.concatenate`, zero main-process scatter!)
  - `build_shadow_queries()` (`encode_shadow_batch()`)
  - `PredictorBackend.apply_predicted_one()` + episode auto-reset

Main process stays 100% dedicated to batched GPU inference (`StaticMacroRunner`, `PredictorBackend`)
and Rust `sts2.FightStarts`.
"""
from __future__ import annotations

import atexit
import multiprocessing as mp
from multiprocessing import shared_memory
import os
import sys
from typing import Any

import numpy as np


def _align64(n: int) -> int:
    return (n + 63) & ~63


def _build_shm_layout(tmpl: dict[str, np.ndarray], T: int, N: int):
    """Compute 64-byte aligned byte offsets for `(T, N, ...)` rollout buffer and `(N, ...)` policy scratch."""
    buf_spec: list[tuple[str, tuple[int, ...], str, int]] = []
    pol_spec: list[tuple[str, tuple[int, ...], str, int]] = []
    off = 0
    for k, v in tmpl.items():
        tail = v.shape[1:]
        dt = np.dtype(v.dtype)
        b_shape = (T, N) + tail
        buf_spec.append((k, b_shape, dt.str, off))
        off = _align64(off + int(np.prod(b_shape)) * dt.itemsize)
        p_shape = (N,) + tail
        pol_spec.append((k, p_shape, dt.str, off))
        off = _align64(off + int(np.prod(p_shape)) * dt.itemsize)
    return buf_spec, pol_spec, off


def _attach_views(shm: shared_memory.SharedMemory, spec: list[tuple[str, tuple[int, ...], str, int]]) -> dict[str, np.ndarray]:
    views: dict[str, np.ndarray] = {}
    for k, shape, dt_str, off in spec:
        views[k] = np.ndarray(shape, dtype=np.dtype(dt_str), buffer=shm.buf, offset=off)
    return views


def _worker_loop(conn, wid: int, offset_w: int, n_local: int, seed: int, character: str | None,
                 progress_mode: str, is_eg: bool, single_boss: bool,
                 shm_name: str, buf_spec: list, pol_spec: list):
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    if root not in sys.path:
        sys.path.insert(0, root)
    rl_dir = os.path.join(root, "rl")
    if rl_dir not in sys.path:
        sys.path.insert(0, rl_dir)
    # Keep worker CPU-only and single-threaded for numpy/torch ops
    os.environ["STS2_DEVICE"] = "cpu"
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"

    from rl.macro.model import encode_run_batch
    from rl.macro.shadow import build_shadow_queries
    from rl.macro.sim import CHARACTERS, MacroRunEnv, PredictorBackend

    shm = shared_memory.SharedMemory(name=shm_name)
    shm_buf = _attach_views(shm, buf_spec)
    shm_pol = _attach_views(shm, pol_spec)
    rng = np.random.default_rng(seed + wid * 1000003)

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
            else:
                ps = min(1.0, (e.floor / 52.0 + 0.15 * e.act) / 1.30)
            return prog_w * ps
        return r

    envs = [MacroRunEnv(seed=_next_seed(), character=character, single_boss=single_boss) for _ in range(n_local)]
    env_t = np.zeros(n_local, np.int32)
    pending_combat = np.zeros(n_local, np.bool_)
    T = 0
    last_phi_sig: list[Any] = [None] * n_local

    def _phi_sig(e: MacroRunEnv):
        return (
            e.character,
            tuple((c.cid, c.upgrade, c.enchant, c.growth) for c in e.deck),
            tuple(e.relics),
            e.max_energy,
            e.max_hp,
        )

    def _phi_meta_for(idxs: list[int], need_phi: bool):
        if not need_phi or not idxs:
            return None
        changed = []  # (pos_in_idxs, local_i, base_scen_dict)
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

    def _encode_dec(need_phi: bool = False):
        dec_idx = [i for i in range(n_local) if env_t[i] < T and not pending_combat[i]]
        n_comb = int(pending_combat.sum())
        if not dec_idx:
            return dec_idx, None, None, n_comb
        b_np = encode_run_batch([envs[i] for i in dec_idx])
        t_arr = env_t[dec_idx].copy()
        g_arr = np.asarray(dec_idx, np.int64) + offset_w
        # Write directly into shared-memory rollout buffer & policy scratch (parallel across workers, zero IPC copy!)
        for k, v in b_np.items():
            shm_buf[k][t_arr, g_arr] = v
            shm_pol[k][g_arr] = v
        return dec_idx, t_arr, _phi_meta_for(dec_idx, need_phi), n_comb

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
                conn.send(_encode_dec(need_phi))
            elif op == "DEC_STEP":
                _, dec_idx, acts_np, prog_w, char_probs, need_phi = cmd
                recs = []  # (ti, local_i, rew, done_f, ep_win_or_None, floor, char)
                for pos, i in enumerate(dec_idx):
                    e = envs[i]
                    ti = int(env_t[i])
                    e.step(int(acts_np[pos]))
                    if e.done:
                        r_val = _shape_done(e, prog_w)
                        w = 1.0 if e.won else 0.0
                        recs.append((ti, i, r_val, 1.0, w, e.floor, e.character))
                        e.reset(seed=_next_seed(), character=_sample_char(char_probs))
                        env_t[i] = ti + 1
                    elif e.stage == "combat":
                        pending_combat[i] = True
                    else:
                        recs.append((ti, i, 0.0, 0.0, None, 0, ""))
                        env_t[i] = ti + 1
                next_dec, next_t, next_phi, next_nc = _encode_dec(need_phi)
                conn.send((recs, next_dec, next_t, next_phi, next_nc))
            elif op == "COMBAT_PREP":
                _, need_shadow = cmd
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
                c_envs = [envs[i] for i in active_c]
                scens = [e.pending_combat["scenario"] for e in c_envs]
                sh_pack = build_shadow_queries(c_envs, fast=True) if (need_shadow and c_envs) else None
                conn.send((active_c, fur_done, scens, sh_pack))
            elif op == "COMBAT_APPLY":
                _, active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w, prog_w, char_probs, need_phi = cmd
                recs = []
                still_c = False
                for i in fur_done:
                    e = envs[i]
                    ti = int(env_t[i])
                    if e.done:
                        r_val = _shape_done(e, prog_w)
                        w = 1.0 if e.won else 0.0
                        recs.append((ti, i, r_val, 1.0, w, e.floor, e.character))
                        e.reset(seed=_next_seed(), character=_sample_char(char_probs))
                    else:
                        recs.append((ti, i, 0.0, 0.0, None, 0, ""))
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
                        if e.done:
                            r_val = _shape_done(e, prog_w)
                            w = 1.0 if e.won else 0.0
                            recs.append((ti, i, r_val, 1.0, w, e.floor, e.character))
                            e.reset(seed=_next_seed(), character=_sample_char(char_probs))
                        else:
                            recs.append((ti, i, 0.0, 0.0, None, 0, ""))
                        pending_combat[i] = False
                        env_t[i] = ti + 1
                if still_c:
                    conn.send((recs, True, [], None, None, int(pending_combat.sum())))
                else:
                    next_dec, next_t, next_phi, next_nc = _encode_dec(need_phi)
                    conn.send((recs, False, next_dec, next_t, next_phi, next_nc))
            elif op == "ENCODE_ALL":
                need_phi = bool(cmd[1]) if len(cmd) > 1 else False
                b_all = encode_run_batch(envs)
                for k, v in b_all.items():
                    shm_pol[k][offset_w:offset_w + n_local] = v
                conn.send(_phi_meta_for(list(range(n_local)), need_phi))
    finally:
        shm.close()


class ParallelMacroPool:
    """Manages `W` spawned CPU worker processes with zero-copy shared-memory rollout & policy buffers."""

    def __init__(self, n_envs: int, horizon: int, n_workers: int, seed: int, character: str | None,
                 progress_mode: str, is_eg: bool, single_boss: bool = False):
        assert n_workers >= 1 and n_envs >= n_workers
        from rl.macro.model import encode_run_batch
        from rl.macro.sim import MacroRunEnv

        self.n_envs = n_envs
        self.horizon = horizon
        self.n_workers = n_workers
        base, rem = divmod(n_envs, n_workers)
        self.counts = [base + (1 if w < rem else 0) for w in range(n_workers)]
        self.offsets = [sum(self.counts[:w]) for w in range(n_workers)]

        tmpl = encode_run_batch([MacroRunEnv(seed=seed, character=character)])
        buf_spec, pol_spec, total_bytes = _build_shm_layout(tmpl, horizon, n_envs)
        self._shm = shared_memory.SharedMemory(create=True, size=total_bytes)
        self._shm_closed = False
        self.buf = _attach_views(self._shm, buf_spec)
        self.pol = _attach_views(self._shm, pol_spec)
        atexit.register(self._cleanup_shm)

        ctx = mp.get_context("spawn")
        self.conns = []
        self.procs = []
        for w in range(n_workers):
            parent_c, child_c = ctx.Pipe()
            p = ctx.Process(
                target=_worker_loop,
                args=(child_c, w, self.offsets[w], self.counts[w], seed, character, progress_mode, is_eg, bool(single_boss),
                      self._shm.name, buf_spec, pol_spec),
                daemon=True,
            )
            p.start()
            child_c.close()
            self.conns.append(parent_c)
            self.procs.append(p)

    def _cleanup_shm(self):
        if not self._shm_closed:
            self._shm_closed = True
            try:
                self._shm.close()
            except Exception:
                pass
            try:
                self._shm.unlink()
            except Exception:
                pass

    def encode_all(self, need_phi: bool = False):
        for c in self.conns:
            c.send(("ENCODE_ALL", need_phi))
        phi_metas = [c.recv() for c in self.conns]
        if not need_phi:
            return self.pol
        return self.pol, phi_metas

    def begin_rollout(self, T: int, need_phi: bool = False):
        for c in self.conns:
            c.send(("BEGIN_ROLLOUT", T, need_phi))
        return [c.recv() for c in self.conns]

    def group_slices(self, n_groups: int) -> list[tuple[list[int], int, int]]:
        """Partition workers into `n_groups` contiguous env-range slices: `(worker_ids, env_start, env_end)`."""
        ng = max(1, min(int(n_groups), self.n_workers))
        out = []
        base, rem = divmod(self.n_workers, ng)
        w0 = 0
        for g in range(ng):
            cnt = base + (1 if g < rem else 0)
            ws = list(range(w0, w0 + cnt))
            e0 = self.offsets[ws[0]]
            e1 = self.offsets[ws[-1]] + self.counts[ws[-1]]
            out.append((ws, e0, e1))
            w0 += cnt
        return out

    def pol_slice(self, e0: int, e1: int) -> dict[str, np.ndarray]:
        """Zero-copy slice view of shared-memory `self.pol` for envs `[e0:e1]`."""
        return {k: v[e0:e1] for k, v in self.pol.items()}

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

    def combat_prep_send(self, ws: list[int], need_shadow: bool):
        for w in ws:
            self.conns[w].send(("COMBAT_PREP", need_shadow))

    def combat_apply_send(self, ws: list[int], payloads: list[tuple], prog_w: float, char_probs, need_phi: bool = False):
        for w, (active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w) in zip(ws, payloads):
            self.conns[w].send(("COMBAT_APPLY", active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w, prog_w, char_probs, need_phi))

    def recv_ws(self, ws: list[int]) -> dict[int, Any]:
        return {w: self.conns[w].recv() for w in ws}

    def dec_step(self, dec_lists: list[list[int]], acts_by_w: list[np.ndarray], prog_w: float, char_probs, need_phi: bool = False):
        active_w = []
        for w, (c, dl, acts_w) in enumerate(zip(self.conns, dec_lists, acts_by_w)):
            if dl:
                c.send(("DEC_STEP", dl, acts_w, prog_w, char_probs, need_phi))
                active_w.append(w)
        out: dict[int, Any] = {}
        for w in active_w:
            out[w] = self.conns[w].recv()
        return out

    def combat_prep(self, need_shadow: bool):
        for c in self.conns:
            c.send(("COMBAT_PREP", need_shadow))
        return [c.recv() for c in self.conns]

    def combat_apply(self, payloads: list[tuple], prog_w: float, char_probs, need_phi: bool = False):
        for c, (active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w) in zip(self.conns, payloads):
            c.send(("COMBAT_APPLY", active_c, fur_done, P_w, PK_w, SR_w, R_w, rt_w, prog_w, char_probs, need_phi))
        return [c.recv() for c in self.conns]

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
