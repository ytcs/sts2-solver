# Combat solver (`rl/`, `crates/sts2env/src/search.rs`)
In: deck, relics, potions, HP, encounter (A10). Out: play maximising the fight objective (default linear: win +1 + 0.5 x HP fraction left, loss/stall -1; aborted 0; Battleworn Dummy time-out = a win without the +1, `OUTCOME_TIMEOUT`). Networks: `models/current.json` (`policy`, `predictor`). Sets: `data/train/eval.json` (1,500 held-out fights), `data/bench/*.json`.

| file | role |
|---|---|
| `rl/model.py` | policy/value net (entity encoders, 2 message-passing rounds, pointer head over the dense action space) |
| `rl/heads.py` | outcome head: categorical over loss / win x end-HP bin (`NC`, `BIN` must match Rust: asserted) |
| `rl/fastsearch.py` | `FastSearch`: networks for the Rust state machine; CUDA graphs per padded batch, `torch.compile`, bf16, copy-stream uploads |
| `rl/solver.py` | `Solver`: batch solver |
| `rl/predictor.py` | fight-start outcome distribution for macro pricing |
| `rl/exit.py` | training (expert iteration) |
| `rl/engine.py` | `Engine`: live decisions and tables (with `rl/proposal.py`, `potions.py`, `pools.py`, `plans.py`) |
| `tools/gen_train.py` | A10 scenario sets (`--seed`, `--energy-prob`) |

## Search
- Each decision: candidates x determinized futures (`Combat::determinize`: pile orders below the known top cards and all 9 RNG streams resampled, visible state unchanged). Candidates: top-M by policy, or with `cover` every distinct legal action. A future plays the policy for `LEAF_TURNS` = 2 player turns, then the value head. Root plays the best mean q.
- `exact_turn`: when the searched values are blind, enumerate every line to the end of the turn (`ExactCfg`, `EXACT_TURN`), each line valued by the value head after the enemy turn; if any line crosses a held enemy death (`Combat::held_deaths`: Test Subject revives, Waterfall Giant, Stock / Infested / Surprise) or leaves one pending (`Combat::death_pending`), every leaf is instead played on by the policy's most likely moves to the `LEAF_TURNS` horizon; with exact on, every play-out (sampled too) continues while a death is pending, up to `SETTLE_TURNS` = 2 more turns, since the value head does not see the HP behind the death (E102). Transpositions merge on `state_key`: every live field, each RNG counter separately; two canonical forms (discard as a multiset unless clairvoyant: its order reaches play only through hidden-RNG input order or the order cards move to the hand; exhaust ordered (Eidolon autoplays in exhaust order); this turn's log as a multiset with play serials as groups); damage / attack / choice registers only under a prompt.
- Live `Engine.decide` = cover + exact turn; `Engine.solve` tables and `Solver` = top-M (`cover` optional).
- State machine: each root has its copies; the engine runs to the next network request on rayon; Python batches rows; `groups=2` alternates CPU sim / GPU eval. Results reproducible per job, independent of pool size and threads.
- Built-in: an option's in-turn play simulated once, futures branch at the first hidden-info step; futures share one rotated shuffle (disjoint next hands); the chosen line's prefix is reused next decision (rarely fires); a full selection auto-confirms.
- Worth: `worth=` per scenario: None = linear, or dict(u=[NC class worths]) combined in Rust with the outcome head (`Engine.worth_ok`). Win-only boss table: `proposal.win_only_worth`.
- A panic aborts only that fight; overflow -> `OUTCOME_OVERFLOW`.
- A bigger top-M budget wins no more (E8); cover adds the actions the prior ranks low (E27).

## API
- `Solver(ckpt=DEFAULT_CKPT, M=3, K=8, roots=None, groups=2, threads=None, cover=False)`; roots default 2048 CUDA / 256 CPU. `solve(scenarios, attempts=32, seed=0, groups=None, worth=None)` (`attempts` scalar or per scenario) -> per scenario win, win_se, hp_lost, hp_lost_se, hp_left_on_win, attempts, aborted, ends, ends_abs, wins, progress; same `groups` id = common random numbers across variants.
- `FastSearch(net, M=3, K=8, max_steps=300, roots=512, groups=2, threads=None, roll_net=None, amp=False, record=False, leaf_turns=None, clairvoyant=False, cover=False, futures=0, exact_turn=None, hp_cap=False, pot_cost=0.0, greedy_from=None, stolen_cost=0.0, gold_cost=0.0, maxhp_cost=0.0)`: `run(scenarios, job_scen, job_seed, starts=None, worth=None)` -> rows [scenario, outcome, hp_lost, hp_end, length, finished, end HP, potions-kept bits]; `decide(scenario, sim, seed=0, worth=None)` one decision on an aligned `sts2.Sim`, `decide_many(scenario, sim, seeds, worth=None)` batched rounds.
- `Engine(M=5, K=32, ckpt=None, cover=True, futures=0, exact_turn=True, hp_cap=True, pot_cost=POT_COST, pot_margin_se=POT_MARGIN_SE)`: `decide(scenario, sim, budget=1.0, seed=None, tol_hp=1.0, keep_potions=False, worth=None, rounds=None)` repeats rounds until budget or the leader's expected regret < `tol_hp` (min 4 rounds); held potions removed via `sim.without_potions`. `solve(scenarios, attempts=64, seed=None, groups=None, worth=None)` for tables (seeded per screen by `table_seed`); `play_on(scenario, starts, seeds, worth=None, record=False)`.
- Precision: 32 attempts per deck ~ +-5.3 win points.

