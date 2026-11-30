# Spec
- Goal: near-optimal Slay the Spire 2 combat at Ascension 10, every character: a blind combat player and a fast fight-outcome model good enough to carry expert-level runs (~90%+) once macro returns on top of it.
- Player: the simulator, search and networks. Scripted policies are instruments, not the player.
- Fair play: the player uses only what a human sees: the screen, public game knowledge (game code, pools, move patterns, odds) and what the fight has revealed. The random state and everything derived from it but not yet shown is hidden. A clairvoyant solver may read it only to make labels and benchmarks. Learned components are judged on seeds disjoint from their training seeds.
- Currency: a fight's outcome distribution (death, HP, potions and other resources), priced by a macro price vector; P(win the run) once macro returns.
- Self-improvement: models and tools change only on evidence through gates.
- Claims: say exactly what was measured; solver results are lower bounds, not verdicts; clairvoyant results are upper bounds on blind play; no blanket bans.
- Records: current state only in files (`docs/plan.md` = plan and operations, `docs/research/evidence.md` = evidence, `docs/game-bugs.md` = game bugs for its developer); history in git.
- Code: one branch, lowest practical entropy, written for AI readers, comments only for silent-correctness invariants, Rust where it pays. Game binaries are never committed or published.
- Autonomy: the agent drives the plan; the user steers.
