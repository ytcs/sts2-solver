"""Uniform combat resolution backends over Rust `sts2.BatchMacroEnv` (zero JSON!).

- `RealCombatBackend`: executes exact `sts2sim` combats via `StreamingCombatQueue.enqueue_from_macro`
  (greedy) and/or `FastSearch.run_from_macro` (adaptive / full search), ALWAYS wiring `goals -> worth`
  and `force_potions=True`.
- `OracleCombatBackend`: ultra-fast GPU surrogate resolver sampling combat outcomes from `CombatOracle`.
"""

from __future__ import annotations

from typing import Protocol

import numpy as np
import torch

import sts2
from rl.combat import heads as H
from rl.combat.search import FastSearch
from rl.common.cuda_graph import BucketedGraphRunner
from rl.common.device import DEV
from .models import MAX_POTIONS
from .oracle import CombatOracle


class CombatBackend(Protocol):
    def resolve(self, menv: sts2.BatchMacroEnv, combat_idxs: list[int], goals: dict[str, np.ndarray] | None = None) -> None: ...


class RealCombatBackend:
    """Zero-JSON real `sts2sim` combat backend supporting `greedy`, `adaptive`, and `search` modes."""

    def __init__(
        self,
        combat_net,
        mode: str = "adaptive",
        roll_net=None,
        n_slots: int = 256,
        max_steps: int = 600,
        M: int = 3,
        K: int = 8,
        roots: int = 256,
        cover: bool = False,
        futures: int = 0,
        exact_turn: bool = False,
        conf_skip: float = 1.0,
        sh: bool = False,
        force_potions: bool = True,
        leaf_turns: int | None = None,
        boss_leaf_turns: int = 2,
        boss_futures: int = 128,
        boss_exact_turn: bool = True,
        boss_conf_skip: float = 1.0,
        boss_use_roll_net: bool = False,
        compile_net: bool = False,
        amp: bool = True,
        dev: torch.device = DEV,
    ):
        assert mode in ("greedy", "adaptive", "search"), mode
        self.net = combat_net.to(dev).eval()
        self.mode = mode
        self.dev = dev
        self.amp = bool(amp and dev.type == "cuda")
        self.is_eg = bool(getattr(self.net, "entity_goals", False))
        self.q = sts2.StreamingCombatQueue(n_slots=n_slots, max_steps=max_steps, turn_cap=H.TURN_CAP, pin_cuda=(dev.type == "cuda"))
        self._dec_cap = 16
        self._s_rows = torch.zeros(self._dec_cap, dtype=torch.long, device=dev)
        self._s_rw = torch.zeros(self._dec_cap, dtype=torch.float32, device=dev)
        self._s_rows_h = torch.zeros(self._dec_cap, dtype=torch.int64, pin_memory=(dev.type == "cuda"))
        self._s_rw_h = torch.zeros(self._dec_cap, dtype=torch.float32, pin_memory=(dev.type == "cuda"))
        self._graphs: dict[tuple[int, int, int], BucketedGraphRunner] = {}
        self.fs = (
            FastSearch(
                self.net, roll_net=roll_net, M=M, K=K, max_steps=max_steps, roots=roots,
                amp=self.amp, cover=cover, futures=futures, exact_turn=exact_turn,
                conf_skip=conf_skip, sh=sh, force_potions=force_potions,
                leaf_turns=leaf_turns, compile_net=compile_net,
            )
            if mode in ("adaptive", "search")
            else None
        )
        # Share CUDA graphs/pool with self.fs and unify into a single call when configs match (zero o_pos/b_pos split!)
        same_as_fs = (
            self.fs is not None
            and self.fs.cover
            and (self.fs.exact is not None) == bool(boss_exact_turn)
            and self.fs.futures >= boss_futures
            and self.fs.leaf_turns >= boss_leaf_turns
            and self.fs.conf_skip >= boss_conf_skip
            and (self.fs.roll_net is (roll_net if boss_use_roll_net and roll_net is not None else self.net))
        )
        self.boss_fs = (
            FastSearch(
                self.net, roll_net=(roll_net if boss_use_roll_net else None), M=M, K=max(K, 8),
                max_steps=max_steps, roots=min(roots, 128), amp=self.amp, cover=True,
                futures=max(futures, boss_futures), exact_turn=boss_exact_turn,
                conf_skip=boss_conf_skip, sh=False, force_potions=force_potions,
                leaf_turns=boss_leaf_turns, compile_net=compile_net,
            )
            if mode in ("adaptive", "search") and boss_futures > 0 and not same_as_fs
            else None
        )
        if self.fs is not None and self.boss_fs is not None:
            self.boss_fs._graphs = self.fs._graphs
            self.boss_fs._pool = self.fs._pool
        self.n_greedy = 0
        self.n_search = 0

    @property
    def supports_streaming(self) -> bool:
        return self.mode == "search" and self.fs is not None and self.boss_fs is None

    def stream_open(self) -> None:
        assert self.fs is not None
        self.fs.stream_open()

    def stream_clear(self) -> None:
        if self.fs is not None:
            self.fs.stream_clear()

    def stream_enqueue(self, menv: sts2.BatchMacroEnv, combat_idxs: list[int], goals: dict[str, np.ndarray] | None = None) -> int:
        assert self.fs is not None
        n = self.fs.stream_enqueue(menv, combat_idxs, goals=goals)
        self.n_search += n
        return n

    def stream_step_until_done(self, min_done: int = 1) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray]:
        assert self.fs is not None
        return self.fs.stream_step_until_done(min_done=min_done)

    def _get_runner(self, E_b: int, L_b: int, dec_mode: int) -> BucketedGraphRunner:
        key = (E_b, L_b, dec_mode)
        r = self._graphs.get(key)
        if r is None:
            shp = dict(E=E_b, L=L_b, has_dec=False) if dec_mode == 0 else (dict(E=E_b, L=L_b, rows=self._s_rows, rows_w=self._s_rw) if dec_mode == 1 else dict(E=E_b, L=L_b, has_dec=True))
            if self.is_eg:
                def _fn(o, m, hk, gw, pk, rg, _shp=shp):
                    gs = dict(hp_knots=hk, global_w=gw, pot_keep=pk, relic_goals=rg)
                    return self.net(o, m, value=False, goals=gs, **_shp)[0].argmax(dim=-1).to(torch.int32)
            else:
                def _fn(o, m, _shp=shp):
                    return self.net(o, m, value=False, **_shp)[0].argmax(dim=-1).to(torch.int32)
            r = BucketedGraphRunner(_fn, buckets=(16, 32, 64, 128, 256, 512), dev=self.dev, amp=self.amp, use_graphs=(self.dev.type == "cuda"))
            self._graphs[key] = r
        return r

    @torch.no_grad()
    def _resolve_greedy(self, menv: sts2.BatchMacroEnv, idxs: list[int], goals: dict[str, np.ndarray] | None) -> None:
        if not idxs:
            return
        self.n_greedy += len(idxs)
        self.q.clear()
        g_by_ei: dict[int, int] = {ei: pos for pos, ei in enumerate(idxs)}
        g_t = {k: torch.as_tensor(v, dtype=torch.float32, device=self.dev) for k, v in goals.items()} if (self.is_eg and goals is not None) else None
        if self.is_eg and g_t is None:
            g_np = H.sample_goals(np.random.default_rng(0), len(idxs), sts2.SETUP_RELICS, mode="macro")
            g_t = {k: torch.from_numpy(v).to(self.dev) for k, v in g_np.items()}

        active, _, E_max, L_max, n_dec = self.q.enqueue_from_macro(menv, idxs)
        done_ids: list[int] = []
        done_ocs: list[np.ndarray] = []
        done_hps: list[np.ndarray] = []
        done_det: list[np.ndarray] = []

        def _drain():
            if self.q.completed_count() > 0:
                jids, ocs, hps, dts, _, _ = self.q.drain_done()
                done_ids.extend(int(x) for x in jids)
                done_ocs.append(ocs.astype(np.int8))
                done_hps.append(hps.astype(np.int32))
                done_det.append(dts)

        _drain()
        while active > 0:
            E_b = 8 if E_max > 4 else 4
            L_b = 64 if L_max > 32 else 32
            if n_dec == 0:
                dec_mode = 0
            elif n_dec <= self._dec_cap:
                dec_mode = 1
                self._s_rows_h.zero_()
                self._s_rw_h.zero_()
                self._s_rows_h[:n_dec] = torch.from_numpy(self.q.dec_rows[:n_dec].astype(np.int64))
                self._s_rw_h[:n_dec] = 1.0
                self._s_rows.copy_(self._s_rows_h, non_blocking=True)
                self._s_rw.copy_(self._s_rw_h, non_blocking=True)
            else:
                dec_mode = 2
            ot = (self.q.obs_t[:active] if self.q._pinned else torch.from_numpy(self.q.obs[:active])).to(self.dev, non_blocking=True)
            mt = (self.q.mask_t[:active] if self.q._pinned else torch.from_numpy(self.q.mask[:active])).to(self.dev, non_blocking=True)
            if self.is_eg and g_t is not None:
                pos_arr = np.array([g_by_ei[int(j)] for j in self.q.slot_job[:active]], dtype=np.int64)
                pt = torch.from_numpy(pos_arr).to(self.dev, non_blocking=True)
                ins = [ot, mt, g_t["hp_knots"][pt], g_t["global_w"][pt], g_t["pot_keep"][pt], g_t["relic_goals"][pt]]
            else:
                ins = [ot, mt]
            acts = self._get_runner(E_b, L_b, dec_mode).run((E_b, L_b, dec_mode), ins, active)[0].cpu().numpy()
            active, _, E_max, L_max, n_dec = self.q.step(acts)
            _drain()

        if done_ids:
            menv.apply_combat_rows(done_ids, np.concatenate(done_ocs), np.concatenate(done_hps), np.concatenate(done_det, axis=0))

    def _resolve_search(self, menv: sts2.BatchMacroEnv, idxs: list[int], goals: dict[str, np.ndarray] | None, use_boss_fs: bool = False) -> None:
        if not idxs:
            return
        eng = self.boss_fs if (use_boss_fs and self.boss_fs is not None) else self.fs
        assert eng is not None
        self.n_search += len(idxs)
        if goals is None and self.is_eg:
            goals = H.sample_goals(np.random.default_rng(0), len(idxs), sts2.SETUP_RELICS, mode="macro")
        res = eng.run_from_macro(menv, idxs, goals=goals)
        ocs = np.rint(res[:, 1]).astype(np.int8)
        hps = np.rint(res[:, 6]).astype(np.int32)
        menv.apply_combat_rows(idxs, ocs, hps, eng.details)

    def resolve(self, menv: sts2.BatchMacroEnv, combat_idxs: list[int], goals: dict[str, np.ndarray] | None = None) -> None:
        if not combat_idxs:
            return
        if self.mode == "greedy":
            self._resolve_greedy(menv, combat_idxs, goals)
            return
        meta = {ei: (k, act, bp) for ei, k, act, bp in menv.pending_combat_meta(combat_idxs)}
        if self.mode == "search":
            if self.boss_fs is None:
                self._resolve_search(menv, combat_idxs, goals, use_boss_fs=False)
                return
            # Route ALL Elites (k==1) and Bosses (k==2) through leaf_turns=2 boss_fs
            b_pos = [p for p, ei in enumerate(combat_idxs) if meta.get(ei, (0, 0, 0))[0] in (1, 2)]
            o_pos = [p for p in range(len(combat_idxs)) if p not in set(b_pos)]
            if o_pos:
                self._resolve_search(menv, [combat_idxs[p] for p in o_pos], {k: v[o_pos] for k, v in goals.items()} if goals is not None else None, use_boss_fs=False)
            if b_pos:
                self._resolve_search(menv, [combat_idxs[p] for p in b_pos], {k: v[b_pos] for k, v in goals.items()} if goals is not None else None, use_boss_fs=True)
            return
        # Adaptive: Bosses & Act 3 Elites -> deep boss_fs (leaf_turns=2); other Elites & low-HP hallways -> FastSearch; safe hallways -> greedy
        summ = menv.summary()
        hp_arr, mhp_arr = summ["hp"], np.maximum(summ["max_hp"], 1)
        b_pos, s_pos, g_pos = [], [], []
        for pos, ei in enumerate(combat_idxs):
            k, act_i, _ = meta.get(ei, (0, 0, 0))
            if (k == 2 or (k == 1 and act_i >= 2)) and self.boss_fs is not None:
                b_pos.append(pos)
            elif k >= 1 or (float(hp_arr[ei]) / float(mhp_arr[ei]) < 0.55):
                s_pos.append(pos)
            else:
                g_pos.append(pos)
        if g_pos:
            self._resolve_greedy(menv, [combat_idxs[p] for p in g_pos], {k: v[g_pos] for k, v in goals.items()} if goals is not None else None)
        if s_pos:
            self._resolve_search(menv, [combat_idxs[p] for p in s_pos], {k: v[s_pos] for k, v in goals.items()} if goals is not None else None, use_boss_fs=False)
        if b_pos:
            self._resolve_search(menv, [combat_idxs[p] for p in b_pos], {k: v[b_pos] for k, v in goals.items()} if goals is not None else None, use_boss_fs=True)


