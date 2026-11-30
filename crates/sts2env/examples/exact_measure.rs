//! Plan stage 1 measurements on `data/train/eval.json` (measurement only).
//! - Per-tree unique states under the strict key vs an OPTIMISTIC key (possibly unsound: discard as a sorted multiset,
//!   history ring suffix as a multiset, CardIdx / power uid / orb uid / play serial relabelled), on 1- and 2-turn trees.
//! - Distinct end-of-turn states per turn start (strict, optimistic) and the survivors of a dominance filter
//!   (same optimistic key with damage/block amounts in the ring blanked; player HP and block >=, every enemy HP <=).
//! - Free bound: per fight, best line within the budget vs win at current HP + `hp_gain_bound` (unbounded when None).
//!
//! `exact_measure [n_scenarios] [fight_budget] [turn_budget]`; threads from RAYON_NUM_THREADS.
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use sts2env::exact::brute::actions;
use sts2env::exact::objective::end_of;
use sts2env::exact::{key, solve, BruteCfg, End, Enum, Price};
use sts2sim::engine::{ActionBuf, HKind, HIST_CAP};
use sts2sim::rng::Rng;
use sts2sim::state::{DecisionSource, RngSet, Stage, PLAYER};
use sts2sim::types::NO;
use sts2sim::Combat;

fn ring_positions(c: &Combat) -> Vec<usize> {
    let n = c.hist_log.n as usize;
    let len = n.min(HIST_CAP);
    let t = c.player.turn_number;
    let mut v: Vec<usize> = (n - len..n).rev().map(|i| i % HIST_CAP).take_while(|&i| c.hist_log.entries[i].turn as i32 >= t - 1).collect();
    v.reverse();
    v
}

fn canon(cx: &Combat) -> Box<Combat> {
    let mut c = Box::new(cx.clone());
    let n = c.n_cards as usize;
    let mut d: Vec<u8> = c.player.discard.as_slice().to_vec();
    d.sort_by_cached_key(|&i| format!("{:?}", c.cards[i as usize]));
    c.player.discard.as_mut_slice().copy_from_slice(&d);
    let mut order: Vec<u8> = Vec::with_capacity(n);
    for pile in [&c.player.hand, &c.player.draw, &c.player.discard, &c.player.exhaust, &c.player.play] {
        order.extend_from_slice(pile.as_slice());
    }
    let mut seen = vec![false; n];
    order.iter().for_each(|&i| seen[i as usize] = true);
    order.extend((0..n as u8).filter(|&i| !seen[i as usize]));
    let mut map = [NO; 256];
    for (new, &old) in order.iter().enumerate() {
        map[old as usize] = new as u8;
    }
    let m = |i: u8| if (i as usize) < n { map[i as usize] } else { i };
    let old = cx.cards;
    for (new, &o) in order.iter().enumerate() {
        c.cards[new] = old[o as usize];
        c.cards[new].dupe_of = m(c.cards[new].dupe_of);
    }
    let p = &mut c.player;
    for pile in [&mut p.hand, &mut p.draw, &mut p.discard, &mut p.exhaust, &mut p.play] {
        pile.as_mut_slice().iter_mut().for_each(|i| *i = m(*i));
    }
    if let Some(dc) = c.decision.as_mut().filter(|dc| dc.source != DecisionSource::Options) {
        dc.cands.as_mut_slice().iter_mut().for_each(|i| *i = m(*i));
    }
    c.choice.cards.as_mut_slice().iter_mut().for_each(|i| *i = m(*i));
    let fin = cx.hist.finished_cards;
    c.hist.finished_cards = [0; 4];
    for i in 0..n {
        if fin[i / 64] >> (i % 64) & 1 != 0 {
            c.hist.set_finished(m(i as u8));
        }
    }
    (c.cur_power_card, c.dmg_card) = (m(c.cur_power_card), m(c.dmg_card));
    let mut uid: HashMap<u16, u16> = HashMap::new();
    for cr in c.creatures.iter_mut() {
        for pw in cr.powers.as_mut_slice() {
            let k = uid.len() as u16 + 1;
            pw.uid = *uid.entry(pw.uid).or_insert(k);
        }
    }
    for r in c.removed_powers.as_mut_slice() {
        r.p.uid = uid.get(&r.p.uid).copied().unwrap_or(0);
    }
    for e in c.hist.play_amounts.as_mut_slice() {
        e.card = m(e.card);
        e.uid = uid.get(&e.uid).copied().unwrap_or(e.uid);
    }
    c.next_power_uid = 0;
    for (k, o) in c.player.orbs.as_mut_slice().iter_mut().enumerate() {
        o.uid = k as u16;
    }
    c.player.next_orb_uid = 0;
    c.play_serial = 0;
    for pc in c.play_stack.as_mut_slice() {
        pc.play.serial = 0;
        pc.play.card = m(pc.play.card);
    }
    for q in c.autoplay_stack.as_mut_slice() {
        q.cards.as_mut_slice().iter_mut().for_each(|i| *i = m(*i));
    }
    let pos = ring_positions(&c);
    let mut es: Vec<_> = pos.iter().map(|&i| c.hist_log.entries[i]).collect();
    for e in es.iter_mut() {
        e.card = m(e.card);
        if e.kind == HKind::CardPlayStarted {
            e.val = 0;
        }
    }
    es.sort_by_cached_key(|e| (e.turn, format!("{e:?}")));
    for (&i, e) in pos.iter().zip(es) {
        c.hist_log.entries[i] = e;
    }
    c
}

