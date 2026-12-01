//! Plan stage 3: a net-free player by per-decision search. Each decision scores every reduced legal action on `n` states:
//! blind, determinizations of the visible state (`sample`); clairvoyant, copies of the true state (the same procedure with
//! the information added). An action's score on a state is the label finder's best priced value from its child at
//! `s / actions` steps (or the child's end); the player takes the best mean score, ties broken by fewest enemy HP left
//! (mean of each search's closest non-win end), then enumeration order. Blind play this way is a lower bound on blind
//! play (strategy fusion).
use sts2sim::engine::ActionBuf;
use sts2sim::{Action, Combat};

use super::brute::{actions, Enum};
use super::finders::{find_hooked, Hook, LABEL};
use super::objective::{end_of, Outcome, Price, Root};

#[derive(Clone, Copy, Debug, Default)]
pub struct Pimc {
    /// States per decision.
    pub n: usize,
    /// Finder steps per state, split over the legal actions.
    pub s: u64,
    pub blind: bool,
    /// Stop sampling (after `EARLY_MIN` states) once every action has the same values on every state so far, or the leader's
    /// paired margin over each other action exceeds `EARLY_Z` standard errors.
    pub early: bool,
    /// `play`: after a search, play on the chosen action's per-state best lines without searching while every line agrees on
    /// the next action and the real step drew nothing hidden (no card drawn, no RNG stream advanced, not the turn end).
    pub commit: bool,
}

const EARLY_MIN: usize = 4;
const EARLY_Z: f64 = 3.0;

/// `cx` with its hidden state (pile orders below the known top cards, every RNG stream) drawn from `seed` as a function
/// of the visible state only: hidden piles go to card-index order before `determinize` shuffles them.
pub fn sample(cx: &Combat, seed: u64) -> Combat {
    let mut c = cx.clone();
    let (k, set) = (c.known_top(), c.known_top_set());
    if set > 1 {
        c.player.draw.as_mut_slice()[..set].sort_unstable();
    }
    c.player.draw.as_mut_slice()[k..].sort_unstable();
    c.player.discard.as_mut_slice().sort_unstable();
    c.player.exhaust.as_mut_slice().sort_unstable();
    assert!(c.determinize(seed), "replay state");
    c
}

fn mix(h: u64, x: u64) -> u64 {
    (h ^ x).wrapping_mul(0x9E37_79B9_7F4A_7C15).rotate_left(29)
}

#[derive(Clone, Debug, Default)]
pub struct Decision {
    pub action: Option<Action>,
    pub legal: usize,
    /// The best mean value is shared (the enemy-HP tie-break decides).
    pub tie: bool,
    /// Blind at a replayed prompt: no search (see `decide`).
    pub replayed: bool,
    pub steps: u64,
    /// States searched.
    pub samples: usize,
    /// With `commit`: the chosen action's best line on each state, from its child.
    pub plans: Vec<Vec<Action>>,
}

/// One decision at `cx`: `allow` filters actions (as the finders' hook), `root` is the fight's start, `seed` picks the
/// samples and finder seeds (never read from `cx`).
pub fn decide(cx: &Combat, root: Root, p: &Price, allow: Option<&dyn Fn(&Combat, Action) -> bool>, cfg: Pimc, seed: u64) -> Decision {
    let mut buf = ActionBuf::new();
    let mut legal = |c: &Combat| {
        let mut a = actions(c, Enum::Reduced, &mut buf);
        if let Some(f) = allow {
            a.retain(|&b| f(c, b));
        }
        a
    };
    let acts = legal(cx);
    let k = acts.len();
    if k <= 1 {
        return Decision { action: acts.first().copied(), legal: k, ..Decision::default() };
    }
    // A replayed prompt (`engine/replay.rs`) holds its hidden state in the pre-action snapshot, which cannot be resampled
    // without changing what is shown: the blind player takes the first action (a visible-only rule).
    if cfg.blind && cx.replay.is_some() {
        return Decision { action: Some(acts[0]), legal: k, replayed: true, ..Decision::default() };
    }
    let budget = (cfg.s / k as u64).max(1);
    let hook = Hook { allow, root: Some(root), ..Hook::default() };
    let (mut val, mut left) = (vec![0f64; k], vec![0f64; k]);
    let mut per: Vec<Vec<f64>> = vec![Vec::new(); k];
    let mut lines: Vec<Vec<Vec<Action>>> = vec![Vec::new(); k];
    let mut steps = 0;
    let mut samples = 0;
    for i in 0..cfg.n {
        let si = mix(seed, i as u64);
        let st = if cfg.blind { sample(cx, si) } else { cx.clone() };
        if cfg.blind {
            assert_eq!(legal(&st), acts, "a determinization changed the legal actions");
        }
        for (j, &a) in acts.iter().enumerate() {
            let mut c = st.clone();
            assert!(c.step(a), "legal action refused");
            let enemy_hp = |c: &Combat| c.enemies.iter().map(|&m| c.cr(m).hp.max(0)).sum::<i32>();
            let (v, l, line) = match end_of(&c, p) {
                Some(e) => (Outcome::of(&c, &root, e).price(p), enemy_hp(&c), Vec::new()),
                // a pick no ascending completion can finish (the same selection is reachable in order): below every end, never chosen
                None if legal(&c).is_empty() => (f32::NEG_INFINITY, i32::MAX / 2, Vec::new()),
                None => {
                    let (mut f, ends) = find_hooked(&c, LABEL, p, &[budget], mix(si, 1), hook);
                    steps += budget;
                    (f[0].value, ends.closest.map_or(0, |x| x.0), std::mem::take(&mut f[0].line))
                }
            };
            val[j] += v as f64;
            left[j] += l as f64;
            per[j].push(v as f64);
            if cfg.commit {
                lines[j].push(line);
            }
        }
        samples += 1;
        if cfg.early && samples >= EARLY_MIN && settled(&per) {
            break;
        }
    }
    let top = val.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let tied: Vec<usize> = (0..k).filter(|&j| val[j] == top).collect();
    let j = *tied.iter().min_by(|&&a, &&b| left[a].total_cmp(&left[b])).unwrap();
    Decision { action: Some(acts[j]), legal: k, tie: tied.len() > 1, replayed: false, steps, samples, plans: std::mem::take(&mut lines[j]) }
}

