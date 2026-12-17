# STS2 combat solver
@SPEC.md

Scope: Slay the Spire 2 combat (micro) at A10 first, then macro on top of v1 combat + predictor to close the real-deck loop. Rust simulator verified against the real game's code, batched search, and a blind combat network trained via blind RL / expert iteration (exact/PIMC finders for bounds and hard-tail diagnostics). Retired macro code: git tag `pre-strip-v114`.

- Plan and live state: `docs/plan.md`. Evidence: `docs/research/evidence.md`. Simulator: `docs/simulator.md`. Solver: `docs/solver.md`. Game bugs for the developer: `docs/game-bugs.md`.
- Accuracy gate for any simulator/search/env change: `bash tools/gate.sh` (cargo profile `fast`). A deliberate behaviour change updates its checksum in the same commit, with the cause stated.
- Fuzz against the oracle after content or engine changes: `tools/fuzz_gen_mix.py` (set `STS2DIFF` to an absolute path of a copied `sts2diff` binary; never rebuild it mid-round).
- Docs are written for AI readers: minimal tokens, current state only; history is git.
- Never commit game binaries or `decomp/`. No git worktrees in this repo (their removal deleted `decomp/` through a junction once).
- Burn-off procedure: skill `burn-off`.
