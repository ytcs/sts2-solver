//! Line finders under a sim-step budget. A finder's value is realised by its line replayed from the root through the sim, so
//! it is a lower bound. Every finder uses the reduced enumeration.
use std::collections::HashMap;
use sts2sim::engine::ActionBuf;
use sts2sim::hooks::Kind;
use sts2sim::rng::Rng;
use sts2sim::state::{DecisionSource, Stage, PLAYER};
use sts2sim::types::Outcome as Res;
use sts2sim::{Action, Combat};

use super::brute::{actions, Enum};
use super::objective::{end_of, End, Front, Outcome, Price, Root};

const MAX_LINE: usize = 4000;
// Memory cap: an archived cell holds a full `Combat` (~26 KB).
const MAX_CELLS: usize = 4096;

#[derive(Clone, Copy, Debug)]
pub enum Finder {
    Random,
    /// Nested rollout policy adaptation: level, iterations per level.
    Nrpa { level: u32, iters: u32 },
    /// Go-Explore: random steps per exploration from a selected cell.
    GoExplore { explore: u32 },
    /// Go-Explore on half the budget, then NRPA restarts that each start with Go-Explore's best line as the incumbent their
    /// policy adapts toward.
    GeNrpa { explore: u32, level: u32, iters: u32 },
    /// Go-Explore until a win is on offer, then NRPA restarts seeded with the incumbent for the rest of the budget (unwon:
    /// Go-Explore throughout). The switch does not depend on the budget, so marks read it exactly.
    GeWin { explore: u32, level: u32, iters: u32 },
}

#[derive(Clone, Debug)]
pub struct Found {
    /// `price.loss` when no line reached the end.
    pub value: f32,
    pub line: Vec<Action>,
    pub steps: u64,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum EndKind {
    Win,
    Death,
    /// The game's own time-out (`ran_out_of_time`).
    Timeout,
    TurnCap,
    Loop,
    Missing,
    Overflow,
}

/// `end_of`'s verdict with the loss and abort causes told apart.
pub fn end_kind(cx: &Combat, p: &Price) -> Option<EndKind> {
    end_of(cx, p)?;
    Some(if cx.missing.is_some() {
        EndKind::Missing
    } else if crate::looped(cx) {
        EndKind::Loop
    } else if cx.overflow != 0 {
        EndKind::Overflow
    } else if cx.stage == Stage::Over {
        match (cx.outcome == Res::Victory, cx.ran_out_of_time) {
            (_, true) => EndKind::Timeout,
            (true, false) => EndKind::Win,
            (false, false) => EndKind::Death,
        }
    } else {
        EndKind::TurnCap
    })
}

/// Terminal states a search offered, by kind.
#[derive(Clone, Debug, Default)]
pub struct Ends {
    /// Indexed by `EndKind as usize`.
    pub n: [u64; 7],
    pub missing: Option<(Kind, u16)>,
    /// Fewest enemy HP left at a non-win end, with its turn.
    pub closest: Option<(i32, i32)>,
    pub closest_line: Vec<Action>,
    /// Every terminal it offered, non-dominated (lines from the root, steps when found).
    pub front: Front,
    /// `front` as it stood at each mark.
    pub fronts: Vec<Front>,
}

fn plain_win(o: &Outcome) -> bool {
    o.end == End::Win
}

/// Plan stage 1 step 6 hook: which actions a line may take, and which terminal outcomes count as a win (GeWin explores
/// until one, then seeds NRPA with the best of them).
#[derive(Clone, Copy)]
pub struct Hook<'a> {
    /// `None`: every reduced action.
    pub allow: Option<&'a dyn Fn(&Combat, Action) -> bool>,
    pub win: &'a dyn Fn(&Outcome) -> bool,
    /// The fight's root the end vector is measured against (`None`: the start state). A search from mid-fight passes the
    /// fight's, or potions spent before it are free.
    pub root: Option<Root>,
    /// Stop once a line satisfying `win` exists and the best value has not risen for this many steps (0: run the budget).
    pub stall: u64,
}

impl Default for Hook<'_> {
    fn default() -> Self {
        Hook { allow: None, win: &plain_win, root: None, stall: 0 }
    }
}

/// `Hook::stall` for `label_run` (0: off).
pub static LABEL_STALL: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// Potion-slot bit of `potion_mask` for potions gained in the fight (not in their root slot).
pub const GAINED: u16 = 1 << 15;

