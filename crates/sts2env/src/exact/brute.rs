//! Brute-force reference: depth-first over every legal action on the true seed (the `Combat` carries its RNG, so play is
//! deterministic). No table, no pruning; feasible only on tiny fights.
use std::collections::HashSet;
use sts2sim::engine::ActionBuf;
use sts2sim::{Action, Combat};

use super::key::key;
use super::objective::{end_of, End, Outcome, Price, Root};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Enum {
    /// Every legal action, `DiscardPotion` and every pick order included: the reference.
    Raw,
    /// Raw minus picks that deselect: a deselect only returns to a state reachable by picking the rest in order (tested), and
    /// its toggle paths are exponential in the selection size.
    Ordered,
    /// `exact_turn`'s reductions (no `DiscardPotion`, picks in increasing view order that can still reach `min`, `interchangeable` duplicates dropped).
    Reduced,
}

#[derive(Clone, Copy, Debug)]
pub struct BruteCfg {
    pub price: Price,
    pub enumerate: Enum,
    /// Actions on one line; deeper is an Abort leaf and the result is not proved.
    pub max_depth: usize,
    /// States expanded; past it every unexplored action is an Abort leaf and the result is not proved.
    pub node_budget: u64,
    /// Measurement only: a state already expanded anywhere is not expanded again and scores as an Abort leaf.
    pub dedup: bool,
}

impl Default for BruteCfg {
    fn default() -> BruteCfg {
        BruteCfg { price: Price::default(), enumerate: Enum::Raw, max_depth: 400, node_budget: u64::MAX, dedup: false }
    }
}

#[derive(Clone, Debug, Default)]
pub struct Stats {
    /// Non-terminal states expanded.
    pub nodes: u64,
    /// Terminal leaves reached (any `End`).
    pub leaves: u64,
    /// Legal (enumerated) actions summed over expanded states.
    pub branch_sum: u64,
    pub choice_nodes: u64,
    pub choice_branch_sum: u64,
    /// `step` refused an enumerated action.
    pub illegal: u64,
    /// States whose key repeats one on the current line (scored as Loss).
    pub cycles: u64,
    /// Abort leaves: sim errors, depth cap, budget, dead ends with no legal action.
    pub aborts: u64,
    /// States with legal actions that delivered no line (every child pruned by the reduced enumeration or refused).
    pub pruned: u64,
    /// `dedup`: states whose key was expanded before.
    pub hits: u64,
    pub max_depth: usize,
    pub leaf_depth_sum: u64,
}

#[derive(Clone, Debug)]
pub struct Solution {
    pub value: f32,
    pub line: Vec<Action>,
    pub out: Outcome,
    /// Every line was enumerated to a real end: no abort anywhere (budget, depth cap, dedup cut, sim error, dead end).
    pub proved: bool,
    pub stats: Stats,
}

struct Frame {
    cx: Box<Combat>,
    acts: Vec<Action>,
    next: usize,
    key: u128,
    // had legal actions: with no line delivered it is a pruned duplicate (reduced picks out of order), not a dead end
    legal: bool,
    // value, outcome, line reversed
    best: Option<(f32, Outcome, Vec<Action>)>,
}

fn copy_of(pool: &mut Vec<Box<Combat>>, src: &Combat) -> Box<Combat> {
    match pool.pop() {
        Some(mut b) => {
            (*b).clone_from(src);
            b
        }
        None => Box::new(src.clone()),
    }
}

pub fn actions(cx: &Combat, e: Enum, buf: &mut ActionBuf) -> Vec<Action> {
    cx.legal_actions(buf);
    if e == Enum::Raw {
        return buf.iter().copied().collect();
    }
    let view = cx.decision.as_ref().map(|d| (cx.decision_view(d), d));
    if e == Enum::Ordered {
        let selects = |idx: u8| view.as_ref().is_none_or(|(v, d)| v.get(idx as usize).is_some_and(|i| !d.selected.contains(i)));
        return buf.iter().copied().filter(|a| !matches!(a, Action::Pick { idx } if !selects(*idx))).collect();
    }
    // in increasing order, and leaving enough higher candidates to reach `min` (else a dead end: the selection is reachable in order)
    let adds = |idx: u8| {
        view.as_ref().is_none_or(|(v, d)| {
            v.get(idx as usize).is_some_and(|i| {
                let need = (d.min as usize).min(v.len()).saturating_sub(d.selected.len() + 1);
                d.selected.len() < d.max as usize && d.selected.iter().all(|&s| s < i) && v.iter().filter(|&&j| j > i).count() >= need
            })
        })
    };
    let mut acts: Vec<Action> = Vec::new();
    for &a in buf.iter() {
        let skip = match a {
            Action::DiscardPotion { .. } => true,
            Action::Pick { idx } => !adds(idx),
            _ => false,
        };
        // `Combat::interchangeable` with the view computed once (it rebuilds it per pair of picks)
        let same = |b: Action| match (b, a, view.as_ref()) {
            (Action::Pick { idx: x }, Action::Pick { idx: y }, Some((v, d))) => {
                x == y
                    || match (v.get(x as usize), v.get(y as usize)) {
                        (Some(i), Some(j)) => d.selected.contains(i) == d.selected.contains(j) && cx.same_card(d.cands[i as usize], d.cands[j as usize]),
                        _ => false,
                    }
            }
            _ => cx.interchangeable(b, a),
        };
        if !skip && !acts.iter().any(|&b| same(b)) {
            acts.push(a);
        }
    }
    acts
}

