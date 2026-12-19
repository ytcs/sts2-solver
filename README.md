# STS2 A10 Full-Run Solver
Slay the Spire 2 (v0.115.0, Ascension 10 double Act 3 Boss, all 6 characters): a Rust combat simulator checked against the game's own code (`sts2sim`), batched GPU search (`FastSearch` + `StreamingCombatQueue`), a blind entity-transformer combat solver (`EntityTransformer`), and a full-run macro RL + human BC stack (`MacroNet` + `MapDAGEncoder`) targeting >90% / >99% / >99.9% A10 win rate. Plan, live metrics, and roadmap: `docs/plan.md`.

## Setup
```bash
cargo test --workspace --profile fast
uv venv .venv && uv pip install maturin numpy --python .venv/Scripts/python.exe
uv pip install torch --index-url https://download.pytorch.org/whl/cu130 --python .venv/Scripts/python.exe
uv pip install triton-windows --python .venv/Scripts/python.exe   # torch.compile on Windows
VIRTUAL_ENV=$PWD/.venv .venv/Scripts/maturin develop --release -m crates/sts2py/Cargo.toml --features obs_v4
export STS2_DEVICE=cuda
```
Oracle (the real game's code headless; .NET 9, Steam app 2868840 installed): `dotnet build -c Release oracle/combat` (`oracle/combat/README.md`). No valid network until the v0.115 retrain (`docs/plan.md`).

## Accuracy
- Gate: `bash tools/gate.sh` passes for any simulator/search/env change (search + env checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness). A deliberate behaviour change updates its checksum in the same commit.
- Fuzz: `python tools/fuzz_gen_mix.py --n 1500 --seed r3 --out target/fz/r3 --jobs 6` (`docs/simulator.md`). Per-entity sweep: `tools/card_sweep.py`.

## Training and evaluation
- Combat Expert Iteration & PPO: `rl/exit.py collect|train`, `rl/ppo.py` (with static-bucket `torch.compile`, `HL_GAUSS_LUT`, `--patience` early stopping).
- Human Macro BC & Real-Combat Macro PPO: `tools/train_macro_bc.py extract|train` (2-step `REST -> SMITH -> DECK_PICK("upgrade")` UI), `rl/macro/ppo.py --backend real --progress-mode convex` (`StreamingCombatQueue`, `~10 min/round` on RTX PRO 4500 Blackwell).
- Full-Run A10 Evaluation & ExIt Harvesting: `rl/macro/dyna.py --use-shadow --use-search --cover --exact-turn --adaptive-search --deep-K 32 --futures 128 --conf-skip 0.96 --sh --save-exit ...`.
- Promotion gates: held-out `human_a10_bench.json` A/B, `tools/death_gate.py`, `tools/power_coverage.py gate`, `tools/bench.py score|play`.
- Pods: `scripts/pod_job.sh`, `pod_setup.sh`, `pod_guard.sh`.

## Layout
| path | what |
|---|---|
| `crates/` | `sts2sim` simulator, `sts2env` batch env + search, `sts2py` bindings, `sts2diff` differential tester |
| `oracle/` | the game's code headless (`combat/`: traces, run replay, server), regression traces, RNG goldens |
| `rl/` | network, outcome head, search driver, `Engine`, training, predictor |
| `tools/` | gate, fuzz, generators, benches, promotion gates |
| `scripts/` | pod scripts; `porting/` (rerun after a game update: `gen_defs.py`, `gen_ids.py`, `gen_relics.py`, `flag_multiplayer_cards.py`) |
| `docs/` | `plan.md`, `simulator.md`, `solver.md`, `game-bugs.md`, `research/` (`evidence.md`, `game_code.md`) |
| `data/`, `models/` | catalog, pools, bench / train sets; network pointers |