## Line finders (`crates/sts2env/src/exact/`)
- Outcome vector `exact/objective.rs` `Outcome` (axes: `docs/plan.md` stage 1 step 6), `price` (same terms as `search.rs`), `dominates` (Pareto; death below every survive, Win / Timeout incomparable, saved relic state equal, HP and HP fraction); `Front` (weak-dominance set of `Point`s: vector, line, steps found; relic-blind view `no_relic_front`).
- Clairvoyant label lines: `finders.rs` (`find_at`, `find_hooked` with `Hook` = action filter (`potion_mask`) + win predicate (GeWin explores until one, then seeds NRPA with the best); `GeWin` = Go-Explore until a win, then NRPA seeded with it; `Ends.front` = every replayed terminal, non-dominated, with line and steps); bake-off `examples/finders.rs` (game seeding, `LINES=dir` writes won / not-won lines as oracle scripts); `label_run` / `label_set` (`LABEL` = GeWin; the label set = potions forbidden + free + direct, pooled); `examples/labels.rs` (forbidden / free / direct / subsets per (fight, seed), plan gate; `LINES=` sampled frontier lines); `tools/oracle_lines.sh DIR` replays those scripts in the oracle and diffs each trace with sts2diff.
- Net-free player (`exact/blind.rs`, plan stage 3): per decision, every reduced action scored on N states (blind: `sample` = canonical hidden-pile order then `determinize`, a function of the visible state; clairvoyant: the true state) by `LABEL` from its child at S / actions steps, priced against the fight's root (`Hook.root`); best mean, ties by enemy HP left. Blind at a replayed prompt (`engine/replay.rs`, Stratagem): first action, no search (the hidden state lives in the pre-action snapshot). Finders return at once from a terminal or dead-end start; `Enum::Reduced` drops picks that cannot reach `min` in increasing order. `examples/gap.rs`: blind vs clairvoyant replanning vs label set, three prices, fresh scenario seeds (`OUT=` per job, `DONE=` resume; keep `OUT` outside `LINES`: `oracle_lines.sh` deletes `*.jsonl` there).

## Performance invariants (a perf change keeps all)
- **Bit identity.** `bash tools/gate.sh` passes unchanged: `searchprof` and `envprof` checksums, cargo tests `sts2diff/regression`, `sts2sim/{observe,rng_golden,sync}`, `sts2env/lookahead_cache`. A deliberate behaviour change updates the checksum in the same commit. Net-side speedups are bitwise or switchable and adopted after a statistical equivalence check.
- **Look-ahead cache key exactness** (`crates/sts2sim/src/engine/monster.rs`): 8-way set-associative LRU per search root. Exact key = digest of every creature (machine state, powers, HP, block, presence) + turn position (`look_key_of`); relaxed key (enemy HP alive/dead, no block) only for projections that read no enemy starting HP/block (`Creature::pristine`, `look_dep`). Player state enters the key only via `LOOK_PLAYER_HOOKS`, `LOOK_READ_POWERS`, `LOOK_READ_RELICS`: any new read inside a projection must extend these or record a `look_dep`. Check: `STS2_LOOK_VERIFY=1` with `envprof`/`searchprof`, and `crates/sts2env/tests/lookahead_cache.rs`.
- **`Combat::clone_from` copies only live state** (`state.rs`): never read past `n_cards`/`len`; a new slot must be fully written.
- **Hook snapshots** (`dispatch.rs` `snapshot_into`): listener order stays the game's; never cache snapshots across state changes (a read-only pass may share one: `observe` builds `mod_snaps` once for every damage / block preview).
- Content registry tables are compile-time `const fn` matches.

## Where time goes
- Search (RTX 4070 Super): GPU-bound in the full-batch phase; the run's tail (batches < 1,800 rows) ~23%; engine advance hidden behind the GPU.
- Env step (7.9 us, 1 thread): look-ahead ~52%, hook snapshots ~15%. 5x32 search: ~57 snapshots per observation row; `Combat` clones ~30% of a projection.
- Profilers: `crates/sts2env/examples/searchprof.rs`, `envprof.rs`, `sampleprof.rs` (Windows); feature `obs_prof`.

