# Combat & Macro Solver (`rl/`, `crates/sts2/src/{env,macro_run}/`)

## Architecture
The RL suite is organized into three clean packages (`rl/common/`, `rl/combat/`, `rl/macro/`) over a 2-crate Rust backend (`crates/sts2`, `crates/sts2py`) using unconditional `obs_v4` (`7224` floats, 9 potion slots, `322` actions) and zero-JSON Rust handoffs between macro and combat.

### `rl/common/`
- `device.py`: `DEV` (`STS2_DEVICE`), TF32/CUDA setup, `amp_ctx`, `to_device`.
- `cuda_graph.py`: `BucketedGraphRunner` — unified CUDA-graph runner with bucketed shapes, `call_host_direct` zero-copy H2D→`sobs`→replay→D2H, and `entity_goals` support.
- `losses.py`: `cosine_lr`, `hl_gauss`, `masked_logp`, `ppo_clip_loss`, `branchless_group_norm` (zero-sync GPU per-group normalization with `std_floor` variance guard), `kl_anchor_loss`, `z_loss`.
- `ema.py`, `ckpt.py`: `torch._foreach` `EMA` and atomic `save_ckpt`/`load_ckpt`.

### `rl/combat/`
- `models.py`: `obs_v4`-only `EntityTransformer` (5.38M params, `d=192, e=48, L=6, H=6`, `entity_goals=True`, zero-init `doom_v4`, `1/N` `pile_mean_enc`) and slim `FastRollNet` (`d=96, L=1`) for search rollouts. Current best: `models/exit_v16.pt` (**`486/500 = 97.2%`** on `human_a10_bench.json` under zero-compromise search after the `900be31c` obs fixes: `SIL 98.9%, REG 98.6%, DEF 98.5%, IRO 96.7%, NEC 94.7%, FOO 88.9%`; Act 1 hallways `1.8–2.0 HP` vs human `4.9 HP`, Act 2 hallways `3.0–3.3 HP` vs human `7.0 HP`).
- `heads.py`: 76-bin distributional outcome head (`NC=76`, `BIN=2`, asserted against Rust), concave HP knots, entity-attached macro goals (`sample_goals`, `goals_value`, `terminal_reward_goals`), and canonical `goals_to_worth()` / `worth_row()`.
- `search.py`: `FastSearch` driving Rust `SearchEngine` (both wave and persistent `StreamingSearchEngine` with 2-group ping-pong + `entity_goals` direct-H2D + `min_done` micro-batching; exact Streaming==Wave bit-parity), CUDA graphs (`zero_dec` / sparse / full, all pre-warmed), `force_potions=True`, tail-capped `exact_turn`, and zero-JSON `run_from_macro(macro_env, idxs, goals=...)`.
- `eval.py`: Unified greedy (`StreamingCombatQueue`) + search (`FastSearch`) evaluator reporting overall win%, per-char, per-kind, Act 3 Boss win%, HP retained, `pots_spent`, `lost_with_unused_pot`, and Brier score.
- `train_exit.py`: Combat ExIt `collect` + `train` (cached Rust replay, TD(lambda) HL-Gauss outcome targets, q-gap weighted anchored policy).
- `train_ppo.py`: Combat PPO using `VecEnv.shape_meta()` (zero CPU obs scan), `BucketedGraphRunner`, and GPU GAE.
- `distill.py`: `FastRollNet` online distillation from a teacher `EntityTransformer`.

