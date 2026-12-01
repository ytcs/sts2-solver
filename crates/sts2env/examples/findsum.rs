//! Finder checksum for `tools/gate.sh`: every finder, the label runs (incl. a potion-subset hook) and a blind / clairvoyant
//! PIMC decision sequence on a few eval fights at small budgets; hashes lines, values, steps and every `Front` point.
//! `findsum [budget] [pimc_s]`; threads from RAYON_NUM_THREADS (the checksum does not depend on them).
mod common;
use common::eval_fights;
use rayon::prelude::*;
use sts2env::exact::blind::{decide, Pimc};
use sts2env::exact::finders::{find_at, label_run, Ends, Finder, Found, LabelRun, GAINED};
use sts2env::exact::objective::end_of;
use sts2env::exact::{Price, Root};

const FINDERS: [Finder; 5] = [
    Finder::Random,
    Finder::Nrpa { level: 2, iters: 32 },
    Finder::GoExplore { explore: 20 },
    Finder::GeWin { explore: 20, level: 2, iters: 32 },
    Finder::GeNrpa { explore: 20, level: 2, iters: 32 },
];
const RUNS: [LabelRun; 4] = [LabelRun::Forbid, LabelRun::Free, LabelRun::Direct, LabelRun::Subset(1 | GAINED)];

fn fnv(h: &mut u64, s: &str) {
    for b in s.bytes() {
        *h = (*h ^ b as u64).wrapping_mul(0x100000001b3);
    }
}

fn digest(found: &[Found], ends: &Ends) -> String {
    let mut s = String::new();
    for f in found {
        s += &format!("{:08x} {} {:?};", f.value.to_bits(), f.steps, f.line);
    }
    s += &format!("{:?};", ends.n);
    for q in &ends.front.pts {
        s += &format!("{:?} {} {:?};", q.out, q.steps, q.line);
    }
    s
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let budget: u64 = args.first().map_or(100_000, |a| a.parse().unwrap());
    let pimc_s: u64 = args.get(1).map_or(10_000, |a| a.parse().unwrap());
    let t = std::time::Instant::now();
    // fight 6: Regent with generators (slow per step); 21: Stratagem in the deck (replayed steps and prompts)
    let fights = eval_fights(6, &[0, 6, 14, 21, 28, 50], 0, "");
    let p = Price::default();
    let mut jobs: Vec<(usize, u64, usize)> = Vec::new();
    for fi in 0..fights.len() {
        for s in 0..2 {
            jobs.extend((0..FINDERS.len() + RUNS.len() + 2).map(|k| (fi, s, k)));
        }
    }
    let out: Vec<String> = jobs
        .par_iter()
        .map(|&(fi, s, k)| {
            let cx = &fights[fi].2;
            let seed = (fights[fi].0 as u64) << 8 | s;
            if k < FINDERS.len() {
                let marks = if matches!(FINDERS[k], Finder::GeNrpa { .. }) { vec![budget] } else { vec![budget / 4, budget] };
                let (f, e) = find_at(cx, FINDERS[k], &p, &marks, seed);
                digest(&f, &e)
            } else if k < FINDERS.len() + RUNS.len() {
                let (f, e) = label_run(cx, RUNS[k - FINDERS.len()], &[budget / 2, budget], seed);
                digest(&f, &e)
            } else {
                // a short PIMC decision sequence (blind, then clairvoyant), N 3
                let cfg = Pimc { n: 3, s: pimc_s, blind: k == FINDERS.len() + RUNS.len(), ..Pimc::default() };
                let root = Root::of(cx);
                let mut c = cx.clone();
                let mut d = String::new();
                for i in 0..8u64 {
                    if end_of(&c, &p).is_some() {
                        break;
                    }
                    let r = decide(&c, root, &p, None, cfg, seed ^ i << 32);
                    d += &format!("{:?} {} {} {} {};", r.action, r.legal, r.tie, r.replayed, r.steps);
                    let Some(a) = r.action else { break };
                    assert!(c.step(a));
                }
                d
            }
        })
        .collect();
    let mut h = 0xcbf29ce484222325u64;
    out.iter().for_each(|s| fnv(&mut h, s));
    println!("{} fights, {} jobs, budget {budget}, pimc S {pimc_s}: {:.1}s; checksum {h:016x}", fights.len(), jobs.len(), t.elapsed().as_secs_f64());
}
