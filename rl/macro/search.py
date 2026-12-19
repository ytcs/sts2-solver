"""Macro decision search over Rust `sts2.BatchMacroEnv`:
- `AfterstateScorer`: evaluates deterministic afterstates `s'_a` via `menv.fork_afterstates` + `CombatOracle` + `V_macro(s')`.
- `CRNSearch`: Common-Random-Number Macro ExIt tree search via `menv.fork_crn` with paired worlds!
"""

from __future__ import annotations

import numpy as np
import torch

import sts2
from rl.common.device import DEV, amp_ctx, to_device
from .backends import CombatBackend
from .models import BASE_GLOBAL_DIM, GLOBAL_DIM, MAX_OPTIONS, SCREEN_REST, CompiledMacroRunner, MacroNet, pick_actions, rest_group_logp
from .oracle import CombatOracle


class AfterstateScorer:
    """Scores legal macro choices by evaluating `V_macro(s'_a, oracle(s'_a)) + prior_weight * log_pi(a|s)`."""

    def __init__(
        self,
        macro_net: MacroNet,
        oracle: CombatOracle | None = None,
        prior_weight: float = 0.08,
        dev: torch.device = DEV,
        amp: bool = True,
        batch: int = 1024,
        runner: CompiledMacroRunner | None = None,
    ):
        self.net = macro_net.to(dev).eval()
        self.oracle = oracle
        self.prior_weight = float(prior_weight)
        self.dev = dev
        self.amp = bool(amp and dev.type == "cuda")
        self.batch = batch
        self.runner = runner if runner is not None else CompiledMacroRunner(self.net, dev=dev, amp=self.amp, enable_compile=True)

    @torch.no_grad()
    def _eval_v_state(self, obs_dict: dict[str, np.ndarray]) -> np.ndarray:
        return self.runner.eval_state(obs_dict, batch=self.batch)

    @torch.no_grad()
    def select(
        self,
        menv: sts2.BatchMacroEnv,
        idxs: list[int],
        obs_cur: dict[str, np.ndarray] | None = None,
        temp: float = 0.0,
        rng: np.random.Generator | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return `(actions, scores_matrix)` for `idxs` using Rust `fork_afterstates` + `CombatOracle`."""
        n = len(idxs)
        if n == 0:
            return np.zeros(0, np.int32), np.zeros((0, MAX_OPTIONS), np.float32)
        if obs_cur is None:
            obs_cur = menv.encode_indices(idxs)
        summ = menv.summary()
        screens = summ["screen"][idxs]

        # Prior policy logits at root state `s` (uses static-bucket compiled runner on GPU)
        pi_logits = self.runner.eval_policy(obs_cur, batch=min(self.batch, 512))

        # Fork all legal deterministic afterstates `s'_a` in Rust (<1 us/state!)
        af_obs, af_pl, af_meta, parents, opts, dones, wons = menv.fork_afterstates(idxs)
        if len(parents) == 0:
            acts = pick_actions(pi_logits, obs_cur["opt_mask"], obs_cur["opt_kind"], screens, greedy=True)
            return acts, pi_logits

        # Attach live CombatOracle micro features to every afterstate `s'_a`!
        if self.oracle is not None and af_obs["glob"].shape[1] >= GLOBAL_DIM:
            af_obs["glob"][:, BASE_GLOBAL_DIM:GLOBAL_DIM] = self.oracle.eval_probes(af_pl, af_meta)

        v_af = self._eval_v_state(af_obs)
        # Override exact terminal afterstates
        v_af = np.where(dones, np.where(wons, 1.0, 0.0), v_af).astype(np.float32)

        scores = np.full((n, MAX_OPTIONS), -1e9, np.float32)
        for p_i in range(n):
            lp = rest_group_logp(pi_logits[p_i], obs_cur["opt_mask"][p_i], obs_cur["opt_kind"][p_i], int(screens[p_i]) == SCREEN_REST)
            scores[p_i] = self.prior_weight * lp

        for k in range(len(parents)):
            p_i, a_i = int(parents[k]), int(opts[k])
            if a_i < MAX_OPTIONS:
                scores[p_i, a_i] = float(v_af[k]) + (float(scores[p_i, a_i]) if scores[p_i, a_i] > -1e8 else 0.0)

        # Mask illegal options strictly
        mask_b = obs_cur["opt_mask"].astype(bool)
        scores = np.where(mask_b, scores, -1e9)
        if temp > 0.0 and rng is not None:
            acts = np.zeros(n, np.int32)
            for i in range(n):
                leg = np.flatnonzero(mask_b[i])
                if len(leg) <= 1:
                    acts[i] = int(leg[0]) if len(leg) else 0
                    continue
                sub = (scores[i, leg].astype(np.float64)) / float(temp)
                sub -= sub.max()
                p = np.exp(sub)
                p /= max(float(p.sum()), 1e-12)
                acts[i] = int(leg[int(rng.choice(len(leg), p=p))])
        else:
            acts = scores.argmax(axis=1).astype(np.int32)
        return acts, scores


class CRNSearch:
    """Common-Random-Number Macro ExIt search: rolls out `K` paired worlds per top-`M` candidate action."""

    def __init__(
        self,
        macro_net: MacroNet,
        backend: CombatBackend,
        oracle: CombatOracle | None = None,
        M: int = 4,
        K: int = 4,
        horizon: int = 6,
        dev: torch.device = DEV,
        amp: bool = True,
    ):
        self.net = macro_net.to(dev).eval()
        self.backend = backend
        self.oracle = oracle
        self.M = M
        self.K = K
        self.horizon = horizon
        self.dev = dev
        self.amp = bool(amp and dev.type == "cuda")

    @torch.no_grad()
    def search(
        self,
        menv: sts2.BatchMacroEnv,
        root_idxs: list[int],
        seed: int = 0,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return `(best_acts, cand_opts[N, M], cand_q[N, M])` using paired CRN rollouts."""
        n = len(root_idxs)
        cand_opts = np.full((n, self.M), -1, np.int32)
        cand_q = np.full((n, self.M), np.nan, np.float32)
        best_acts = np.zeros(n, np.int32)
        if n == 0:
            return best_acts, cand_opts, cand_q

        if self.oracle is not None:
            self.oracle.attach(menv, root_idxs)
        obs = menv.encode_indices(root_idxs)
        bt = to_device(obs, self.dev)
        with amp_ctx(self.amp, self.dev):
            lg = self.net(bt, policy=True)[0].float().cpu().numpy()

        rng = np.random.default_rng(seed)
        cand_lists: list[list[int]] = []
        shared_seeds: list[list[int]] = []
        active_roots: list[int] = []
        active_pos: list[int] = []

        for i, ri in enumerate(root_idxs):
            legal = np.flatnonzero(obs["opt_mask"][i].astype(bool))
            if len(legal) <= 1:
                best_acts[i] = int(legal[0]) if len(legal) else 0
                continue
            order = legal[np.argsort(-lg[i, legal])]
            cands = [int(a) for a in order[:self.M]]
            cand_opts[i, :len(cands)] = cands
            cand_lists.append(cands)
            shared_seeds.append([int(s) for s in rng.integers(1, 1 << 62, size=self.K, dtype=np.uint64)])
            active_roots.append(ri)
            active_pos.append(i)

        if not active_roots:
            return best_acts, cand_opts, cand_q

        # Fork all paired CRN worlds in Rust (`<1 us/branch`!)
        branch_env = menv.fork_crn(active_roots, cand_lists, shared_seeds)
        nb = len(branch_env)
        for _ in range(self.horizon):
            mac, com, _ = branch_env.stages()
            if not mac and not com:
                break
            if com:
                self.backend.resolve(branch_env, com)
            mac, _, _ = branch_env.stages()
            if mac:
                if self.oracle is not None:
                    self.oracle.attach(branch_env, mac)
                b_obs = branch_env.encode_indices(mac)
                b_summ = branch_env.summary()
                with amp_ctx(self.amp, self.dev):
                    b_lg = self.net(to_device(b_obs, self.dev), policy=True)[0].float().cpu().numpy()
                b_acts = pick_actions(b_lg, b_obs["opt_mask"], b_obs["opt_kind"], b_summ["screen"][mac], greedy=True)
                branch_env.step_indices(mac, b_acts)

        # Evaluate leaf state values V_macro(s_H) with exact terminal overrides
        summ = branch_env.summary()
        done = summ["done"].astype(bool)
        won = summ["won"].astype(bool)
        v_leaf = np.where(won, 1.0, 0.0).astype(np.float32)
        alive_idxs = [int(i) for i in np.flatnonzero(~done)]
        if alive_idxs:
            if self.oracle is not None:
                self.oracle.attach(branch_env, alive_idxs)
            l_obs = branch_env.encode_indices(alive_idxs)
            with amp_ctx(self.amp, self.dev):
                _, vl = self.net(to_device(l_obs, self.dev), policy=False, state_only=True)
            v_leaf[alive_idxs] = torch.sigmoid(vl.float()).cpu().numpy()

        # Average paired K worlds per candidate action
        off = 0
        for pos, cands in zip(active_pos, cand_lists):
            for ci in range(len(cands)):
                cand_q[pos, ci] = float(v_leaf[off:off + self.K].mean())
                off += self.K
            best_ci = int(np.nanargmax(cand_q[pos, :len(cands)]))
            best_acts[pos] = cands[best_ci]
        return best_acts, cand_opts, cand_q
