#!/usr/bin/env python3
"""Blind combat PPO trainer in sts2sim with entity-attached macro goals (concave HP curve, per-slot potion keep values,
stateful relic setup targets/bonuses, global resource weights), distributional outcome head, and auxiliary entity heads.

Usage:
  python rl/ppo.py --fights target/train/cur_v115.json --eval data/train/eval.json --out models/ppo_v2.pt
"""
import argparse
import concurrent.futures
import copy
import json
import math
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sts2  # noqa: E402
import heads as H  # noqa: E402
from model import C, DEV, EntityTransformer, Net, SEC, load  # noqa: E402

DEC_COL = SEC["decision"][0]
ENEMY_OFF, ENEMY_STRIDE, ENEMY_MAX = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"]
PILE_OFFS = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))
POT_OFF, POT_K = SEC["potions"][0], C["MAX_POTIONS"]
N_SR = len(sts2.SETUP_RELICS)


def _host_row_meta(obs_np):
    """Per-row active E, pile L, and decision flag on CPU (zero GPU sync)."""
    occ = obs_np[:, ENEMY_OFF:ENEMY_OFF + ENEMY_MAX * ENEMY_STRIDE:ENEMY_STRIDE] > 0.5
    e_r = np.where(occ.any(1), ENEMY_MAX - np.argmax(occ[:, ::-1], axis=1), 1).astype(np.int32)
    l_r = np.ones(len(obs_np), np.int32)
    for po in PILE_OFFS:
        l_r = np.maximum(l_r, (obs_np[:, po:po + 128:2] > 0).sum(1).astype(np.int32))
    dec_r = obs_np[:, DEC_COL] > 0.5
    return e_r, l_r, dec_r


def _bucket_el(E: int, L: int, bucket: bool) -> tuple[int, int]:
    L = min(64, max(1, L))
    if not bucket:
        return E, L
    return (8, 64) if (E > 4 or L > 32) else (4, 32)


def _host_shape_kwargs(obs_np, dev, bucket: bool = False):
    """Compute E, dynamic pile L, and decision row indices on CPU to avoid GPU->CPU syncs."""
    occ = (obs_np[:, ENEMY_OFF:ENEMY_OFF + ENEMY_MAX * ENEMY_STRIDE:ENEMY_STRIDE] > 0.5).any(0)
    E = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
    L = 1
    for po in PILE_OFFS:
        L = max(L, int((obs_np[:, po:po + 128:2] > 0).sum(1).max()))
    E, L = _bucket_el(E, L, bucket)
    rows_np = np.flatnonzero(obs_np[:, DEC_COL] > 0.5)
    if len(rows_np) == 0:
        return dict(E=E, L=L, has_dec=False)
    return dict(E=E, L=L, rows=torch.from_numpy(rows_np).to(dev, non_blocking=True))


def _goals_to_dev(g_np, idx=None, dev=DEV):
    if idx is None:
        return {k: torch.from_numpy(v).to(dev, non_blocking=True) for k, v in g_np.items()}
    return {k: torch.from_numpy(v[idx]).to(dev, non_blocking=True) for k, v in g_np.items()}


def _unpack_mask(bits_f32, K):
    b = bits_f32.astype(np.int64)
    return ((b[:, None] >> np.arange(K, dtype=np.int64)[None, :]) & 1).astype(np.float32)


def hl_gauss(cls, sigma=0.75):
    t = torch.zeros(len(cls), H.NC, device=cls.device, dtype=torch.float32)
    win = cls > 0
    t[~win, 0] = 1.0
    if win.any():
        b = torch.arange(1, H.NC, device=cls.device, dtype=torch.float32)
        g = torch.exp(-0.5 * ((b.unsqueeze(0) - cls[win].float().unsqueeze(1)) / sigma) ** 2)
        t[win, 1:] = g / g.sum(1, keepdim=True)
    return t


def _masked_log_probs(logits, mask):
    m = mask > 0
    lg = logits.float().masked_fill(~m, -1e9)
    return F.log_softmax(lg, dim=-1)


class _RolloutGraphRunner:
    """CUDA-graph-captured rollout policy+value runner for fixed batch size `ng` (EntityTransformer on CUDA)."""

    def __init__(self, net, ng: int, is_eg: bool, amp: bool, dev):
        self.net = net
        self.ng = ng
        self.is_eg = is_eg
        self.amp = amp
        self.dev = dev
        self.dec_cap = 16 if ng > 16 else 0
        self.pool = torch.cuda.graph_pool_handle()
        self.graphs = {}
        self.s_obs = torch.empty((ng, sts2.OBS_SIZE), device=dev, dtype=torch.float32)
        self.s_mask = torch.empty((ng, sts2.ACTIONS), device=dev, dtype=torch.uint8)
        if is_eg:
            self.s_goals = {
                "hp_knots": torch.empty((ng, H.HP_KNOTS), device=dev, dtype=torch.float32),
                "global_w": torch.empty((ng, H.N_GLOBAL_W), device=dev, dtype=torch.float32),
                "pot_keep": torch.empty((ng, POT_K), device=dev, dtype=torch.float32),
                "relic_goals": torch.empty((ng, N_SR, 2), device=dev, dtype=torch.float32),
            }
            self.s_price = None
        else:
            self.s_goals = None
            self.s_price = torch.empty((ng, H.PRICE_DIM), device=dev, dtype=torch.float32)
        if self.dec_cap > 0:
            self.s_rows_h = torch.zeros(self.dec_cap, dtype=torch.int64, pin_memory=True)
            self.s_rw_h = torch.zeros(self.dec_cap, dtype=torch.float32, pin_memory=True)
            self.s_rows = torch.zeros(self.dec_cap, device=dev, dtype=torch.int64)
            self.s_rw = torch.zeros(self.dec_cap, device=dev, dtype=torch.float32)

    def _capture(self, E_s: int, L_s: int, dec_mode: int):
        if dec_mode == 0:
            shp = dict(E=E_s, L=L_s, has_dec=False)
        elif dec_mode == -1:
            shp = dict(E=E_s, L=L_s, has_dec=True)
        else:
            shp = dict(E=E_s, L=L_s, rows=self.s_rows, rows_w=self.s_rw)
        self.net.sync_eval_caches()

        def _fn():
            with torch.autocast(self.dev.type, dtype=torch.bfloat16, enabled=self.amp):
                if self.is_eg:
                    lg, val = self.net(self.s_obs, self.s_mask, goals=self.s_goals, value=True, **shp)
                else:
                    lg, val, _ol, _rn = self.net(self.s_obs, self.s_mask, price=self.s_price, resources=True, **shp)
            lp = _masked_log_probs(lg, self.s_mask)
            return lp, lp.exp(), val.float()

        s = torch.cuda.Stream(device=self.dev)
        s.wait_stream(torch.cuda.current_stream(device=self.dev))
        with torch.cuda.stream(s), torch.no_grad():
            for _ in range(2):
                _fn()
        torch.cuda.current_stream(device=self.dev).wait_stream(s)
        g = torch.cuda.CUDAGraph()
        with torch.cuda.graph(g, pool=self.pool), torch.no_grad():
            lp_out, probs_out, val_out = _fn()
        entry = (g, lp_out, probs_out, val_out)
        self.graphs[(E_s, L_s, dec_mode)] = entry
        return entry

    @torch.no_grad()
    def run(self, ot, mt, gt_or_pt, E_s: int, L_s: int, d_rows):
        self.s_obs.copy_(ot)
        self.s_mask.copy_(mt)
        if self.is_eg:
            for k, v in gt_or_pt.items():
                self.s_goals[k].copy_(v)
        else:
            self.s_price.copy_(gt_or_pt)
        nd = len(d_rows)
        if nd == 0:
            dec_mode = 0
        elif self.dec_cap > 0 and nd <= self.dec_cap:
            dec_mode = self.dec_cap
            self.s_rows_h.zero_()
            self.s_rw_h.zero_()
            self.s_rows_h[:nd] = torch.from_numpy(d_rows)
            self.s_rw_h[:nd] = 1.0
            self.s_rows.copy_(self.s_rows_h, non_blocking=True)
            self.s_rw.copy_(self.s_rw_h, non_blocking=True)
        else:
            dec_mode = -1
        key = (E_s, L_s, dec_mode)
        entry = self.graphs.get(key)
        if entry is None:
            entry = self._capture(E_s, L_s, dec_mode)
        g, lp_out, probs_out, val_out = entry
        g.replay()
        return lp_out, probs_out, val_out


