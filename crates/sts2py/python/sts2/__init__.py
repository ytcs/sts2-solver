import json
import numpy as np

from ._sts2 import Sim, replay as _replay, replay_rows as _replay_rows, SearchEnginePy as _SearchEngine, BatchEnv as _BatchEnv, CombatQueue as _CombatQueue, FightStartsPy as _FightStarts, obs_size, action_space, layout, names  # noqa: F401

OBS_SIZE = obs_size()
ACTIONS = action_space()
OBS_VERSION = layout()["consts"]["OBS_VERSION"]
OBS_SIZE_V2 = layout()["consts"]["OBS_SIZE_V2"]
RESOURCE_NAMES = ("pots_spent", "pots_gained", "max_hp_delta", "gold_delta", "cards_lost", "deck_gain", "extra_rewards", "lizard_used")
SETUP_RELICS = names()["setup_relics"]
DETAILS_COLS = 16 + len(SETUP_RELICS) + names()["worth_pot"] + 4
_ENC = json.JSONEncoder(check_circular=False, separators=(",", ":"))


class VecEnv:
    def __init__(self, n_envs, scenarios, seed=0, max_steps=2000, win=1.0, loss=-1.0, hp_bonus=0.0, round_robin=False, turn_cap=0, auto_reset=True):
        if isinstance(scenarios, dict):
            scenarios = [scenarios]
        self.n = n_envs
        self._env = _BatchEnv(n_envs, [s if isinstance(s, str) else _ENC.encode(s) for s in scenarios], seed, max_steps, win, loss, hp_bonus, round_robin, turn_cap, auto_reset)
        self.obs = np.zeros((n_envs, OBS_SIZE), np.float32)
        self.mask = np.zeros((n_envs, ACTIONS), np.uint8)
        self.reward = np.zeros(n_envs, np.float32)
        self.done = np.zeros(n_envs, np.uint8)
        self.outcome = np.zeros(n_envs, np.int8)
        self.illegal = np.zeros(n_envs, np.uint8)
        self._ep = np.zeros((n_envs, 7), np.float32)
        self._res = np.zeros((n_envs, 8), np.float32)
        self._goals = np.zeros((n_envs, 2 + len(SETUP_RELICS)), np.float32)
        self._details = np.zeros((n_envs, DETAILS_COLS), np.float32)

    def reset(self):
        self._env.observe_all(self.obs, self.mask)
        return self.obs, self.mask

    def step(self, actions):
        a = np.ascontiguousarray(actions, dtype=np.int32)
        self._env.step(a, self.obs, self.mask, self.reward, self.done, self.outcome, self.illegal)
        return self.obs, self.mask, self.reward, self.done, {"outcome": self.outcome, "illegal": self.illegal}

    def episode_info(self):
        self._env.episode_info(self._ep)
        e = self._ep
        return {"scenario": e[:, 0].astype(np.int32), "hp_lost": e[:, 1], "hp_end": e[:, 2], "length": e[:, 3].astype(np.int32),
                "hp_end_abs": e[:, 4].astype(np.int32), "max_hp_end": e[:, 5].astype(np.int32), "turns": e[:, 6].astype(np.int32)}

    def episode_resources(self):
        self._env.episode_resources(self._res)
        return self._res

    def episode_goals(self):
        self._env.episode_goals(self._goals)
        return self._goals

    def episode_details(self):
        self._env.episode_details(self._details)
        return self._details


class CombatQueue:
    """Queue-draining batched combat runner with in-Rust forced-single-action auto-skip."""

    def __init__(self, scenarios, n_slots=256, seed=0, max_steps=300, turn_cap=0):
        if isinstance(scenarios, dict):
            scenarios = [scenarios]
        self._q = _CombatQueue([s if isinstance(s, str) else _ENC.encode(s) for s in scenarios], int(n_slots), int(seed), int(max_steps), int(turn_cap))
        self.n_slots = self._q.n_slots()
        self.n_jobs = self._q.n_jobs()
        self.obs = np.zeros((self.n_slots, OBS_SIZE), np.float32)
        self.mask = np.zeros((self.n_slots, ACTIONS), np.uint8)
        self.slot_job = np.full((self.n_slots,), -1, np.int32)

    def reset(self):
        active = self._q.reset(self.obs, self.mask, self.slot_job)
        return self.obs, self.mask, self.slot_job, active

    def step(self, actions):
        a = np.ascontiguousarray(actions, dtype=np.int32)
        active = self._q.step(a, self.obs, self.mask, self.slot_job)
        return self.obs, self.mask, self.slot_job, active

    def results(self):
        n = self.n_jobs
        oc = np.empty(n, np.int8)
        hp = np.empty(n, np.int32)
        det = np.empty((n, DETAILS_COLS), np.float32)
        e0 = np.empty(n, np.float32)
        em = np.empty(n, np.float32)
        self._q.results(oc, hp, det, e0, em)
        return oc.astype(np.int32), hp, det, e0, em


class FightStarts:
    """First observations of scenarios parsed once: observe(seed) equals VecEnv(len, scenarios, seed, round_robin=True).reset()."""

    def __init__(self, scenarios):
        self._st = _FightStarts([s if isinstance(s, str) else _ENC.encode(s) for s in scenarios])
        self.n = len(self._st)
        self._obs = None
        self._mask = None

    def observe(self, seed):
        if self._obs is None:
            self._obs = np.zeros((self.n, OBS_SIZE), np.float32)
            self._mask = np.zeros((self.n, ACTIONS), np.uint8)
        self._st.observe(int(seed), self._obs, self._mask)
        return self._obs, self._mask

    def observe_shuffles_into(self, seeds, out_obs):
        self._st.observe_shuffles_into([int(s) for s in seeds], out_obs)
        return out_obs


def replay(scenario, seed, actions):
    return _replay(json.dumps(scenario), int(seed), np.ascontiguousarray(actions, np.int32))


def replay_rows(scenarios, scen, seeds, actions, off, steps, soff, starts=None):
    """starts: per scenario None or the Sim its fights begin at (rl/exit.py `root`)"""
    return _replay_rows([json.dumps(s) for s in scenarios], [int(x) for x in scen], [int(x) for x in seeds], np.ascontiguousarray(actions, np.int32),
                        [int(x) for x in off], [int(x) for x in steps], [int(x) for x in soff], starts)
