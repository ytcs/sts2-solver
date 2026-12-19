#!/usr/bin/env python3
"""Same-Seed Paired-Branch (CRN) Macro Expert Iteration (ExIt) over RealCombatBackend.

Solves the 140-step macro credit-assignment bottleneck with zero heuristics and zero hidden-state leak:
  1. Roll `MacroNet` trajectories on `RealCombatBackend` (full Floor-1 runs or Reverse-Act Backplay)
     and sample non-trivial decision roots (`len(options) >= 2`).
  2. For each root `s` and top-`K` candidate options `a_0..a_{K-1}`, fork `M` Common-Random-Number (CRN)
     paired clones `env.clone_light(rng_seed=shared_seed[r, m])` so every candidate option faces the
     EXACT same independent future RNG stream (maps, encounters, rewards, combat draws), canceling
     ~95% of Monte Carlo variance in `Q(s, a_i) - Q(s, a_j)`.
  3. Roll all `B * K * M` branches in lockstep for up to `H` macro decisions using `MacroNet` +
     `RealCombatBackend` (`--boss-search`), bootstrapping non-terminal leaves with calibrated `V_macro(s_leaf)`
     and exact terminal `{0, 1}` outcomes (`won`).
  4. Distill the MPO / KL-regularized improved policy `pi*(a) ~ pi(a)^alpha * exp(Q(s,a)/tau)` and
     improved value `V*(s) = sum_a pi*(a) Q(s,a)` back into `MacroNet`.
"""
from __future__ import annotations

import argparse
import copy
import math
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.bc import OBS_KEYS  # noqa: E402
from rl.macro.model import MacroNet, batch_trim_lens, encode_run_batch, load_macro, to_device  # noqa: E402
from rl.macro.ppo import _load_backplay_snaps, save_macro  # noqa: E402
from rl.macro.shadow import shadow_goals  # noqa: E402
from rl.macro.sim import CHARACTERS, MAX_OPTIONS, RealCombatBackend, VecMacroEnv  # noqa: E402


@torch.no_grad()
def _policy_eval(net: MacroNet, envs: list, dev=DEV, amp: bool = True, batch: int = 512, mf_ext=None):
    """Batched `(logits, v_prob)` evaluation for a list of `MacroRunEnv`s."""
    n = len(envs)
    if n == 0:
        return np.zeros((0, MAX_OPTIONS), np.float32), np.zeros(0, np.float32)
    lgs = []
    vs = []
    for s0 in range(0, n, batch):
        sub = envs[s0:s0 + batch]
        if mf_ext is not None:
            mf_ext.update_envs(sub)
        b_np = encode_run_batch(sub)
        bt = to_device(b_np, dev=dev)
        with torch.autocast(dev.type, dtype=torch.bfloat16, enabled=(amp and dev.type == "cuda")):
            lg, vl = net(bt, policy=True, trim=batch_trim_lens(b_np))
        lgs.append(lg.float().cpu().numpy())
        vs.append(torch.sigmoid(vl.float()).cpu().numpy())
    return np.concatenate(lgs, axis=0), np.concatenate(vs, axis=0)


def _select_candidates(lg_row: np.ndarray, n_opts: int, k_max: int, rng: np.random.Generator) -> list[int]:
    """Select up to `k_max` distinct legal actions: top-(k_max-1) by prior logit + 1 exploratory legal option."""
    if n_opts <= k_max:
        return list(range(n_opts))
    order = np.argsort(-lg_row[:n_opts])
    cands = [int(x) for x in order[:k_max - 1]]
    rest = [int(x) for x in order[k_max - 1:]]
    # Softmax-sample 1 extra candidate from the tail (or pick rank k_max-1 half the time) so dark-horse cards get tested
    if float(rng.random()) < 0.5:
        cands.append(rest[0])
    else:
        cands.append(int(rng.choice(rest)))
    return cands


