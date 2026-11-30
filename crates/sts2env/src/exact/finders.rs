//! Line finders under a sim-step budget. A finder's value is realised by its line replayed from the root through the sim, so
//! it is a lower bound whatever key it dedups with (the optimistic key included). Every finder uses the reduced enumeration.
use std::collections::HashMap;
use sts2sim::engine::ActionBuf;
use sts2sim::rng::Rng;
use sts2sim::state::{DecisionSource, PLAYER};
use sts2sim::{Action, Combat};

use super::brute::{actions, Enum};
use super::objective::{end_of, Outcome, Price, Root};
use super::okey::optimistic;

const MAX_LINE: usize = 4000;
// Memory caps: an archived cell or beam state holds a full `Combat` (~tens of KB).
const MAX_CELLS: usize = 4096;
const MAX_WIDTH: usize = 64;
const MAX_ENDS: usize = 4096;

#[derive(Clone, Copy, Debug)]
pub enum Finder {
    Random,
    /// Nested rollout policy adaptation: level, iterations per level.
    Nrpa { level: u32, iters: u32 },
    /// Go-Explore: random steps per exploration from a selected cell.
    GoExplore { explore: u32 },
    /// Turn-level beam: starting width (doubled per pass), node cap per turn, play-outs per ranked state.
    Beam { width: usize, turn_cap: u64, rollouts: u32 },
}

#[derive(Clone, Debug)]
pub struct Found {
    /// `price.loss` when no line reached the end.
    pub value: f32,
    pub line: Vec<Action>,
    pub steps: u64,
}

struct Ctx<'a> {
    p: &'a Price,
    root: Root,
    steps: u64,
    budget: u64,
    best: f32,
    line: Vec<Action>,
    buf: ActionBuf,
    rng: Rng,
    // Spare states: a `Combat` (~26 KB) is past the Windows low-fragmentation heap, so fresh boxes serialise threads on the heap lock.
    pool: Vec<Box<Combat>>,
}

type Trace = Vec<(usize, Vec<u64>)>;

