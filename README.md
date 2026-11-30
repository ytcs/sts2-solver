# STS2 self-play harness
Claude plays Slay the Spire 2 (v0.113.1, A10) in the real game: Rust combat simulator + search for combat, run model and calculators for macro, an outer loop for skills and networks. Goal: win the run; tiebreak end HP. Spec `SPEC.md`, plan and live state `docs/plan.md`.

```
game + mods/AgentBridge :15555  <-  agent daemon :15556 (python -m agent <cmd>)  <-  Claude
oracle/combat `serve --port N` (headless game, same protocol)  <-  STS2_BRIDGE=127.0.0.1:N (daemon N+1)
```

## Setup
```bash
cargo test --workspace
uv venv .venv && uv pip install maturin numpy torch --python .venv/Scripts/python.exe
VIRTUAL_ENV=$PWD/.venv .venv/Scripts/maturin develop --release -m crates/sts2py/Cargo.toml --features obs_v4   # matches models/current.json (solver_r9_v4); obs_v3 + solver_r9.pt to roll back
export STS2_DEVICE=cuda
bash mods/AgentBridge/dev.sh       # .NET 9, Steam 2868840: build + install mod, relaunch (GUI=1 window)
```
The networks in `models/` were trained on v0.111 ids and need retraining on v0.113 data before scored play (`docs/plan.md` live state).

## Play
`python -m agent s` (daemon starts on first use), `python -m agent a 1 ironclad 10 SEED` (seeded run from the menu). Headless operator run: `bash scripts/operator_server.sh SEED [PORT] [CHARACTER]`, then `STS2_BRIDGE=127.0.0.1:PORT python -m agent <cmd>`. Rules + skill loading `CLAUDE.md`; commands `sts2-harness`; bridge `mods/AgentBridge/README.md`. Human terminal: daemon with `STS2_SKILL_GATE=off`. `agent/fight.py` rebuilds the fight from visible state (hidden info = the simulator's own sample).
Dashboard: `python tools/dashboard/extract_assets.py` (once per game update), then `python tools/dashboard/serve.py` -> http://localhost:8777.

## Outer loop
`python -m agent.improve review|lessons|gaps|corpus`; `python -m agent.hindsight <fight> --log`; `python -m agent.fidelity_sweep`. Protocol: `sts2-harness` "Review loop". Records `runs/<id>/events.jsonl`, `evals/`.

## Training and evaluation
- Expert iteration: `tools/collect.sh <rl/exit.py collect args>` (`--ckpt --fights --out [--cover --K --futures]`), `rl/exit.py train --init --data --out` (policy + TD value). Pools: `tools/gen_curriculum.py`, `signal_pool.py`, `gen_train.py`, `round_pool.py`, `round_roots.py`, `contrast.py`. After a simulator change: `tools/prune_divergent.py`.
- Promotion gates: `tools/death_gate.py` (death bench), `tools/power_coverage.py gate` (sign gate), `tools/bench.py score|play`, `tools/nearmiss_bench.py eval`.
- Pods: `scripts/pod_job.sh` (runs an uploaded `job.sh`; `pod_round.sh`, `pod_r10.sh` are job bodies), `pod_setup.sh`, `pod_guard.sh` (terminates the pod at `DEADLINE`).
- Benchmarks: `tools/bench.py build|build-plans|relabel|score|play|screen`, `tools/nearmiss_bench.py build|eval`, `tools/bench_search.py`, `tools/exact_turn_check.py`, `tools/leaf_bench.py`.
- Headless baseline: `tools/baseline.py` (N `OracleCombat serve` games round-robin, one shared Engine, fixed search rounds, `runmodel.BasePolicy` macro, win = The Architect reached; `evals/baseline/<tag>.jsonl`).
- Community replays: `tools/codex.py`, `tools/codex_replay.py` (fidelity, roots), `tools/human_gap.py`, `tools/community_lut.py` (harness `prior`).
- Live networks: `models/current.json`. Expert re-enactment: `tools/expert.py`, skill `expert-reenact`.

## Accuracy gate
`bash tools/gate.sh` passes unchanged for any simulator/search/env change: search + env checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness. A deliberate behaviour change updates its checksum in the same commit.

## Layout
| path | what |
|---|---|
| `agent/` | harness, bridge client, fight rebuild, engine, run model (`runmodel`, `price`, `tracker`), `eval` / `routes` / `restcalc` calculators, decision guards, skill gate, outer loop |
| `mods/AgentBridge/` | game mod (C#) |
| `.claude/skills/` | operator book (rules) |
| `rl/` | network + outcome head, `fastsearch`, `solver`, `exit`, `predictor` |
| `crates/` | `sts2sim` simulator, `sts2env` batch env + search, `sts2py` bindings, `sts2diff` differential tester |
| `oracle/` | the game's code headless (combat traces, whole-run replay, headless server), regression traces, RNG goldens |
| `tools/` | gate, benches, pool generators, baseline arms + analysis, community replays, dashboard, expert pipeline |
| `scripts/` | pod scripts, `operator_server.sh`, `skill_gate.py` (hook), `porting/` (rerun after a game update: `gen_defs.py`, `gen_ids.py`, `gen_relics.py`, `flag_multiplayer_cards.py`) |
| `tests/` | harness and dashboard tests (`python tests/agent/run.py`) |
| `docs/` | `plan.md`, `simulator.md`, `solver.md`, `game-bugs.md`, `research/` (`evidence.md`, `game_code.md`, `review.md`) |
| `data/`, `models/` | catalogs, pools, bench/train sets, community tables, expert records; networks |
| `runs/`, `evals/` | run records; gaps, rule ledger (`evals/rules/`) |
