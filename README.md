# STS2 A10 Full-Run Solver

Slay the Spire 2 (v0.115.0, Ascension 10 double Act 3 Boss, all 6 characters): a 2-crate Rust combat + macro simulator checked against the game's own code (`crates/sts2` + `crates/sts2py`), GPU-batched combat search (`FastSearch` + `StreamingCombatQueue`), an entity-transformer combat solver (`EntityTransformer` over `obs_v4`), and a macro RL/ExIt stack (`MacroNet` + `MapDAGEncoder` + `CombatOracle` + `AfterstateScorer`) targeting >90% / >99% / >99.9% A10 win rate.

## Setup
```bash
cargo test --workspace --profile fast
uv venv .venv && uv pip install maturin numpy torch
VIRTUAL_ENV=$PWD/.venv .venv/bin/maturin develop --release -m crates/sts2py/Cargo.toml
export STS2_DEVICE=cuda
```
Oracle (headless game code; .NET 9, Steam app 2868840): `dotnet build -c Release oracle/combat` (`oracle/combat/README.md`).

## Verification
- Gate (~10s): `bash tools/gate.sh` (search + env bit-identity checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness, and Rust `macro_run` fidelity tests).

## Training & Evaluation
- **Combat Eval**: `python -m rl.combat.eval --ckpt models/exit_v16.pt --fights target/codex/human_a10_bench.json --mode greedy|search`
- **Combat ExIt**: `python -m rl.combat.train_exit collect|train ...` (`--cover --exact-turn --force-potions`)
- **Combat PPO / Distill**: `python -m rl.combat.train_ppo ...`, `python -m rl.combat.distill ...`
- **Macro Oracle**: `python -m rl.macro.oracle --collect ...` / `python -m rl.macro.oracle --npz ... --out models/pred_lite_v19.pt`
- **Macro BC**: `python -m rl.macro.train_bc --data target/codex/human_macro_bc_v7.npz --out models/macro_v8_bc_bal.pt` (1/6 char-balanced + screen-balanced)
- **Macro Reverse-Act ExIt / PPO**: `python -m rl.macro.train_exit ...`, `python -m rl.macro.train_ppo --episodic --prog-mode scaling ...`
- **Full-Run A10 Eval**: `python -m rl.macro.eval --macro models/macro_v9_dyna2_s3_last.pt --combat models/exit_v16.pt --oracle models/pred_lite_v19.pt --mode policy|afterstate --combat-mode search --cover --exact-turn --futures 64 --leaf-turns 2 --conf-skip 1.0`

## Layout
| path | what |
|---|---|
| `crates/sts2` | Rust combat simulator, `obs_v4` encoder, `BatchEnv`/`StreamingCombatQueue`, `SearchEngine`, differential replayer (`sts2diff` bin), and full A10 `macro_run` engine |
| `crates/sts2py` | PyO3 bindings (`import sts2`: `Sim`, `VecEnv`, `StreamingCombatQueue`, `BatchMacroEnv`, `_SearchEngine`) |
| `rl/common` | Shared CUDA device/AMP, `BucketedGraphRunner`, `EMA`, `ckpt`, branchless PPO/KL/HL-Gauss losses |
| `rl/combat` | `EntityTransformer`, `FastRollNet`, `heads` (`goals_to_worth`), `FastSearch` (zero-JSON `run_from_macro`), `eval`, `train_exit`, `train_ppo`, `distill` |
| `rl/macro` | `MacroNet`, `MapDAGEncoder`, `PredLiteNet`, `CombatOracle`, `shadow`, `backends` (zero-JSON `RealCombatBackend`), `AfterstateScorer` & `CRNSearch`, `eval`, `train_bc`, `train_exit`, `train_ppo` |
| `oracle/` | Headless game code (`combat/`), regression traces, RNG goldens |
| `tools/` | `gate.sh`, `fetch_codex_replays.py` |
| `scripts/` | Pod helpers & `porting/` generators (`gen_defs.py`, `gen_ids.py`, `gen_relics.py`, `gen_relic_mask.py`, `gen_card_powers.py`, `flag_multiplayer_cards.py`) |
| `docs/` | `simulator.md`, `solver.md`, `game-bugs.md`, `guides/` |
| `data/` | Game catalog, pools, ancients, events, relics |
