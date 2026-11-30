//! Plan stage 1 step 4: tree size, branching, depth and strict-key transposition rate on `data/train/eval.json`.
//! `exact_measure [n_scenarios] [fight_budget] [turn_budget]`; threads from RAYON_NUM_THREADS.
use rayon::prelude::*;
use sts2env::exact::objective::end_of;
use sts2env::exact::{solve, BruteCfg, Enum, Price, Stats};
use sts2sim::engine::ActionBuf;
use sts2sim::rng::Rng;
use sts2sim::state::RngSet;
use sts2sim::Combat;

#[derive(Default, Clone)]
struct Agg {
    runs: u64,
    proved: u64,
    s: Stats,
    secs: f64,
    // runs whose no-dedup tree completed: (nodes without dedup, nodes with dedup)
    full: u64,
    tree: u64,
    unique: u64,
}

impl Agg {
    fn add(&mut self, s: &Stats, proved: bool, secs: f64) {
        self.runs += 1;
        self.proved += proved as u64;
        let t = &mut self.s;
        t.nodes += s.nodes;
        t.hits += s.hits;
        t.leaves += s.leaves;
        t.branch_sum += s.branch_sum;
        t.choice_nodes += s.choice_nodes;
        t.choice_branch_sum += s.choice_branch_sum;
        t.illegal += s.illegal;
        t.cycles += s.cycles;
        t.aborts += s.aborts;
        t.max_depth = t.max_depth.max(s.max_depth);
        t.leaf_depth_sum += s.leaf_depth_sum;
        self.secs += secs;
    }
    fn merge(mut self, o: &Agg) -> Agg {
        let (runs, proved) = (self.runs + o.runs, self.proved + o.proved);
        self.add(&o.s, false, o.secs);
        (self.runs, self.proved) = (runs, proved);
        self.full += o.full;
        self.tree += o.tree;
        self.unique += o.unique;
        self
    }
    fn print(&self, name: &str) {
        let s = &self.s;
        let n = s.nodes.max(1) as f64;
        println!(
            "{name:<26} runs {:>4} proved {:>4} nodes/run {:>9.0} branch {:.2} choice {:4.1}% (branch {:5.2}) leaf depth {:5.1} max {:>3} hits/visit {:.3} illegal {} cycles {} aborts {} nodes/s {:.0}",
            self.runs,
            self.proved,
            n / self.runs.max(1) as f64,
            s.branch_sum as f64 / n,
            100.0 * s.choice_nodes as f64 / n,
            s.choice_branch_sum as f64 / s.choice_nodes.max(1) as f64,
            s.leaf_depth_sum as f64 / s.leaves.max(1) as f64,
            s.max_depth,
            s.hits as f64 / (s.hits as f64 + n),
            s.illegal,
            s.cycles,
            s.aborts,
            (s.nodes + s.hits) as f64 / self.secs.max(1e-9),
        );
        if self.full > 0 {
            println!("{:<26} completed trees {:>4}: {} nodes -> {} unique states (x{:.3})", "", self.full, self.tree, self.unique, self.unique as f64 / self.tree.max(1) as f64);
        }
    }
}

// (name, enumeration); each runs without and with dedup
const MODES: [(&str, Enum); 2] = [("raw", Enum::Raw), ("reduced", Enum::Reduced)];
// fight, 1-turn, 2-turn (reduced only) horizons
const HORIZONS: [&str; 3] = ["fight", "turn", "2 turns"];

fn pair(cx: &Combat, price: Price, e: Enum, budget: u64, agg: &mut [Agg]) {
    let mut res = Vec::new();
    for (i, dedup) in [false, true].into_iter().enumerate() {
        let t = std::time::Instant::now();
        let s = solve(cx, &BruteCfg { price, enumerate: e, dedup, node_budget: budget, ..BruteCfg::default() });
        agg[i].add(&s.stats, s.proved, t.elapsed().as_secs_f64());
        res.push(s);
    }
    if res[0].proved {
        agg[1].full += 1;
        agg[1].tree += res[0].stats.nodes;
        agg[1].unique += res[1].stats.nodes;
    }
}

fn main() {
    let args: Vec<u64> = std::env::args().skip(1).map(|a| a.parse().unwrap()).collect();
    let n = *args.first().unwrap_or(&24) as usize;
    let fight_budget = *args.get(1).unwrap_or(&200_000);
    let turn_budget = *args.get(2).unwrap_or(&1_000_000);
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
    // agg[horizon][mode][dedup]
    let res: Vec<(Vec<Vec<Vec<Agg>>>, Vec<u64>)> = starts
        .par_iter()
        .enumerate()
        .map(|(i, cx)| {
            let mut agg = vec![vec![vec![Agg::default(); 2]; MODES.len()]; HORIZONS.len()];
            let mut sizes = Vec::new();
            for (m, &(_, e)) in MODES.iter().enumerate() {
                pair(cx, p, e, fight_budget, &mut agg[0][m]);
            }
            // Turns exhausted from the start of each of the first 4 player turns along a random play-out.
            let mut c = cx.clone();
            let mut rng = Rng::new(i as u64 + 99);
            let mut buf = ActionBuf::new();
            for _ in 0..4 {
                if end_of(&c, &p).is_some() {
                    break;
                }
                let t0 = c.player.turn_number;
                for (m, &(_, e)) in MODES.iter().enumerate() {
                    let before = agg[1][m][0].s.nodes;
                    pair(&c, Price { turn_cap: t0, ..p }, e, turn_budget, &mut agg[1][m]);
                    if e == Enum::Reduced {
                        sizes.push(agg[1][m][0].s.nodes - before);
                        pair(&c, Price { turn_cap: t0 + 1, ..p }, e, turn_budget, &mut agg[2][m]);
                    }
                }
                while c.player.turn_number == t0 && end_of(&c, &p).is_none() {
                    c.legal_actions(&mut buf);
                    if buf.is_empty() {
                        break;
                    }
                    c.step(buf[rng.next_int(buf.len() as i32) as usize]);
                }
            }
            (agg, sizes)
        })
        .collect();
    println!("{} scenarios; fight DFS budget {fight_budget} nodes, turn budget {turn_budget} nodes", starts.len());
    for (h, hname) in HORIZONS.iter().enumerate() {
        for (m, (mname, _)) in MODES.iter().enumerate() {
            for (d, dname) in ["", "+dedup"].iter().enumerate() {
                let a = res.iter().fold(Agg::default(), |a, r| a.merge(&r.0[h][m][d]));
                if a.runs > 0 {
                    a.print(&format!("{hname} {mname}{dname}"));
                }
            }
        }
    }
    let mut sizes: Vec<u64> = res.iter().flat_map(|r| r.1.iter().copied()).collect();
    sizes.sort();
    let q = |x: f64| sizes[((sizes.len() - 1) as f64 * x) as usize];
    println!("reduced 1-turn tree nodes: n {} p10 {} p50 {} p90 {} p99 {} max {}", sizes.len(), q(0.1), q(0.5), q(0.9), q(0.99), q(1.0));
}