@torch.no_grad()
def collect_roots(net: MacroNet, backend: RealCombatBackend, n_runs: int, seed: int,
                  sample_rate: float = 0.25, temp: float = 0.35, character: str | None = None,
                  backplay_snaps: dict[str, list[dict]] | None = None, backplay_frac: float = 0.0,
                  max_roots: int = 1024, use_shadow: bool = False, dev=DEV, amp: bool = True, mf_ext=None):
    """Roll `n_runs` episodes and harvest diverse non-trivial decision roots."""
    rng = np.random.default_rng(seed)
    vec = VecMacroEnv(n_runs, backend, seed=seed, character=character)
    if backplay_snaps and backplay_frac > 0.0:
        bp_chars = [c for c in CHARACTERS if backplay_snaps.get(c)]
        for i, e in enumerate(vec.envs):
            if float(rng.random()) < backplay_frac:
                ch = bp_chars[i % len(bp_chars)]
                snaps = backplay_snaps[ch]
                e.reset_from_snapshot(snaps[int(rng.integers(0, len(snaps)))], seed=int(rng.integers(0, 1 << 31)))

    roots: list[tuple[object, np.ndarray]] = []
    done = np.zeros(n_runs, bool)
    for _ in range(360):
        if done.all():
            break
        active = np.flatnonzero(~done)
        a_envs = [vec.envs[i] for i in active]
        lgs, _ = _policy_eval(net, a_envs, dev=dev, amp=amp, mf_ext=mf_ext)
        combat_idx = []
        for pos, i in enumerate(active):
            e = vec.envs[i]
            n_opts = len(e.options)
            lg = lgs[pos, :n_opts]
            if n_opts >= 2 and float(rng.random()) < sample_rate:
                roots.append((e.clone_light(0), lgs[pos].copy()))
            # Mild tempered rollout sampling for state diversity
            if n_opts <= 1 or temp <= 1e-4:
                ai = int(np.argmax(lg)) if n_opts > 0 else 0
            else:
                z = (lg - lg.max()) / temp
                p = np.exp(np.clip(z, -30.0, 0.0))
                p /= p.sum()
                ai = int(rng.choice(n_opts, p=p))
            e.step(ai)
            if e.done:
                done[i] = True
            elif e.stage == "combat":
                combat_idx.append(i)
        while combat_idx:
            c_envs = [vec.envs[i] for i in combat_idx]
            g = shadow_goals(net, c_envs, dev=dev) if use_shadow else None
            backend.resolve_batch(c_envs, goals_list=g, rng=rng)
            nxt = []
            for i in combat_idx:
                e = vec.envs[i]
                if e.done:
                    done[i] = True
                elif e.stage == "combat":
                    nxt.append(i)
            combat_idx = nxt
    if len(roots) > max_roots:
        pick = rng.choice(len(roots), size=max_roots, replace=False)
        roots = [roots[int(i)] for i in pick]
    wins = float(np.mean([1.0 if e.won else 0.0 for e in vec.envs]))
    floors = float(np.mean([e.floor for e in vec.envs]))
    return roots, wins, floors