@torch.no_grad()
def evaluate_policy(net, scenarios, n_eval=256, seed=9001, max_steps=300, price_vec=None, goals_mode="linear", batch=256):
    """Greedy blind evaluation on held-out scenarios using sts2.VecEnv (one attempt per scenario)."""
    was_train = net.training
    net.eval()
    sc = scenarios[:n_eval]
    n = len(sc)
    env = sts2.VecEnv(n, sc, seed=seed, max_steps=max_steps, win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, round_robin=True, turn_cap=H.TURN_CAP)
    obs, mask = env.reset()
    is_eg = isinstance(net, EntityTransformer) and net.entity_goals
    is_tx = isinstance(net, EntityTransformer)

    if is_eg:
        g_np = H.sample_goals(np.random.default_rng(0), n, sts2.SETUP_RELICS, max_potions=POT_K, mode=goals_mode)
        if goals_mode == "hoard":
            g_np = H.sample_goals(np.random.default_rng(0), n, sts2.SETUP_RELICS, max_potions=POT_K, mode="macro")
            g_np["pot_keep"][:] = 0.35
            g_np["relic_goals"][:, :, 1] = H.MAX_RELIC_BONUS
        g_t = _goals_to_dev(g_np, dev=DEV)
        pr_np = pr_t = None
    else:
        pv = H.DEFAULT_LINEAR_PRICE if price_vec is None else np.asarray(price_vec, np.float32)
        pr_np = np.broadcast_to(pv[None, :], (n, H.PRICE_DIM)).copy()
        pr_t = torch.from_numpy(pr_np).to(DEV)
        g_np = g_t = None

    # Fight-start win probability prediction for Brier calibration
    p0 = np.empty(n, np.float32)
    use_amp = (DEV.type == "cuda")
    for b in range(0, n, batch):
        ob_b = obs[b:b + batch]
        shp = _host_shape_kwargs(ob_b, DEV) if is_tx else {}
        ot = torch.from_numpy(ob_b).to(DEV, non_blocking=True)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
            if is_eg:
                gb = {k: v[b:b + batch] for k, v in g_t.items()}
                ol = net.heads_out(ot, goals=gb, **shp)
            elif is_tx:
                ol = net.heads_out(ot, price=pr_t[b:b + batch], **shp)
            else:
                ol = net.heads_out(ot)
        p0[b:b + batch] = 1.0 - torch.softmax(ol.float(), 1)[:, 0].cpu().numpy()

    finished = np.zeros(n, bool)
    outcomes = np.zeros(n, np.int8)
    hp_ends = np.zeros(n, np.float32)
    rewards = np.zeros(n, np.float32)
    pots_spent = np.zeros(n, np.float32)
    sr_owned_tot, sr_hit_tot = 0, 0
    steps = 0
    while not finished.all() and steps < max_steps + 5:
        acts = np.zeros(n, np.int32)
        active = np.flatnonzero(~finished)
        for b in range(0, len(active), batch):
            idx = active[b:b + batch]
            ob_b = obs[idx]
            shp = _host_shape_kwargs(ob_b, DEV) if is_tx else {}
            ot = torch.from_numpy(ob_b).to(DEV, non_blocking=True)
            mt = torch.from_numpy(mask[idx]).to(DEV, non_blocking=True)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                if is_eg:
                    gb = {k: v[idx] for k, v in g_t.items()}
                    lg = net(ot, mt, value=False, goals=gb, **shp)[0]
                elif is_tx:
                    lg = net(ot, mt, value=False, price=pr_t[idx], **shp)[0]
                else:
                    lg = net(ot, mt, value=False)[0]
            acts[idx] = lg.argmax(1).cpu().numpy().astype(np.int32)
        obs, mask, _r, done, info = env.step(acts)
        newly = (~finished) & (done > 0)
        if newly.any():
            ei = env.episode_info()
            er = env.episode_resources()
            eg = env.episode_goals()
            oc = info["outcome"][newly]
            outcomes[newly] = oc
            hp_ends[newly] = ei["hp_end"][newly]
            pots_spent[newly] = er[newly, 0]
            if is_eg:
                gn = {k: v[newly] for k, v in g_np.items()}
                rewards[newly] = H.terminal_reward_goals(oc, ei["hp_end_abs"][newly], ei["max_hp_end"][newly], er[newly], eg[newly],
                                                         gn["hp_knots"], gn["global_w"], gn["pot_keep"], gn["relic_goals"])
                won_m = (oc == 1) | (oc == 5)
                if won_m.any():
                    re_ = eg[newly][won_m, 2:]
                    tg_ = gn["relic_goals"][won_m, :, 0]
                    own = re_ >= 0
                    sr_owned_tot += int(own.sum())
                    sr_hit_tot += int((own & (np.abs(re_ - tg_) < 0.5)).sum())
            else:
                rewards[newly] = H.terminal_reward(oc, ei["hp_end_abs"][newly], ei["max_hp_end"][newly], er[newly], pr_np[newly])
            finished[newly] = True
        steps += 1
    if was_train:
        net.train()
    valid = (outcomes == 1) | (outcomes == -1) | (outcomes == 5)
    won = (outcomes == 1).astype(np.float32)
    brier = float(np.mean((p0[valid] - won[valid]) ** 2)) if valid.any() else float("nan")
    return {
        "n": int(valid.sum()),
        "win": float(won[valid].mean()) if valid.any() else 0.0,
        "val": float(rewards[valid].mean()) if valid.any() else 0.0,
        "hp_win": float(hp_ends[outcomes == 1].mean()) if (outcomes == 1).any() else 0.0,
        "brier": brier,
        "pots": float(pots_spent[valid].mean()) if valid.any() else 0.0,
        "sr_hit": (sr_hit_tot / sr_owned_tot) if sr_owned_tot else float("nan"),
        "sr_n": sr_owned_tot,
    }


def make_net(a):
    if a.init:
        net = load(a.init).train()
        ck = torch.load(a.init, map_location="cpu", weights_only=False)
        args = ck.get("args", {})
        if getattr(a, "reset_pot_heads", False) and getattr(net, "entity_goals", False):
            with torch.no_grad():
                net.potion_enc[0].weight[:, -1].zero_()
                net.b_pot[0].weight[:, -1].zero_()
                net.disc_pot[0].weight[:, -1].zero_()
                net.pot_keep_head[2].weight.zero_()
                net.pot_keep_head[2].bias.zero_()
                w2 = net.b_pot[2].weight[0]
                neg_idx = (w2 < 0).nonzero().squeeze(1)
                if len(neg_idx):
                    net.b_pot[0].weight[neg_idx, -1] = 1.5
            print("Reset pot_keep_head & initialized negative pot_keep sensitivity on b_pot", flush=True)
        return net, args
    if a.arch == "transformer":
        eg = bool(a.entity_goals)
        net = EntityTransformer(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=True, obs=sts2.OBS_VERSION, entity_goals=eg).to(DEV)
        args = dict(arch="transformer", d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=True, obs_version=sts2.OBS_VERSION, entity_goals=eg)
    else:
        net = Net(d=a.d, e=a.e, rounds=a.layers, heads=True, obs=sts2.OBS_VERSION).to(DEV)
        args = dict(arch="mlp", d=a.d, e=a.e, rounds=a.layers, heads=True, obs_version=sts2.OBS_VERSION)
    return net, args