/// An `allow` that lets a line use or discard root potion `k` only with bit `k` of `mask`, a gained potion only with `GAINED`.
pub fn potion_mask(root: Root, mask: u16) -> impl Fn(&Combat, Action) -> bool {
    move |c, a| match a {
        Action::UsePotion { slot, .. } | Action::DiscardPotion { slot } => {
            let k = slot as usize;
            mask & if c.player.potions[k].is_some_and(|p| p.id == root.pots[k]) { 1 << k } else { GAINED } != 0
        }
        _ => true,
    }
}

struct Ctx<'a> {
    p: &'a Price,
    hook: Hook<'a>,
    root: Root,
    steps: u64,
    budget: u64,
    best: f32,
    // Step count when `best` last rose.
    rose: u64,
    line: Vec<Action>,
    buf: ActionBuf,
    // Best line satisfying `hook.win`.
    won: Option<(f32, Vec<Action>)>,
    rng: Rng,
    // Spare states: a `Combat` (~26 KB) is past the Windows low-fragmentation heap, so fresh boxes serialise threads on the heap lock.
    pool: Vec<Box<Combat>>,
    marks: &'a [u64],
    snaps: Vec<Found>,
    ends: Ends,
}

type Trace = Vec<(usize, Vec<u64>)>;
type Best = (f32, Vec<Action>, Trace);

fn none() -> Best {
    (f32::NEG_INFINITY, Vec::new(), Vec::new())
}

impl Ctx<'_> {
    fn finish(mut self) -> (Vec<Found>, Ends) {
        while self.snaps.len() < self.marks.len() {
            let s = self.snap();
            self.snaps.push(s);
            self.ends.fronts.push(self.ends.front.clone());
        }
        (self.snaps, self.ends)
    }
    fn out(&self) -> bool {
        self.steps >= self.budget || (self.hook.stall > 0 && self.won.is_some() && self.steps - self.rose >= self.hook.stall)
    }
    fn snap(&self) -> Found {
        let value = if self.best == f32::NEG_INFINITY { self.p.loss } else { self.best };
        Found { value, line: self.line.clone(), steps: self.steps }
    }
    fn step(&mut self, c: &mut Combat, a: Action) -> bool {
        // A run with budget m stops before step m + 1, so the incumbent here is exactly what it returns.
        while self.marks.get(self.snaps.len()) == Some(&self.steps) {
            let s = self.snap();
            self.snaps.push(s);
            self.ends.fronts.push(self.ends.front.clone());
        }
        self.steps += 1;
        c.step(a)
    }
    fn acts(&mut self, c: &Combat) -> Vec<Action> {
        let mut a = actions(c, Enum::Reduced, &mut self.buf);
        if let Some(f) = self.hook.allow {
            a.retain(|&b| f(c, b));
        }
        a
    }
    fn take(&mut self, src: &Combat) -> Box<Combat> {
        match self.pool.pop() {
            Some(mut b) => {
                (*b).clone_from(src);
                b
            }
            None => Box::new(src.clone()),
        }
    }
    fn give(&mut self, b: Box<Combat>) {
        if self.pool.len() < MAX_CELLS + 256 {
            self.pool.push(b);
        }
    }
    fn pick(&mut self, n: usize) -> usize {
        self.rng.next_int(n as i32) as usize
    }
    /// Terminal value of `c`, offering its line.
    fn end(&mut self, c: &Combat, line: &[Action]) -> Option<f32> {
        let e = end_of(c, self.p)?;
        let k = end_kind(c, self.p).expect("terminal");
        self.ends.n[k as usize] += 1;
        if k == EndKind::Missing && self.ends.missing.is_none() {
            self.ends.missing = c.missing;
        }
        if k != EndKind::Win {
            let left = (c.enemies.iter().map(|&m| c.cr(m).hp.max(0)).sum::<i32>(), c.player.turn_number);
            if self.ends.closest.is_none_or(|b| left.0 < b.0) {
                self.ends.closest = Some(left);
                self.ends.closest_line = line.to_vec();
            }
        }
        let o = Outcome::of(c, &self.root, e);
        let v = o.price(self.p);
        self.ends.front.insert(&o, line, self.steps, self.p);
        if (self.hook.win)(&o) && self.won.as_ref().is_none_or(|w| v > w.0) {
            self.won = Some((v, line.to_vec()));
        }
        if v > self.best {
            self.best = v;
            self.rose = self.steps;
            self.line = line.to_vec();
        }
        Some(v)
    }
    /// Uniform random play-out; an unfinished one (budget, dead end) is worth a loss and offers nothing.
    fn playout(&mut self, mut c: Box<Combat>, line: &mut Vec<Action>) -> f32 {
        let v = loop {
            if let Some(v) = self.end(&c, line) {
                break v;
            }
            let acts = self.acts(&c);
            if acts.is_empty() || self.out() || line.len() > MAX_LINE {
                break self.p.loss;
            }
            let a = acts[self.pick(acts.len())];
            line.push(a);
            if !self.step(&mut c, a) {
                break self.p.loss;
            }
        };
        self.give(c);
        v
    }
}