fn opt_key(cx: &Combat) -> u128 {
    key(&canon(cx))
}

// (optimistic key with HP / block / damage amounts blanked, player HP, player block, enemy HPs)
fn dom_form(cx: &Combat) -> (u128, i32, i32, Vec<i32>) {
    let mut c = canon(cx);
    let (hp, block) = (c.cr(PLAYER).hp, c.cr(PLAYER).block);
    let foes: Vec<i32> = c.enemies.iter().map(|&e| c.cr(e).hp).collect();
    c.cr_mut(PLAYER).hp = 0;
    c.cr_mut(PLAYER).block = 0;
    for e in c.enemies.clone().iter() {
        c.cr_mut(*e).hp = 0;
    }
    c.hist_log.player_hits_taken = 0;
    for i in ring_positions(&c) {
        let e = &mut c.hist_log.entries[i];
        if matches!(e.kind, HKind::DamageReceived | HKind::BlockGained) {
            e.val = 0;
        }
    }
    (key(&c), hp, block, foes)
}

#[derive(Default)]
struct Tree {
    complete: bool,
    nodes: u64,
    strict: HashSet<u128>,
    opt: HashSet<u128>,
    // next-turn states (1-turn trees only)
    ends: u64,
    end_strict: HashSet<u128>,
    end_opt: HashMap<u128, (u128, i32, i32, Vec<i32>)>,
    wins: u64,
}

// Every line from `cx` (reduced enumeration) until the player turn passes `cap`.
fn walk(cx: &Combat, cap: i32, budget: u64, ends: bool) -> Tree {
    let p = Price { turn_cap: cap, ..Price::default() };
    let mut t = Tree { complete: true, ..Tree::default() };
    let mut buf = ActionBuf::new();
    let mut stack: Vec<(Box<Combat>, Vec<sts2sim::Action>, usize)> = Vec::new();
    let root = Box::new(cx.clone());
    let acts = actions(&root, Enum::Reduced, &mut buf);
    stack.push((root, acts, 0));
    t.nodes = 1;
    t.strict.insert(key(cx));
    t.opt.insert(opt_key(cx));
    loop {
        let depth = stack.len();
        let Some((c, acts, next)) = stack.last_mut() else { break };
        if *next == acts.len() || depth > 400 {
            stack.pop();
            continue;
        }
        let a = acts[*next];
        *next += 1;
        if t.nodes >= budget {
            t.complete = false;
            break;
        }
        let mut k = Box::new((**c).clone());
        if !k.step(a) {
            continue;
        }
        k.sync_overflow();
        match end_of(&k, &p) {
            Some(e) => {
                if ends && e == End::Loss && k.stage != Stage::Over && k.player.turn_number > cap {
                    t.ends += 1;
                    t.end_strict.insert(key(&k));
                    t.end_opt.insert(opt_key(&k), dom_form(&k));
                }
                t.wins += (e == End::Win) as u64;
            }
            None => {
                t.nodes += 1;
                t.strict.insert(key(&k));
                t.opt.insert(opt_key(&k));
                let acts = actions(&k, Enum::Reduced, &mut buf);
                stack.push((k, acts, 0));
            }
        }
    }
    t
}

fn survivors(forms: Vec<(u128, i32, i32, Vec<i32>)>) -> u64 {
    let mut groups: HashMap<u128, Vec<(i32, i32, Vec<i32>)>> = HashMap::new();
    for (k, hp, b, f) in forms {
        groups.entry(k).or_default().push((hp, b, f));
    }
    let dominates = |a: &(i32, i32, Vec<i32>), b: &(i32, i32, Vec<i32>)| a.0 >= b.0 && a.1 >= b.1 && a.2.len() == b.2.len() && a.2.iter().zip(&b.2).all(|(x, y)| x <= y);
    let mut n = 0;
    for g in groups.values() {
        for (i, s) in g.iter().enumerate() {
            if !g.iter().enumerate().any(|(j, o)| j != i && dominates(o, s) && (o != s || j < i)) {
                n += 1;
            }
        }
    }
    n
}

#[derive(Default)]
struct Sum {
    trees: u64,
    complete: u64,
    nodes: u64,
    strict: u64,
    opt: u64,
}

