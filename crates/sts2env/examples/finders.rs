//! Finder bake-off on `data/train/eval.json` at budgets B, 2B, 4B sim steps (no network), plus the turn-1 HP bound probe.
//! Every reported value is the replay of the finder's line from the root.
//! `finders [n_fights] [B] [turn1_cap]`; threads from RAYON_NUM_THREADS.
use rayon::prelude::*;
use sts2env::exact::brute::actions;
use sts2env::exact::finders::{find, Finder};
use sts2env::exact::objective::end_of;
use sts2env::exact::{Enum, Outcome, Price, Root};
use sts2sim::engine::ActionBuf;
use sts2sim::state::{RngSet, Stage, PLAYER};
use sts2sim::Combat;

const FINDERS: [(&str, Finder); 4] = [
    ("random", Finder::Random),
    ("nrpa", Finder::Nrpa { level: 2, iters: 32 }),
    ("go-explore", Finder::GoExplore { explore: 20 }),
    ("beam", Finder::Beam { width: 4, turn_cap: 2000, rollouts: 2 }),
];
const MULT: [u64; 3] = [1, 2, 4];

fn replayed(cx: &Combat, line: &[sts2sim::Action], p: &Price) -> f32 {
    if line.is_empty() {
        return p.loss;
    }
    let root = Root::of(cx);
    let mut c = cx.clone();
    for &a in line {
        assert!(end_of(&c, p).is_none() && c.step(a), "line does not replay");
    }
    let e = end_of(&c, p).expect("line ends the fight");
    Outcome::of(&c, &root, e).price(p)
}

// Max player HP over every turn-1 line (after the first enemy turn, or at a turn-1 win); None when the tree passes `cap`.
fn turn1_max_hp(cx: &Combat, p: &Price, cap: u64) -> Option<i32> {
    let t0 = cx.player.turn_number;
    let mut buf = ActionBuf::new();
    let mut best = i32::MIN;
    let mut stack = vec![(Box::new(cx.clone()), actions(cx, Enum::Reduced, &mut buf), 0usize)];
    let mut nodes = 0u64;
    loop {
        let Some((c, acts, next)) = stack.last_mut() else { break };
        if *next == acts.len() {
            stack.pop();
            continue;
        }
        let a = acts[*next];
        *next += 1;
        nodes += 1;
        if nodes > cap {
            return None;
        }
        let mut k = c.clone();
        if !k.step(a) {
            continue;
        }
        if end_of(&k, p).is_some() || k.player.turn_number != t0 {
            if k.stage != Stage::Over || k.outcome == sts2sim::types::Outcome::Victory {
                best = best.max(k.cr(PLAYER).hp);
            }
        } else {
            let acts = actions(&k, Enum::Reduced, &mut buf);
            stack.push((k, acts, 0));
        }
    }
    Some(best.max(0))
}

struct Row {
    v: Vec<[f32; 3]>,
    ub0: f32,
    ub1: Option<f32>,
}