// Boxes outlive a find: fresh 26 KB allocations serialise threads on the Windows heap.
thread_local! {
    static POOL: std::cell::Cell<Vec<Box<Combat>>> = const { std::cell::Cell::new(Vec::new()) };
}

/// Best line from `cx` within `budget` sim steps.
pub fn find(cx: &Combat, f: Finder, p: &Price, budget: u64, seed: u64) -> Found {
    find_at(cx, f, p, &[budget], seed).0.pop().expect("one mark")
}

/// One run to the last of the increasing `marks`, returning what a run with each mark as its budget returns (identical
/// trajectories up to the mark), and the terminal states it offered. `GeNrpa` splits the last mark, so it takes one mark.
pub fn find_at(cx: &Combat, f: Finder, p: &Price, marks: &[u64], seed: u64) -> (Vec<Found>, Ends) {
    find_hooked(cx, f, p, marks, seed, Hook::default())
}

/// `find_at` under `hook`.
pub fn find_hooked(cx: &Combat, f: Finder, p: &Price, marks: &[u64], seed: u64, hook: Hook) -> (Vec<Found>, Ends) {
    assert!(marks.windows(2).all(|w| w[0] < w[1]) && !(matches!(f, Finder::GeNrpa { .. }) && marks.len() != 1));
    let budget = *marks.last().expect("a mark");
    let mut x = Ctx {
        p,
        hook,
        root: hook.root.unwrap_or_else(|| Root::of(cx)),
        steps: 0,
        budget,
        best: f32::NEG_INFINITY,
        rose: 0,
        line: Vec::new(),
        buf: ActionBuf::new(),
        won: None,
        rng: Rng::new(seed),
        pool: POOL.take(),
        marks,
        snaps: Vec::new(),
        ends: Ends::default(),
    };
    // A terminal or dead-end start (e.g. a pick no ascending completion can finish) offers no step: every finder would spin.
    if end_of(cx, p).is_some() || x.acts(cx).is_empty() {
        x.end(cx, &[]);
        POOL.set(std::mem::take(&mut x.pool));
        return x.finish();
    }
    match f {
        Finder::Random => {
            while !x.out() {
                let c = x.take(cx);
                x.playout(c, &mut Vec::new());
            }
        }
        Finder::Nrpa { level, iters } => {
            while !x.out() {
                nrpa(&mut x, cx, level, iters, HashMap::new(), none());
            }
        }
        Finder::GoExplore { explore } => go_explore(&mut x, cx, explore, false),
        Finder::GeWin { explore, level, iters } => {
            go_explore(&mut x, cx, explore, true);
            seeded_nrpa(&mut x, cx, level, iters);
        }
        Finder::GeNrpa { explore, level, iters } => {
            x.budget = budget / 2;
            go_explore(&mut x, cx, explore, false);
            x.budget = budget;
            seeded_nrpa(&mut x, cx, level, iters);
        }
    }
    POOL.set(std::mem::take(&mut x.pool));
    x.finish()
}

fn mix(h: u64, x: u64) -> u64 {
    (h ^ x).wrapping_mul(0x9E37_79B9_7F4A_7C15).rotate_left(29)
}

// Transferable move features of `acts`: what is played, not where it sits.
fn features(c: &Combat, acts: &[Action]) -> Vec<u64> {
    let view = c.decision.as_ref().filter(|_| acts.iter().any(|a| matches!(a, Action::Pick { .. }))).map(|d| c.decision_view(d));
    acts.iter().map(|&a| feature(c, a, view.as_ref())).collect()
}

