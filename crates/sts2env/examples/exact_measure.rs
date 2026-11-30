//! Plan stage 1 step 4: tree size, branching, depth and strict-key transposition hit rate on `data/train/eval.json`.
//! `exact_measure [n_scenarios] [fight_budget] [turn_budget]`; threads from RAYON_NUM_THREADS.
use rayon::prelude::*;
use sts2env::exact::{solve, BruteCfg, Enum, Price, Stats};
use sts2sim::engine::ActionBuf;
use sts2sim::rng::Rng;
use sts2sim::state::RngSet;
use sts2sim::Combat;

#[derive(Default, Clone)]
struct Agg {
    runs: u64,
    proved: u64,
    nodes: u64,
    hits: u64,
    leaves: u64,
    branch: u64,
    choice_nodes: u64,
    choice_branch: u64,
    depth_max: usize,
    leaf_depth: u64,
    secs: f64,
}

impl Agg {
    fn add(&mut self, s: &Stats, proved: bool, secs: f64) {
        self.runs += 1;
        self.proved += proved as u64;
        self.nodes += s.nodes;
        self.hits += s.hits;
        self.leaves += s.leaves;
        self.branch += s.branch_sum;
        self.choice_nodes += s.choice_nodes;
        self.choice_branch += s.choice_branch_sum;
        self.depth_max = self.depth_max.max(s.max_depth);
        self.leaf_depth += s.leaf_depth_sum;
        self.secs += secs;
    }
    fn merge(mut self, o: Agg) -> Agg {
        let s = Stats { nodes: o.nodes, hits: o.hits, leaves: o.leaves, branch_sum: o.branch, choice_nodes: o.choice_nodes, choice_branch_sum: o.choice_branch, max_depth: o.depth_max, leaf_depth_sum: o.leaf_depth, ..Stats::default() };
        let (runs, proved, secs) = (self.runs + o.runs, self.proved + o.proved, self.secs + o.secs);
        self.add(&s, false, 0.0);
        (self.runs, self.proved, self.secs) = (runs, proved, secs);
        self
    }
    fn print(&self, name: &str) {
        let n = self.nodes.max(1) as f64;
        println!(
            "{name:<34} runs {:>4} proved {:>4} nodes/run {:>10.0} branch {:.2} choice {:.1}% (branch {:.2}) leaf depth {:.1} max {:>3} hit rate {:.3} nodes/s {:.0}",
            self.runs,
            self.proved,
            n / self.runs.max(1) as f64,
            self.branch as f64 / n,
            100.0 * self.choice_nodes as f64 / n,
            self.choice_branch as f64 / self.choice_nodes.max(1) as f64,
            self.leaf_depth as f64 / self.leaves.max(1) as f64,
            self.depth_max,
            self.hits as f64 / (self.hits as f64 + n),
            (self.nodes + self.hits) as f64 / self.secs.max(1e-9),
        );
    }
}

fn run(cx: &Combat, cfg: &BruteCfg, agg: &mut Agg) {
    let t = std::time::Instant::now();
    let s = solve(cx, cfg);
    agg.add(&s.stats, s.proved, t.elapsed().as_secs_f64());
}

fn main() {
    let args: Vec<u64> = std::env::args().skip(1).map(|a| a.parse().unwrap()).collect();
    let n = *args.first().unwrap_or(&24) as usize;
    let fight_budget = *args.get(1).unwrap_or(&200_000);
    let turn_budget = *args.get(2).unwrap_or(&2_000_000);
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
    // (name, enumeration, dedup)
    let modes = [("raw", Enum::Raw, false), ("raw+dedup", Enum::Raw, true), ("reduced", Enum::Reduced, false), ("reduced+dedup", Enum::Reduced, true)];
    let res: Vec<(Vec<Agg>, Vec<Agg>, Vec<u64>)> = starts
        .par_iter()
        .enumerate()
        .map(|(i, cx)| {
            let mut fight = vec![Agg::default(); modes.len()];
            let mut turn = vec![Agg::default(); modes.len()];
            let mut sizes = Vec::new();
            for (m, &(_, e, dedup)) in modes.iter().enumerate() {
                let cfg = BruteCfg { enumerate: e, dedup, node_budget: fight_budget, ..BruteCfg::default() };
                run(cx, &cfg, &mut fight[m]);
            }
            // Single turns exhausted from the start of each of the first 4 player turns along a random play-out.
            let mut c = cx.clone();
            let mut rng = Rng::new(i as u64 + 99);
            let mut buf = ActionBuf::new();
            for _ in 0..4 {
                if sts2env::exact::objective::end_of(&c, &Price::default()).is_some() {
                    break;
                }
                let t0 = c.player.turn_number;
                for (m, &(_, e, dedup)) in modes.iter().enumerate() {
                    let cfg = BruteCfg { price: Price { turn_cap: t0, ..Price::default() }, enumerate: e, dedup, node_budget: turn_budget, ..BruteCfg::default() };
                    let before = turn[m].nodes;
                    run(&c, &cfg, &mut turn[m]);
                    if m == 2 {
                        sizes.push(turn[m].nodes - before);
                    }
                }
                while c.player.turn_number == t0 && sts2env::exact::objective::end_of(&c, &Price::default()).is_none() {
                    c.legal_actions(&mut buf);
                    if buf.is_empty() {
                        break;
                    }
                    c.step(buf[rng.next_int(buf.len() as i32) as usize]);
                }
            }
            (fight, turn, sizes)
        })
        .collect();
    let sum = |f: &dyn Fn(&(Vec<Agg>, Vec<Agg>, Vec<u64>)) -> &Vec<Agg>, m: usize| res.iter().map(|r| f(r)[m].clone()).fold(Agg::default(), Agg::merge);
    println!("{} scenarios; fight DFS budget {fight_budget} nodes, single-turn budget {turn_budget} nodes", starts.len());
    for (m, (name, _, _)) in modes.iter().enumerate() {
        sum(&|r| &r.0, m).print(&format!("fight {name}"));
    }
    for (m, (name, _, _)) in modes.iter().enumerate() {
        sum(&|r| &r.1, m).print(&format!("turn {name}"));
    }
    let mut sizes: Vec<u64> = res.iter().flat_map(|r| r.2.iter().copied()).collect();
    sizes.sort();
    let q = |p: f64| sizes[((sizes.len() - 1) as f64 * p) as usize];
    println!("reduced single-turn tree nodes: n {} p10 {} p50 {} p90 {} p99 {} max {}", sizes.len(), q(0.1), q(0.5), q(0.9), q(0.99), q(1.0));
}