@torch.no_grad()
def _build_curriculum_pool(net, scenarios, rng, seed=7001, max_steps=600, batch=512, easy_floor=0.15):
    """Dynamic difficulty curriculum (Prioritized Level Replay): shift easy solved fights down to `easy_floor`
    while upsampling frontier losses & close wins (especially long/hard Boss & Elite fights). Zero card/relic heuristics."""
    was_train = net.training
    net.eval()
    is_tx = isinstance(net, EntityTransformer)
    is_eg = is_tx and net.entity_goals
    if is_tx:
        net.sync_eval_caches()
    n_tot = len(scenarios)
    use_amp = (DEV.type == "cuda")
    oc_all = np.zeros(n_tot, np.int8)
    hp_lost = np.zeros(n_tot, np.float32)
    p0_all = np.zeros(n_tot, np.float32)
    chunk = min(batch, n_tot)
    for s0 in range(0, n_tot, chunk):
        sub = scenarios[s0:s0 + chunk]
        m = len(sub)
        env = sts2.VecEnv(m, sub, seed=seed + s0, max_steps=max_steps, win=H.WIN, loss=H.LOSS,
                          hp_bonus=H.HP_BONUS, round_robin=True, turn_cap=H.TURN_CAP)
        obs, mask = env.reset()
        if is_eg:
            g_np = H.sample_goals(np.random.default_rng(0), m, sts2.SETUP_RELICS, max_potions=POT_K, mode="linear")
            g_t = _goals_to_dev(g_np, dev=DEV)
        else:
            pr_t = torch.from_numpy(np.broadcast_to(H.DEFAULT_LINEAR_PRICE[None, :], (m, H.PRICE_DIM)).copy()).to(DEV)
        shp0 = _host_shape_kwargs(obs, DEV) if is_tx else {}
        ot0 = torch.from_numpy(obs).to(DEV, non_blocking=True)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
            ol0 = net.heads_out(ot0, goals=g_t, **shp0) if is_eg else (net.heads_out(ot0, price=pr_t, **shp0) if is_tx else net.heads_out(ot0))
        p0_all[s0:s0 + m] = 1.0 - torch.softmax(ol0.float(), 1)[:, 0].cpu().numpy()

        finished = np.zeros(m, bool)
        steps = 0
        while not finished.all() and steps < max_steps + 5:
            acts = np.zeros(m, np.int32)
            active = np.flatnonzero(~finished)
            ob_b = obs[active]
            shp = _host_shape_kwargs(ob_b, DEV) if is_tx else {}
            ot = torch.from_numpy(ob_b).to(DEV, non_blocking=True)
            mt = torch.from_numpy(mask[active]).to(DEV, non_blocking=True)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                if is_eg:
                    lg = net(ot, mt, value=False, goals={k: v[active] for k, v in g_t.items()}, **shp)[0]
                elif is_tx:
                    lg = net(ot, mt, value=False, price=pr_t[active], **shp)[0]
                else:
                    lg = net(ot, mt, value=False)[0]
            acts[active] = lg.argmax(1).cpu().numpy().astype(np.int32)
            obs, mask, _r, done, info = env.step(acts)
            newly = (~finished) & (done > 0)
            if newly.any():
                ei = env.episode_info()
                oc_all[s0 + np.flatnonzero(newly)] = info["outcome"][newly]
                mx = np.maximum(ei["max_hp_end"][newly], 1.0)
                hp0 = np.array([float(sub[i].get("hp", sub[i].get("max_hp", 80))) for i in np.flatnonzero(newly)], np.float32)
                hp_lost[s0 + np.flatnonzero(newly)] = np.maximum(0.0, hp0 - ei["hp_end_abs"][newly]) / mx
                finished[newly] = True
            steps += 1
    if was_train:
        net.train()

    pool = []
    n_easy = n_easy_kept = n_close = n_floss = n_xloss = 0
    for i, sc in enumerate(scenarios):
        won = (oc_all[i] == 1)
        p0 = float(p0_all[i])
        if not won:
            if p0 >= 0.03:
                pool.extend([sc] * 6)
                n_floss += 1
            else:
                pool.extend([sc] * 2)
                n_xloss += 1
        elif hp_lost[i] >= 0.25 or p0 < 0.85:
            pool.extend([sc] * 3)
            n_close += 1
        else:
            n_easy += 1
            if rng.random() < easy_floor:
                pool.append(sc)
                n_easy_kept += 1
    if not pool:
        pool = list(scenarios)
    stats = f"pool {n_tot}->{len(pool)} (easy={n_easy} kept {n_easy_kept}, close={n_close}x3, frontier_loss={n_floss}x6, extreme_loss={n_xloss}x2)"
    return pool, stats


