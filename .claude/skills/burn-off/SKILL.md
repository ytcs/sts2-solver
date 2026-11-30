---
name: burn-off
description: Repo burn-off procedure. Behaviour-preserving purge of everything not load-bearing, to minimise codebase entropy and token spend. Use when the user asks for a burn-off, or after a batch of plan stages lands.
---

# burn-off

Goal: lowest practical entropy. Keep only what is load-bearing; performance and output accuracy must not change.

## Preconditions
- All subagents and running jobs are finished. Plan nothing before that.
- Consolidate every branch into `master`; delete merged branches (local and remote).
- `bash tools/gate.sh` passes on master. That is the baseline.

## Manifest (read-only, before any change)
- Classify every tracked file as KEEP / GATE / COMPRESS / DELETE / UNCERTAIN, from its references (imports incl. in-function ones, executed scripts, data reads, CLAUDE.md, Cargo, the csproj, models/current.json) and from the plan's target layout.
- Load-bearing:
  - simulator, search, bindings, the oracle and what it compiles;
  - the training and collection pipeline (`rl/`, the pool / round / bench tools, pod scripts);
  - code for in-progress or planned studies;
  - data the kept code reads;
  - the plan, the evidence record, the game-bug tracker;
  - the gate.
- Also list: dead code in kept files (file:line), docs that break if a module goes, Python->Rust candidates, and every ignored / untracked file under a directory to delete (`git status --ignored`): delete only with `git rm`.
- Send the user one message: the counts, the UNCERTAIN questions, a recommended answer for each. Wait for the reply.

## Phases (one commit and push each; gate after each)
1. Delete files that need no code change. Then build, import-smoke every kept module, run the gate, rebuild the oracle and fuzz ~1,000 fights.
2. Simplify code: dead functions, flags and branches; the features the user ablated; fold one-use helpers. No numeric changes, no Python->Rust ports.
3. Compress docs and skills to a current-state snapshot (details below). Keep every name and string the code checks.
4. Comments: extremely scarce; code is self-documenting; the readers are AI. Keep one terse line only for a non-obvious invariant whose violation would silently break correctness (SAFETY, the information contract, cache-key exactness, ordering requirements). Prefer renaming.
5. Last: delete tests outside the gate. The user's active work stays untouched.

## Docs and skills style
- Skills: terse imperative rules, each with its tag ([code]/[sim]/[expert]/[hyp] plus test) and number. No why unless the why is a rule. No history, no examples from play. Aim for about a third of the size.
- Plan: one file, current state, each stage as goal / status / gate.
- Evidence: each E# in 1-3 lines, finding plus numbers.
- No reference may point at a deleted file, command or option (grep for each).

## Parallelism
- One manifest agent (read-only).
- Then the phases in this checkout, in order (no git worktrees: removing one deleted `decomp/` through a junction). Delegate only read-only checks.

## After
- Performance pass on a quiet GPU: profile, then port to Rust only what is hot. It must stay bit-identical under the gate, or show statistical equivalence for numerics changes.
- Then resume the studies.
