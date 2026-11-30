# STS2 combat solver
Slay the Spire 2 (v0.114.0, A10) combat: a Rust simulator checked against the game's own code, batched search, and a blind combat network trained by expert iteration. Spec `SPEC.md`, plan and live state `docs/plan.md`.

## Setup
```bash
cargo test --workspace --profile fast
uv venv .venv && uv pip install maturin numpy torch --python .venv/Scripts/python.exe
VIRTUAL_ENV=$PWD/.venv .venv/Scripts/maturin develop --release -m crates/sts2py/Cargo.toml --features obs_v4
export STS2_DEVICE=cuda
```
Oracle (the real game's code headless; .NET 9, Steam app 2868840 installed): `dotnet build -c Release oracle/combat` (`oracle/combat/README.md`). No valid network until the v0.114 retrain (`docs/plan.md`).

## Accuracy
- Gate: `bash tools/gate.sh` passes for any simulator/search/env change (search + env checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness). A deliberate behaviour change updates its checksum in the same commit.
- Fuzz: `python tools/fuzz_gen_mix.py --n 1500 --seed r3 --out target/fz/r3 --jobs 6` (`docs/simulator.md`). Per-entity sweep: `tools/card_sweep.py`.

## Training and evaluation
- Expert iteration: `tools/collect.sh <rl/exit.py collect args>`, `rl/exit.py train --init --data --out`. Pools: `tools/gen_train.py`, `gen_curriculum.py`, `signal_pool.py`, `round_pool.py`, `round_decks.py`, `round_roots.py`, `round_shards.py`, `contrast.py`. After a simulator change: `tools/prune_divergent.py`.
- Promotion gates: `tools/death_gate.py`, `tools/power_coverage.py gate`, `tools/bench.py score|play`, `tools/nearmiss_bench.py eval`.
- Benchmarks: `tools/bench_search.py`, `tools/leaf_bench.py`, `tools/engine_ab.py`, `tools/headroom.py`, `tools/fight_calib.py` + `calib_fit.py` (predictor calibration).
- Community replays: `tools/codex.py`, `tools/codex_replay.py`, `tools/human_gap.py`.
- Pods: `scripts/pod_job.sh`, `pod_setup.sh`, `pod_guard.sh`.

## Layout
| path | what |
|---|---|
| `crates/` | `sts2sim` simulator, `sts2env` batch env + search, `sts2py` bindings, `sts2diff` differential tester |
| `oracle/` | the game's code headless (`combat/`: traces, run replay, server), regression traces, RNG goldens |
| `rl/` | network, outcome head, search driver, `Engine`, fight rebuild, training, predictor |
| `tools/` | gate, fuzz, generators, benches, promotion gates, community replays |
| `scripts/` | pod scripts; `porting/` (rerun after a game update: `gen_defs.py`, `gen_ids.py`, `gen_relics.py`, `flag_multiplayer_cards.py`) |
| `docs/` | `plan.md`, `simulator.md`, `solver.md`, `game-bugs.md`, `research/` (`evidence.md`, `game_code.md`) |
| `data/`, `models/` | catalog, pools, bench / train sets; network pointers |