fn main() {
    let args: Vec<u64> = std::env::args().skip(1).map(|a| a.parse().unwrap()).collect();
    let n = *args.first().unwrap_or(&12) as usize;
    let fight_budget = *args.get(1).unwrap_or(&100_000);
    let turn_budget = *args.get(2).unwrap_or(&200_000);
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../data/train/eval.json");
    let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let starts: Vec<Combat> = v
        .as_array()
        .unwrap()
        .iter()
        .enumerate()
        .filter_map(|(i, sj)| {
            let (sc, ex) = sts2diff::convert::scenario_ex(sj).ok()?;
            sc.validate().ok()?;
            let mut cx = Combat::try_new_with(&sc, &ex).ok()?;
            cx.reset_validated(&sc, &ex, i as u64 + 1, RngSet::from_run_seed_fast(i as u64 + 1)).ok()?;
            Some(cx)
        })
        .take(n)
        .collect();
    let p = Price::default();
    type Row = (Vec<Tree>, Vec<Tree>, f32, f32, bool);
    let rows: Vec<Row> = starts
        .par_iter()
        .enumerate()
        .map(|(i, cx)| {
            let s = solve(cx, &BruteCfg { enumerate: Enum::Reduced, node_budget: fight_budget, ..BruteCfg::default() });
            let me = cx.cr(PLAYER);
            let gain = cx.hp_gain_bound();
            let top = gain.map_or(me.max_hp, |g| (me.hp + g).min(me.max_hp));
            let ub = p.win + p.hp_bonus * top as f32 / me.max_hp.max(1) as f32;
            let (mut one, mut two) = (Vec::new(), Vec::new());
            let mut c = cx.clone();
            let mut rng = Rng::new(i as u64 + 99);
            let mut buf = ActionBuf::new();
            for _ in 0..4 {
                if end_of(&c, &p).is_some() {
                    break;
                }
                let t0 = c.player.turn_number;
                one.push(walk(&c, t0, turn_budget, true));
                two.push(walk(&c, t0 + 1, turn_budget, false));
                while c.player.turn_number == t0 && end_of(&c, &p).is_none() {
                    c.legal_actions(&mut buf);
                    if buf.is_empty() {
                        break;
                    }
                    c.step(buf[rng.next_int(buf.len() as i32) as usize]);
                }
            }
            (one, two, s.value, ub, gain.is_none())
        })
        .collect();
    println!("{} scenarios; fight budget {fight_budget}, tree budget {turn_budget} nodes (reduced enumeration)", starts.len());
    for (h, name) in ["1-turn", "2-turn"].iter().enumerate() {
        let mut s = Sum::default();
        for r in &rows {
            for t in if h == 0 { &r.0 } else { &r.1 } {
                s.trees += 1;
                if t.complete {
                    s.complete += 1;
                    s.nodes += t.nodes;
                    s.strict += t.strict.len() as u64;
                    s.opt += t.opt.len() as u64;
                }
            }
        }
        println!(
            "{name} trees {} complete {}: nodes {} strict-unique {} (x{:.3}) optimistic-unique {} (x{:.3})",
            s.trees,
            s.complete,
            s.nodes,
            s.strict,
            s.strict as f64 / s.nodes.max(1) as f64,
            s.opt,
            s.opt as f64 / s.nodes.max(1) as f64
        );
    }
    let mut per: Vec<(u64, u64, u64, u64)> = Vec::new();
    for r in &rows {
        for t in r.0.iter().filter(|t| t.complete) {
            per.push((t.ends, t.end_strict.len() as u64, t.end_opt.len() as u64, survivors(t.end_opt.values().cloned().collect())));
        }
    }
    let col = |f: fn(&(u64, u64, u64, u64)) -> u64| {
        let mut v: Vec<u64> = per.iter().map(f).collect();
        v.sort();
        let q = |x: f64| v[((v.len() - 1) as f64 * x) as usize];
        format!("sum {} p10 {} p50 {} p90 {} max {}", v.iter().sum::<u64>(), q(0.1), q(0.5), q(0.9), q(1.0))
    };
    println!("end-of-turn states over {} complete 1-turn trees:", per.len());
    println!("  lines reaching next turn  {}", col(|x| x.0));
    println!("  distinct strict           {}", col(|x| x.1));
    println!("  distinct optimistic       {}", col(|x| x.2));
    println!("  after dominance filter    {}", col(|x| x.3));
    let wins = rows.iter().filter(|r| r.2 > 0.0).count();
    let bounded: Vec<&Row> = rows.iter().filter(|r| !r.4).collect();
    let gaps: Vec<f32> = rows.iter().map(|r| r.3 - r.2).collect();
    println!(
        "free bound: {} fights, best-within-budget is a win in {}, hp gain unbounded in {}; gap ub-best mean {:.3} (wins only {:.3}), gap 0 in {}",
        rows.len(),
        wins,
        rows.len() - bounded.len(),
        gaps.iter().sum::<f32>() / gaps.len().max(1) as f32,
        rows.iter().filter(|r| r.2 > 0.0).map(|r| r.3 - r.2).sum::<f32>() / wins.max(1) as f32,
        gaps.iter().filter(|&&g| g <= 1e-6).count()
    );
    for r in &rows {
        print!("{:.3}/{:.3}{} ", r.2, r.3, if r.4 { "u" } else { "" });
    }
    println!();
}
