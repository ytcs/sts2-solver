# STS2 game-code bugs

Found while porting the game bit-exactly (v0.111.0; not re-checked on v0.113.1). Not fixable from our side; the simulator guards against each.

## 1. Soft-lock: Pillage + Hellraiser + Velvet Choker
**Effect:** the game hangs mid-turn; the fight never ends.
**Reproduce:** Ironclad, Velvet Choker, Hellraiser in play, Pillage in hand; draw + discard hold only Strike-tagged cards; play 6 cards, then Pillage (or let its auto-played Strikes reach 6).
**Loop:** Pillage draws a Strike -> Hellraiser auto-plays it -> Choker refuses the 7th play -> `CardCmd.AutoPlay` discards it unplayed -> Pillage drew an Attack, draws again -> empty draw pile reshuffles the same Strike -> repeat.
**Cause:** `Pillage.OnPlay` loops `do { Draw } while (drawn is Attack && hand < MaxCardsInHand)` and a refused auto-play never fills the hand; `VelvetChoker` refuses at 6 plays and counts auto-plays; `CardPileCmd.ShuffleIfNecessary` has no per-draw limit; `HellraiserPower._infiniteAutoPlayCap = 9` applies only vs infinite-HP enemies.
**Fix:** stop the loop when a drawn card leaves the hand unplayed, or cap draws per play.
**Simulator:** `engine/budget.rs` cuts the step (`ov::LOOP`) and scores it as a loss (evidence E6). Observed in a training fight vs KNIGHTS_ELITE.

## 2. Random move roll can throw (float rounding)
**Effect:** exception in an enemy's move roll, ~1 in millions.
**Cause:** `RandomBranchState.GetNextState`: `max = States.Sum(weights)` (double accumulate, cast to float), `num = rng.NextFloat(max)`, then subtract each weight in float and return at `num <= 0f`; a tiny positive remainder falls through to `throw new InvalidOperationException("No valid state found ...")`.
**Reproduce:** any `RandomBranchState` with non-integer or several weights when the draw lands just below the total.
**Fix:** return the last positive-weight branch after the loop, or walk in double.
**Simulator:** returns the last positive-weight branch (`crates/sts2sim/src/engine/monster.rs`).

## 3. Turn loop dies: Entropy transforms while the combat is ending
**Effect:** `Log.Error` "turn loop died while its combat is in progress"; the fight is stuck until the room is restarted. Seen on v0.114.0 (still present on v0.115.0).
**Reproduce (verified in the oracle):** Defect, Entropy 2+ and Smokestack active, the last enemy at <= Smokestack's damage with no block, a Status in hand at turn start. At Entropy's prompt pick the Status first, then any card: the Status transforms into a Status, `AfterCardGeneratedForCombat` fires Smokestack, the enemy dies, and the second `TransformToRandom` throws. Status second: no crash. Fuzz scenario: Defect vs TEST_SUBJECT_BOSS, round 20 (`tools/fuzz_gen_mix.py --seed w2act2 --act 2 --fool-w 40`, scenario 2987).
**Cause:** `CardCmd.Transform(IEnumerable<CardTransformation>, ...)` returns an empty array when `CombatManager.IsEnding`; `TransformToRandom` calls `.First()` on it and throws `InvalidOperationException`.
**Fix:** `FirstOrDefault()` in `TransformToRandom` (callers already handle a missing result), or stop Entropy's loop once the combat is ending.
**Simulator:** an Entropy transform while ending trips the loop guard: scored as a loss, like 1.

## 4. Gold share counts monster types, not creatures (latent)
**Effect:** a monster room's gold reward after an escape is scaled by `1 - escaped creatures / distinct monster types spawned`; the doc comment says "fraction of spawned enemies that were defeated". Two of one type with one escaping pays 0; one escapee among three creatures of two types pays 1/2 instead of 2/3. No v0.115.0 encounter hits it (escapers: Thieving Hopper alone; Fat Gremlin under the Gremlin Merc override; Battleworn Dummy is an event).
**Cause:** `EncounterModel.OnCreatureSpawned` adds `creature.Monster.CanonicalInstance` once per model (`SpawnedEnemies`), `CalculateGoldProportion` divides `CombatState.EscapedCreatures.Count` by it.
**Fix:** count spawned creatures.
**Simulator:** ported as the game does (`Combat::gold_share`).