def save_ckpt(path, net, net_args, step, extra=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    payload = {"net": {k: v.detach().cpu() for k, v in net.state_dict().items()}, "args": net_args, "ppo_step": step}
    if extra:
        payload["ppo"] = extra
    tmp = path + ".tmp"
    torch.save(payload, tmp)
    os.replace(tmp, path)


def train(a):
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    scenarios = [s for f in a.fights for s in json.load(open(f))]
    eval_scen = json.load(open(a.eval)) if a.eval else None
    net, net_args = make_net(a)
    is_tx = isinstance(net, EntityTransformer)
    is_eg = is_tx and net.entity_goals
    n_params = sum(p.numel() for p in net.parameters())
    ema_net = copy.deepcopy(net).eval() if a.ema > 0 else None
    if ema_net is not None:
        for p in ema_net.parameters():
            p.requires_grad_(False)

    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    net_params = list(net.parameters())
    ema_params = list(ema_net.parameters()) if ema_net is not None else []
    opt = torch.optim.AdamW(net_params, lr=a.lr, weight_decay=a.wd, eps=1e-5, fused=(DEV.type == "cuda"))
    amp = a.amp and DEV.type == "cuda"
    use_compile = a.compile and DEV.type == "cuda"
    use_cg = a.cuda_graph and is_tx and DEV.type == "cuda"
    if use_compile:
        torch._dynamo.config.recompile_limit = 32
    fwd_net = net
    train_fwd = torch.compile(net, dynamic=False) if use_compile else net
    hl_lut = hl_gauss(torch.arange(H.NC, device=DEV), a.sigma)

    N, T = a.envs, a.horizon
    n_groups = 2 if (N >= 64 and N % 2 == 0) else 1
    ng = N // n_groups
    roll_runner = _RolloutGraphRunner(net, ng, is_eg, amp, DEV) if use_cg else None
    envs_g, obs_g, mask_g, _pinned_ptrs = [], [], [], []

    def _reset_envs(scen_pool, seed_off=0):
        for ptr in _pinned_ptrs:
            try:
                torch.cuda.cudart().cudaHostUnregister(ptr)
            except Exception:
                pass
        _pinned_ptrs.clear()
        envs_g.clear()
        obs_g.clear()
        mask_g.clear()
        for g in range(n_groups):
            ev_i = sts2.VecEnv(ng, scen_pool, seed=a.seed + seed_off + g * 1000003, max_steps=a.max_steps,
                               win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, round_robin=False, turn_cap=H.TURN_CAP)
            if DEV.type == "cuda":
                for arr in (ev_i.obs, ev_i.mask):
                    ptr = int(arr.ctypes.data)
                    if int(torch.cuda.cudart().cudaHostRegister(ptr, arr.nbytes, 0)) == 0:
                        _pinned_ptrs.append(ptr)
            o_i, m_i = ev_i.reset()
            envs_g.append(ev_i)
            obs_g.append(o_i)
            mask_g.append(m_i)

    init_pool = scenarios
    if a.curriculum_every > 0 and a.init:
        t_c = time.time()
        init_pool, c_stats = _build_curriculum_pool(net, scenarios, rng, seed=a.seed + 7001, max_steps=a.max_steps, easy_floor=a.easy_floor)
        print(f"  [curriculum upd 0, {time.time() - t_c:.1f}s] {c_stats}", flush=True)
    _reset_envs(init_pool, seed_off=0)
    step_pool = concurrent.futures.ThreadPoolExecutor(1) if n_groups > 1 else None
    best_eval_s = -1e9
    best_eval_brier = 1e9
    no_imp_evals = 0
    collapse_evals = 0

    if is_eg:
        cur_goals = H.sample_goals(rng, N, sts2.SETUP_RELICS, max_potions=POT_K, mode=a.price_mode)
        g_cur_goals = {k: torch.from_numpy(v).to(DEV) for k, v in cur_goals.items()}
        cur_price = g_cur_price = None
    else:
        cur_price = H.sample_prices(rng, N, mode=a.price_mode)
        g_cur_price = torch.from_numpy(cur_price).to(DEV)
        cur_goals = g_cur_goals = None

    # Pre-allocated GPU rollout buffers (obs, mask, act, logp, choice, goals stay on GPU -> zero redundant H2D!)
    B_tot = T * N
    g_obs_3d = torch.empty((T, N, sts2.OBS_SIZE), device=DEV, dtype=torch.float32)
    g_mask_3d = torch.empty((T, N, sts2.ACTIONS), device=DEV, dtype=torch.uint8)
    g_act_3d = torch.empty((T, N), device=DEV, dtype=torch.int64)
    g_logp_3d = torch.empty((T, N), device=DEV, dtype=torch.float32)
    g_ch_3d = torch.empty((T, N), device=DEV, dtype=torch.float32)
    pack_h = torch.empty((2, ng), dtype=torch.float32, pin_memory=(DEV.type == "cuda"))
    b_e_max = np.ones((T, N), np.int32)
    b_l_max = np.ones((T, N), np.int32)
    b_dec_row = np.zeros((T, N), np.bool_)
    b_val = np.empty((T, N), np.float32)
    b_rew = np.empty((T, N), np.float32)
    b_done = np.empty((T, N), np.float32)
    b_cls = np.empty((T, N), np.int16)
    if is_eg:
        g_goals_3d = {k: torch.empty((T, N, *v.shape[1:]), device=DEV, dtype=torch.float32) for k, v in cur_goals.items()}
        b_res = np.empty((T, N, H.N_GLOBAL_W), np.float32)
        b_pk_mask = np.empty((T, N, POT_K), np.float32)
        b_pk_tgt = np.empty((T, N, POT_K), np.float32)
        b_sr_mask = np.empty((T, N, N_SR), np.float32)
        b_sr_tgt = np.empty((T, N, N_SR), np.float32)
        g_scale = H.GLOBAL_SCALE[None, :]
    else:
        g_price_3d = torch.empty((T, N, H.PRICE_DIM), device=DEV, dtype=torch.float32)
        b_res = np.empty((T, N, H.N_RES), np.float32)
        res_scale = H.RES_SCALE[None, :]

    # Pre-allocate epoch-shuffled contiguous GPU buffers when VRAM comfortably allows (eliminates scattered minibatch gathers)
    use_ep_buf = (
        DEV.type == "cuda"
        and torch.cuda.get_device_properties(DEV).total_memory >= 16 * (1024 ** 3)
        and (B_tot * sts2.OBS_SIZE * 4) < 3_000_000_000
    )
    if use_ep_buf:
        ep_obs_buf = torch.empty((B_tot, sts2.OBS_SIZE), device=DEV, dtype=torch.float32)
        ep_mask_buf = torch.empty((B_tot, sts2.ACTIONS), device=DEV, dtype=torch.uint8)
        ep_act_buf = torch.empty(B_tot, device=DEV, dtype=torch.int64)
        ep_logp_buf = torch.empty(B_tot, device=DEV, dtype=torch.float32)
        ep_adv_buf = torch.empty(B_tot, device=DEV, dtype=torch.float32)
        ep_ret_buf = torch.empty(B_tot, device=DEV, dtype=torch.float32)
        ep_cls_buf = torch.empty(B_tot, device=DEV, dtype=torch.int64)
        ep_res_buf = torch.empty((B_tot, b_res.shape[2]), device=DEV, dtype=torch.float32)
        ep_ch_buf = torch.empty(B_tot, device=DEV, dtype=torch.float32)
        if is_eg:
            ep_goals_buf = {k: torch.empty((B_tot, *v.shape[1:]), device=DEV, dtype=torch.float32) for k, v in cur_goals.items()}
            ep_pkm_buf = torch.empty((B_tot, POT_K), device=DEV, dtype=torch.float32)
            ep_pkt_buf = torch.empty((B_tot, POT_K), device=DEV, dtype=torch.float32)
            ep_srm_buf = torch.empty((B_tot, N_SR), device=DEV, dtype=torch.float32)
            ep_srt_buf = torch.empty((B_tot, N_SR), device=DEV, dtype=torch.float32)
        else:
            ep_price_buf = torch.empty((B_tot, H.PRICE_DIM), device=DEV, dtype=torch.float32)

    # Pre-allocated race-free pinned/GPU decision-row buffers for compiled PPO updates
    n_mb_per_ep = (B_tot + a.mb - 1) // a.mb
    cap1, cap2 = (64, 256) if a.mb >= 1024 else (32, 96)
    if use_compile:
        u_slots = max(1, a.epochs * n_mb_per_ep)
        u_rows_h = torch.zeros((u_slots, cap2), dtype=torch.int64, pin_memory=True)
        u_rw_h = torch.zeros((u_slots, cap2), dtype=torch.float32, pin_memory=True)
        u_rows_g = torch.zeros(cap2, device=DEV, dtype=torch.int64)
        u_rw_g = torch.zeros(cap2, device=DEV, dtype=torch.float32)

    print(f"PPO start: {len(scenarios)} train fights, {a.arch} (entity_goals={is_eg}, {n_params:,} params), dev={DEV}, amp={amp}, compile={use_compile}, cg={use_cg}, "
          f"envs={N}(g={n_groups}), T={T}, mb={a.mb}, ep_buf={use_ep_buf}, updates={a.updates}, price_mode={a.price_mode}", flush=True)

    if eval_scen and a.eval_every > 0:
        ev = evaluate_policy(net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, goals_mode="linear", batch=a.eval_batch)
        print(f"upd 0 eval(lin): win={ev['win']:.3f} val={ev['val']:+.3f} hp_win={ev['hp_win']:.3f} brier={ev['brier']:.4f} pots={ev['pots']:.2f}", flush=True)

    def _finish_step(g_i: int, t_i: int, step_res):
        s0, s1 = g_i * ng, (g_i + 1) * ng
        o_n, m_n, _r, done, info = step_res
        obs_g[g_i], mask_g[g_i] = o_n, m_n
        d_bool = done > 0
        b_done[t_i, s0:s1] = d_bool.astype(np.float32)
        oc = info["outcome"]
        rew = np.zeros(ng, np.float32)
        b_cls[t_i, s0:s1] = -1
        b_res[t_i, s0:s1] = 0.0
        if is_eg:
            b_pk_mask[t_i, s0:s1] = 0.0
            b_pk_tgt[t_i, s0:s1] = 0.0
            b_sr_mask[t_i, s0:s1] = 0.0
            b_sr_tgt[t_i, s0:s1] = 0.0
        if d_bool.any():
            ev_i = envs_g[g_i]
            ei = ev_i.episode_info()
            er = ev_i.episode_resources()
            idx = np.flatnonzero(d_bool)
            gidx = idx + s0
            oc_d = oc[idx]
            if is_eg:
                eg = ev_i.episode_goals()[idx]
                tr = H.terminal_reward_goals(oc_d, ei["hp_end_abs"][idx], ei["max_hp_end"][idx], er[idx], eg,
                                             cur_goals["hp_knots"][gidx], cur_goals["global_w"][gidx],
                                             cur_goals["pot_keep"][gidx], cur_goals["relic_goals"][gidx])
                rew[idx] = tr
                wl = (oc_d == 1) | (oc_d == -1)
                if wl.any():
                    wli_l = idx[wl]
                    wli_g = gidx[wl]
                    won = oc_d[wl] == 1
                    b_cls[t_i, wli_g] = H.end_class(won, ei["hp_end_abs"][wli_l]).astype(np.int16)
                    g_res = er[wli_l][:, H.GLOBAL_RES_IDX]
                    b_res[t_i, wli_g] = np.where(won[:, None], g_res / g_scale, 0.0)
                surv = (oc_d == 1) | (oc_d == 5)
                if surv.any():
                    si_g = gidx[surv]
                    egs = eg[surv]
                    b_pk_mask[t_i, si_g] = _unpack_mask(egs[:, 0], POT_K)
                    b_pk_tgt[t_i, si_g] = _unpack_mask(egs[:, 1], POT_K)
                    re_ = egs[:, 2:]
                    own = re_ >= 0
                    b_sr_mask[t_i, si_g] = own.astype(np.float32)
                    b_sr_tgt[t_i, si_g] = (own & (np.abs(re_ - cur_goals["relic_goals"][si_g, :, 0]) < 0.5)).astype(np.float32)
                fresh = H.sample_goals(rng, len(idx), sts2.SETUP_RELICS, max_potions=POT_K, mode=a.price_mode)
                gidx_t = torch.from_numpy(gidx).to(DEV, non_blocking=True)
                for k in cur_goals:
                    cur_goals[k][gidx] = fresh[k]
                    g_cur_goals[k].index_copy_(0, gidx_t, torch.from_numpy(fresh[k]).to(DEV, non_blocking=True))
            else:
                tr = H.terminal_reward(oc_d, ei["hp_end_abs"][idx], ei["max_hp_end"][idx], er[idx], cur_price[gidx])
                rew[idx] = tr
                wl = (oc_d == 1) | (oc_d == -1)
                if wl.any():
                    wli_l = idx[wl]
                    wli_g = gidx[wl]
                    won = oc_d[wl] == 1
                    b_cls[t_i, wli_g] = H.end_class(won, ei["hp_end_abs"][wli_l]).astype(np.int16)
                    b_res[t_i, wli_g] = np.where(won[:, None], er[wli_l] / res_scale, 0.0)
                fresh_p = H.sample_prices(rng, len(idx), mode=a.price_mode)
                cur_price[gidx] = fresh_p
                gidx_t = torch.from_numpy(gidx).to(DEV, non_blocking=True)
                g_cur_price.index_copy_(0, gidx_t, torch.from_numpy(fresh_p).to(DEV, non_blocking=True))
            for k_i, o_k in enumerate(oc_d):
                if o_k in (1, -1, 5):
                    ep_wins.append(1.0 if o_k == 1 else 0.0)
                    ep_vals.append(float(tr[k_i]))
                    ep_lens.append(int(ei["length"][idx[k_i]]))
        b_rew[t_i, s0:s1] = rew

    t_start = time.time()
    total_steps = 0
    ep_wins, ep_vals, ep_lens = [], [], []

    for upd in range(1, a.updates + 1):
        t0 = time.time()
        frac = (upd - 1) / max(1, a.updates)
        lr_now = a.lr * max(a.lr_floor, 0.5 * (1.0 + math.cos(math.pi * frac)))
        ent_now = a.ent_end + (a.ent_coef - a.ent_end) * max(0.0, 1.0 - frac)
        for pg in opt.param_groups:
            pg["lr"] = lr_now

        # 1. Collect T steps across N envs (groups=2 overlaps Rust VecEnv.step with GPU forward!)
        net.eval()
        if is_tx:
            net.sync_eval_caches()
        pending_fut = None
        pending_meta = None
        for t in range(T):
            for g_i in range(n_groups):
                s0, s1 = g_i * ng, (g_i + 1) * ng
                if pending_fut is not None and pending_meta[0] == g_i:
                    _finish_step(pending_meta[0], pending_meta[1], pending_fut.result())
                    pending_fut = None
                ob_g = obs_g[g_i]
                mk_g = mask_g[g_i]
                e_r, l_r, dec_r = _host_row_meta(ob_g)
                b_e_max[t, s0:s1] = e_r
                b_l_max[t, s0:s1] = l_r
                b_dec_row[t, s0:s1] = dec_r

                d_rows = np.flatnonzero(dec_r)
                E_s, L_s = _bucket_el(int(e_r.max()), int(l_r.max()), use_compile or use_cg)
                with torch.no_grad():
                    g_obs_3d[t, s0:s1].copy_(torch.from_numpy(ob_g), non_blocking=True)
                    g_mask_3d[t, s0:s1].copy_(torch.from_numpy(mk_g), non_blocking=True)
                    ot = g_obs_3d[t, s0:s1]
                    mt = g_mask_3d[t, s0:s1]
                    g_ch_3d[t, s0:s1].copy_((mt.sum(1) > 1).float())
                    if is_eg:
                        gt = {k: v[s0:s1] for k, v in g_cur_goals.items()}
                        for k, v in gt.items():
                            g_goals_3d[k][t, s0:s1].copy_(v)
                    else:
                        pt = g_cur_price[s0:s1]
                        g_price_3d[t, s0:s1].copy_(pt)

                    if roll_runner is not None:
                        lp, probs, val_f = roll_runner.run(ot, mt, gt if is_eg else pt, E_s, L_s, d_rows)
                    else:
                        shp = dict(E=E_s, L=L_s,
                                   **(dict(has_dec=False) if len(d_rows) == 0 else dict(rows=torch.from_numpy(d_rows).to(DEV, non_blocking=True))))
                        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                            if is_eg:
                                lg, val = fwd_net(ot, mt, goals=gt, value=True, **shp)
                            elif is_tx:
                                lg, val, _ol, _rn = fwd_net(ot, mt, price=pt, resources=True, **shp)
                            else:
                                lg, val = fwd_net(ot, mt, policy=True, value=True, **shp)
                        lp = _masked_log_probs(lg, mt)
                        probs = lp.exp()
                        val_f = val.float()
                    act = torch.multinomial(probs, 1).squeeze(1)
                    logp = lp.gather(1, act.unsqueeze(1)).squeeze(1)
                    g_act_3d[t, s0:s1].copy_(act)
                    g_logp_3d[t, s0:s1].copy_(logp)
                    pack_h[0].copy_(act.float())
                    pack_h[1].copy_(val_f)
                act_np = pack_h[0].numpy().astype(np.int32)
                b_val[t, s0:s1] = pack_h[1].numpy()

                if step_pool is not None:
                    if pending_fut is not None:
                        _finish_step(pending_meta[0], pending_meta[1], pending_fut.result())
                    pending_fut = step_pool.submit(envs_g[g_i].step, act_np)
                    pending_meta = (g_i, t)
                else:
                    _finish_step(g_i, t, envs_g[g_i].step(act_np))
        if pending_fut is not None:
            _finish_step(pending_meta[0], pending_meta[1], pending_fut.result())
            pending_fut = None

        # Bootstrap value for final state
        last_val = np.empty(N, np.float32)
        with torch.no_grad():
            for g_i in range(n_groups):
                s0, s1 = g_i * ng, (g_i + 1) * ng
                ob_g = obs_g[g_i]
                ot = torch.from_numpy(ob_g).to(DEV, non_blocking=True)
                shp = _host_shape_kwargs(ob_g, DEV, bucket=use_compile)
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if is_eg:
                        gt = {k: v[s0:s1] for k, v in g_cur_goals.items()}
                        last_val[s0:s1] = fwd_net(ot, None, policy=False, value=True, goals=gt, **shp)[1].float().cpu().numpy()
                    elif is_tx:
                        pt = g_cur_price[s0:s1]
                        last_val[s0:s1] = fwd_net(ot, None, policy=False, value=True, price=pt, **shp)[1].float().cpu().numpy()
                    else:
                        last_val[s0:s1] = fwd_net(ot, None, policy=False, value=True, **shp)[1].float().cpu().numpy()
        t_roll = time.time() - t0

        # 2. GAE advantages and backwards propagation of completed-episode targets
        adv = np.empty((T, N), np.float32)
        ep_cls = np.full((T, N), -1, np.int16)
        ep_res = np.zeros_like(b_res)
        if is_eg:
            ep_pk_m = np.zeros_like(b_pk_mask)
            ep_pk_t = np.zeros_like(b_pk_tgt)
            ep_sr_m = np.zeros_like(b_sr_mask)
            ep_sr_t = np.zeros_like(b_sr_tgt)
            c_pkm, c_pkt = np.zeros((N, POT_K), np.float32), np.zeros((N, POT_K), np.float32)
            c_srm, c_srt = np.zeros((N, N_SR), np.float32), np.zeros((N, N_SR), np.float32)
        gae = np.zeros(N, np.float32)
        cur_cls = np.full(N, -1, np.int16)
        cur_res = np.zeros((N, b_res.shape[2]), np.float32)
        for t in range(T - 1, -1, -1):
            nonterm = 1.0 - b_done[t]
            next_v = last_val if t == T - 1 else b_val[t + 1]
            delta = b_rew[t] + a.gamma * next_v * nonterm - b_val[t]
            gae = delta + a.gamma * a.gae_lam * nonterm * gae
            adv[t] = gae
            d_i = b_done[t] > 0.5
            if d_i.any():
                cur_cls = np.where(d_i, b_cls[t], cur_cls)
                cur_res = np.where(d_i[:, None], b_res[t], cur_res)
                if is_eg:
                    c_pkm = np.where(d_i[:, None], b_pk_mask[t], c_pkm)
                    c_pkt = np.where(d_i[:, None], b_pk_tgt[t], c_pkt)
                    c_srm = np.where(d_i[:, None], b_sr_mask[t], c_srm)
                    c_srt = np.where(d_i[:, None], b_sr_tgt[t], c_srt)
            ep_cls[t] = cur_cls
            ep_res[t] = cur_res
            if is_eg:
                ep_pk_m[t], ep_pk_t[t] = c_pkm, c_pkt
                ep_sr_m[t], ep_sr_t[t] = c_srm, c_srt
        ret = adv + b_val

        # Flatten (T * N) — obs, mask, act, logp, choice, goals are ALREADY resident on GPU from rollout!
        g_obs = g_obs_3d.view(B_tot, sts2.OBS_SIZE)
        g_mask = g_mask_3d.view(B_tot, sts2.ACTIONS)
        g_act = g_act_3d.view(B_tot)
        g_logp = g_logp_3d.view(B_tot)
        g_ch = g_ch_3d.view(B_tot)
        e_row_max = b_e_max.reshape(B_tot)
        l_row_max = b_l_max.reshape(B_tot)
        dec_row = b_dec_row.reshape(B_tot)
        f_adv = adv.reshape(B_tot)
        f_ret = ret.reshape(B_tot)
        f_cls = ep_cls.reshape(B_tot)
        f_res = ep_res.reshape(B_tot, -1)

        g_adv = torch.from_numpy(f_adv).to(DEV, non_blocking=True)
        g_ret = torch.from_numpy(f_ret).to(DEV, non_blocking=True)
        g_cls = torch.from_numpy(f_cls.astype(np.int64)).to(DEV, non_blocking=True)
        g_res = torch.from_numpy(f_res).to(DEV, non_blocking=True)
        if is_eg:
            g_goals = {k: v.view(B_tot, *v.shape[2:]) for k, v in g_goals_3d.items()}
            g_pkm = torch.from_numpy(ep_pk_m.reshape(B_tot, POT_K)).to(DEV, non_blocking=True)
            g_pkt = torch.from_numpy(ep_pk_t.reshape(B_tot, POT_K)).to(DEV, non_blocking=True)
            g_srm = torch.from_numpy(ep_sr_m.reshape(B_tot, N_SR)).to(DEV, non_blocking=True)
            g_srt = torch.from_numpy(ep_sr_t.reshape(B_tot, N_SR)).to(DEV, non_blocking=True)
        else:
            g_price = g_price_3d.view(B_tot, H.PRICE_DIM)
        t_gae = time.time() - t0 - t_roll

        # 3. PPO update epochs
        net.train()
        st_gpu = torch.zeros(9, device=DEV, dtype=torch.float64)
        nb = 0
        opt_step = (upd - 1) * a.epochs * n_mb_per_ep
        for _ep in range(a.epochs):
            perm = rng.permutation(B_tot)
            perm_t = torch.from_numpy(perm).to(DEV, non_blocking=True)
            if use_ep_buf:
                torch.index_select(g_obs, 0, perm_t, out=ep_obs_buf)
                torch.index_select(g_mask, 0, perm_t, out=ep_mask_buf)
                torch.index_select(g_act, 0, perm_t, out=ep_act_buf)
                torch.index_select(g_logp, 0, perm_t, out=ep_logp_buf)
                torch.index_select(g_adv, 0, perm_t, out=ep_adv_buf)
                torch.index_select(g_ret, 0, perm_t, out=ep_ret_buf)
                torch.index_select(g_cls, 0, perm_t, out=ep_cls_buf)
                torch.index_select(g_res, 0, perm_t, out=ep_res_buf)
                torch.index_select(g_ch, 0, perm_t, out=ep_ch_buf)
                if is_eg:
                    for k in g_goals:
                        torch.index_select(g_goals[k], 0, perm_t, out=ep_goals_buf[k])
                    torch.index_select(g_pkm, 0, perm_t, out=ep_pkm_buf)
                    torch.index_select(g_pkt, 0, perm_t, out=ep_pkt_buf)
                    torch.index_select(g_srm, 0, perm_t, out=ep_srm_buf)
                    torch.index_select(g_srt, 0, perm_t, out=ep_srt_buf)
                else:
                    torch.index_select(g_price, 0, perm_t, out=ep_price_buf)
                ep_e_max = e_row_max[perm]
                ep_l_max = l_row_max[perm]
                ep_dec = dec_row[perm]
            for s0 in range(0, B_tot, a.mb):
                s1 = min(s0 + a.mb, B_tot)
                if use_ep_buf:
                    E_mb, L_mb = _bucket_el(int(ep_e_max[s0:s1].max()), int(ep_l_max[s0:s1].max()), use_compile)
                    d_rows = np.flatnonzero(ep_dec[s0:s1])
                else:
                    ib = perm[s0:s1]
                    ibt = perm_t[s0:s1]
                    E_mb, L_mb = _bucket_el(int(e_row_max[ib].max()), int(l_row_max[ib].max()), use_compile)
                    d_rows = np.flatnonzero(dec_row[ib])
                nd = len(d_rows)
                if nd == 0:
                    shp = dict(E=E_mb, L=L_mb, has_dec=False)
                elif use_compile and (s1 - s0) == a.mb:
                    r_cap = cap1 if nd <= cap1 else (cap2 if nd <= cap2 else a.mb)
                    if r_cap == a.mb:
                        shp = dict(E=E_mb, L=L_mb, has_dec=True)
                    else:
                        u_rows_h[nb, :r_cap].zero_()
                        u_rw_h[nb, :r_cap].zero_()
                        u_rows_h[nb, :nd] = torch.from_numpy(d_rows)
                        u_rw_h[nb, :nd] = 1.0
                        u_rows_g[:r_cap].copy_(u_rows_h[nb, :r_cap], non_blocking=True)
                        u_rw_g[:r_cap].copy_(u_rw_h[nb, :r_cap], non_blocking=True)
                        shp = dict(E=E_mb, L=L_mb, rows=u_rows_g[:r_cap], rows_w=u_rw_g[:r_cap])
                else:
                    shp = dict(E=E_mb, L=L_mb, rows=torch.from_numpy(d_rows).to(DEV, non_blocking=True))
                if use_ep_buf:
                    ot = ep_obs_buf[s0:s1]
                    mt = ep_mask_buf[s0:s1]
                    at = ep_act_buf[s0:s1]
                    old_lp = ep_logp_buf[s0:s1]
                    adv_t = ep_adv_buf[s0:s1]
                    ret_t = ep_ret_buf[s0:s1]
                    cls_t = ep_cls_buf[s0:s1]
                    res_t = ep_res_buf[s0:s1]
                    ch_t = ep_ch_buf[s0:s1]
                else:
                    ot = g_obs[ibt]
                    mt = g_mask[ibt]
                    at = g_act[ibt]
                    old_lp = g_logp[ibt]
                    adv_t = g_adv[ibt]
                    ret_t = g_ret[ibt]
                    cls_t = g_cls[ibt]
                    res_t = g_res[ibt]
                    ch_t = g_ch[ibt]
                adv_t = (adv_t - adv_t.mean()) / (adv_t.std(unbiased=False) + 1e-8)

                tfn = train_fwd if (use_compile and (s1 - s0) == a.mb) else net
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if is_eg:
                        gt = {k: v[s0:s1] for k, v in ep_goals_buf.items()} if use_ep_buf else {k: v[ibt] for k, v in g_goals.items()}
                        lg, val, ol, rn, pk_l, sr_l = tfn(ot, mt, goals=gt, resources=True, **shp)
                    elif is_tx:
                        pt = ep_price_buf[s0:s1] if use_ep_buf else g_price[ibt]
                        lg, val, ol, rn = tfn(ot, mt, price=pt, resources=True, **shp)
                    else:
                        lg, val, ol = tfn(ot, mt, outcome=True, **shp)
                        rn = None

                lp = _masked_log_probs(lg, mt)
                new_lp = lp.gather(1, at.unsqueeze(1)).squeeze(1)
                ratio = (new_lp - old_lp).exp()
                pg1 = -adv_t * ratio
                pg2 = -adv_t * ratio.clamp(1.0 - a.clip, 1.0 + a.clip)
                ch_sum = ch_t.sum().clamp(min=1.0)
                pg_loss = (torch.maximum(pg1, pg2) * ch_t).sum() / ch_sum

                ent = -(lp.exp() * lp.clamp(min=-30.0)).sum(1)
                ent_loss = (ent * ch_t).sum() / ch_sum
                vf_loss = F.mse_loss(val.float(), ret_t)

                # Branchless GPU masks (eliminates 3 GPU->CPU sync stalls per minibatch)
                valid_ep = (cls_t >= 0).float()
                v_sum = valid_ep.sum().clamp(min=1.0)
                cls_safe = cls_t.clamp(min=0)
                tv = hl_lut[cls_safe]
                dist_loss = (-(tv * F.log_softmax(ol.float(), 1)).sum(1) * valid_ep).sum() / v_sum
                if rn is not None:
                    res_loss = (F.smooth_l1_loss(rn.float(), res_t, reduction="none").mean(1) * valid_ep).sum() / v_sum
                else:
                    res_loss = torch.zeros((), device=DEV)

                pk_loss = torch.zeros((), device=DEV)
                sr_loss = torch.zeros((), device=DEV)
                if is_eg:
                    # Only supervise pot_keep on slots that are currently held in obs AND were root potions
                    cur_pot_p = (ot[:, POT_OFF:POT_OFF + POT_K * 2:2] > 0.5).float()
                    pkm = (ep_pkm_buf[s0:s1] if use_ep_buf else g_pkm[ibt]) * cur_pot_p
                    pkt = ep_pkt_buf[s0:s1] if use_ep_buf else g_pkt[ibt]
                    pk_loss = (F.binary_cross_entropy_with_logits(pk_l.float(), pkt, reduction="none") * pkm).sum() / pkm.sum().clamp(min=1.0)
                    srm = ep_srm_buf[s0:s1] if use_ep_buf else g_srm[ibt]
                    srt = ep_srt_buf[s0:s1] if use_ep_buf else g_srt[ibt]
                    sr_loss = (F.binary_cross_entropy_with_logits(sr_l.float(), srt, reduction="none") * srm).sum() / srm.sum().clamp(min=1.0)

                loss = (pg_loss + a.vf_coef * vf_loss + a.dist_coef * dist_loss + a.res_coef * res_loss
                        + a.entity_coef * (pk_loss + sr_loss) - ent_now * ent_loss)
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net_params, a.max_grad_norm)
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
                    st_gpu[2] += dist_loss.detach()
                    st_gpu[3] += res_loss.detach()
                    st_gpu[4] += pk_loss.detach()
                    st_gpu[5] += sr_loss.detach()
                    st_gpu[6] += ent_loss.detach()
                    st_gpu[7] += kl
                    st_gpu[8] += clipfrac
                nb += 1

        st = st_gpu.cpu().numpy()

        total_steps += B_tot
        dt = time.time() - t0
        t_upd = dt - t_roll - t_gae
        sps = B_tot / max(dt, 1e-6)
        if upd == 1 or upd % a.log_every == 0 or upd == a.updates:
            w_mean = float(np.mean(ep_wins[-500:])) if ep_wins else 0.0
            v_mean = float(np.mean(ep_vals[-500:])) if ep_vals else 0.0
            l_mean = float(np.mean(ep_lens[-500:])) if ep_lens else 0.0
            st /= max(nb, 1)
            eg_str = f" pk={st[4]:.3f} sr={st[5]:.3f}" if is_eg else ""
            print(f"upd {upd}/{a.updates} steps {total_steps:,} ({sps:,.0f}/s, {dt:.1f}s [r={t_roll:.1f} g={t_gae:.1f} u={t_upd:.1f}]) | tr_win={w_mean:.3f} tr_val={v_mean:+.3f} len={l_mean:.1f} | "
                  f"pg={st[0]:+.4f} vf={st[1]:.4f} dist={st[2]:.3f} res={st[3]:.4f}{eg_str} ent={st[6]:.3f} kl={st[7]:.4f} clip={st[8]:.2f} lr={lr_now:.2e}",
                  flush=True)

        stop_early = False
        if eval_scen and a.eval_every > 0 and (upd % a.eval_every == 0 or upd == a.updates):
            ev_net = ema_net if ema_net is not None else net
            ev_lin = evaluate_policy(ev_net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, price_vec=H.DEFAULT_LINEAR_PRICE, goals_mode="linear", batch=a.eval_batch)
            ev_mac = evaluate_policy(ev_net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, price_vec=H.DEFAULT_MACRO_PRICE, goals_mode="macro", batch=a.eval_batch)
            sr_info = f" sr_hit={ev_lin['sr_hit']:.2f}->{ev_mac['sr_hit']:.2f}(n={ev_mac['sr_n']})" if is_eg and ev_mac["sr_n"] else ""
            print(f"  eval(lin): win={ev_lin['win']:.3f} val={ev_lin['val']:+.3f} hp_win={ev_lin['hp_win']:.3f} brier={ev_lin['brier']:.4f} pots={ev_lin['pots']:.2f} | "
                  f"eval(mac): win={ev_mac['win']:.3f} val={ev_mac['val']:+.3f} pots={ev_mac['pots']:.2f}{sr_info}", flush=True)
            ev_s = 0.5 * (float(ev_lin["val"]) + float(ev_mac["val"]))
            brier_now = float(ev_lin["brier"])
            improved = (ev_s > best_eval_s + 0.008) or (brier_now < best_eval_brier - 0.002)
            if ev_s > best_eval_s:
                best_eval_s = ev_s
                stem, ext = os.path.splitext(a.out)
                save_ckpt(f"{stem}_best_ema{ext}", ev_net, net_args, total_steps, extra=vars(a))
            if brier_now < best_eval_brier:
                best_eval_brier = brier_now
            if improved:
                no_imp_evals = 0
                collapse_evals = 0
            else:
                no_imp_evals += 1
                collapse_evals = (collapse_evals + 1) if (ev_s < best_eval_s - 0.05) else 0
            if a.patience > 0 and upd >= max(40, int(0.35 * a.updates)):
                if collapse_evals >= 2:
                    print(f"  [early stop] eval val collapsed ({ev_s:+.3f} vs best {best_eval_s:+.3f}); best saved at _best_ema.pt", flush=True)
                    stop_early = True
                elif no_imp_evals >= a.patience:
                    print(f"  [early stop] plateau for {no_imp_evals} evals (best_S={best_eval_s:+.3f}, best_brier={best_eval_brier:.4f}); best saved at _best_ema.pt", flush=True)
                    stop_early = True

        if a.save_every > 0 and (upd % a.save_every == 0 or upd == a.updates or stop_early):
            save_ckpt(a.out, net, net_args, total_steps, extra=vars(a))
            if ema_net is not None:
                stem, ext = os.path.splitext(a.out)
                save_ckpt(f"{stem}_ema{ext}", ema_net, net_args, total_steps, extra=vars(a))
        if a.curriculum_every > 0 and upd % a.curriculum_every == 0 and upd < a.updates and not stop_early:
            t_c = time.time()
            cur_net = ema_net if ema_net is not None else net
            new_pool, c_stats = _build_curriculum_pool(cur_net, scenarios, rng, seed=a.seed + 7001 + upd * 131, max_steps=a.max_steps, easy_floor=a.easy_floor)
            _reset_envs(new_pool, seed_off=upd * 97)
            print(f"  [curriculum upd {upd}, {time.time() - t_c:.1f}s] {c_stats}", flush=True)

        if stop_early:
            break

    for ptr in _pinned_ptrs:
        try:
            torch.cuda.cudart().cudaHostUnregister(ptr)
        except Exception:
            pass
    if step_pool is not None:
        step_pool.shutdown(wait=True)
    print(f"done in {(time.time() - t_start) / 60:.1f} min -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fights", nargs="+", required=True)
    ap.add_argument("--eval", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--init", default=None)
    ap.add_argument("--reset-pot-heads", action="store_true", help="reset pot_keep_head and init negative pot_keep prior on b_pot when fine-tuning")
    ap.add_argument("--arch", choices=["transformer", "mlp"], default="transformer")
    ap.add_argument("--entity-goals", action=argparse.BooleanOptionalAction, default=True,
                    help="Phase B entity-attached goals (concave HP curve, per-slot pot_keep, stateful relic tokens)")
    ap.add_argument("--d", type=int, default=128)
    ap.add_argument("--e", type=int, default=32)
    ap.add_argument("--layers", type=int, default=4)
    ap.add_argument("--nhead", type=int, default=4)
    ap.add_argument("--ffn-mult", type=int, default=2)
    ap.add_argument("--envs", type=int, default=256)
    ap.add_argument("--horizon", type=int, default=128)
    ap.add_argument("--updates", type=int, default=500)
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--mb", type=int, default=1024)
    ap.add_argument("--lr", type=float, default=3e-4)
    ap.add_argument("--lr-floor", type=float, default=0.1)
    ap.add_argument("--wd", type=float, default=1e-4)
    ap.add_argument("--gamma", type=float, default=0.999)
    ap.add_argument("--gae-lam", type=float, default=0.95)
    ap.add_argument("--clip", type=float, default=0.2)
    ap.add_argument("--vf-coef", type=float, default=0.5)
    ap.add_argument("--dist-coef", type=float, default=0.25)
    ap.add_argument("--res-coef", type=float, default=0.25)
    ap.add_argument("--entity-coef", type=float, default=0.2)
    ap.add_argument("--ent-coef", type=float, default=0.006)
    ap.add_argument("--ent-end", type=float, default=0.0005)
    ap.add_argument("--sigma", type=float, default=0.75)
    ap.add_argument("--max-grad-norm", type=float, default=1.0)
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--price-mode", choices=["mix", "linear", "macro"], default="mix")
    ap.add_argument("--max-steps", type=int, default=600)
    ap.add_argument("--curriculum-every", type=int, default=0,
                    help="re-weight scenario pool every K updates (0 = disabled): shift solved easy fights down to --easy-floor and upsample frontier losses/close wins")
    ap.add_argument("--easy-floor", type=float, default=0.15, help="retention probability for solved easy fights in dynamic curriculum")
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--compile", action="store_true")
    ap.add_argument("--cuda-graph", action=argparse.BooleanOptionalAction, default=True,
                    help="capture CUDA graphs for fixed-batch rollout forward passes on CUDA")
    ap.add_argument("--log-every", type=int, default=5)
    ap.add_argument("--eval-every", type=int, default=25)
    ap.add_argument("--eval-n", type=int, default=256)
    ap.add_argument("--eval-batch", type=int, default=256)
    ap.add_argument("--patience", type=int, default=0, help="early-stop after N evals without val/brier improvement (0 = disabled; always saves _best_ema.pt)")
    ap.add_argument("--save-every", type=int, default=50)
    ap.add_argument("--seed", type=int, default=1)
    train(ap.parse_args())


if __name__ == "__main__":
    main()