fn feature(c: &Combat, a: Action, view: Option<&sts2sim::util::ArrayVec<u8, { sts2sim::state::MAX_CARDS }>>) -> u64 {
    let turn = c.player.turn_number.min(6) as u64;
    let slot = |t: u8| c.enemies.iter().position(|&e| e == t).map_or(0xFF, |i| i as u64);
    match a {
        Action::PlayCard { hand_pos, target } => {
            let k = &c.cards[c.player.hand[hand_pos as usize] as usize];
            mix(mix(mix(1, k.id as u64 | (k.upgrade as u64) << 16), slot(target)), turn)
        }
        Action::UsePotion { slot: s, target } => mix(mix(2, c.player.potions[s as usize].map_or(0, |p| p.id as u64)), slot(target)),
        Action::DiscardPotion { slot: s } => mix(3, c.player.potions[s as usize].map_or(0, |p| p.id as u64)),
        Action::Pick { idx } => {
            let d = c.decision.as_ref().expect("a pick has a decision");
            let cand = view.expect("a pick has a view").get(idx as usize).map_or(0, |i| d.cands[i as usize]);
            let what = if d.source == DecisionSource::Options { cand as u64 } else { c.cards[cand as usize].id as u64 | (c.cards[cand as usize].upgrade as u64) << 16 };
            mix(mix(4, d.purpose as u64), what)
        }
        Action::Confirm => mix(5, c.decision.as_ref().map_or(0, |d| d.purpose as u64)),
        Action::EndTurn => mix(6, turn),
    }
}

fn policy_playout(x: &mut Ctx, cx: &Combat, pol: &HashMap<u64, f32>) -> (f32, Vec<Action>, Trace) {
    let mut c = x.take(cx);
    let (mut line, mut trace) = (Vec::new(), Vec::new());
    let v = loop {
        if let Some(v) = x.end(&c, &line) {
            break v;
        }
        let acts = x.acts(&c);
        if acts.is_empty() || x.out() || line.len() > MAX_LINE {
            break x.p.loss;
        }
        let fs = features(&c, &acts);
        let ws: Vec<f32> = fs.iter().map(|f| pol.get(f).copied().unwrap_or(0.0).exp()).collect();
        let mut u = x.rng.next_float() * ws.iter().sum::<f32>();
        let mut i = 0;
        while i + 1 < ws.len() && u >= ws[i] {
            u -= ws[i];
            i += 1;
        }
        line.push(acts[i]);
        trace.push((i, fs));
        if !x.step(&mut c, acts[i]) {
            break x.p.loss;
        }
    };
    x.give(c);
    (v, line, trace)
}

fn adapt(pol: &mut HashMap<u64, f32>, trace: &Trace) {
    const ALPHA: f32 = 1.0;
    // Weights read the policy before this update; the updates apply in trace order (no clone: a large map is a heap-lock
    // allocation per play-out on Windows).
    let mut ops: Vec<(u64, f32)> = Vec::new();
    for (i, fs) in trace {
        let ws: Vec<f32> = fs.iter().map(|f| pol.get(f).copied().unwrap_or(0.0).exp()).collect();
        let z: f32 = ws.iter().sum();
        ops.push((fs[*i], ALPHA));
        ops.extend(fs.iter().zip(ws).map(|(f, w)| (*f, -(ALPHA * w / z))));
    }
    for (f, d) in ops {
        *pol.entry(f).or_insert(0.0) += d;
    }
}

// The policy features of `line` replayed from `cx` (steps counted); stops where the line leaves the reduced enumeration.
fn trace_of(x: &mut Ctx, cx: &Combat, line: &[Action]) -> Trace {
    let mut c = x.take(cx);
    let mut trace = Vec::new();
    for &a in line {
        let acts = x.acts(&c);
        let Some(i) = acts.iter().position(|&b| b == a) else { break };
        trace.push((i, features(&c, &acts)));
        if !x.step(&mut c, a) {
            break;
        }
    }
    x.give(c);
    trace
}

// NRPA restarts for the rest of the budget, each starting with the best win (else the incumbent).
fn seeded_nrpa(x: &mut Ctx, cx: &Combat, level: u32, iters: u32) {
    if x.out() {
        return;
    }
    let (v, line) = x.won.clone().unwrap_or_else(|| (x.best, x.line.clone()));
    let inc = (v, line.clone(), trace_of(x, cx, &line));
    while !x.out() {
        nrpa(x, cx, level, iters, HashMap::new(), inc.clone());
    }
}

/// `best` is the incumbent the policy adapts toward until a play-out matches it.
fn nrpa(x: &mut Ctx, cx: &Combat, level: u32, iters: u32, mut pol: HashMap<u64, f32>, mut best: Best) -> Best {
    if level == 0 {
        return policy_playout(x, cx, &pol);
    }
    for _ in 0..iters {
        if x.out() {
            break;
        }
        let r = if level == 1 { policy_playout(x, cx, &pol) } else { nrpa(x, cx, level - 1, iters, pol.clone(), none()) };
        if r.0 >= best.0 {
            best = r;
        }
        adapt(&mut pol, &best.2);
    }
    best
}

