//! Blind-vs-clairvoyant gap (plan stage 3), net-free, on `data/train/eval.json` fights re-seeded with a fresh scenario
//! seed string (`<seed>-<TAG><t>`; the true hidden state, disjoint from the label runs' seeds). Per (fight, true seed):
//! label set (`label_run` Forbid / Free / Direct, read at N x S and at the full budget per run), and `blind::play` blind
//! and clairvoyant (same procedure on the true state) under three prices: default, potions free, potions forbidden.
//! `gap <n_fights> <true_seeds> <N> <S> <label_budget>`; FIGHTS= / FROM= (eval indices), TAG= (default "gap"),
//! OUT=<file> one JSON line per job, LINES=<dir> blind default-price lines as oracle scripts (first true seed), DONE=<jsonl,...>
//! jobs already in those OUT files are read back (resume); EARLY=1 / COMMIT=1 set `Pimc::early` / `commit`; ARMS= filters arms.
mod common;
use common::{combat_of, eval_fights, mean_se, replay, write_line};
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use serde_json::{json, Value};
use std::io::Write;
use std::sync::Mutex;
use sts2env::exact::blind::{play, Pimc};
use sts2env::exact::finders::{free_price, label_run, potion_mask, LabelRun};
use sts2env::exact::{End, Front, Outcome, Price, Root};
use sts2sim::{Action, Combat};

const PRICES: [&str; 3] = ["default", "free", "forbid"];