// Every action ties on every state so far, or the leader's paired margin over each other action is > `EARLY_Z` se.
fn settled(per: &[Vec<f64>]) -> bool {
    if per.iter().all(|v| v == &per[0]) {
        return true;
    }
    let n = per[0].len() as f64;
    let mean = |v: &[f64]| v.iter().sum::<f64>() / n;
    let lead = (0..per.len()).max_by(|&a, &b| mean(&per[a]).total_cmp(&mean(&per[b]))).unwrap();
    (0..per.len()).filter(|&j| j != lead).all(|j| {
        let d: Vec<f64> = per[lead].iter().zip(&per[j]).map(|(a, b)| a - b).collect();
        let m = mean(&d);
        if !m.is_finite() {
            return m > 0.0;
        }
        let var = d.iter().map(|x| (x - m).powi(2)).sum::<f64>() / (n - 1.0);
        m > EARLY_Z * (var / n).sqrt()
    })
}

// What a real step can reveal beyond the action itself: cards drawn (pile sizes) and RNG use.
fn reveal(c: &Combat) -> (usize, i32, [i32; 9]) {
    let r = &c.rng;
    let k = [r.shuffle, r.combat_card_generation, r.combat_potion_generation, r.combat_card_selection, r.combat_energy_costs, r.combat_targets, r.monster_ai, r.niche, r.combat_orbs].map(|x| x.counter);
    (c.player.draw.len(), c.player.turn_number, k)
}

#[derive(Clone, Debug, Default)]
pub struct Played {
    pub line: Vec<Action>,
    pub out: Outcome,
    /// Decisions with >= 2 legal actions, those settled by the tie-break, blind ones at a replayed prompt, finder steps.
    pub decisions: u32,
    pub ties: u32,
    pub replayed: u32,
    pub steps: u64,
    /// Actions played from a committed plan (no search).
    pub committed: u32,
}

/// Plays the fight from its start `cx` by `decide` at every decision; the end vector is against `cx`.
pub fn play(cx: &Combat, p: &Price, allow: Option<&dyn Fn(&Combat, Action) -> bool>, cfg: Pimc, seed: u64) -> Played {
    const MAX_LINE: usize = 4000;
    let root = Root::of(cx);
    let mut c = cx.clone();
    let mut o = Played::default();
    // committed plans (one per searched state) and the position of their next action
    let (mut plans, mut pos): (Vec<Vec<Action>>, usize) = (Vec::new(), 0);
    let mut buf = ActionBuf::new();
    while end_of(&c, p).is_none() && o.line.len() < MAX_LINE {
        let next = plans.first().and_then(|l| l.get(pos).copied());
        // a replayed prompt is the blind rule's (`decide`)
        let agreed = next.filter(|a| c.replay.is_none() && plans.iter().all(|l| l.get(pos) == Some(a)) && {
            let mut acts = actions(&c, Enum::Reduced, &mut buf);
            if let Some(f) = allow {
                acts.retain(|&b| f(&c, b));
            }
            acts.contains(a)
        });
        let a = match agreed {
            Some(a) => {
                o.committed += 1;
                pos += 1;
                a
            }
            None => {
                let d = decide(&c, root, p, allow, cfg, mix(seed, o.line.len() as u64));
                let Some(a) = d.action else { break };
                o.decisions += (d.legal > 1) as u32;
                o.ties += d.tie as u32;
                o.replayed += d.replayed as u32;
                o.steps += d.steps;
                (plans, pos) = (d.plans, 0);
                a
            }
        };
        let before = reveal(&c);
        assert!(c.step(a), "legal action refused");
        o.line.push(a);
        if a == Action::EndTurn || reveal(&c) != before {
            plans.clear();
        }
    }
    o.out = end_of(&c, p).map_or(Outcome::default(), |e| Outcome::of(&c, &root, e));
    o
}