impl Ctx<'_> {
    fn out(&self) -> bool {
        self.steps >= self.budget
    }
    fn step(&mut self, c: &mut Combat, a: Action) -> bool {
        self.steps += 1;
        c.step(a)
    }
    fn acts(&mut self, c: &Combat) -> Vec<Action> {
        actions(c, Enum::Reduced, &mut self.buf)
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
        let v = Outcome::of(c, &self.root, e).price(self.p);
        if v > self.best {
            self.best = v;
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
    let mut x = Ctx { p, root: Root::of(cx), steps: 0, budget, best: f32::NEG_INFINITY, line: Vec::new(), buf: ActionBuf::new(), rng: Rng::new(seed), pool: POOL.take() };
    match f {
        Finder::Random => {
            while !x.out() {
                let c = x.take(cx);
                x.playout(c, &mut Vec::new());
            }
        }
        Finder::Nrpa { level, iters } => {
            while !x.out() {
                nrpa(&mut x, cx, level, iters, HashMap::new());
            }
        }
        Finder::GoExplore { explore } => go_explore(&mut x, cx, explore),
        Finder::Beam { width, turn_cap, rollouts } => {
            let mut w = width;
            while !x.out() {
                beam(&mut x, cx, w, turn_cap, rollouts);
                w = (w * 2).min(MAX_WIDTH);
            }
        }
    }
    POOL.set(std::mem::take(&mut x.pool));
    if x.best == f32::NEG_INFINITY {
        return Found { value: p.loss, line: Vec::new(), steps: x.steps };
    }
    Found { value: x.best, line: x.line, steps: x.steps }
}

fn mix(h: u64, x: u64) -> u64 {
    (h ^ x).wrapping_mul(0x9E37_79B9_7F4A_7C15).rotate_left(29)
}

// Transferable move feature: what is played, not where it sits.
fn feature(c: &Combat, a: Action) -> u64 {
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
            let cand = c.decision_view(d).get(idx as usize).map_or(0, |i| d.cands[i as usize]);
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
        let fs: Vec<u64> = acts.iter().map(|&a| feature(&c, a)).collect();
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
    let old = pol.clone();
    for (i, fs) in trace {
        let ws: Vec<f32> = fs.iter().map(|f| old.get(f).copied().unwrap_or(0.0).exp()).collect();
        let z: f32 = ws.iter().sum();
        *pol.entry(fs[*i]).or_insert(0.0) += ALPHA;
        for (f, w) in fs.iter().zip(ws) {
            *pol.entry(*f).or_insert(0.0) -= ALPHA * w / z;
        }
    }
}

fn nrpa(x: &mut Ctx, cx: &Combat, level: u32, iters: u32, mut pol: HashMap<u64, f32>) -> (f32, Vec<Action>, Trace) {
    if level == 0 {
        return policy_playout(x, cx, &pol);
    }
    let mut best: (f32, Vec<Action>, Trace) = (f32::NEG_INFINITY, Vec::new(), Vec::new());
    for _ in 0..iters {
        if x.out() {
            break;
        }
        let r = nrpa(x, cx, level - 1, iters, pol.clone());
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

fn go_explore(x: &mut Ctx, cx: &Combat, explore: u32) {
    let mut index: HashMap<u64, usize> = HashMap::from([(cell(cx), 0)]);
    let mut cells = vec![Cell { cx: Box::new(cx.clone()), line: Vec::new(), visits: 0, score: progress(cx) }];
    let mut ws = vec![1.0f64];
    let mut line = Vec::new();
    while !x.out() {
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

// The states one player turn after `cx` (reduced enumeration up to `cap` nodes, then random completions), deduped by the
// optimistic key; finished lines are offered on the way.
fn expand_turn(x: &mut Ctx, cx: &Combat, prefix: &[Action], cap: u64, ends: &mut HashMap<u128, (Box<Combat>, Vec<Action>)>) {
    let t0 = cx.player.turn_number;
    let mut stack: Vec<(Box<Combat>, Vec<Action>, usize, Vec<Action>)> = Vec::new();
    let acts = x.acts(cx);
    let root = x.take(cx);
    stack.push((root, acts, 0, prefix.to_vec()));
    let mut nodes = 0u64;
    let mut capped = false;
    let keep = |x: &mut Ctx, ends: &mut HashMap<u128, (Box<Combat>, Vec<Action>)>, c: Box<Combat>, line: Vec<Action>| {
        if x.end(&c, &line).is_some() {
            x.give(c);
            return;
        }
        let k = optimistic(&c);
        if ends.len() >= MAX_ENDS || ends.contains_key(&k) {
            x.give(c);
        } else {
            ends.insert(k, (c, line));
        }
    };
    loop {
        let Some((c, acts, next, line)) = stack.last_mut() else { break };
        if *next == acts.len() {
            if let Some(f) = stack.pop() {
                x.give(f.0);
            }
            continue;
        }
        if nodes >= cap || x.out() {
            capped = nodes >= cap;
            break;
        }
        let a = acts[*next];
        *next += 1;
        let mut k = x.take(c);
        let mut l = line.clone();
        l.push(a);
        nodes += 1;
        if !x.step(&mut k, a) {
            x.give(k);
            continue;
        }
        if end_of(&k, x.p).is_some() || k.player.turn_number != t0 {
            keep(x, ends, k, l);
        } else {
            let acts = x.acts(&k);
            stack.push((k, acts, 0, l));
        }
    }
    for f in stack {
        x.give(f.0);
    }
    if capped {
        for _ in 0..cap / 8 {
            let (mut c, mut l) = (x.take(cx), prefix.to_vec());
            while end_of(&c, x.p).is_none() && c.player.turn_number == t0 && !x.out() && l.len() < MAX_LINE {
                let acts = x.acts(&c);
                if acts.is_empty() {
                    break;
                }
                let a = acts[x.pick(acts.len())];
                l.push(a);
                if !x.step(&mut c, a) {
                    break;
                }
            }
            if end_of(&c, x.p).is_some() || c.player.turn_number != t0 {
                keep(x, ends, c, l);
            } else {
                x.give(c);
            }
        }
    }
}

fn beam(x: &mut Ctx, cx: &Combat, width: usize, cap: u64, rollouts: u32) {
    let mut beam: Vec<(Box<Combat>, Vec<Action>)> = vec![(x.take(cx), Vec::new())];
    while !beam.is_empty() && !x.out() {
        let mut ends: HashMap<u128, (Box<Combat>, Vec<Action>)> = HashMap::new();
        for (c, line) in &beam {
            expand_turn(x, c, line, cap, &mut ends);
        }
        for (c, _) in beam {
            x.give(c);
        }
        let mut scored: Vec<(f32, Box<Combat>, Vec<Action>)> = Vec::new();
        for (_, (c, line)) in ends {
            let mut v = 0.0;
            for _ in 0..rollouts {
                let k = x.take(&c);
                v += x.playout(k, &mut line.clone());
            }
            scored.push((v / rollouts as f32, c, line));
        }
        scored.sort_by(|a, b| b.0.total_cmp(&a.0));
        for (_, c, _) in scored.drain(width.min(scored.len())..) {
            x.give(c);
        }
        beam = scored.into_iter().map(|(_, c, l)| (c, l)).collect();
    }
}