### `rl/macro/`
- `models.py`: `MacroNet` + `MapDAGEncoder` (bottom-up 17x7 planar Act DAG DP) and `PredLiteNet` v2 sharing ONE static card/relic feature table (`data/catalog.json`).
- `oracle.py`: `CombatOracle` computing the 10-d micro combat-readiness vector in ~1ms/batch from Rust `BatchMacroEnv.encode_oracle_probes` + `ProbeMetaBatch.pack_micro`, plus zero-JSON self-play real-combat collector (`--collect`) and `PredLiteNet` trainer (`--npz`, training both HP-outcome HL-Gauss and potion-survival heads; scalar features match Rust `write_pl_row` bit-for-bit). Current best: `models/pred_lite_v19.pt` (`val_ce=2.6540`, `0.3%` calibration error on exact `1/6` char-balanced fixed-sim fights).
- `shadow.py`: Fixed `V_macro` shadow-price bridge over Rust `BatchMacroEnv.encode_shadow` (normalized scaling `2.0 / max(0.25, v_base)` and fight-kind potion caps; `0.0` on Act 3 Final Boss).
- `backends.py`: `RealCombatBackend` (`greedy` / `adaptive` / `search` via zero-JSON `StreamingCombatQueue` + streaming `FastSearch` with `goals -> worth`) and exact-encounter `OracleCombatBackend` (uses Rust `BatchMacroEnv.encode_pending_combats`, 8× fewer rows than probe encoding).
- `search.py`: `AfterstateScorer` (`V_macro(s'_a, oracle(s'_a)) + prior_weight * log_pi(a|s)` via Rust `fork_afterstates`) and `CRNSearch` (Common-Random-Number paired-world macro search via Rust `fork_crn`).
- `eval.py`: Full-run A10 & Act 2/3 Backplay evaluator with per-char and progression telemetry.
- `train_bc.py`: Human BC with inverse-sqrt screen balancing AND exact `1/6` character balancing (`models/macro_v8_bc_bal.pt`).
- `train_exit.py`: Reverse-Act Value Iteration & CRN Macro ExIt.
- `train_ppo.py`: Zero-multiprocessing Macro PPO over Rust `BatchMacroEnv` with `--episodic` (complete-episode Monte-Carlo terminal returns eliminating `horizon=24` credit-assignment severance), `--prog-mode scaling` (zero Act-1/Act-2 survival reward killing cowardly Rest/Elite-dodge hacking), mixed multi-act backplay (`--mix-a2`, `--mix-a3`) with exact `1/6` character-stratified sampling, `n_groups=18` (`(char, start_act)`) normalization with `std_floor=0.08`, and `--log-oracle-npz`.

## Current State & Hand-Off (2026-12-20, commit `900be31c`, RunPod balance `$63.16`, 0 active pods)

### Best Local Checkpoints (`models/`, gitignored)
| Checkpoint | Role & Measured Real Zero-Compromise `exit_v16` Performance |
|---|---|
| `models/exit_v16.pt` | Best combat net: **`486/500 (97.2%)`** on `human_a10_bench.json` (`SIL 98.9%, REG 98.6%, DEF 98.5%, IRO 96.7%, NEC 94.7%, FOO 88.9%`; `AEONGLASS 86.7%`, `DECIMILLIPEDE 100%`). Always run zero-compromise (`cover=True, exact_turn=True, futures=64, leaf_turns=2, conf_skip=1.0`). |
| `models/pred_lite_v19.pt` | Best calibrated combat oracle (`val_ce=2.6540`, trained on exact `1/6` char-balanced real `exit_v16` fights on the fixed `97.2%` sim). Also have `pred_lite_v17.pt` (`brier=0.0544`) & `pred_lite_v18.pt` (`13k` fights, `brier=0.0526`). |
| `models/macro_v8_bc_bal.pt` | Exact `1/6` char-balanced human BC warm-start (`val_ce=1.1031`, `val_acc=56.1%`, fixes `40.5%` Ironclad / `8.4%` Fool skew in `human_macro_bc_v7.npz`). |
| `models/macro_v8_ep_ppo.pt` | Best held-out Act 3 Double Boss (`bp_val_a3`, `n=30`, Afterstate): **`win = 36.7% (11/30)`** (`DEF 80%, REG 60%, SIL 40%`, `A3B2=63.3%`). |
| `models/macro_v9_dyna2_s1_last.pt` | Highest held-out Floor-1 real `exit_v16` win rate (`n=60` POL): **`win = 6.7% (4/60)`** (`IRO 40%, DEF 9%, SIL 8%`, `fl=24.5, A3=16.7%, rel=8.0, upg=4.1`). |
| `models/macro_v9_dyna2_s3_last.pt` | Highest held-out Floor-1 real `exit_v16` reach & scaling (`n=60` POL): **`A2 = 65.0%, A3 = 25.0%, A3B2 = 10.0%, fl = 28.4, rel = 9.4, dk = 23.2, upg = 5.3`** (`IRO 40% win / fl=38.0`, `DEF A3=55% / fl=34.7`). |
| `models/macro_v9_dyna3_s4_last.pt` | Highest held-out Floor-1 real `exit_v16` Afterstate (`n=60` AS): **`win = 5.0%`** (`A2=58.3%, A3=18.3%, fl=25.9, dk=21.0, upg=5.0`). |