/// Optimal line from `cx` under `cfg.price` (ties: the first action in enumeration order).
pub fn solve(cx: &Combat, cfg: &BruteCfg) -> Solution {
    let root = Root::of(cx);
    let p = &cfg.price;
    let mut st = Stats::default();
    let leaf = |c: &Combat, end: End| -> (f32, Outcome) {
        let o = Outcome::of(c, &root, end);
        (o.price(p), o)
    };
    if let Some(end) = end_of(cx, p) {
        let (value, out) = leaf(cx, end);
        return Solution { value, line: Vec::new(), out, proved: end != End::Abort, stats: st };
    }
    let mut pool: Vec<Box<Combat>> = Vec::new();
    let mut buf = ActionBuf::new();
    let mut path: HashSet<u128> = HashSet::new();
    let mut seen: HashSet<u128> = HashSet::new();
    let mut stack: Vec<Frame> = Vec::new();
    {
        let mut c = Box::new(cx.clone());
        let acts = actions(&c, cfg.enumerate, &mut buf);
        c.sync_overflow();
        let k = key(&c);
        st.nodes += 1;
        st.branch_sum += acts.len() as u64;
        path.insert(k);
        seen.insert(k);
        stack.push(Frame { cx: c, acts, next: 0, key: k, legal: !buf.is_empty(), best: None });
    }
    loop {
        let depth = stack.len();
        let f = stack.last_mut().expect("the root frame");
        if f.next == f.acts.len() {
            let f = stack.pop().expect("the frame just checked");
            path.remove(&f.key);
            let best = match f.best {
                Some(b) => Some(b),
                None if f.legal && !stack.is_empty() => {
                    st.pruned += 1;
                    None
                }
                None => {
                    st.aborts += 1;
                    let (v, o) = leaf(&f.cx, End::Abort);
                    Some((v, o, Vec::new()))
                }
            };
            pool.push(f.cx);
            let Some((v, o, line)) = best else { continue };
            match stack.last_mut() {
                Some(parent) => {
                    let a = parent.acts[parent.next - 1];
                    offer(parent, a, v, o, line);
                }
                None => {
                    let mut line = line;
                    line.reverse();
                    return Solution { value: v, line, out: o, proved: st.aborts == 0, stats: st };
                }
            }
            continue;
        }
        let a = f.acts[f.next];
        f.next += 1;
        if st.nodes >= cfg.node_budget {
            st.aborts += 1;
            let (v, o) = leaf(&f.cx, End::Abort);
            offer(f, a, v, o, Vec::new());
            continue;
        }
        let mut c = copy_of(&mut pool, &f.cx);
        if !c.step(a) {
            st.illegal += 1;
            pool.push(c);
            continue;
        }
        let end = end_of(&c, p);
        let mut acts = Vec::new();
        let mut k = 0;
        let end = end.or_else(|| {
            acts = actions(&c, cfg.enumerate, &mut buf);
            c.sync_overflow();
            if let Some(e) = end_of(&c, p) {
                return Some(e);
            }
            k = key(&c);
            if path.contains(&k) {
                st.cycles += 1;
                Some(End::Loss)
            } else if depth >= cfg.max_depth {
                Some(End::Abort)
            } else if cfg.dedup && seen.contains(&k) {
                st.hits += 1;
                Some(End::Abort)
            } else {
                None
            }
        });
        match end {
            Some(e) => {
                st.leaves += 1;
                st.leaf_depth_sum += depth as u64;
                st.aborts += (e == End::Abort) as u64;
                let (v, o) = leaf(&c, e);
                pool.push(c);
                offer(f, a, v, o, Vec::new());
            }
            None => {
                st.nodes += 1;
                st.branch_sum += acts.len() as u64;
                if c.decision.is_some() {
                    st.choice_nodes += 1;
                    st.choice_branch_sum += acts.len() as u64;
                }
                st.max_depth = st.max_depth.max(depth + 1);
                path.insert(k);
                if cfg.dedup {
                    seen.insert(k);
                }
                stack.push(Frame { cx: c, acts, next: 0, key: k, legal: !buf.is_empty(), best: None });
            }
        }
    }
}

fn offer(f: &mut Frame, a: Action, v: f32, o: Outcome, mut line: Vec<Action>) {
    if f.best.as_ref().is_none_or(|b| v > b.0) {
        line.push(a);
        f.best = Some((v, o, line));
    }
}