fn main() {
    let args: Vec<u64> = std::env::args().skip(1).map(|a| a.parse().unwrap()).collect();
    let n = *args.first().unwrap_or(&100) as usize;
    let b = *args.get(1).unwrap_or(&100_000);
    let cap = *args.get(2).unwrap_or(&200_000);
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
    println!("size_of Combat {} bytes", std::mem::size_of::<Combat>());
    let t = std::time::Instant::now();
    let rows: Vec<Row> = starts
        .par_iter()
        .enumerate()
        .map(|(i, cx)| {
            let v = FINDERS
                .iter()
                .map(|&(_, f)| {
                    let mut out = [0.0; 3];
                    for (k, m) in MULT.iter().enumerate() {
                        let r = find(cx, f, &p, b * m, i as u64 + 1);
                        let rv = replayed(cx, &r.line, &p);
                        assert_eq!(rv, r.value, "fight {i}: reported value differs from the replay");
                        out[k] = rv;
                    }
                    out
                })
                .collect();
            let me = cx.cr(PLAYER);
            let frac = |hp: i32| p.win + p.hp_bonus * hp.min(me.max_hp) as f32 / me.max_hp.max(1) as f32;
            let gain = cx.hp_gain_bound();
            let ub0 = gain.map_or(frac(me.max_hp), |g| frac(me.hp + g));
            let ub1 = gain.and_then(|g| turn1_max_hp(cx, &p, cap).map(|h| frac(h + g).min(ub0)));
            println!("fight {i} values {:?} ub0 {ub0:.4} ub1 {ub1:?}", v);
            Row { v, ub0, ub1 }
        })
        .collect();
    println!("{} fights, B = {b} sim steps, {:.0} s", rows.len(), t.elapsed().as_secs_f64());
    for (fi, (name, _)) in FINDERS.iter().enumerate() {
        let cols: Vec<String> = (0..3)
            .map(|k| {
                let vals: Vec<f32> = rows.iter().map(|r| r.v[fi][k]).collect();
                format!("{}B wins {:>3} mean {:.4}", MULT[k], vals.iter().filter(|&&x| x > 0.0).count(), vals.iter().sum::<f32>() / vals.len() as f32)
            })
            .collect();
        println!("{name:<11} {}", cols.join(" | "));
    }
    let best: Vec<f32> = rows.iter().map(|r| r.v.iter().flat_map(|x| x.iter().copied()).fold(f32::MIN, f32::max)).collect();
    for (fi, (name, _)) in FINDERS.iter().enumerate() {
        let hit = rows.iter().zip(&best).filter(|(r, &bv)| r.v[fi][2] >= bv).count();
        println!("{name:<11} at 4B equals the best of all runs in {hit} fights");
    }
    let mut rank: Vec<(f32, usize)> = (0..FINDERS.len()).map(|fi| (rows.iter().map(|r| r.v[fi][2]).sum::<f32>(), fi)).collect();
    rank.sort_by(|a, b| b.0.total_cmp(&a.0));
    let (a, c) = (rank[0].1, rank[1].1);
    let dis: Vec<(usize, f32, f32)> = rows.iter().enumerate().filter(|(_, r)| (r.v[a][2] - r.v[c][2]).abs() > 1e-6).map(|(i, r)| (i, r.v[a][2], r.v[c][2])).collect();
    println!("top two at 4B: {} vs {}: disagree on {} of {} fights; {} better in {}", FINDERS[a].0, FINDERS[c].0, dis.len(), rows.len(), FINDERS[a].0, dis.iter().filter(|d| d.1 > d.2).count());
    for d in &dis {
        print!("#{} {:.3}/{:.3} ", d.0, d.1, d.2);
    }
    println!();
    let bounded: Vec<(&Row, f32)> = rows.iter().zip(best.iter().copied()).filter(|(r, _)| r.ub1.is_some()).collect();
    let gap0: f32 = bounded.iter().map(|(r, bv)| r.ub0 - bv).sum();
    let gap1: f32 = bounded.iter().map(|(r, bv)| r.ub1.unwrap() - bv).sum();
    let wins: Vec<&(&Row, f32)> = bounded.iter().filter(|(_, bv)| *bv > 0.0).collect();
    let w0: f32 = wins.iter().map(|(r, bv)| r.ub0 - bv).sum();
    let w1: f32 = wins.iter().map(|(r, bv)| r.ub1.unwrap() - bv).sum();
    println!(
        "turn-1 bound: computed on {} of {} fights (rest: unbounded heal or tree > {cap}); gap sum free {:.3} -> turn-1 {:.3} ({:.1}% closed); on {} won fights {:.3} -> {:.3} ({:.1}% closed)",
        bounded.len(),
        rows.len(),
        gap0,
        gap1,
        100.0 * (gap0 - gap1) / gap0.max(1e-9),
        wins.len(),
        w0,
        w1,
        100.0 * (w0 - w1) / w0.max(1e-9)
    );
}
