#!/usr/bin/env python3
"""Blind combat PPO trainer in sts2sim with macro price-vector conditioning, distributional outcome head, and resource head.

Usage:
  python rl/ppo.py --fights target/train/cur_v115.json --eval data/train/eval.json --out models/ppo_v1.pt
"""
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sts2  # noqa: E402
import heads as H  # noqa: E402
from model import C, DEV, EntityTransformer, Net, SEC, load  # noqa: E402

DEC_COL = SEC["decision"][0]
ENEMY_OFF, ENEMY_STRIDE, ENEMY_MAX = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"]


def _host_shape_kwargs(obs_np, dev):
    """Compute E and decision row indices on CPU to avoid GPU->CPU .item()/.nonzero() syncs."""
    occ = (obs_np[:, ENEMY_OFF:ENEMY_OFF + ENEMY_MAX * ENEMY_STRIDE:ENEMY_STRIDE] > 0.5).any(0)
    E = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
    rows_np = np.flatnonzero(obs_np[:, DEC_COL] > 0.5)
    if len(rows_np) == 0:
        return dict(E=E, L=64, has_dec=False)
    return dict(E=E, L=64, rows=torch.from_numpy(rows_np).to(dev, non_blocking=True))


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


@torch.no_grad()
def evaluate_policy(net, scenarios, n_eval=256, seed=9001, max_steps=300, price_vec=None, batch=256):
    """Greedy blind evaluation on held-out scenarios using sts2.VecEnv (one attempt per scenario)."""
    was_train = net.training
    net.eval()
    sc = scenarios[:n_eval]
    n = len(sc)
    env = sts2.VecEnv(n, sc, seed=seed, max_steps=max_steps, win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, round_robin=True, turn_cap=H.TURN_CAP)
    obs, mask = env.reset()
    pv = H.DEFAULT_LINEAR_PRICE if price_vec is None else np.asarray(price_vec, np.float32)
    pr_np = np.broadcast_to(pv[None, :], (n, H.PRICE_DIM)).copy()
    pr_t = torch.from_numpy(pr_np).to(DEV)

    # Record initial fight-start win probability prediction for Brier calibration
    p0 = np.empty(n, np.float32)
    for b in range(0, n, batch):
        ot = torch.from_numpy(obs[b:b + batch]).to(DEV)
        ol = net.heads_out(ot, price=pr_t[b:b + batch]) if isinstance(net, EntityTransformer) else net.heads_out(ot)
        p0[b:b + batch] = 1.0 - torch.softmax(ol.float(), 1)[:, 0].cpu().numpy()

    finished = np.zeros(n, bool)
    outcomes = np.zeros(n, np.int8)
    hp_ends = np.zeros(n, np.float32)
    rewards = np.zeros(n, np.float32)
    pots_spent = np.zeros(n, np.float32)
    steps = 0
    while not finished.all() and steps < max_steps + 5:
        acts = np.zeros(n, np.int32)
        active = np.flatnonzero(~finished)
        for b in range(0, len(active), batch):
            idx = active[b:b + batch]
            ot = torch.from_numpy(obs[idx]).to(DEV)
            mt = torch.from_numpy(mask[idx]).to(DEV)
            if isinstance(net, EntityTransformer):
                lg = net(ot, mt, value=False, price=pr_t[idx])[0]
            else:
                lg = net(ot, mt, value=False)[0]
            acts[idx] = lg.argmax(1).cpu().numpy().astype(np.int32)
        obs, mask, _r, done, info = env.step(acts)
        newly = (~finished) & (done > 0)
        if newly.any():
            ei = env.episode_info()
            er = env.episode_resources()
            oc = info["outcome"][newly]
            outcomes[newly] = oc
            hp_ends[newly] = ei["hp_end"][newly]
            pots_spent[newly] = er[newly, 0]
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
    }


