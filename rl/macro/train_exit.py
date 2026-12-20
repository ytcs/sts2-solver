"""Reverse-Act Value Iteration & CRN Macro ExIt over Rust `sts2.BatchMacroEnv`.

Primary Macro RL algorithm:
  1. Reverse-Act schedule (`--acts 2,1,0`): learn sharp `V_macro(s')` + `pi_macro` on Act 3 Backplay first,
     then Act 2 Backplay, then full Floor-1 A10 runs!
  2. Collects real full-run trajectories (using `AfterstateScorer` + optional `CRNSearch` on key screens)
     with real `sts2sim` combats (`RealCombatBackend`) and `CombatOracle` micro features.
  3. Trains BOTH screen-invariant Afterstate Value `V_macro(s')` (realized win + TD(lambda) targets) and
     policy `pi_macro(a|s)` (winning-trajectory & CRN Q-anchored CE + forward-KL anchor).

Usage:
  python -m rl.macro.train_exit --init models/macro_v7_bc_clean.pt --combat models/exit_v14.pt --backplay target/codex/human_backplay_v6.json --acts 2,1,0 --out models/macro_exit.pt --amp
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
from rl.common.losses import cosine_lr, kl_anchor_loss, masked_logp, z_loss
from .backends import OracleCombatBackend, RealCombatBackend
from .eval import eval_macro, format_macro_report
from .models import MAX_OPTIONS, CompiledMacroRunner, load_macro, load_pred_lite, pick_actions
from .oracle import CombatOracle
from .search import AfterstateScorer, CRNSearch
from .shadow import compute_shadow_goals


def _concat_dicts(items: list[dict[str, np.ndarray]]) -> dict[str, np.ndarray]:
    keys = items[0].keys()
    return {k: np.concatenate([d[k] for d in items], axis=0) for k in keys}


@torch.no_grad()
def _collect_round(
    macro_net,
    backend,
    oracle: CombatOracle | None,
    n_runs: int,
    seed: int,
    snaps: list[dict] | None,
    use_afterstate: bool,
    afterstate_prior: float,
    collect_temp: float,
    crn: CRNSearch | None,
    crn_frac: float,
    use_shadow: bool,
    dev: torch.device,
    amp: bool,
    runner: CompiledMacroRunner | None = None,
) -> dict:
    rng = np.random.default_rng(seed)
    if snaps:
        chosen = [snaps[int(i)] for i in rng.integers(0, len(snaps), size=n_runs)]
        menv = sts2.BatchMacroEnv(n_runs, seed=seed)
        menv.reset_from_snapshots(list(range(n_runs)), [json.dumps(s) for s in chosen], [seed + i * 97 for i in range(n_runs)])
    else:
        menv = sts2.BatchMacroEnv(n_runs, seed=seed)

    af = AfterstateScorer(macro_net, oracle=oracle, prior_weight=afterstate_prior, dev=dev, amp=amp, runner=runner) if use_afterstate else None
    per_env_obs: list[list[dict[str, np.ndarray]]] = [[] for _ in range(n_runs)]
    per_env_act: list[list[int]] = [[] for _ in range(n_runs)]
    per_env_q: list[list[np.ndarray | None]] = [[] for _ in range(n_runs)]
    per_env_has_pol: list[list[bool]] = [[] for _ in range(n_runs)]

    step = 0
    use_stream = bool(getattr(backend, "supports_streaming", False) and (crn is None or crn_frac <= 0))
    in_flight: set[int] = set()
    if use_stream:
        backend.stream_open()
    try:
        while step < (25000 if use_stream else 2500):
            mac, com, done = menv.stages()
            if len(done) == n_runs:
                break
            if mac:
                if oracle is not None:
                    oracle.attach(menv, mac)
                obs = menv.encode_indices(mac)
                summ = menv.summary()
                q_mat: np.ndarray | None = None
                if crn is not None and crn_frac > 0 and rng.random() < crn_frac:
                    acts, c_opts, c_q = crn.search(menv, mac, seed=seed + step * 17)
                    q_mat = np.full((len(mac), MAX_OPTIONS), np.nan, np.float32)
                    for row_i in range(len(mac)):
                        for ci in range(c_opts.shape[1]):
                            oi = int(c_opts[row_i, ci])
                            if oi >= 0 and np.isfinite(c_q[row_i, ci]):
                                q_mat[row_i, oi] = c_q[row_i, ci]
                elif af is not None:
                    acts, _ = af.select(menv, mac, obs_cur=obs, temp=collect_temp, rng=rng)
                else:
                    with amp_ctx(amp, dev):
                        lg = macro_net(to_device(obs, dev), policy=True)[0].float().cpu().numpy()
                    acts = pick_actions(lg / 0.75, obs["opt_mask"], obs["opt_kind"], summ["screen"][mac], greedy=(collect_temp <= 0.0), rng=rng)

                # Record single-row slices for non-trivial (>1 legal option) decisions
                for row_i, ei in enumerate(mac):
                    if int(obs["opt_mask"][row_i].sum()) >= 2:
                        per_env_obs[ei].append({k: v[row_i:row_i + 1] for k, v in obs.items()})
                        per_env_act[ei].append(int(acts[row_i]))
                        per_env_q[ei].append(None if q_mat is None else q_mat[row_i])
                        per_env_has_pol[ei].append(True)
                menv.step_indices(mac, acts)
                step += 1
                if use_stream:
                    continue
            elif com:
                if use_stream:
                    new_com = [ei for ei in com if ei not in in_flight]
                    if new_com:
                        if oracle is not None:
                            oracle.attach(menv, new_com)
                        obs_c = menv.encode_indices(new_com)
                        for row_i, ei in enumerate(new_com):
                            per_env_obs[ei].append({k: v[row_i:row_i + 1] for k, v in obs_c.items()})
                            per_env_act[ei].append(0)
                            per_env_q[ei].append(None)
                            per_env_has_pol[ei].append(False)
                        goals = compute_shadow_goals(menv, new_com, macro_net if use_shadow else None, fast=True, dev=dev, amp=amp)
                        backend.stream_enqueue(menv, new_com, goals=goals)
                        in_flight.update(new_com)
                    if not in_flight:
                        break
                    done_eis, ocs, hps, det = backend.stream_step_until_done(min_done=max(1, min(16, len(in_flight) // 4)))
                    if done_eis:
                        menv.apply_combat_rows(done_eis, ocs, hps, det)
                        in_flight.difference_update(done_eis)
                else:
                    # Also record Stage::Combat entry states for V_macro so AfterstateScorer is 100% in-distribution on Elite/Hallway/Boss map nodes!
                    if oracle is not None:
                        oracle.attach(menv, com)
                    obs_c = menv.encode_indices(com)
                    for row_i, ei in enumerate(com):
                        per_env_obs[ei].append({k: v[row_i:row_i + 1] for k, v in obs_c.items()})
                        per_env_act[ei].append(0)
                        per_env_q[ei].append(None)
                        per_env_has_pol[ei].append(False)
                    goals = compute_shadow_goals(menv, com, macro_net if use_shadow else None, fast=True, dev=dev, amp=amp)
                    backend.resolve(menv, com, goals=goals)
            step += 1
    finally:
        if use_stream:
            backend.stream_clear()

    s = menv.summary()
    won = s["won"].astype(bool)
    obs_list, act_list, y_win_list, q_list, has_q_list, has_pol_list = [], [], [], [], [], []
    for ei in range(n_runs):
        w = 1.0 if won[ei] else 0.0
        for o_i, a_i, q_i, hp_i in zip(per_env_obs[ei], per_env_act[ei], per_env_q[ei], per_env_has_pol[ei]):
            obs_list.append(o_i)
            act_list.append(a_i)
            y_win_list.append(w)
            has_pol_list.append(hp_i)
            if q_i is not None and np.isfinite(q_i).sum() >= 2:
                q_list.append(q_i)
                has_q_list.append(True)
            else:
                q_list.append(np.full(MAX_OPTIONS, np.nan, np.float32))
                has_q_list.append(False)

    return dict(
        obs=_concat_dicts(obs_list) if obs_list else {},
        act=np.array(act_list, np.int64),
        y_win=np.array(y_win_list, np.float32),
        q_mat=np.stack(q_list, axis=0) if q_list else np.zeros((0, MAX_OPTIONS), np.float32),
        has_q=np.array(has_q_list, bool),
        has_pol=np.array(has_pol_list, bool),
        win_rate=float(won.mean()),
        mean_floor=float(s["floor"].mean()),
    )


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

    oracle = CombatOracle(load_pred_lite(a.oracle, DEV), DEV) if a.oracle else None
    if a.combat_mode == "oracle":
        assert oracle is not None, "--oracle required for oracle mode"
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
        ) if a.strong_eval else backend
        if backend.fs is not None and eval_backend is not backend and eval_backend.fs is not None:
            eval_backend.fs._graphs = backend.fs._graphs
            eval_backend.fs._pool = backend.fs._pool
            if eval_backend.boss_fs is not None:
                eval_backend.boss_fs._graphs = backend.fs._graphs
                eval_backend.boss_fs._pool = backend.fs._pool
    crn = CRNSearch(net, backend=backend, oracle=oracle, M=a.crn_m, K=a.crn_k, horizon=a.crn_horizon, dev=DEV, amp=use_amp) if a.crn_frac > 0 else None

    all_snaps = json.load(open(a.backplay)) if a.backplay else []
    val_all_snaps = json.load(open(a.val_backplay)) if a.val_backplay else all_snaps
    act_sched = [int(x) for x in a.acts.split(",")]
    best_win = -1.0
    no_imp = 0
    prev_act: int | None = None
    replay: list[dict] = []

    for rnd in range(1, a.rounds + 1):
        t0 = time.time()
        stage_act = act_sched[min(len(act_sched) - 1, (rnd - 1) * len(act_sched) // max(1, a.rounds))]
        if prev_act is not None and stage_act != prev_act:
            best_win = -1.0
            no_imp = 0
            replay.clear()
        prev_act = stage_act
        snaps = [s for s in all_snaps if int(s.get("act", -1)) == stage_act] if (stage_act > 0 and all_snaps) else None
        val_snaps = [s for s in val_all_snaps if int(s.get("act", -1)) == stage_act] if (stage_act > 0 and val_all_snaps) else None

        ev_net = ema.module if ema is not None else net
        ev_net.eval()
        ev_runner = CompiledMacroRunner(ev_net, dev=DEV, amp=use_amp, enable_compile=False)
        data = _collect_round(
            ev_net, backend, oracle, n_runs=a.runs_per_round, seed=a.seed + rnd * 1009,
            snaps=snaps, use_afterstate=(a.afterstate and (rnd > 1 or a.afterstate_rnd1)),
            afterstate_prior=a.afterstate_prior, collect_temp=a.collect_temp,
            crn=crn, crn_frac=a.crn_frac, use_shadow=(a.use_shadow and rnd > 1), dev=DEV, amp=use_amp, runner=ev_runner,
        )
        if len(data["act"]) == 0:
            continue
        replay.append(data)
        if len(replay) > max(1, a.replay_rounds):
            replay.pop(0)
        buf = dict(
            obs=_concat_dicts([r["obs"] for r in replay]),
            act=np.concatenate([r["act"] for r in replay], axis=0),
            y_win=np.concatenate([r["y_win"] for r in replay], axis=0),
            q_mat=np.concatenate([r["q_mat"] for r in replay], axis=0),
            has_q=np.concatenate([r["has_q"] for r in replay], axis=0),
            has_pol=np.concatenate([r["has_pol"] for r in replay], axis=0),
        )
        n_rows = len(buf["act"])

        net.train()
        total_steps = a.epochs * ((n_rows + a.mb - 1) // a.mb)
        step = 0
        vl_acc = pl_acc = brier_acc = vstd_acc = 0.0
        nb = 0
        for _ in range(a.epochs):
            sh = rng.permutation(n_rows)
            for b0 in range(0, n_rows, a.mb):
                ib = sh[b0:b0 + a.mb]
                lr = cosine_lr(step, total_steps, a.lr, 0.1)
                opt.param_groups[0]["lr"] = lr
                opt.param_groups[1]["lr"] = lr * 5.0
                bt = to_device({k: v[ib] for k, v in buf["obs"].items()}, DEV)
                at = torch.from_numpy(buf["act"][ib]).to(DEV, non_blocking=True)
                yt = torch.from_numpy(buf["y_win"][ib]).to(DEV, non_blocking=True)
                hq = torch.from_numpy(buf["has_q"][ib]).to(DEV, non_blocking=True)
                hp = torch.from_numpy(buf["has_pol"][ib]).to(DEV, non_blocking=True)
                qm = torch.from_numpy(buf["q_mat"][ib]).to(DEV, non_blocking=True)

                with amp_ctx(use_amp, DEV):
                    lg, vl_opt, vl_st = tr_runner.train_both(bt, mb=a.mb)
                # Train state_only V_macro on ALL states (Decision + Combat entry); train vl_opt on Decision states
                v_loss_st = F.binary_cross_entropy_with_logits(vl_st, yt)
                v_loss_opt = F.binary_cross_entropy_with_logits(vl_opt[hp], yt[hp]) if hp.any() else v_loss_st
                v_loss = 0.5 * (v_loss_st + v_loss_opt)
                lp = masked_logp(lg, bt["opt_mask"])

                # Policy loss: winning trajectory BC + CRN Q-anchored distribution (Decision rows only!)
                p_loss = torch.zeros((), device=DEV)
                win_m = (yt > 0.5) & hp
                if win_m.any():
                    p_loss = p_loss + (-lp[win_m].gather(1, at[win_m].unsqueeze(1)).squeeze(1)).mean()
                if (hq & hp).any():
                    hm = hq & hp
                    q_sub = qm[hm]
                    ok = torch.isfinite(q_sub)
                    q_f = torch.where(ok, q_sub, torch.full_like(q_sub, -1e9))
                    t_p = torch.softmax(q_f / a.q_temp, dim=1)
                    p_loss = p_loss + (-(t_p * lp[hm].clamp(min=-30.0)).sum(1)).mean()

                loss = v_loss + a.pol_coef * p_loss + (1e-3 * z_loss(lg[hp], bt["opt_mask"][hp]) if hp.any() else 0.0)
                if ref is not None and hp.any():
                    with torch.no_grad(), amp_ctx(use_amp, DEV):
                        ref_lg = ref(bt, policy=True)[0]
                    loss = loss + a.kl_coef * kl_anchor_loss(lp, masked_logp(ref_lg, bt["opt_mask"]), bt["opt_mask"], mode="forward", weight=hp)

                opt.zero_grad(set_to_none=True)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
                opt.step()
                if ema is not None:
                    ema.update(net)
                with torch.no_grad():
                    vp = torch.sigmoid(vl_st.float())
                    brier_acc += float(((vp - yt) ** 2).mean().item())
                    vstd_acc += float(vp.std(unbiased=False).item())
                vl_acc += float(v_loss.item())
                pl_acc += float(p_loss.item())
                nb += 1
                step += 1

        print(
            f"round {rnd}/{a.rounds} act={stage_act + 1} rows={n_rows:,} (new={len(data['act']):,}) collect_win={data['win_rate'] * 100:.1f}% "
            f"fl={data['mean_floor']:.1f} vl={vl_acc / max(1, nb):.4f} brier={brier_acc / max(1, nb):.4f} vstd={vstd_acc / max(1, nb):.3f} pl={pl_acc / max(1, nb):.4f} ({time.time() - t0:.1f}s)",
            flush=True,
        )
        if rnd % a.eval_every == 0 or rnd == a.rounds:
            ev_net = ema.module if ema is not None else net
            ev_runner = CompiledMacroRunner(ev_net, dev=DEV, amp=use_amp, enable_compile=False)
            ev = eval_macro(
                ev_net, eval_backend, oracle=oracle, n_runs=a.eval_runs, seed=a.seed + 77777,
                backplay_snaps=val_snaps, decision_mode=("afterstate" if a.afterstate else "policy"),
                afterstate_prior=a.afterstate_prior,
                use_shadow=a.use_shadow, dev=DEV, amp=use_amp, runner=ev_runner,
            )
            print("  EVAL_AS  " + format_macro_report(ev), flush=True)
            if a.eval_policy_too and a.afterstate:
                ev_p = eval_macro(
                    ev_net, eval_backend, oracle=oracle, n_runs=a.eval_runs, seed=a.seed + 77777,
                    backplay_snaps=val_snaps, decision_mode="policy",
                    use_shadow=a.use_shadow, dev=DEV, amp=use_amp, runner=ev_runner,
                )
                print("  EVAL_POL " + format_macro_report(ev_p), flush=True)
            if ev["win"] > best_win:
                best_win = ev["win"]
                no_imp = 0
                save_ckpt(a.out, ev_net, args=m_args, extra={"round": rnd, "act": stage_act, "eval": ev})
                if len(set(act_sched)) > 1:
                    save_ckpt(a.out.replace(".pt", f"_act{stage_act + 1}.pt"), ev_net, args=m_args, extra={"round": rnd, "act": stage_act, "eval": ev})
            else:
                no_imp += 1
            if a.patience > 0 and no_imp >= a.patience:
                print(f"EARLY STOP at round {rnd}: no eval improvement for {no_imp} evals (best_win={best_win * 100:.1f}%)", flush=True)
                break


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", required=True)
    ap.add_argument("--combat", default=None)
    ap.add_argument("--roll-ckpt", default=None)
    ap.add_argument("--oracle", default=None)
    ap.add_argument("--backplay", default=None)
    ap.add_argument("--val-backplay", default=None, help="Optional held-out validation backplay JSON")
    ap.add_argument("--acts", default="2,1,0", help="Reverse-Act curriculum (0-indexed: 2=Act3, 1=Act2, 0=Floor1)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--rounds", type=int, default=12)
    ap.add_argument("--runs-per-round", type=int, default=64)
    ap.add_argument("--replay-rounds", type=int, default=3, help="Sliding replay window in rounds for V_macro calibration")
    ap.add_argument("--eval-runs", type=int, default=30)
    ap.add_argument("--eval-every", type=int, default=2)
    ap.add_argument("--epochs", type=int, default=6)
    ap.add_argument("--mb", type=int, default=256)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--pol-coef", type=float, default=0.5)
    ap.add_argument("--kl-coef", type=float, default=0.05)
    ap.add_argument("--q-temp", type=float, default=0.08)
    ap.add_argument("--ema", type=float, default=0.0)
    ap.add_argument("--afterstate", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--afterstate-rnd1", action="store_true", help="Enable Afterstate on round 1 too (when init V_macro is already trained)")
    ap.add_argument("--collect-temp", type=float, default=0.04, help="Afterstate Boltzmann exploration temp during collection (0=greedy)")
    ap.add_argument("--crn-frac", type=float, default=0.0)
    ap.add_argument("--crn-m", type=int, default=4)
    ap.add_argument("--crn-k", type=int, default=4)
    ap.add_argument("--crn-horizon", type=int, default=6)
    ap.add_argument("--combat-mode", choices=["greedy", "adaptive", "search", "oracle"], default="adaptive")
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--roots", type=int, default=256)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--futures", type=int, default=32)
    ap.add_argument("--conf-skip", type=float, default=1.0)
    ap.add_argument("--leaf-turns", type=int, default=2)
    ap.add_argument("--compile-net", action="store_true")
    ap.add_argument("--boss-futures", type=int, default=0)
    ap.add_argument("--boss-leaf-turns", type=int, default=2)
    ap.add_argument("--boss-exact-turn", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--boss-conf-skip", type=float, default=1.0)
    ap.add_argument("--boss-use-roll-net", action="store_true")
    ap.add_argument("--strong-eval", action="store_true")
    ap.add_argument("--eval-policy-too", action="store_true")
    ap.add_argument("--afterstate-prior", type=float, default=0.08)
    ap.add_argument("--patience", type=int, default=0)
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--sh", action="store_true")
    ap.add_argument("--use-shadow", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--compile", action=argparse.BooleanOptionalAction, default=True)
    train(ap.parse_args())


if __name__ == "__main__":
    main()
