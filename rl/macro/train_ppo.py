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
from .models import CHARACTERS, CompiledMacroRunner, load_macro, load_pred_lite
from .oracle import CombatOracle
from .shadow import compute_shadow_goals


def train(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    net = load_macro(a.init, DEV).train()
    ref = load_macro(a.init, DEV).eval() if a.kl_coef > 0 else None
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
    else:
        cnet = load_combat(a.combat, DEV)
        rnet = load_combat(a.roll_ckpt, DEV) if a.roll_ckpt else None
        backend = RealCombatBackend(
            cnet, mode=a.combat_mode, roll_net=rnet, M=a.M, K=a.K, roots=a.roots,
            cover=a.cover, futures=a.futures, exact_turn=a.exact_turn, sh=a.sh,
            boss_futures=a.boss_futures, force_potions=True, dev=DEV,
        )

    snaps = json.load(open(a.backplay)) if a.backplay else None
    if snaps is not None and a.act is not None:
        snaps = [s for s in snaps if int(s.get("act", -1)) == a.act]
    val_snaps = json.load(open(a.val_backplay)) if a.val_backplay else snaps
    if val_snaps is not None and a.act is not None and a.val_backplay:
        val_snaps = [s for s in val_snaps if int(s.get("act", -1)) == a.act]

    N, T = a.envs, a.horizon
    menv = sts2.BatchMacroEnv(N, seed=a.seed, single_boss=a.single_boss)
    seed_ctr = a.seed + 10_000

    def _reset_envs(idxs: list[int]) -> None:
        nonlocal seed_ctr
        if not idxs:
            return
        seeds = [seed_ctr + i for i in range(len(idxs))]
        seed_ctr += len(idxs)
        if snaps:
            chosen = [json.dumps(snaps[int(i)]) for i in rng.integers(0, len(snaps), size=len(idxs))]
            menv.reset_from_snapshots(idxs, chosen, seeds)
        else:
            menv.reset_indices(idxs, seeds, [-1] * len(idxs))

    if snaps:
        _reset_envs(list(range(N)))

    best_win = -1.0
    for upd in range(1, a.updates + 1):
        t0 = time.time()
        net.eval()

        # Collect T macro decision steps across N Rust envs
        step_obs: list[dict[str, np.ndarray]] = []
        step_act = np.zeros((T, N), np.int64)
        step_lp = np.zeros((T, N), np.float32)
        step_val = np.zeros((T, N), np.float32)
        step_rew = np.zeros((T, N), np.float32)
        step_done = np.zeros((T, N), np.float32)
        step_valid = np.zeros((T, N), np.bool_)
        step_cid = np.zeros((T, N), np.int64)
        ep_wins = ep_tot = 0

        for t in range(T):
            # Ensure all envs are at a macro decision before stepping
            for _ in range(8):
                mac, com, done = menv.stages()
                if done:
                    _reset_envs(done)
                if com:
                    goals = compute_shadow_goals(menv, com, net if a.use_shadow else None, fast=True, dev=DEV, amp=use_amp)
                    backend.resolve(menv, com, goals=goals)
                mac, com, done = menv.stages()
                if not com and not done:
                    break

            all_idx = list(range(N))
            if oracle is not None:
                oracle.attach(menv, all_idx)
            obs = menv.encode_indices(all_idx)
            step_obs.append(obs)
            step_cid[t] = obs["char_id"].astype(np.int64)

            with torch.no_grad(), amp_ctx(use_amp, DEV):
                bt = to_device(obs, DEV)
                lg, vl = net(bt, policy=True)
            lp = masked_logp(lg, bt["opt_mask"])
            probs = lp.exp().clamp(min=0)
            act = torch.multinomial(probs, 1).squeeze(1)
            step_act[t] = act.cpu().numpy()
            step_lp[t] = lp.gather(1, act.unsqueeze(1)).squeeze(1).cpu().numpy()
            step_val[t] = torch.sigmoid(vl.float()).cpu().numpy()
            step_valid[t] = obs["opt_mask"].sum(axis=1) >= 2

            mac, _, _ = menv.stages()
            if mac:
                menv.step_indices(mac, step_act[t, mac].astype(np.int32))

            # Immediately drain any combats & terminal states triggered by action `t` (zero boundary drops!)
            for _ in range(8):
                _, com, done = menv.stages()
                if com:
                    goals = compute_shadow_goals(menv, com, net if a.use_shadow else None, fast=True, dev=DEV, amp=use_amp)
                    backend.resolve(menv, com, goals=goals)
                _, com, done = menv.stages()
                if done:
                    s = menv.summary()
                    for ei in done:
                        ep_tot += 1
                        w = bool(s["won"][ei])
                        ep_wins += int(w)
                        if w:
                            r_term = 1.0
                        elif a.prog_rew > 0.0:
                            ac = int(s["act"][ei])
                            bp = int(s["boss_phase"][ei])
                            fl = int(s["floor"][ei])
                            if a.act == 2:
                                r_term = a.prog_rew * (0.75 * min(bp, 1) + 0.25 * min(1.0, max(0.0, (fl - 33) / 14.0)))
                            elif a.act == 1:
                                r_term = a.prog_rew * (0.45 * max(0, ac - 1) + 0.35 * min(bp, 1) + 0.20 * min(1.0, max(0.0, (fl - 17) / 31.0)))
                            else:
                                r_term = a.prog_rew * (0.30 * ac + 0.25 * min(bp, 1) + 0.15 * min(1.0, max(0.0, fl / 48.0)))
                        else:
                            r_term = 0.0
                        step_rew[t, ei] += r_term
                        step_done[t, ei] = 1.0
                    _reset_envs(done)
                _, com, done = menv.stages()
                if not com and not done:
                    break

        # Bootstrap final value & compute GAE on GPU
        with torch.no_grad():
            all_idx = list(range(N))
            if oracle is not None:
                oracle.attach(menv, all_idx)
            last_obs = menv.encode_indices(all_idx)
            with amp_ctx(use_amp, DEV):
                _, last_vl = net(to_device(last_obs, DEV), policy=False, state_only=True)
            last_v = torch.sigmoid(last_vl.float())
            val_t = torch.from_numpy(step_val).to(DEV)
            rew_t = torch.from_numpy(step_rew).to(DEV)
            done_t = torch.from_numpy(step_done).to(DEV)
            adv_t = torch.empty((T, N), device=DEV, dtype=torch.float32)
            gae = torch.zeros(N, device=DEV, dtype=torch.float32)
            nv = last_v
            for t in range(T - 1, -1, -1):
                nt = 1.0 - done_t[t]
                delta = rew_t[t] + a.gamma * nv * nt - val_t[t]
                gae = delta + a.gamma * a.gae_lam * nt * gae
                adv_t[t] = gae
                nv = val_t[t]
            ret_t = (adv_t + val_t).clamp(0.0, 1.0)

            valid_f = torch.from_numpy(step_valid.reshape(-1)).to(DEV)
            cid_f = torch.from_numpy(step_cid.reshape(-1)).to(DEV)
            adv_norm = branchless_group_norm(adv_t.reshape(-1), cid_f, valid_f, n_groups=len(CHARACTERS))

        # Flatten rollout obs & run PPO epochs
        flat_obs = {k: np.concatenate([o[k] for o in step_obs], axis=0) for k in step_obs[0].keys()}
        act_f = torch.from_numpy(step_act.reshape(-1)).to(DEV)
        old_lp_f = torch.from_numpy(step_lp.reshape(-1)).to(DEV)
        ret_f = ret_t.reshape(-1)
        M = T * N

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
        print(f"upd {upd}/{a.updates} eps={ep_tot} win={wr * 100:.1f}% pl={pl_acc / nb:.4f} vl={vl_acc / nb:.4f} vstd={vstd_acc / nb:.3f} kl={kl_acc / max(1, nb):.4f} lr={lr:.2e} ({time.time() - t0:.2f}s)", flush=True)

        if upd % a.eval_every == 0 or upd == a.updates:
            ev_net = ema.module if ema is not None else net
            ev = eval_macro(
                ev_net, backend, oracle=oracle, n_runs=a.eval_runs, seed=a.seed + 55555,
                backplay_snaps=val_snaps, decision_mode=("afterstate" if a.eval_afterstate else "policy"),
                use_shadow=a.use_shadow, dev=DEV, amp=use_amp,
            )
            print("  EVAL " + format_macro_report(ev), flush=True)
            if ev["win"] >= best_win:
                best_win = ev["win"]
                save_ckpt(a.out, ev_net, args=m_args, extra={"upd": upd, "eval": ev})
            save_ckpt(a.out.replace(".pt", "_last.pt"), ev_net, args=m_args, extra={"upd": upd, "eval": ev})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", required=True)
    ap.add_argument("--combat", default=None)
    ap.add_argument("--roll-ckpt", default=None)
    ap.add_argument("--oracle", default=None)
    ap.add_argument("--backplay", default=None)
    ap.add_argument("--val-backplay", default=None)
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