def make_net(a):
    if a.init:
        net = load(a.init).train()
        ck = torch.load(a.init, map_location="cpu", weights_only=False)
        args = ck.get("args", {})
        return net, args
    if a.arch == "transformer":
        net = EntityTransformer(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=True, obs=sts2.OBS_VERSION).to(DEV)
        args = dict(arch="transformer", d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult, heads=True, obs_version=sts2.OBS_VERSION)
    else:
        net = Net(d=a.d, e=a.e, rounds=a.layers, heads=True, obs=sts2.OBS_VERSION).to(DEV)
        args = dict(arch="mlp", d=a.d, e=a.e, rounds=a.layers, heads=True, obs_version=sts2.OBS_VERSION)
    return net, args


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
    n_params = sum(p.numel() for p in net.parameters())
    ema_net = copy.deepcopy(net).eval() if a.ema > 0 else None
    if ema_net is not None:
        for p in ema_net.parameters():
            p.requires_grad_(False)

    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=a.wd, eps=1e-5)
    amp = a.amp and DEV.type == "cuda"
    use_compile = a.compile and DEV.type == "cuda"
    fwd_net = torch.compile(net) if use_compile else net

    N, T = a.envs, a.horizon
    env = sts2.VecEnv(N, scenarios, seed=a.seed, max_steps=a.max_steps, win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, round_robin=False, turn_cap=H.TURN_CAP)
    obs, mask = env.reset()
    cur_price = H.sample_prices(rng, N, mode=a.price_mode)

    # Pre-allocated rollout buffers on host
    b_obs = np.empty((T, N, sts2.OBS_SIZE), np.float32)
    b_mask = np.empty((T, N, sts2.ACTIONS), np.uint8)
    b_price = np.empty((T, N, H.PRICE_DIM), np.float32)
    b_act = np.empty((T, N), np.int64)
    b_logp = np.empty((T, N), np.float32)
    b_val = np.empty((T, N), np.float32)
    b_rew = np.empty((T, N), np.float32)
    b_done = np.empty((T, N), np.float32)
    b_oc = np.empty((T, N), np.int8)
    b_cls = np.empty((T, N), np.int16)
    b_res = np.empty((T, N, H.N_RES), np.float32)
    res_scale = H.RES_SCALE[None, :]

    print(f"PPO start: {len(scenarios)} train fights, {a.arch} ({n_params:,} params), dev={DEV}, amp={amp}, envs={N}, T={T}, "
          f"updates={a.updates}, price_mode={a.price_mode}", flush=True)

    if eval_scen and a.eval_every > 0:
        ev = evaluate_policy(net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, batch=a.eval_batch)
        print(f"upd 0 eval(lin): win={ev['win']:.3f} val={ev['val']:+.3f} hp_win={ev['hp_win']:.3f} brier={ev['brier']:.4f} pots={ev['pots']:.2f}", flush=True)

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

        # 1. Collect T steps across N envs
        net.eval()
        for t in range(T):
            b_obs[t] = obs
            b_mask[t] = mask
            b_price[t] = cur_price
            with torch.no_grad():
                ot = torch.from_numpy(obs).to(DEV, non_blocking=True)
                mt = torch.from_numpy(mask).to(DEV, non_blocking=True)
                pt = torch.from_numpy(cur_price).to(DEV, non_blocking=True)
                shp = _host_shape_kwargs(obs, DEV)
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if is_tx:
                        lg, val, _ol, _rn = fwd_net(ot, mt, price=pt, resources=True, **shp)
                    else:
                        lg, val = fwd_net(ot, mt, policy=True, value=True, **shp)
                lp = _masked_log_probs(lg, mt)
                probs = lp.exp()
                act = torch.multinomial(probs, 1).squeeze(1)
                logp = lp.gather(1, act.unsqueeze(1)).squeeze(1)
            act_np = act.cpu().numpy()
            b_act[t] = act_np
            b_logp[t] = logp.cpu().numpy()
            b_val[t] = val.float().cpu().numpy()

            obs, mask, _r, done, info = env.step(act_np.astype(np.int32))
            d_bool = done > 0
            b_done[t] = d_bool.astype(np.float32)
            oc = info["outcome"]
            b_oc[t] = oc
            rew = np.zeros(N, np.float32)
            b_cls[t] = -1
            b_res[t] = 0.0
            if d_bool.any():
                ei = env.episode_info()
                er = env.episode_resources()
                idx = np.flatnonzero(d_bool)
                oc_d = oc[idx]
                tr = H.terminal_reward(oc_d, ei["hp_end_abs"][idx], ei["max_hp_end"][idx], er[idx], cur_price[idx])
                rew[idx] = tr
                # Outcome & resource targets for completed Win/Loss fights
                wl = (oc_d == 1) | (oc_d == -1)
                if wl.any():
                    wli = idx[wl]
                    won = oc_d[wl] == 1
                    b_cls[t, wli] = H.end_class(won, ei["hp_end_abs"][wli]).astype(np.int16)
                    b_res[t, wli] = np.where(won[:, None], er[wli] / res_scale, 0.0)
                for k_i, o_k in enumerate(oc_d):
                    if o_k in (1, -1, 5):
                        ep_wins.append(1.0 if o_k == 1 else 0.0)
                        ep_vals.append(float(tr[k_i]))
                        ep_lens.append(int(ei["length"][idx[k_i]]))
                cur_price[idx] = H.sample_prices(rng, len(idx), mode=a.price_mode)
            b_rew[t] = rew

        # Bootstrap value for final state
        with torch.no_grad():
            ot = torch.from_numpy(obs).to(DEV, non_blocking=True)
            pt = torch.from_numpy(cur_price).to(DEV, non_blocking=True)
            shp = _host_shape_kwargs(obs, DEV)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                if is_tx:
                    last_val = fwd_net(ot, None, policy=False, value=True, price=pt, **shp)[1].float().cpu().numpy()
                else:
                    last_val = fwd_net(ot, None, policy=False, value=True, **shp)[1].float().cpu().numpy()

        # 2. Compute GAE advantages and propagate completed-episode outcome/resource targets backwards
        adv = np.empty((T, N), np.float32)
        ep_cls = np.full((T, N), -1, np.int16)
        ep_res = np.zeros((T, N, H.N_RES), np.float32)
        gae = np.zeros(N, np.float32)
        cur_cls = np.full(N, -1, np.int16)
        cur_res = np.zeros((N, H.N_RES), np.float32)
        for t in range(T - 1, -1, -1):
            nonterm = 1.0 - b_done[t]
            next_v = last_val if t == T - 1 else b_val[t + 1]
            delta = b_rew[t] + a.gamma * next_v * nonterm - b_val[t]
            gae = delta + a.gamma * a.gae_lam * nonterm * gae
            adv[t] = gae
            # Episode targets: at done[t], replace running target with this step's terminal outcome (or -1 if truncated/timeout)
            d_i = b_done[t] > 0.5
            if d_i.any():
                cur_cls = np.where(d_i, b_cls[t], cur_cls)
                cur_res = np.where(d_i[:, None], b_res[t], cur_res)
            ep_cls[t] = cur_cls
            ep_res[t] = cur_res
        ret = adv + b_val

        # Flatten (T * N)
        B_tot = T * N
        f_obs = b_obs.reshape(B_tot, sts2.OBS_SIZE)
        f_mask = b_mask.reshape(B_tot, sts2.ACTIONS)
        f_price = b_price.reshape(B_tot, H.PRICE_DIM)
        f_act = b_act.reshape(B_tot)
        f_logp = b_logp.reshape(B_tot)
        f_adv = adv.reshape(B_tot)
        f_ret = ret.reshape(B_tot)
        f_cls = ep_cls.reshape(B_tot)
        f_res = ep_res.reshape(B_tot, H.N_RES)
        # Skip single-action forced states from PPO policy ratio gradient (entropy = 0, logp = 0)
        n_legal = f_mask.sum(1)
        f_choice = (n_legal > 1).astype(np.float32)

        # 3. PPO update epochs
        net.train()
        st = np.zeros(7, np.float64)
        nb = 0
        opt_step = (upd - 1) * a.epochs * ((B_tot + a.mb - 1) // a.mb)
        for _ep in range(a.epochs):
            perm = rng.permutation(B_tot)
            for s0 in range(0, B_tot, a.mb):
                ib = perm[s0:s0 + a.mb]
                ob_mb = f_obs[ib]
                shp = _host_shape_kwargs(ob_mb, DEV)
                ot = torch.from_numpy(ob_mb).to(DEV, non_blocking=True)
                mt = torch.from_numpy(f_mask[ib]).to(DEV, non_blocking=True)
                pt = torch.from_numpy(f_price[ib]).to(DEV, non_blocking=True)
                at = torch.from_numpy(f_act[ib]).to(DEV, non_blocking=True)
                old_lp = torch.from_numpy(f_logp[ib]).to(DEV, non_blocking=True)
                adv_t = torch.from_numpy(f_adv[ib]).to(DEV, non_blocking=True)
                ret_t = torch.from_numpy(f_ret[ib]).to(DEV, non_blocking=True)
                cls_t = torch.from_numpy(f_cls[ib].astype(np.int64)).to(DEV, non_blocking=True)
                res_t = torch.from_numpy(f_res[ib]).to(DEV, non_blocking=True)
                ch_t = torch.from_numpy(f_choice[ib]).to(DEV, non_blocking=True)

                # Normalize advantages over choice steps
                adv_t = (adv_t - adv_t.mean()) / (adv_t.std(unbiased=False) + 1e-8)

                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if is_tx:
                        lg, val, ol, rn = fwd_net(ot, mt, price=pt, resources=True, **shp)
                    else:
                        lg, val, ol = fwd_net(ot, mt, outcome=True, **shp)
                        rn = None

                lp = _masked_log_probs(lg, mt)
                new_lp = lp.gather(1, at.unsqueeze(1)).squeeze(1)
                ratio = (new_lp - old_lp).exp()
                pg1 = -adv_t * ratio
                pg2 = -adv_t * ratio.clamp(1.0 - a.clip, 1.0 + a.clip)
                ch_sum = ch_t.sum().clamp(min=1.0)
                pg_loss = (torch.maximum(pg1, pg2) * ch_t).sum() / ch_sum

                probs = lp.exp()
                ent = -(probs * lp.clamp(min=-30.0)).sum(1)
                ent_loss = (ent * ch_t).sum() / ch_sum

                vf_loss = F.mse_loss(val.float(), ret_t)

                valid_ep = cls_t >= 0
                if valid_ep.any():
                    tv = hl_gauss(cls_t[valid_ep], a.sigma)
                    dist_loss = -(tv * F.log_softmax(ol[valid_ep].float(), 1)).sum(1).mean()
                    res_loss = F.smooth_l1_loss(rn[valid_ep].float(), res_t[valid_ep]) if rn is not None else torch.zeros((), device=DEV)
                else:
                    dist_loss = torch.zeros((), device=DEV)
                    res_loss = torch.zeros((), device=DEV)

                loss = pg_loss + a.vf_coef * vf_loss + a.dist_coef * dist_loss + a.res_coef * res_loss - ent_now * ent_loss
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), a.max_grad_norm)
                opt.step()

                if ema_net is not None:
                    opt_step += 1
                    decay = min(a.ema, (1.0 + opt_step) / (10.0 + opt_step))
                    with torch.no_grad():
                        for pe, p in zip(ema_net.parameters(), net.parameters()):
                            pe.mul_(decay).add_(p, alpha=1.0 - decay)

                with torch.no_grad():
                    kl = ((old_lp - new_lp) * ch_t).sum() / ch_sum
                    clipfrac = (((ratio - 1.0).abs() > a.clip).float() * ch_t).sum() / ch_sum
                st += [pg_loss.item(), vf_loss.item(), dist_loss.item(), res_loss.item(), ent_loss.item(), kl.item(), clipfrac.item()]
                nb += 1

        total_steps += B_tot
        dt = time.time() - t0
        sps = B_tot / max(dt, 1e-6)
        if upd == 1 or upd % a.log_every == 0 or upd == a.updates:
            w_mean = float(np.mean(ep_wins[-500:])) if ep_wins else 0.0
            v_mean = float(np.mean(ep_vals[-500:])) if ep_vals else 0.0
            l_mean = float(np.mean(ep_lens[-500:])) if ep_lens else 0.0
            st /= max(nb, 1)
            print(f"upd {upd}/{a.updates} steps {total_steps:,} ({sps:,.0f}/s, {dt:.1f}s) | tr_win={w_mean:.3f} tr_val={v_mean:+.3f} len={l_mean:.1f} | "
                  f"pg={st[0]:+.4f} vf={st[1]:.4f} dist={st[2]:.3f} res={st[3]:.4f} ent={st[4]:.3f} kl={st[5]:.4f} clip={st[6]:.2f} lr={lr_now:.2e}",
                  flush=True)

        if eval_scen and a.eval_every > 0 and (upd % a.eval_every == 0 or upd == a.updates):
            ev_net = ema_net if ema_net is not None else net
            ev_lin = evaluate_policy(ev_net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, price_vec=H.DEFAULT_LINEAR_PRICE, batch=a.eval_batch)
            ev_mac = evaluate_policy(ev_net, eval_scen, n_eval=a.eval_n, seed=9001, max_steps=a.max_steps, price_vec=H.DEFAULT_MACRO_PRICE, batch=a.eval_batch)
            print(f"  eval(lin): win={ev_lin['win']:.3f} val={ev_lin['val']:+.3f} hp_win={ev_lin['hp_win']:.3f} brier={ev_lin['brier']:.4f} pots={ev_lin['pots']:.2f} | "
                  f"eval(mac): win={ev_mac['win']:.3f} val={ev_mac['val']:+.3f} pots={ev_mac['pots']:.2f}", flush=True)

        if a.save_every > 0 and (upd % a.save_every == 0 or upd == a.updates):
            save_ckpt(a.out, net, net_args, total_steps, extra=vars(a))
            if ema_net is not None:
                stem, ext = os.path.splitext(a.out)
                save_ckpt(f"{stem}_ema{ext}", ema_net, net_args, total_steps, extra=vars(a))

    print(f"done in {(time.time() - t_start) / 60:.1f} min -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fights", nargs="+", required=True)
    ap.add_argument("--eval", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--init", default=None)
    ap.add_argument("--arch", choices=["transformer", "mlp"], default="transformer")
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
    ap.add_argument("--dist-coef", type=float, default=0.5)
    ap.add_argument("--res-coef", type=float, default=0.25)
    ap.add_argument("--ent-coef", type=float, default=0.02)
    ap.add_argument("--ent-end", type=float, default=0.005)
    ap.add_argument("--sigma", type=float, default=0.75)
    ap.add_argument("--max-grad-norm", type=float, default=1.0)
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--price-mode", choices=["mix", "linear", "macro"], default="mix")
    ap.add_argument("--max-steps", type=int, default=300)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--compile", action="store_true")
    ap.add_argument("--log-every", type=int, default=5)
    ap.add_argument("--eval-every", type=int, default=25)
    ap.add_argument("--eval-n", type=int, default=256)
    ap.add_argument("--eval-batch", type=int, default=256)
    ap.add_argument("--save-every", type=int, default=50)
    ap.add_argument("--seed", type=int, default=1)
    train(ap.parse_args())


if __name__ == "__main__":
    main()