fn price(k: usize) -> Price {
    if k == 1 {
        free_price()
    } else {
        Price::default()
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum Arm {
    Label,
    Pimc { blind: bool, price: usize },
}

/// One arm's result under one price: value, won.
type Res = (f64, bool);

struct Job {
    fi: usize,
    t: u64,
    arm: Arm,
    /// Label: [price][small, full]; Pimc: one.
    res: Vec<Vec<Res>>,
}

fn best(fs: &[&Front], p: &Price) -> Res {
    fs.iter().flat_map(|f| f.pts.iter()).map(|q| (q.out.price(p) as f64, q.out.end == End::Win)).fold((p.loss as f64, false), |a, b| if b.0 > a.0 { b } else { a })
}

fn class(enc: &str) -> &'static str {
    if enc.contains("BATTLEWORN") {
        "dummy"
    } else if enc.ends_with("_BOSS") {
        "boss"
    } else if enc.ends_with("_ELITE") {
        "elite"
    } else if enc.contains("EVENT") {
        "event"
    } else {
        "normal"
    }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    // STALL=<steps>: label runs stop once won and not improved for that many steps (`Hook::stall`)
    if let Ok(x) = std::env::var("STALL") {
        sts2env::exact::finders::LABEL_STALL.store(x.parse().unwrap(), std::sync::atomic::Ordering::Relaxed);
    }
    let n: usize = args.first().map_or(100, |a| a.parse().unwrap());
    let seeds: u64 = args.get(1).map_or(1, |a| a.parse().unwrap());
    let nn: usize = args.get(2).map_or(8, |a| a.parse().unwrap());
    let s: u64 = args.get(3).map_or(20_000, |a| a.parse().unwrap());
    let full: u64 = args.get(4).map_or(1_280_000, |a| a.parse().unwrap());
    let small = nn as u64 * s;
    assert!(small < full);
    let only: Vec<u64> = std::env::var("FIGHTS").map_or(vec![], |x| x.split(',').filter(|x| !x.is_empty()).map(|x| x.parse().unwrap()).collect());
    let from: usize = std::env::var("FROM").map_or(0, |x| x.parse().unwrap());
    let tag = std::env::var("TAG").unwrap_or_else(|_| "gap".into());
    // EARLY=1, COMMIT=1: `Pimc` early stop, plan commit
    let (early, commit) = (std::env::var("EARLY").is_ok(), std::env::var("COMMIT").is_ok());
    // (eval index, scenario json with the true seed, root state) per fight and true seed
    let mut fights: Vec<(usize, Vec<(Value, Combat)>)> = Vec::new();
    for (idx, sj, _) in eval_fights(n, &only, from, "") {
        let per: Vec<(Value, Combat)> = (0..seeds)
            .filter_map(|t| {
                let mut v = sj.clone();
                v["seed"] = json!(format!("{}-{tag}{t}", sj["seed"].as_str().unwrap()));
                combat_of(&v).map(|c| (v, c))
            })
            .collect();
        if per.len() == seeds as usize {
            fights.push((idx, per));
        }
    }
    let nf = fights.len();
    let mut jobs: Vec<(usize, u64, Arm)> = Vec::new();
    for fi in 0..nf {
        for t in 0..seeds {
            for price in 0..3 {
                for blind in [true, false] {
                    jobs.push((fi, t, Arm::Pimc { blind, price }));
                }
            }
            jobs.push((fi, t, Arm::Label));
        }
    }
    // ARMS=<substring;..>: keep only jobs whose arm (Debug form) contains one of them (the summary then reads absent arms as 0)
    if let Ok(a) = std::env::var("ARMS") {
        jobs.retain(|j| a.split(';').any(|x| format!("{:?}", j.2).contains(x)));
    }
    println!("{nf} fights x {seeds} true seeds (tag {tag}); N {nn} S {s} (N x S {small}); label budget {full} per run; {} jobs", jobs.len());
    let out = std::env::var("OUT").ok().map(|p| Mutex::new(std::io::BufWriter::new(std::fs::File::create(p).unwrap())));
    let lines_dir = std::env::var("LINES").ok();
    let t0 = std::time::Instant::now();
    // DONE=<jsonl,...>: jobs already recorded (runs are deterministic) are read back, not rerun
    let prior: HashMap<(u64, u64, String), Value> = std::env::var("DONE")
        .map_or(vec![], |x| x.split(',').filter(|f| !f.is_empty()).map(String::from).collect())
        .iter()
        .flat_map(|f| std::fs::read_to_string(f).unwrap().lines().map(|l| serde_json::from_str::<Value>(l).unwrap()).collect::<Vec<_>>())
        .map(|v| ((v["fight"].as_u64().unwrap(), v["t"].as_u64().unwrap(), v["arm"].as_str().unwrap().to_string()), v))
        .collect();
    let run = |&(fi, t, arm): &(usize, u64, Arm)| -> Job {
            let (idx, per) = &fights[fi];
            let (sj, cx) = &per[t as usize];
            let seed = (*idx as u64) << 16 | t << 8 | 0x5A;
            if let Some(v) = prior.get(&(*idx as u64, t, format!("{arm:?}"))) {
                let rd = |x: &Value| (x[0].as_f64().unwrap(), x[1].as_bool().unwrap());
                let res = match arm {
                    Arm::Label => (0..3).map(|k| (0..2).map(|m| rd(&v["label"][k][m])).collect()).collect(),
                    Arm::Pimc { .. } => vec![vec![(v["value"].as_f64().unwrap(), v["win"].as_bool().unwrap())]],
                };
                return Job { fi, t, arm, res };
            }
            let t1 = std::time::Instant::now();
            let (res, rec) = match arm {
                Arm::Label => {
                    let runs: Vec<Vec<Front>> = [LabelRun::Forbid, LabelRun::Free, LabelRun::Direct].iter().map(|&r| label_run(cx, r, &[small, full], seed).1.fronts).collect();
                    let res: Vec<Vec<Res>> = (0..3)
                        .map(|k| {
                            (0..2)
                                .map(|m| match k {
                                    2 => best(&[&runs[0][m]], &price(0)),
                                    _ => best(&[&runs[0][m], &runs[1][m], &runs[2][m]], &price(k)),
                                })
                                .collect()
                        })
                        .collect();
                    let rec = json!({"label": res.iter().map(|r| r.iter().map(|x| json!([x.0, x.1])).collect::<Vec<_>>()).collect::<Vec<_>>()});
                    (res, rec)
                }
                Arm::Pimc { blind, price: k } => {
                    let p = price(k);
                    let mask = potion_mask(Root::of(cx), 0);
                    let allow: Option<&dyn Fn(&Combat, Action) -> bool> = if k == 2 { Some(&mask) } else { None };
                    let pl = play(cx, &p, allow, Pimc { n: nn, s, blind, early, commit }, seed);
                    let o: Outcome = replay(cx, &pl.line, &p).0;
                    assert_eq!(o, pl.out, "fight {idx}: played line differs from its replay");
                    if let (Some(dir), true, 0, 0) = (&lines_dir, blind, k, t) {
                        write_line(dir, &format!("blind_{idx}"), sj, cx, &pl.line);
                    }
                    let r = (o.price(&p) as f64, o.end == End::Win);
                    (vec![vec![r]], json!({"value": r.0, "win": r.1, "end": format!("{:?}", o.end), "hp": o.hp, "pots_gone": o.pots_gone(), "len": pl.line.len(),
                        "decisions": pl.decisions, "ties": pl.ties, "replayed": pl.replayed, "steps": pl.steps, "committed": pl.committed}))
                }
            };
            let mut rec = rec;
            rec["fight"] = json!(idx);
            rec["t"] = json!(t);
            rec["arm"] = json!(format!("{arm:?}"));
            rec["secs"] = json!(t1.elapsed().as_secs_f64());
            println!("job {rec} at {:.0}s", t0.elapsed().as_secs_f64());
            if let Some(w) = &out {
                let mut w = w.lock().unwrap();
                writeln!(w, "{rec}").unwrap();
                w.flush().unwrap();
            }
            Job { fi, t, arm, res }
    };
    // a shared queue, not rayon: its lazily split job ranges left most threads idle behind a few long jobs
    let next = AtomicUsize::new(0);
    let slots: Vec<Mutex<Option<Job>>> = jobs.iter().map(|_| Mutex::new(None)).collect();
    std::thread::scope(|sc| {
        for _ in 0..std::thread::available_parallelism().map_or(16, |n| n.get()) {
            sc.spawn(|| loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                let Some(j) = jobs.get(i) else { break };
                *slots[i].lock().unwrap() = Some(run(j));
            });
        }
    });
    let done: Vec<Job> = slots.into_iter().map(|m| m.into_inner().unwrap().expect("job ran")).collect();
    let wall = t0.elapsed().as_secs_f64();

    // r[fi][t][arm][price]: arms 0 blind, 1 clairvoyant replanning, 2 label at N x S per run, 3 label at full budget
    let mut r = vec![vec![[[(0.0, false); 3]; 4]; seeds as usize]; nf];
    for j in &done {
        match j.arm {
            Arm::Pimc { blind, price } => r[j.fi][j.t as usize][if blind { 0 } else { 1 }][price] = j.res[0][0],
            Arm::Label => {
                for k in 0..3 {
                    r[j.fi][j.t as usize][2][k] = j.res[k][0];
                    r[j.fi][j.t as usize][3][k] = j.res[k][1];
                }
            }
        }
    }
    const ARMS: [&str; 4] = ["blind", "clairvoyant-replan", "label@NxS", "label@full"];
    let enc = |fi: usize| fights[fi].1[0].0["encounter"].as_str().unwrap_or("").to_string();
    // per fight: mean over its true seeds in `sel` of f; se over fights
    let stat = |fis: &[usize], sel: &dyn Fn(usize, usize) -> bool, f: &dyn Fn(usize, usize) -> f64| -> String {
        let xs: Vec<f64> = fis
            .iter()
            .filter_map(|&fi| {
                let v: Vec<f64> = (0..seeds as usize).filter(|&t| sel(fi, t)).map(|t| f(fi, t)).collect();
                (!v.is_empty()).then(|| v.iter().sum::<f64>() / v.len() as f64)
            })
            .collect();
        if xs.is_empty() {
            return "n/a".into();
        }
        let (m, se) = mean_se(&xs);
        format!("{m:+.4} +- {se:.4} ({})", xs.len())
    };
    let main: Vec<usize> = (0..nf).filter(|&fi| class(&enc(fi)) != "dummy").collect();
    let all = |_: usize, _: usize| true;
    println!("== {} fights (Battleworn apart) x {seeds} true seeds; N {nn} S {s}; label {full}; mean over seeds per fight, se over fights (n fights)", main.len());
    for k in 0..3 {
        println!("-- price {}", PRICES[k]);
        for (a, name) in ARMS.iter().enumerate() {
            println!("  {name:<20} value {} | win {}", stat(&main, &all, &|fi, t| r[fi][t][a][k].0), stat(&main, &all, &|fi, t| r[fi][t][a][k].1 as u8 as f64));
        }
        let won = |fi: usize, t: usize| r[fi][t][3][0].1;
        for (sel, nm) in [(&all as &dyn Fn(usize, usize) -> bool, "all"), (&won, "label@full won (default price)"), (&|fi, t| !won(fi, t), "not won at label budget")] {
            let g = |a: usize, b: usize| stat(&main, sel, &|fi, t| r[fi][t][a][k].0 - r[fi][t][b][k].0);
            let gw = |a: usize, b: usize| stat(&main, sel, &|fi, t| r[fi][t][a][k].1 as u8 as f64 - r[fi][t][b][k].1 as u8 as f64);
            println!("  gap [{nm}] value: label@full - blind {} | replan - blind {} | label@NxS - blind {} | label@full - replan {}", g(3, 0), g(1, 0), g(2, 0), g(3, 1));
            println!("  gap [{nm}] win:   label@full - blind {} | replan - blind {} | label@NxS - blind {} | label@full - replan {}", gw(3, 0), gw(1, 0), gw(2, 0), gw(3, 1));
        }
        for c in ["normal", "elite", "boss", "event"] {
            let fis: Vec<usize> = main.iter().copied().filter(|&fi| class(&enc(fi)) == c).collect();
            if !fis.is_empty() {
                println!("  {c:<6} label@full - blind {} | replan - blind {}", stat(&fis, &all, &|fi, t| r[fi][t][3][k].0 - r[fi][t][0][k].0), stat(&fis, &all, &|fi, t| r[fi][t][1][k].0 - r[fi][t][0][k].0));
            }
        }
        for act in 0..3 {
            let fis: Vec<usize> = main.iter().copied().filter(|&fi| fights[fi].1[0].0["act"].as_i64() == Some(act)).collect();
            if !fis.is_empty() {
                println!("  act {act}  label@full - blind {} | replan - blind {}", stat(&fis, &all, &|fi, t| r[fi][t][3][k].0 - r[fi][t][0][k].0), stat(&fis, &all, &|fi, t| r[fi][t][1][k].0 - r[fi][t][0][k].0));
            }
        }
    }
    for fi in (0..nf).filter(|&fi| class(&enc(fi)) == "dummy") {
        let row = |a: usize| (0..seeds as usize).map(|t| format!("{:.3}{}", r[fi][t][a][0].0, if r[fi][t][a][0].1 { "W" } else { "" })).collect::<Vec<_>>().join(" ");
        println!("Battleworn f{} {}: default price, per true seed: blind {} | replan {} | label@full {}", fights[fi].0, enc(fi), row(0), row(1), row(3));
    }
    let secs = |f: &dyn Fn(&Arm) -> bool| done.iter().filter(|j| f(&j.arm)).count();
    println!("wall {wall:.0} s; jobs: pimc {} label {}", secs(&|a| matches!(a, Arm::Pimc { .. })), secs(&|a| *a == Arm::Label));
}