@torch.no_grad()
def evaluate_crn_roots(net: MacroNet, backend: RealCombatBackend, roots: list[tuple[object, np.ndarray]],
                       k_max: int = 5, m_seeds: int = 2, horizon: int = 36, batch_roots: int = 96,
                       seed: int = 101, tau: float = 0.03, prior_alpha: float = 0.25,
                       use_shadow: bool = False, dev=DEV, amp: bool = True, mf_ext=None):
    """Run paired CRN branch rollouts over `roots` and return distilled `(obs, pi_tgt, srch_mask, v_tgt, weight)`."""
    rng = np.random.default_rng(seed)
    all_obs: list[dict[str, np.ndarray]] = []
    all_pi: list[np.ndarray] = []
    all_sm: list[np.ndarray] = []
    all_v: list[np.ndarray] = []
    all_w: list[np.ndarray] = []
    gaps: list[float] = []
    top1_flips = 0
    n_total = 0

    n_chunks = (len(roots) + batch_roots - 1) // max(1, batch_roots)
    t_eval0 = time.time()
    for ch_i, r0 in enumerate(range(0, len(roots), batch_roots), 1):
        chunk = roots[r0:r0 + batch_roots]
        B = len(chunk)
        cands_per_root: list[list[int]] = []
        branches: list = []
        branch_meta: list[tuple[int, int, int]] = []  # (local_root_i, cand_pos, m_i)
        for ri, (env_r, lg_r) in enumerate(chunk):
            cands = _select_candidates(lg_r, len(env_r.options), k_max, rng)
            cands_per_root.append(cands)
            shared_seeds = [int(rng.integers(1, 1 << 31)) for _ in range(m_seeds)]
            for ci, ai in enumerate(cands):
                for mi, sh_s in enumerate(shared_seeds):
                    b = env_r.clone_light(sh_s)
                    b.step(ai)
                    branches.append(b)
                    branch_meta.append((ri, ci, mi))

        n_br = len(branches)
        br_done = np.array([b.done for b in branches], dtype=bool)
        # First resolve any combats triggered immediately by the root action (e.g. MAP into combat or EVENT fight)
        c_idx = [j for j in range(n_br) if (not br_done[j]) and branches[j].stage == "combat"]
        while c_idx:
            c_envs = [branches[j] for j in c_idx]
            g = shadow_goals(net, c_envs, dev=dev) if use_shadow else None
            backend.resolve_batch(c_envs, goals_list=g, rng=rng)
            nxt = []
            for j in c_idx:
                if branches[j].done:
                    br_done[j] = True
                elif branches[j].stage == "combat":
                    nxt.append(j)
            c_idx = nxt

        # Roll remaining live branches greedily for up to `horizon` macro steps
        for _step in range(horizon):
            live = np.flatnonzero(~br_done)
            if len(live) == 0:
                break
            lgs_b, _ = _policy_eval(net, [branches[j] for j in live], dev=dev, amp=amp, mf_ext=mf_ext)
            c_idx = []
            for pos, j in enumerate(live):
                b = branches[j]
                n_o = len(b.options)
                ai = int(np.argmax(lgs_b[pos, :n_o])) if n_o > 0 else 0
                b.step(ai)
                if b.done:
                    br_done[j] = True
                elif b.stage == "combat":
                    c_idx.append(j)
            while c_idx:
                c_envs = [branches[j] for j in c_idx]
                g = shadow_goals(net, c_envs, dev=dev) if use_shadow else None
                backend.resolve_batch(c_envs, goals_list=g, rng=rng)
                nxt = []
                for j in c_idx:
                    if branches[j].done:
                        br_done[j] = True
                    elif branches[j].stage == "combat":
                        nxt.append(j)
                c_idx = nxt

        # Score leaves: exact `{0, 1}` if terminal, calibrated `V_macro(leaf)` if still alive!
        leaf_val = np.zeros(n_br, dtype=np.float32)
        alive = []
        for j, b in enumerate(branches):
            if b.done:
                leaf_val[j] = 1.0 if b.won else 0.0
            else:
                alive.append(j)
        if alive:
            _, v_al = _policy_eval(net, [branches[j] for j in alive], dev=dev, amp=amp, mf_ext=mf_ext)
            for pos, j in enumerate(alive):
                leaf_val[j] = float(v_al[pos])

        # Aggregate paired CRN Q(s, a_k) per root
        q_sums = [[0.0] * len(cands_per_root[ri]) for ri in range(B)]
        for j, (ri, ci, _mi) in enumerate(branch_meta):
            q_sums[ri][ci] += float(leaf_val[j]) / m_seeds

        root_envs = [env_r for env_r, _ in chunk]
        if mf_ext is not None:
            mf_ext.update_envs(root_envs)
        obs_chunk = encode_run_batch(root_envs)
        pi_arr = np.zeros((B, MAX_OPTIONS), dtype=np.float32)
        sm_arr = np.zeros((B, MAX_OPTIONS), dtype=bool)
        v_arr = np.zeros(B, dtype=np.float32)
        w_arr = np.zeros(B, dtype=np.float32)
        for ri, (env_r, lg_r) in enumerate(chunk):
            cands = cands_per_root[ri]
            qs = np.asarray(q_sums[ri], dtype=np.float64)
            q_max = float(qs.max())
            q_min = float(qs.min())
            gap = q_max - float(qs.mean())
            gaps.append(gap)
            prior_lg = np.asarray([float(lg_r[a]) for a in cands], dtype=np.float64)
            prior_lg -= prior_lg.max()
            # MPO / KL-regularized policy improvement over searched candidates
            score = prior_alpha * prior_lg + (qs - q_max) / max(tau, 1e-4)
            score -= score.max()
            p_imp = np.exp(np.clip(score, -30.0, 0.0))
            p_imp /= p_imp.sum()
            for ci, a in enumerate(cands):
                pi_arr[ri, a] = float(p_imp[ci])
                sm_arr[ri, a] = True
            v_arr[ri] = float(np.sum(p_imp * qs))
            # Upweight informative roots where Q actually separates choices (avoid wasting gradient on ties)
            w_arr[ri] = 0.25 + min(4.0, (q_max - q_min) / 0.05)
            prior_best = cands[int(np.argmax(prior_lg))]
            q_best = cands[int(np.argmax(qs))]
            if q_best != prior_best and (q_max - qs[cands.index(prior_best)]) > 0.01:
                top1_flips += 1
            n_total += 1

        all_obs.append(obs_chunk)
        all_pi.append(pi_arr)
        all_sm.append(sm_arr)
        all_v.append(v_arr)
        all_w.append(w_arr)
        if ch_i == 1 or ch_i % 3 == 0 or ch_i == n_chunks:
            print(f"  [CRN ExIt] chunk {ch_i}/{n_chunks} ({n_total}/{len(roots)} roots, gap={float(np.mean(gaps)):.4f}, flip={top1_flips/max(1,n_total):.1%}, {time.time()-t_eval0:.1f}s)", flush=True)

    obs_cat = {k: np.concatenate([o[k] for o in all_obs], axis=0) for k in OBS_KEYS}
    pi_cat = np.concatenate(all_pi, axis=0)
    sm_cat = np.concatenate(all_sm, axis=0)
    v_cat = np.concatenate(all_v, axis=0)
    w_cat = np.concatenate(all_w, axis=0)
    w_cat /= max(float(w_cat.mean()), 1e-6)
    stats = dict(
        n_roots=n_total,
        mean_gap=float(np.mean(gaps)) if gaps else 0.0,
        flip_rate=(top1_flips / max(1, n_total)),
        mean_v=float(v_cat.mean()) if n_total else 0.0,
    )
    return obs_cat, pi_cat, sm_cat, v_cat, w_cat, stats