### Key Verified Findings & Next-Session Roadmap Toward Milestone 1 (`>90%` Real A10)
1. **All sim/obs gaps from the 6-char & killer-boss audit are now fixed in `900be31c` (`bash tools/gate.sh` 8/8 `GATE PASS`):**
   - `card_powers.rs`: 10 Regent star-cost cards (incl. `FALLING_STAR`, `METEOR_SHOWER`), Necrobinder `HIGH_FIVE`, and 4 Knowledge Demon cards populated.
   - `observe.rs`: Osty `DieForYouPower` absorption + end-of-turn `Wither`/`Burn`/`DisintegrationPower` damage added to `derived`; Fool `EncorePower`/`EnnuiPower`/`ImpaledPower` obs added; `SovereignBlade`/`Sacrifice` CalcBlock preview fixed.
   - `gen_cards.rs` / `regent.rs` / `necrobinder_misc.rs` / `necro.rs`: `THE_SCYTHE` base damage `13` + counter fixed; `doom_kill` dead guard added.
   - `macro_run/env.rs`: `transform_card_at` Basic starter card pool fixed (`FOOLISH_SHOT`, `FALLING_STAR`, `VENERATE`, `BODYGUARD`, `UNLEASH`, etc. now transform into class cards instead of Colorless).
   - Just those obs fixes lifted `exit_v16` on `bench_500` from **`95.6% → 97.2%`** (`-36%` losses) with zero retraining.
2. **Dyna (`OracleCombatBackend`) exact boundary is mapped:**
   - Calibrated `pred_lite` (`5s/upd`, 30× faster than real search) is an excellent cold-start bootstrapper (`BC_clean 0.0% / fl=18.2` → `6.7% / A2=65% / A3=25% / fl=28.4` in ~$0.20), then plateaus around `fl ~ 25–28` because a bag-of-cards oracle cannot distinguish fine-grained scaling synergies.
3. **Recommended Next Session Start (direct real `exit_v16` + Fool combat boost):**
   - **Track 1 — Real Zero-Compromise `exit_v16` Character-Balanced Episodic PPO (from `macro_v9_dyna2_s3_last.pt`):** In the interrupted run before quota hit, `upd 1–7` was already running cleanly at `140–175s/upd` (`100%` GPU util, `vstd=0.10–0.14`, stochastic F1 double-boss wins on `upd 3 & 5`, `upd 7 EVAL A2=55.0%, A3=23.3%, fl=26.8`). Run `24–36` uninterrupted real updates with `--episodic --prog-mode scaling --prog-rew 0.30` and exact `1/6` char slots + `n_groups=18, std_floor=0.08` (evaluate `POL` + `AS` every 6–8 updates; also consider testing `--oracle None` once past cold-start to evaluate dropping `PredLite` as a moving part).
   - **Track 2 (optional, ~25 min) — `exit_v17` Combat ExIt on the fixed `97.2%` obs:** Specifically oversample **Fool** (`88.9%` vs `95–99%` on other 5 chars) and the 3 remaining sub-88% bosses (`WATERFALL_GIANT`, `CEREMONIAL_BEAST`, `AEONGLASS`) to push `bench_500` to `98.5%+` and Fool damage down from `21.2 → ~10 HP`.
   - **Campfire / Deck Scaling Watchpoint:** `DYNA2_S3` still over-heals at campfires (`HEAL 61% at 54% HP` vs `UPG 37% at 82% HP`), entering Act 1/2 bosses at `77–83%` HP with only `1.9 / 4.9` upgrades. Direct real `exit_v16` episodic PPO with `prog_mode=scaling` (zero Act-1 survival reward) is the clean lever to shift campfires toward Smithing & scaling cards.

## Search & Performance Invariants
- **Bit identity:** `bash tools/gate.sh` checks search + env checksums, oracle regression traces, RNG goldens, information contract, sync, look-ahead cache exactness, and Rust `macro_run` fidelity.
- **Look-ahead cache key exactness** (`crates/sts2/src/sim/engine/monster.rs`): 8-way set-associative LRU per search root; verified by `crates/sts2/tests/lookahead_cache.rs`.
- **`Combat::clone_from`** (`crates/sts2/src/sim/state.rs`): copies only live state; `reset_validated` destructures every field.
- **`force_potions` guard** (`crates/sts2/src/env/search.rs`): disables `conf_skip` and injects playable potions into root candidates whenever lethal/low-HP survival is at risk (`cover=false`).
- **`exact_turn` cap** (`crates/sts2/src/env/search.rs`): caps `ex.redo` re-expansion to `ks <= 4` & `nodes <= 256` with `safe_win` tie-spam guard.
