"""Entity-goal-conditioned Combat PPO trainer over `sts2.VecEnv`.

Uses `VecEnv.shape_meta()` (zero CPU obs scans during rollout), `BucketedGraphRunner` for CUDA-graphed
rollout collection, GPU GAE, HL-Gauss distributional outcome loss, and auxiliary resource/potion/relic heads.

Usage:
  python -m rl.combat.train_ppo --init models/exit_v14.pt --fights target/codex/human_a10_train.json --eval target/codex/human_a10_bench.json --out models/ppo_combat.pt --amp
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np
import torch
import torch.nn.functional as F

import sts2
from rl.common.ckpt import save_ckpt
from rl.common.cuda_graph import BucketedGraphRunner
from rl.common.device import DEV, amp_ctx, configure_cuda
from rl.common.ema import EMA
from rl.common.losses import cosine_lr, kl_anchor_loss, masked_logp, ppo_clip_loss
from . import heads as H
from .eval import eval_greedy, format_report
from .models import C, EntityTransformer, SEC, load_combat

POT_K = C["MAX_POTIONS"]
N_SR = len(sts2.SETUP_RELICS)


def _unpack_bits(bits_f32: np.ndarray, K: int) -> np.ndarray:
    b = bits_f32.astype(np.int64)
    return ((b[:, None] >> np.arange(K, dtype=np.int64)[None, :]) & 1).astype(np.float32)


def _shape_from_obs(obs_np: np.ndarray, dev: torch.device) -> dict:
    e_off, e_stride, e_max = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"]
    pile_offs = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))
    occ = (obs_np[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5).any(0)
    E = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
    L = 1
    for po in pile_offs:
        L = max(L, int((obs_np[:, po:po + 128:2] > 0).sum(1).max()))
    d_rows = np.flatnonzero(obs_np[:, SEC["decision"][0]] > 0.5)
    if len(d_rows) == 0:
        return dict(E=E, L=min(64, max(1, L)), has_dec=False)
    return dict(E=E, L=min(64, max(1, L)), rows=torch.from_numpy(d_rows).to(dev, non_blocking=True))


def train(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    train_scen = [s for f in a.fights for s in json.load(open(f))]
    eval_scen = [s for f in a.eval for s in json.load(open(f))] if a.eval else None

    if a.init:
        net = load_combat(a.init, DEV).train()
        init_args = torch.load(a.init, map_location="cpu", weights_only=False).get("args", {})
        ref = load_combat(a.init, DEV).eval() if a.kl_coef > 0 else None
    else:
        net = EntityTransformer(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, heads=True, entity_goals=True).to(DEV)
        init_args = dict(arch="transformer", d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=2, heads=True, obs_version=4, entity_goals=True)
        ref = None
    assert getattr(net, "entity_goals", False), "train_ppo requires entity_goals=True EntityTransformer"

    ema = EMA(net, decay=a.ema) if a.ema > 0 else None
    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))

    N, T = a.envs, a.horizon
    env = sts2.VecEnv(N, train_scen, seed=a.seed, max_steps=a.max_steps, win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, turn_cap=H.TURN_CAP)
    obs_np, mask_np = env.reset()
    goals_np = H.sample_goals(rng, N, sts2.SETUP_RELICS, max_potions=POT_K, mode=a.goals_mode)
    goals_t = {k: torch.from_numpy(v).to(DEV) for k, v in goals_np.items()}

    # CUDA-graphed rollout runners with sparse decision rows (cap=16)
    DEC_CAP = 16
    s_rows = torch.zeros(DEC_CAP, dtype=torch.long, device=DEV)
    s_rw = torch.zeros(DEC_CAP, dtype=torch.float32, device=DEV)
    s_rows_h = torch.zeros(DEC_CAP, dtype=torch.int64, pin_memory=(DEV.type == "cuda"))
    s_rw_h = torch.zeros(DEC_CAP, dtype=torch.float32, pin_memory=(DEV.type == "cuda"))
    runners: dict[tuple[int, int, int], BucketedGraphRunner] = {}

    def _get_runner(E_b: int, L_b: int, dec_mode: int) -> BucketedGraphRunner:
        key = (E_b, L_b, dec_mode)
        r = runners.get(key)
        if r is None:
            shp = dict(E=E_b, L=L_b, has_dec=False) if dec_mode == 0 else (dict(E=E_b, L=L_b, rows=s_rows, rows_w=s_rw) if dec_mode == 1 else dict(E=E_b, L=L_b, has_dec=True))
            def _fn(o, m, hk, gw, pk, rg, _shp=shp):
                lg, val = net(o, m, goals=dict(hp_knots=hk, global_w=gw, pot_keep=pk, relic_goals=rg), value=True, **_shp)
                lp = masked_logp(lg, m)
                return lp, lp.exp(), val.float()
            r = BucketedGraphRunner(_fn, buckets=(N,), dev=DEV, amp=use_amp, use_graphs=(DEV.type == "cuda"))
            runners[key] = r
        return r

    # Static-shape compiled training forward (1.5-1.8x faster on Blackwell, zero SymPy stall!)
    train_fns: dict[tuple[int, int, bool], object] = {}
    ref_fns: dict[tuple[int, int, bool], object] = {}
    use_compile = bool(a.compile and DEV.type == "cuda")

    def _train_fwd(ob, mk, gb, E_b: int, L_b: int, has_dec: bool):
        if not use_compile or ob.shape[0] != a.mb:
            return net(ob, mk, goals=gb, resources=True, E=E_b, L=L_b, has_dec=has_dec)
        key = (E_b, L_b, has_dec)
        fn = train_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda o, m, g, _e=E_b, _l=L_b, _hd=has_dec: net(o, m, goals=g, resources=True, E=_e, L=_l, has_dec=_hd), dynamic=False)
            train_fns[key] = fn
        return fn(ob, mk, gb)

    def _ref_fwd(ob, mk, gb, E_b: int, L_b: int, has_dec: bool):
        if not use_compile or ob.shape[0] != a.mb:
            return ref(ob, mk, value=False, goals=gb, E=E_b, L=L_b, has_dec=has_dec)[0]
        key = (E_b, L_b, has_dec)
        fn = ref_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda o, m, g, _e=E_b, _l=L_b, _hd=has_dec: ref(o, m, value=False, goals=g, E=_e, L=_l, has_dec=_hd)[0], dynamic=False)
            ref_fns[key] = fn
        return fn(ob, mk, gb)

    # Pre-allocated GPU rollout buffers (on CUDA ~473 MB -> eliminates 0.41s/upd unpinned PCIe H2D!)
    buf_dev = DEV if DEV.type == "cuda" else torch.device("cpu")
    b_obs = torch.empty((T, N, sts2.OBS_SIZE), dtype=torch.float32, device=buf_dev)
    b_mask = torch.empty((T, N, sts2.ACTIONS), dtype=torch.uint8, device=buf_dev)
    b_act = torch.empty((T, N), dtype=torch.long, device=DEV)
    b_lp = torch.empty((T, N), dtype=torch.float32, device=DEV)
    b_val = torch.empty((T, N), dtype=torch.float32, device=DEV)
    b_rew = np.empty((T, N), np.float32)
    b_done = np.empty((T, N), np.float32)
    b_hk = torch.empty((T, N, H.HP_KNOTS), dtype=torch.float32, device=buf_dev)
    b_gw = torch.empty((T, N, H.N_GLOBAL_W), dtype=torch.float32, device=buf_dev)
    b_pk = torch.empty((T, N, POT_K), dtype=torch.float32, device=buf_dev)
    b_rg = torch.empty((T, N, N_SR, 2), dtype=torch.float32, device=buf_dev)
    b_has_dec = np.zeros((T, N), np.bool_)
    # Episode-level targets back-filled upon episode completion
    b_ep_cls = np.full((T, N), -1, np.int64)
    b_ep_res = np.zeros((T, N, H.N_GLOBAL_W), np.float32)
    b_ep_pk = np.zeros((T, N, POT_K), np.float32)
    b_ep_pk_m = np.zeros((T, N, POT_K), np.float32)
    b_ep_rh = np.zeros((T, N, N_SR), np.float32)
    b_ep_rh_m = np.zeros((T, N, N_SR), np.float32)
    ep_start = np.zeros(N, np.int32)

    best_win = -1.0
    for upd in range(1, a.updates + 1):
        t0 = time.time()
        net.eval()
        if DEV.type == "cuda":
            net.sync_eval_caches()
        ep_start[:] = 0
        b_ep_cls[:] = -1
        b_has_dec[:] = False
        wins, losses = 0, 0

        for t in range(T):
            ot = torch.from_numpy(obs_np).to(DEV, non_blocking=True)
            mt = torch.from_numpy(mask_np).to(DEV, non_blocking=True)
            b_obs[t].copy_(ot, non_blocking=True)
            b_mask[t].copy_(mt, non_blocking=True)
            b_hk[t].copy_(goals_t["hp_knots"], non_blocking=True)
            b_gw[t].copy_(goals_t["global_w"], non_blocking=True)
            b_pk[t].copy_(goals_t["pot_keep"], non_blocking=True)
            b_rg[t].copy_(goals_t["relic_goals"], non_blocking=True)

            e_m, l_m, dec_r = env.shape_meta()
            E_b = 8 if e_m > 4 else 4
            L_b = 64 if l_m > 32 else 32
            nd = len(dec_r)
            if nd == 0:
                dec_mode = 0
            elif nd <= DEC_CAP:
                dec_mode = 1
                b_has_dec[t, dec_r] = True
                s_rows_h.zero_()
                s_rw_h.zero_()
                s_rows_h[:nd] = torch.from_numpy(dec_r.astype(np.int64))
                s_rw_h[:nd] = 1.0
                s_rows.copy_(s_rows_h, non_blocking=True)
                s_rw.copy_(s_rw_h, non_blocking=True)
            else:
                dec_mode = 2
                b_has_dec[t, dec_r] = True
            lp, pr, val = _get_runner(E_b, L_b, dec_mode).run(
                (E_b, L_b, dec_mode),
                [ot, mt, goals_t["hp_knots"], goals_t["global_w"], goals_t["pot_keep"], goals_t["relic_goals"]],
                N,
            )
            act = torch.multinomial(pr.clamp(min=0), 1).squeeze(1)
            b_act[t] = act
            b_lp[t] = lp.gather(1, act.unsqueeze(1)).squeeze(1)
            b_val[t] = val

            obs_np, mask_np, _, done_np, info = env.step(act.cpu().numpy().astype(np.int32))
            done_b = done_np > 0
            b_done[t] = done_b.astype(np.float32)
            b_rew[t] = 0.0

            if done_b.any():
                di = np.flatnonzero(done_b)
                ei = env.episode_info()
                res = env.episode_resources()
                eg = env.episode_goals()
                oc = info["outcome"][di]
                wins += int((oc == 1).sum())
                losses += int((oc == -1).sum())
                rew_d = H.terminal_reward_goals(
                    oc, ei["hp_end_abs"][di], ei["max_hp_end"][di], res[di], eg[di],
                    goals_np["hp_knots"][di], goals_np["global_w"][di], goals_np["pot_keep"][di], goals_np["relic_goals"][di],
                )
                b_rew[t, di] = rew_d
                cls_d = H.end_class(oc == 1, ei["hp_end_abs"][di])
                gres_d = res[di][:, H.GLOBAL_RES_IDX] / H.GLOBAL_SCALE[None, :]
                p_root = _unpack_bits(eg[di, 0], POT_K)
                p_kept = _unpack_bits(eg[di, 1], POT_K)
                r_end = eg[di, 2:]
                r_own = (r_end >= 0).astype(np.float32)
                r_hit = ((r_end >= 0) & (np.abs(r_end - goals_np["relic_goals"][di, :, 0]) < 0.5)).astype(np.float32)
                for k_i, j in enumerate(di):
                    s0 = int(ep_start[j])
                    b_ep_cls[s0:t + 1, j] = cls_d[k_i]
                    b_ep_res[s0:t + 1, j] = gres_d[k_i]
                    b_ep_pk[s0:t + 1, j] = p_kept[k_i]
                    b_ep_pk_m[s0:t + 1, j] = p_root[k_i] * float(oc[k_i] == 1)
                    b_ep_rh[s0:t + 1, j] = r_hit[k_i]
                    b_ep_rh_m[s0:t + 1, j] = r_own[k_i] * float(oc[k_i] == 1)
                    ep_start[j] = t + 1
                # Resample entity goals for reset envs
                new_g = H.sample_goals(rng, len(di), sts2.SETUP_RELICS, max_potions=POT_K, mode=a.goals_mode)
                for k, v in new_g.items():
                    goals_np[k][di] = v
                    goals_t[k][di] = torch.from_numpy(v).to(DEV, non_blocking=True)

        # Bootstrap value & GPU GAE
        with torch.no_grad():
            e_m, l_m, dec_r = env.shape_meta()
            E_b = 8 if e_m > 4 else 4
            L_b = 64 if l_m > 32 else 32
            nd = len(dec_r)
            dec_mode = 0 if nd == 0 else (1 if nd <= DEC_CAP else 2)
            if dec_mode == 1:
                s_rows_h.zero_()
                s_rw_h.zero_()
                s_rows_h[:nd] = torch.from_numpy(dec_r.astype(np.int64))
                s_rw_h[:nd] = 1.0
                s_rows.copy_(s_rows_h, non_blocking=True)
                s_rw.copy_(s_rw_h, non_blocking=True)
            ot = torch.from_numpy(obs_np).to(DEV, non_blocking=True)
            mt = torch.from_numpy(mask_np).to(DEV, non_blocking=True)
            last_v = _get_runner(E_b, L_b, dec_mode).run(
                (E_b, L_b, dec_mode),
                [ot, mt, goals_t["hp_knots"], goals_t["global_w"], goals_t["pot_keep"], goals_t["relic_goals"]],
                N,
            )[2]
            rew_t = torch.from_numpy(b_rew).to(DEV)
            done_t = torch.from_numpy(b_done).to(DEV)
            adv_t = torch.empty((T, N), device=DEV, dtype=torch.float32)
            gae = torch.zeros(N, device=DEV, dtype=torch.float32)
            nv = last_v
            for t in range(T - 1, -1, -1):
                nt = 1.0 - done_t[t]
                delta = rew_t[t] + a.gamma * nv * nt - b_val[t]
                gae = delta + a.gamma * a.gae_lam * nt * gae
                adv_t[t] = gae
                nv = b_val[t]
            ret_t = adv_t + b_val
            adv_f = adv_t.reshape(-1)
            adv_f = (adv_f - adv_f.mean()) / (adv_f.std() + 1e-8)

        # PPO epochs
        net.train()
        lr = cosine_lr(upd - 1, a.updates, a.lr, a.lr_floor)
        for g in opt.param_groups:
            g["lr"] = lr

        M = T * N
        f_obs = b_obs.reshape(M, -1)
        f_mask = b_mask.reshape(M, -1)
        f_hk = b_hk.reshape(M, H.HP_KNOTS)
        f_gw = b_gw.reshape(M, H.N_GLOBAL_W)
        f_pk = b_pk.reshape(M, POT_K)
        f_rg = b_rg.reshape(M, N_SR, 2)
        f_dec = b_has_dec.reshape(M)
        f_cls = b_ep_cls.reshape(M)
        f_res = b_ep_res.reshape(M, H.N_GLOBAL_W)
        f_pk_t = b_ep_pk.reshape(M, POT_K)
        f_pk_m = b_ep_pk_m.reshape(M, POT_K)
        f_rh_t = b_ep_rh.reshape(M, N_SR)
        f_rh_m = b_ep_rh_m.reshape(M, N_SR)
        f_act = b_act.reshape(M)
        f_lp = b_lp.reshape(M)
        f_ret = ret_t.reshape(M)

        pl_acc = vl_acc = ent_acc = kl_acc = 0.0
        n_mb = 0
        for _ in range(a.epochs):
            perm = rng.permutation(M)
            for b0 in range(0, M, a.mb):
                ib = perm[b0:b0 + a.mb]
                ibt = torch.from_numpy(ib).to(DEV, non_blocking=True)
                has_dec_mb = bool(f_dec[ib].any())
                ob = f_obs[ibt] if buf_dev == DEV else f_obs[ib].to(DEV, non_blocking=True)
                mk = f_mask[ibt] if buf_dev == DEV else f_mask[ib].to(DEV, non_blocking=True)
                gb = dict(
                    hp_knots=f_hk[ibt] if buf_dev == DEV else f_hk[ib].to(DEV, non_blocking=True),
                    global_w=f_gw[ibt] if buf_dev == DEV else f_gw[ib].to(DEV, non_blocking=True),
                    pot_keep=f_pk[ibt] if buf_dev == DEV else f_pk[ib].to(DEV, non_blocking=True),
                    relic_goals=f_rg[ibt] if buf_dev == DEV else f_rg[ib].to(DEV, non_blocking=True),
                )
                with amp_ctx(use_amp, DEV):
                    lg, val, ol, rn, pk_l, rh_l = _train_fwd(ob, mk, gb, E_b=8, L_b=64, has_dec=has_dec_mb)
                lp = masked_logp(lg, mk)
                new_lp = lp.gather(1, f_act[ibt].unsqueeze(1)).squeeze(1)
                p_loss, kl_v, _ = ppo_clip_loss(adv_f[ibt], new_lp, f_lp[ibt], a.clip)
                ent = -(lp.exp() * lp.clamp(min=-30.0) * (mk > 0).float()).sum(1).mean()

                # Value + distributional outcome + auxiliary heads
                v_loss = F.smooth_l1_loss(val.float(), f_ret[ibt])
                cls_b = torch.from_numpy(f_cls[ib]).to(DEV, non_blocking=True)
                has_ep = cls_b >= 0
                if has_ep.any():
                    tv = H.hl_gauss_bins(cls_b[has_ep], sigma=0.75)
                    v_loss = v_loss + (-(tv * F.log_softmax(ol[has_ep].float(), 1)).sum(1).mean())
                    res_t = torch.from_numpy(f_res[ib]).to(DEV, non_blocking=True)
                    v_loss = v_loss + 0.25 * F.smooth_l1_loss(rn[has_ep].float(), res_t[has_ep])
                    pk_m = torch.from_numpy(f_pk_m[ib]).to(DEV, non_blocking=True)
                    if pk_m.sum() > 0:
                        pk_t = torch.from_numpy(f_pk_t[ib]).to(DEV, non_blocking=True)
                        v_loss = v_loss + 0.2 * (F.binary_cross_entropy_with_logits(pk_l.float(), pk_t, reduction="none") * pk_m).sum() / pk_m.sum().clamp(min=1.0)
                    rh_m = torch.from_numpy(f_rh_m[ib]).to(DEV, non_blocking=True)
                    if rh_m.sum() > 0:
                        rh_t = torch.from_numpy(f_rh_t[ib]).to(DEV, non_blocking=True)
                        v_loss = v_loss + 0.2 * (F.binary_cross_entropy_with_logits(rh_l.float(), rh_t, reduction="none") * rh_m).sum() / rh_m.sum().clamp(min=1.0)

                loss = p_loss + a.vf_coef * v_loss - a.ent_coef * ent
                if ref is not None:
                    with torch.no_grad(), amp_ctx(use_amp, DEV):
                        ref_lg = _ref_fwd(ob, mk, gb, E_b=8, L_b=64, has_dec=has_dec_mb)
                    kl_ref = kl_anchor_loss(lp, masked_logp(ref_lg, mk), mk, mode="forward")
                    loss = loss + a.kl_coef * kl_ref
                    kl_acc += float(kl_ref.item())
                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
                if ema is not None:
                    ema.update(net)
                pl_acc += float(p_loss.item())
                vl_acc += float(v_loss.item())
                ent_acc += float(ent.item())
                n_mb += 1

        wr = wins / max(1, wins + losses)
        dt = time.time() - t0
        print(
            f"upd {upd}/{a.updates} eps={wins + losses} win={wr * 100:.1f}% "
            f"pl={pl_acc / n_mb:.4f} vl={vl_acc / n_mb:.4f} ent={ent_acc / n_mb:.3f} "
            f"kl={kl_acc / max(1, n_mb):.4f} lr={lr:.2e} ({dt:.2f}s)",
            flush=True,
        )

        if eval_scen is not None and (upd % a.eval_every == 0 or upd == a.updates):
            eval_net = ema.module if ema is not None else net
            t_ev = time.time()
            ev = eval_greedy(eval_net, eval_scen[:a.eval_limit] if a.eval_limit else eval_scen, goals_mode="linear")
            print("  EVAL " + format_report(ev, time.time() - t_ev), flush=True)
            if ev["win"] > best_win:
                best_win = ev["win"]
                save_ckpt(a.out, eval_net, args=init_args, extra={"upd": upd, "eval": ev})
        elif upd == a.updates:
            save_ckpt(a.out, ema.module if ema is not None else net, args=init_args, extra={"upd": upd})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", default=None)
    ap.add_argument("--fights", nargs="+", required=True)
    ap.add_argument("--eval", nargs="+", default=None)
    ap.add_argument("--eval-limit", type=int, default=512)
    ap.add_argument("--eval-every", type=int, default=10)
    ap.add_argument("--out", required=True)
    ap.add_argument("--envs", type=int, default=256)
    ap.add_argument("--horizon", type=int, default=64)
    ap.add_argument("--max-steps", type=int, default=300)
    ap.add_argument("--updates", type=int, default=100)
    ap.add_argument("--epochs", type=int, default=2)
    ap.add_argument("--mb", type=int, default=2048)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--lr-floor", type=float, default=0.1)
    ap.add_argument("--clip", type=float, default=0.15)
    ap.add_argument("--gamma", type=float, default=0.995)
    ap.add_argument("--gae-lam", type=float, default=0.95)
    ap.add_argument("--vf-coef", type=float, default=0.5)
    ap.add_argument("--ent-coef", type=float, default=0.005)
    ap.add_argument("--kl-coef", type=float, default=0.02)
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--goals-mode", choices=["mix", "linear", "macro", "boss"], default="mix")
    ap.add_argument("--d", type=int, default=192)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--layers", type=int, default=6)
    ap.add_argument("--nhead", type=int, default=6)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--compile", action=argparse.BooleanOptionalAction, default=True)
    train(ap.parse_args())


if __name__ == "__main__":
    main()