class OracleCombatBackend:
    """Ultra-fast GPU surrogate combat resolver using `CombatOracle` (`PredLiteNet`) for fast proposals/ablation."""

    def __init__(self, oracle: CombatOracle, seed: int = 0):
        self.oracle = oracle
        self.rng = np.random.default_rng(seed)

    def resolve(self, menv: sts2.BatchMacroEnv, combat_idxs: list[int], goals: dict[str, np.ndarray] | None = None) -> None:
        if not combat_idxs:
            return
        pl_dict, _ = menv.encode_oracle_probes(combat_idxs)
        obs = menv.encode_indices(combat_idxs)
        n = len(combat_idxs)
        P_all, PK_all, _, _ = self.oracle.predict_batch(pl_dict)
        meta = {ei: (k, act, bp) for ei, k, act, bp in menv.pending_combat_meta(combat_idxs)}
        summ = menv.summary()
        ocs = np.empty(n, np.int8)
        hps = np.empty(n, np.int32)
        det = np.zeros((n, sts2.DETAILS_COLS), np.float32)
        n_sr = len(sts2.SETUP_RELICS)
        off_pot = 16 + n_sr
        # Sentinel -1 preserves setup-relic counters & marks empty potion slots
        det[:, 16:off_pot] = -1.0
        det[:, off_pot:off_pot + MAX_POTIONS] = -1.0
        pot_ids = pl_dict["pot_id"]
        cursor = 0
        for i, ei in enumerate(combat_idxs):
            k, _, _ = meta.get(ei, (0, 0, 0))
            el_len = max(1, int((obs["rem_elite_id"][i] > 0).sum()))
            hp_cur = int(summ["hp"][ei])
            mhp_cur = max(1, int(summ["max_hp"][ei]))
            has_heal = int(hp_cur < mhp_cur)
            if k == 0:
                base_row = cursor
            elif k == 1:
                base_row = cursor + 1 + int(self.rng.integers(0, el_len))
            else:
                base_row = cursor + 1 + el_len
            cursor += 3 + el_len + 2 * has_heal
            base_row = min(len(P_all) - 1, base_row)
            p = P_all[base_row]
            p = p / max(float(p.sum()), 1e-8)
            cls = int(self.rng.choice(len(p), p=p))
            if cls == 0:
                ocs[i] = -1
                hps[i] = 0
            else:
                ocs[i] = 1
                hps[i] = int(min(mhp_cur, max(1, round(float(H.CENTERS0[cls])))))
            # Sample per-slot potion survival from calibrated PredLiteNet PK head
            out_slot = 0
            for j in range(MAX_POTIONS):
                pid = int(pot_ids[base_row, j]) - 1
                if pid >= 0 and float(self.rng.random()) < float(PK_all[base_row, j]):
                    det[i, off_pot + out_slot] = float(pid)
                    out_slot += 1
        menv.apply_combat_rows(combat_idxs, ocs, hps, det)