fn cell(c: &Combat) -> u64 {
    let mut h = mix(c.player.turn_number as u64, (c.cr(PLAYER).hp / 4) as u64);
    for &e in c.enemies.iter() {
        h = mix(h, (c.cr(e).hp.max(0) / 8) as u64);
    }
    mix(mix(h, c.player.energy as u64 | (c.player.hand.len() as u64) << 8), c.decision.is_some() as u64)
}

fn progress(c: &Combat) -> i32 {
    c.cr(PLAYER).hp * 1000 - c.enemies.iter().map(|&e| c.cr(e).hp.max(0)).sum::<i32>()
}

struct Cell {
    cx: Box<Combat>,
    line: Vec<Action>,
    visits: u32,
    score: i32,
}

/// Stops early once a win is on offer when `until_win`.
fn go_explore(x: &mut Ctx, cx: &Combat, explore: u32, until_win: bool) {
    let mut index: HashMap<u64, usize> = HashMap::from([(cell(cx), 0)]);
    let mut cells = vec![Cell { cx: x.take(cx), line: Vec::new(), visits: 0, score: progress(cx) }];
    let mut ws = vec![1.0f64];
    let mut line = Vec::new();
    while !x.out() && !(until_win && x.won.is_some()) {
        let mut u = x.rng.next_double() * ws.iter().sum::<f64>();
        let mut i = 0;
        while i + 1 < ws.len() && u >= ws[i] {
            u -= ws[i];
            i += 1;
        }
        let src = &mut cells[i];
        src.visits += 1;
        ws[i] = 1.0 / (src.visits as f64 + 1.0).sqrt();
        let mut c = x.take(&src.cx);
        line.clone_from(&src.line);
        for _ in 0..explore {
            if x.end(&c, &line).is_some() || x.out() {
                break;
            }
            let acts = x.acts(&c);
            if acts.is_empty() {
                break;
            }
            let a = acts[x.pick(acts.len())];
            line.push(a);
            if !x.step(&mut c, a) || end_of(&c, x.p).is_some() {
                x.end(&c, &line);
                break;
            }
            let (k, s) = (cell(&c), progress(&c));
            match index.get(&k).map(|&j| &mut cells[j]) {
                Some(old) if old.score > s || (old.score == s && old.line.len() <= line.len()) => {}
                Some(old) => {
                    (*old.cx).clone_from(&c);
                    old.line.clone_from(&line);
                    old.score = s;
                }
                None if index.len() < MAX_CELLS => {
                    index.insert(k, cells.len());
                    cells.push(Cell { cx: x.take(&c), line: line.clone(), visits: 0, score: s });
                    ws.push(1.0);
                }
                None => {}
            }
        }
        x.give(c);
    }
    cells.into_iter().for_each(|c| x.give(c.cx));
}

/// The adopted label finder (plan stage 1 step 6).
pub const LABEL: Finder = Finder::GeWin { explore: 20, level: 2, iters: 32 };

/// A label run: no potion use (`Forbid`), potions at zero cost (`Free`), root-slot subset `potion_mask` bits at zero cost,
/// or `Direct` under the default price.
#[derive(Clone, Copy, PartialEq, Debug)]
pub enum LabelRun {
    Forbid,
    Free,
    Subset(u16),
    Direct,
}

/// The default price with free potions.
pub fn free_price() -> Price {
    Price { pot_cost: 0.0, ..Price::default() }
}

/// `LABEL` from the fight's start `cx` as `run` asks.
pub fn label_run(cx: &Combat, run: LabelRun, marks: &[u64], seed: u64) -> (Vec<Found>, Ends) {
    let root = Root::of(cx);
    let (p, mask) = match run {
        LabelRun::Direct => (Price::default(), None),
        LabelRun::Free => (free_price(), None),
        LabelRun::Forbid => (free_price(), Some(0)),
        LabelRun::Subset(m) => (free_price(), Some(m)),
    };
    let allow = potion_mask(root, mask.unwrap_or(u16::MAX));
    let stall = LABEL_STALL.load(std::sync::atomic::Ordering::Relaxed);
    let hook = Hook { allow: mask.map(|_| &allow as &dyn Fn(&Combat, Action) -> bool), stall, ..Hook::default() };
    find_hooked(cx, LABEL, &p, marks, seed, hook)
}

/// The label set of one (fight, seed): `Forbid`, `Free` and `Direct` at `budget`, pooled. Dominance reads every term the
/// default price reads, so under it the set's best >= `Direct`'s.
pub fn label_set(cx: &Combat, budget: u64, seed: u64) -> Front {
    let mut o = Front::default();
    for run in [LabelRun::Forbid, LabelRun::Free, LabelRun::Direct] {
        o.merge(&label_run(cx, run, &[budget], seed).1.front, &free_price());
    }
    o
}
