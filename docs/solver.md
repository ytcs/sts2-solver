# Combat & Macro Solver (`rl/`, `crates/sts2/src/{env,macro_run}/`)

## Architecture
The RL suite is organized into three clean packages (`rl/common/`, `rl/combat/`, `rl/macro/`) over a 2-crate Rust backend (`crates/sts2`, `crates/sts2py`) using unconditional `obs_v4` (`7224` floats, 9 potion slots, `322` actions) and zero-JSON Rust handoffs between macro and combat.

### `rl/common/`
- `device.py`: `DEV` (`STS2_DEVICE`), TF32/CUDA setup, `amp_ctx`, `to_device`.
- `cuda_graph.py`: `BucketedGraphRunner` — unified CUDA-graph runner with bucketed shapes and `entity_goals` support.
- `losses.py`: `cosine_lr`, `hl_gauss`, `masked_logp`, `ppo_clip_loss`, `branchless_group_norm` (zero-sync GPU per-character normalization), `kl_anchor_loss`, `z_loss`.
- `ema.py`, `ckpt.py`: `torch._foreach` `EMA` and atomic `save_ckpt`/`load_ckpt`.

### `rl/combat/`
- `models.py`: `obs_v4`-only `EntityTransformer` (5.38M params, `d=192, e=48, L=6, H=6`, `entity_goals=True`, zero-init `doom_v4`, `1/N` `pile_mean_enc`) and slim `FastRollNet` (`d=96, L=1`) for search rollouts. `load_combat()` loads `models/exit_v14.pt` with `strict=True` (0.00e+00 max diff).
- `heads.py`: 76-bin distributional outcome head (`NC=76`, `BIN=2`, asserted against Rust), concave HP knots, entity-attached macro goals (`sample_goals`, `goals_value`, `terminal_reward_goals`), and canonical `goals_to_worth()` / `worth_row()`.
- `search.py`: `FastSearch` driving Rust `SearchEngine` with CUDA graphs (`zero_dec` / sparse / full), `force_potions=True` lethal/low-HP potion guard, capped `exact_turn`, fixed `entity_goals` warmup, automatic `goals -> worth` wiring, and zero-JSON `run_from_macro(macro_env, idxs, goals=...)`.
- `eval.py`: Unified greedy (`StreamingCombatQueue`) + search (`FastSearch`) evaluator reporting overall win%, per-char, per-kind, Act 3 Boss win%, HP retained, `pots_spent`, `lost_with_unused_pot`, and Brier score.
- `train_exit.py`: Combat ExIt `collect` + `train` (cached Rust replay, TD(lambda) HL-Gauss outcome targets, q-gap weighted anchored policy).
- `train_ppo.py`: Combat PPO using `VecEnv.shape_meta()` (zero CPU obs scan), `BucketedGraphRunner`, and GPU GAE.
- `distill.py`: `FastRollNet` online distillation from a teacher `EntityTransformer`.

### `rl/macro/`
- `models.py`: `MacroNet` + `MapDAGEncoder` (bottom-up 17x7 planar Act DAG DP) and `PredLiteNet` v2 sharing ONE static card/relic feature table (`data/catalog.json`). Loads `models/macro_v7_bc_clean.pt` with `strict=True`.
- `oracle.py`: `CombatOracle` computing the 10-d micro combat-readiness vector in ~1ms/batch from Rust `BatchMacroEnv.encode_oracle_probes` + `ProbeMetaBatch.pack_micro`, plus `PredLiteNet` calibration trainer (`python -m rl.macro.oracle`).
- `shadow.py`: Fixed `V_macro` shadow-price bridge over Rust `BatchMacroEnv.encode_shadow` (normalized scaling `2.0 / max(0.25, v_base)` and fight-kind potion caps; `0.0` on Act 3 Final Boss).
- `backends.py`: `RealCombatBackend` (`greedy` / `adaptive` / `search` via zero-JSON `StreamingCombatQueue.enqueue_from_macro` + `FastSearch.run_from_macro` with `goals -> worth` wired everywhere) and `OracleCombatBackend`.
- `search.py`: `AfterstateScorer` (`V_macro(s'_a, oracle(s'_a)) + prior_weight * log_pi(a|s)` via Rust `fork_afterstates`) and `CRNSearch` (Common-Random-Number paired-world macro search via Rust `fork_crn`).
- `eval.py`: Full-run A10 & Act 2/3 Backplay evaluator with per-char and progression telemetry.
- `train_bc.py`, `train_exit.py`, `train_ppo.py`: Human BC, Reverse-Act Value Iteration & CRN Macro ExIt, and zero-multiprocessing Macro PPO over Rust `BatchMacroEnv`.

## Search & Performance Invariants
- **Bit identity:** `bash tools/gate.sh` checks search + env checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness, and Rust `macro_run` fidelity.
- **Look-ahead cache key exactness** (`crates/sts2/src/sim/engine/monster.rs`): 8-way set-associative LRU per search root; verified by `crates/sts2/tests/lookahead_cache.rs`.
- **`Combat::clone_from`** (`crates/sts2/src/sim/state.rs`): copies only live state; `reset_validated` destructures every field.
- **`force_potions` guard** (`crates/sts2/src/env/search.rs`): disables `conf_skip` and injects playable potions into root candidates whenever lethal/low-HP survival is at risk (`cover=false`).
- **`exact_turn` cap** (`crates/sts2/src/env/search.rs`): caps `ex.redo` re-expansion to `ks <= 4` & `nodes <= 256` with `safe_win` tie-spam guard.