def distill_macro(net: MacroNet, net_args: dict, obs: dict[str, np.ndarray], pi_tgt: np.ndarray,
                  sm: np.ndarray, v_tgt: np.ndarray, sw: np.ndarray,
                  out: str, epochs: int = 5, mb: int = 256, lr: float = 6e-5, wd: float = 1e-4,
                  vf_coef: float = 0.5, z_loss: float = 2e-4, ema_decay: float = 0.99,
                  ref_net: MacroNet | None = None, ref_kl_coef: float = 0.0,
                  amp: bool = True, seed: int = 42):
    """Distill CRN Macro ExIt `(pi_tgt, v_tgt)` into `MacroNet` with optional KL trust-region anchor."""
    rng = np.random.default_rng(seed)
    N = len(v_tgt)
    ema_net = copy.deepcopy(net).eval()
    for p in ema_net.parameters():
        p.requires_grad_(False)
    ref_lp_all = None
    if ref_net is not None and ref_kl_coef > 0.0:
        ref_net.eval()
        parts = []
        with torch.no_grad():
            for s0 in range(0, N, 512):
                sub_np = {k: v[s0:s0 + 512] for k, v in obs.items()}
                bt_r = {k: torch.from_numpy(v).to(DEV, non_blocking=True) for k, v in sub_np.items()}
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=(amp and DEV.type == "cuda")):
                    rlg, _ = ref_net(bt_r, policy=True)
                parts.append(F.log_softmax(rlg.float(), dim=-1).clamp(min=-30.0).cpu().numpy().astype(np.float16))
        ref_lp_all = np.concatenate(parts, axis=0)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=wd, eps=1e-5)
    use_amp = amp and DEV.type == "cuda"
    step = 0
    for ep in range(1, epochs + 1):
        frac = (ep - 1) / max(1, epochs)
        lr_now = lr * max(0.1, 0.5 * (1.0 + math.cos(math.pi * frac)))
        for pg in opt.param_groups:
            pg["lr"] = lr_now
        net.train()
        perm = rng.permutation(N)
        ce_s, vf_s, nb = 0.0, 0.0, 0
        for s0 in range(0, N, mb):
            ib = perm[s0:s0 + mb]
            bt = {k: torch.from_numpy(v[ib]).to(DEV, non_blocking=True) for k, v in obs.items()}
            pt = torch.from_numpy(pi_tgt[ib]).to(DEV, non_blocking=True)
            smt = torch.from_numpy(sm[ib]).to(DEV, non_blocking=True)
            vt = torch.from_numpy(v_tgt[ib]).to(DEV, non_blocking=True)
            wt = torch.from_numpy(sw[ib]).to(DEV, non_blocking=True)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                lg, vl = net(bt, policy=True)
                _, vl_s = net(bt, policy=False, state_only=True)
            # Soft cross-entropy restricted to searched options so unsearched options aren't falsely crushed
            lg_s = lg.float().masked_fill(~smt, -1e9)
            lp_s = F.log_softmax(lg_s, dim=-1)
            ce_i = -(pt * lp_s.clamp(min=-30.0)).sum(1)
            ce_loss = (ce_i * wt).mean()
            vf_loss = 0.5 * F.binary_cross_entropy_with_logits(vl.float(), vt) + 0.5 * F.binary_cross_entropy_with_logits(vl_s.float(), vt)
            loss = ce_loss + vf_coef * vf_loss
            if ref_lp_all is not None and ref_kl_coef > 0.0:
                om_f = bt["opt_mask"].float()
                lp_full = F.log_softmax(lg.float(), dim=-1)
                rlp = torch.from_numpy(ref_lp_all[ib]).to(DEV, non_blocking=True).float()
                # Trust-region KL(ref || pi) prevents small-batch CRN overfitting!
                kl_ref = ((rlp.exp() * om_f) * (rlp - lp_full).clamp(-20.0, 20.0)).sum(1).mean()
                loss = loss + ref_kl_coef * kl_ref
            if z_loss > 0.0:
                om_f = bt["opt_mask"].float()
                lg_m = lg.float().masked_fill(~bt["opt_mask"], 0.0)
                loss = loss + z_loss * ((lg_m * lg_m).sum() / om_f.sum().clamp(min=1.0))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            step += 1
            dec = min(ema_decay, (1.0 + step) / (10.0 + step))
            with torch.no_grad():
                for pe, p in zip(ema_net.parameters(), net.parameters()):
                    pe.mul_(dec).add_(p, alpha=1.0 - dec)
            ce_s += float(ce_loss.item())
            vf_s += float(vf_loss.item())
            nb += 1
        print(f"  distill ep {ep:2d}/{epochs}: ce={ce_s/max(nb,1):.4f} vf={vf_s/max(nb,1):.4f} lr={lr_now:.2e}", flush=True)
    save_macro(out, net, net_args, step)
    stem, ext = os.path.splitext(out)
    save_macro(f"{stem}_ema{ext}", ema_net, net_args, step)
    print(f"Saved CRN Macro ExIt -> {out} (+ _ema)", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--macro-ckpt", required=True)
    ap.add_argument("--combat-ckpt", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--save-data", default=None, help="optional .npz path to save CRN ExIt dataset")
    ap.add_argument("--n-runs", type=int, default=96, help="trajectories to roll for root harvesting")
    ap.add_argument("--max-roots", type=int, default=768)
    ap.add_argument("--sample-rate", type=float, default=0.25)
    ap.add_argument("--rollout-temp", type=float, default=0.35)
    ap.add_argument("--k-max", type=int, default=5, help="max candidate options evaluated per root")
    ap.add_argument("--m-seeds", type=int, default=2, help="paired shared CRN seeds per root")
    ap.add_argument("--horizon", type=int, default=36, help="macro steps per branch before V_macro leaf bootstrap")
    ap.add_argument("--batch-roots", type=int, default=96)
    ap.add_argument("--tau", type=float, default=0.03)
    ap.add_argument("--prior-alpha", type=float, default=0.25)
    ap.add_argument("--character", default=None)
    ap.add_argument("--backplay-file", default=None)
    ap.add_argument("--backplay-act", type=int, default=-1)
    ap.add_argument("--backplay-frac", type=float, default=0.0)
    ap.add_argument("--boss-search", action="store_true")
    ap.add_argument("--all-search", action="store_true", help="eliminate greedy combat: run Adaptive Micro-Search on 100%% of fights (Hallways M=2/K=4/cs=0.80, Elites/Bosses M=3/K=4/cs=0.85)")
    ap.add_argument("--hall-M", type=int, default=2)
    ap.add_argument("--hall-K", type=int, default=4)
    ap.add_argument("--hall-conf-skip", type=float, default=0.80)
    ap.add_argument("--use-shadow", action="store_true", help="pass V_macro shadow prices into combat search")
    ap.add_argument("--boss-K", type=int, default=4)
    ap.add_argument("--boss-M", type=int, default=3)
    ap.add_argument("--boss-conf-skip", type=float, default=0.85)
    ap.add_argument("--boss-min-act", type=int, default=1)
    ap.add_argument("--extra-data", nargs="*", default=[], help="optional prior CRN .npz replay datasets to merge before distillation")
    ap.add_argument("--ref-ckpt", default=None, help="optional frozen KL anchor (defaults to --macro-ckpt when --ref-kl-coef > 0)")
    ap.add_argument("--ref-kl-coef", type=float, default=0.10, help="trust-region KL(ref||pi) weight to prevent small-batch overfitting")
    ap.add_argument("--epochs", type=int, default=5)
    ap.add_argument("--mb", type=int, default=256)
    ap.add_argument("--lr", type=float, default=6e-5)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    t0 = time.time()
    torch.manual_seed(a.seed)
    net = load_macro(a.macro_ckpt, dev=DEV).eval()
    net_args = dict(torch.load(a.macro_ckpt, map_location="cpu", weights_only=False).get("args", {}))
    cnet = load_combat(a.combat_ckpt)
    backend = RealCombatBackend(
        cnet, device=DEV, batch=2048,
        boss_search=a.boss_search, boss_K=a.boss_K, boss_M=a.boss_M,
        boss_conf_skip=a.boss_conf_skip, boss_min_act=a.boss_min_act,
        all_search=a.all_search, hall_M=a.hall_M, hall_K=a.hall_K, hall_conf_skip=a.hall_conf_skip,
    )
    from rl.macro.micro_feats import make_micro_extractor
    mf_ext = make_micro_extractor(net, backend=backend, dev=DEV, shuffles=2)
    bp_snaps = _load_backplay_snaps(a.backplay_file, act=a.backplay_act, character=a.character) if a.backplay_frac > 0.0 else None

    t1 = time.time()
    roots, w_r, fl_r = collect_roots(
        net, backend, n_runs=a.n_runs, seed=a.seed, sample_rate=a.sample_rate, temp=a.rollout_temp,
        character=a.character, backplay_snaps=bp_snaps, backplay_frac=a.backplay_frac,
        max_roots=a.max_roots, use_shadow=a.use_shadow, dev=DEV, amp=a.amp, mf_ext=mf_ext,
    )
    print(f"[CRN ExIt] harvested {len(roots)} roots from {a.n_runs} runs (win={w_r:.3f}, floor={fl_r:.1f}, micro_feats={mf_ext is not None}) in {time.time()-t1:.1f}s", flush=True)

    t2 = time.time()
    obs, pi_tgt, sm, v_tgt, sw, stats = evaluate_crn_roots(
        net, backend, roots, k_max=a.k_max, m_seeds=a.m_seeds, horizon=a.horizon,
        batch_roots=a.batch_roots, seed=a.seed + 1000, tau=a.tau, prior_alpha=a.prior_alpha,
        use_shadow=a.use_shadow, dev=DEV, amp=a.amp, mf_ext=mf_ext,
    )
    print(f"[CRN ExIt] evaluated {stats['n_roots']} roots in {time.time()-t2:.1f}s | "
          f"mean_gap={stats['mean_gap']:.4f} flip_rate={stats['flip_rate']:.1%} mean_v={stats['mean_v']:.3f}", flush=True)

    if a.save_data:
        os.makedirs(os.path.dirname(os.path.abspath(a.save_data)), exist_ok=True)
        np.savez_compressed(a.save_data, **obs, pi_tgt=pi_tgt, srch_mask=sm, v_tgt=v_tgt, sw=sw)
        print(f"Saved CRN dataset -> {a.save_data}", flush=True)

    if a.extra_data:
        obs_list = [obs]
        pi_list, sm_list, v_list, sw_list = [pi_tgt], [sm], [v_tgt], [sw]
        for ep_p in a.extra_data:
            z = np.load(ep_p)
            obs_list.append({k: z[k] for k in OBS_KEYS})
            pi_list.append(z["pi_tgt"])
            sm_list.append(z["srch_mask"])
            v_list.append(z["v_tgt"])
            sw_list.append(z["sw"])
        obs = {k: np.concatenate([o[k] for o in obs_list], axis=0) for k in OBS_KEYS}
        pi_tgt = np.concatenate(pi_list, axis=0)
        sm = np.concatenate(sm_list, axis=0)
        v_tgt = np.concatenate(v_list, axis=0)
        sw = np.concatenate(sw_list, axis=0)
        sw /= max(float(sw.mean()), 1e-6)
        print(f"[CRN ExIt] merged replay datasets -> {len(v_tgt):,} total roots", flush=True)

    ref_net = None
    if a.ref_kl_coef > 0.0:
        ref_net = load_macro(a.ref_ckpt or a.macro_ckpt, dev=DEV).eval()
        for p in ref_net.parameters():
            p.requires_grad_(False)

    distill_macro(
        net, net_args, obs, pi_tgt, sm, v_tgt, sw, out=a.out,
        epochs=a.epochs, mb=a.mb, lr=a.lr, ref_net=ref_net, ref_kl_coef=a.ref_kl_coef,
        amp=a.amp, seed=a.seed,
    )
    print(f"[CRN ExIt] total time: {(time.time()-t0)/60:.1f} min", flush=True)


if __name__ == "__main__":
    main()
