"""Unified full-run A10 macro evaluator & forensic autopsy reporter over Rust `sts2.BatchMacroEnv`.

Usage:
  python -m rl.macro.eval --macro models/macro_v7_bc_clean.pt --combat models/exit_v14.pt --n-runs 60 --mode policy --combat-mode adaptive
  python -m rl.macro.eval --macro models/macro_v7_bc_clean.pt --combat models/exit_v14.pt --backplay target/codex/human_backplay_v6.json --act 2 --mode afterstate --combat-mode search --cover
"""

from __future__ import annotations

import argparse
import collections
import json
import time

import numpy as np
import torch

import sts2
from rl.combat.models import load_combat
from rl.common.device import DEV, amp_ctx, configure_cuda, to_device
from .backends import CombatBackend, OracleCombatBackend, RealCombatBackend
from .models import CHARACTERS, CompiledMacroRunner, MacroNet, load_macro, load_pred_lite, pick_actions
from .oracle import CombatOracle
from .search import AfterstateScorer, CRNSearch
from .shadow import compute_shadow_goals


@torch.no_grad()
def eval_macro(
    macro_net: MacroNet,
    backend: CombatBackend,
    oracle: CombatOracle | None = None,
    n_runs: int = 60,
    seed: int = 1000,
    char_idx: int | None = None,
    single_boss: bool = False,
    backplay_snaps: list[dict] | None = None,
    decision_mode: str = "policy",
    afterstate_prior: float = 0.08,
    crn_m: int = 4,
    crn_k: int = 4,
    crn_horizon: int = 6,
    use_shadow: bool = False,
    dev: torch.device = DEV,
    amp: bool = True,
    runner: CompiledMacroRunner | None = None,
) -> dict:
    """Run `n_runs` full A10 (or backplay) runs inside Rust `BatchMacroEnv` and return full telemetry."""
    macro_net.eval()
    use_amp = bool(amp and dev.type == "cuda")

    if backplay_snaps:
        snaps = backplay_snaps[:n_runs]
        n = len(snaps)
        menv = sts2.BatchMacroEnv(n, seed=seed, char_idx=None, single_boss=single_boss)
        menv.reset_from_snapshots(
            list(range(n)),
            [json.dumps(s) for s in snaps],
            [seed + i * 97 for i in range(n)],
        )
    else:
        n = n_runs
        menv = sts2.BatchMacroEnv(n, seed=seed, char_idx=char_idx, single_boss=single_boss)

    if runner is None:
        runner = CompiledMacroRunner(macro_net, dev=dev, amp=use_amp, enable_compile=False)
    af = AfterstateScorer(macro_net, oracle=oracle, prior_weight=afterstate_prior, dev=dev, amp=use_amp, runner=runner) if decision_mode == "afterstate" else None
    crn = CRNSearch(macro_net, backend=backend, oracle=oracle, M=crn_m, K=crn_k, horizon=crn_horizon, dev=dev, amp=use_amp) if decision_mode == "crn" else None

    t0 = time.time()
    step = 0
    if getattr(backend, "supports_streaming", False) and decision_mode != "crn":
        backend.stream_open()
        in_flight: set[int] = set()
        try:
            while step < 25000:
                mac, com, done = menv.stages()
                if len(done) == n:
                    break
                if mac:
                    if oracle is not None:
                        oracle.attach(menv, mac)
                    if decision_mode == "afterstate" and af is not None:
                        acts, _ = af.select(menv, mac)
                    else:
                        obs = menv.encode_indices(mac)
                        summ = menv.summary()
                        lg = runner.eval_policy(obs)
                        acts = pick_actions(lg, obs["opt_mask"], obs["opt_kind"], summ["screen"][mac], greedy=True)
                    menv.step_indices(mac, acts)
                    step += 1
                    continue
                new_com = [ei for ei in com if ei not in in_flight]
                if new_com:
                    goals = compute_shadow_goals(menv, new_com, macro_net if use_shadow else None, fast=False, dev=dev, amp=use_amp, runner=runner if use_shadow else None)
                    backend.stream_enqueue(menv, new_com, goals=goals)
                    in_flight.update(new_com)
                if not in_flight:
                    break
                done_eis, ocs, hps, det = backend.stream_step_until_done(min_done=max(1, min(8, len(in_flight) // 4)))
                if done_eis:
                    menv.apply_combat_rows(done_eis, ocs, hps, det)
                    in_flight.difference_update(done_eis)
                step += 1
        finally:
            backend.stream_clear()
    else:
        while step < 2500:
            mac, com, done = menv.stages()
            if len(done) == n:
                break
            if mac:
                if oracle is not None:
                    oracle.attach(menv, mac)
                if decision_mode == "afterstate" and af is not None:
                    acts, _ = af.select(menv, mac)
                elif decision_mode == "crn" and crn is not None:
                    acts, _, _ = crn.search(menv, mac, seed=seed + step * 31)
                else:
                    obs = menv.encode_indices(mac)
                    summ = menv.summary()
                    lg = runner.eval_policy(obs)
                    acts = pick_actions(lg, obs["opt_mask"], obs["opt_kind"], summ["screen"][mac], greedy=True)
                menv.step_indices(mac, acts)
            elif com:
                goals = compute_shadow_goals(menv, com, macro_net if use_shadow else None, fast=False, dev=dev, amp=use_amp, runner=runner if use_shadow else None)
                backend.resolve(menv, com, goals=goals)
            step += 1

    dt = time.time() - t0
    s = menv.summary()
    won = s["won"].astype(bool)
    act = s["act"].astype(np.int32)
    floor = s["floor"].astype(np.int32)
    bp = s["boss_phase"].astype(np.int32)
    cid = s["char_id"].astype(np.int32)
    by_char: dict[str, list[float]] = collections.defaultdict(list)
    for i in range(n):
        by_char[CHARACTERS[int(cid[i])]].append(float(won[i]))

    return {
        "n": n,
        "win": float(won.mean()),
        "reach_a2": float((act >= 1).mean()),
        "reach_a3": float((act >= 2).mean()),
        "reach_a3b2": float(((act >= 2) & (bp >= 1)).mean()),
        "mean_floor": float(floor.mean()),
        "mean_relics": float(s["n_relics"].mean()),
        "mean_deck": float(s["n_deck"].mean()),
        "mean_upgs": float(s["n_upgs"].mean()),
        "mean_pots_end": float(s["n_pots"].mean()),
        "by_char": {k: (float(np.mean(v)), len(v)) for k, v in sorted(by_char.items())},
        "dt": dt,
    }


def format_macro_report(r: dict) -> str:
    chars = " ".join(f"{k[:3]}:{v * 100:.0f}%({n})" for k, (v, n) in r["by_char"].items())
    return (
        f"n={r['n']} win={r['win'] * 100:.1f}% A2={r['reach_a2'] * 100:.1f}% A3={r['reach_a3'] * 100:.1f}% "
        f"A3B2={r['reach_a3b2'] * 100:.1f}% fl={r['mean_floor']:.1f} rel={r['mean_relics']:.1f} "
        f"dk={r['mean_deck']:.1f} upg={r['mean_upgs']:.1f} pots={r['mean_pots_end']:.2f} ({r['dt']:.1f}s)\n"
        f"  chars: {chars}"
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--macro", required=True)
    ap.add_argument("--combat", default=None)
    ap.add_argument("--roll-ckpt", default=None)
    ap.add_argument("--oracle", default=None, help="PredLiteNet checkpoint for CombatOracle (and oracle combat mode)")
    ap.add_argument("--n-runs", type=int, default=60)
    ap.add_argument("--seed", type=int, default=1000)
    ap.add_argument("--char", default=None, choices=list(CHARACTERS))
    ap.add_argument("--single-boss", action="store_true")
    ap.add_argument("--backplay", default=None)
    ap.add_argument("--act", type=int, default=None, help="Filter backplay snapshots to 0-indexed act (1=Act 2, 2=Act 3)")
    ap.add_argument("--mode", choices=["policy", "afterstate", "crn"], default="policy")
    ap.add_argument("--afterstate-prior", type=float, default=0.08)
    ap.add_argument("--crn-m", type=int, default=4)
    ap.add_argument("--crn-k", type=int, default=4)
    ap.add_argument("--crn-horizon", type=int, default=6)
    ap.add_argument("--combat-mode", choices=["greedy", "adaptive", "search", "oracle"], default="adaptive")
    ap.add_argument("--M", type=int, default=3)
    ap.add_argument("--K", type=int, default=8)
    ap.add_argument("--roots", type=int, default=256)
    ap.add_argument("--cover", action="store_true")
    ap.add_argument("--futures", type=int, default=64)
    ap.add_argument("--exact-turn", action="store_true")
    ap.add_argument("--conf-skip", type=float, default=1.0)
    ap.add_argument("--leaf-turns", type=int, default=2)
    ap.add_argument("--boss-futures", type=int, default=64)
    ap.add_argument("--compile-net", action="store_true")
    ap.add_argument("--sh", action="store_true")
    ap.add_argument("--use-shadow", action="store_true")
    a = ap.parse_args()

    configure_cuda()
    macro_net = load_macro(a.macro, DEV)
    oracle = CombatOracle(load_pred_lite(a.oracle, DEV), DEV) if a.oracle else None
    if a.combat_mode == "oracle":
        assert oracle is not None, "--oracle required for --combat-mode oracle"
        backend: CombatBackend = OracleCombatBackend(oracle, seed=a.seed)
    else:
        assert a.combat is not None, "--combat required for real combat modes"
        cnet = load_combat(a.combat, DEV)
        rnet = load_combat(a.roll_ckpt, DEV) if a.roll_ckpt else None
        backend = RealCombatBackend(
            cnet, mode=a.combat_mode, roll_net=rnet, M=a.M, K=a.K, roots=a.roots,
            cover=a.cover, futures=a.futures, exact_turn=a.exact_turn, conf_skip=a.conf_skip, sh=a.sh,
            leaf_turns=a.leaf_turns, boss_futures=a.boss_futures, compile_net=a.compile_net,
            force_potions=True, dev=DEV,
        )

    snaps = None
    if a.backplay:
        snaps = json.load(open(a.backplay))
        if a.act is not None:
            snaps = [s for s in snaps if int(s.get("act", -1)) == a.act]
        if a.char is not None:
            snaps = [s for s in snaps if s.get("character") == a.char]

    c_idx = CHARACTERS.index(a.char) if a.char is not None else None
    res = eval_macro(
        macro_net, backend, oracle=oracle, n_runs=a.n_runs, seed=a.seed, char_idx=c_idx,
        single_boss=a.single_boss, backplay_snaps=snaps, decision_mode=a.mode,
        afterstate_prior=a.afterstate_prior, crn_m=a.crn_m, crn_k=a.crn_k, crn_horizon=a.crn_horizon,
        use_shadow=a.use_shadow, dev=DEV,
    )
    print(format_macro_report(res), flush=True)


if __name__ == "__main__":
    main()
