//! Outcome-vector labels (plan stage 1 step 6) on `data/train/eval.json`. Per (fight, seed), GeWin runs at one budget and
//! seed: root potions forbidden (A: no potion use at all), free (B: zero cost), then, where B adds a root-potion-spending
//! point A does not cover and >= 2 root potions, subsets (singles, leave-one-out; gained potions allowed); and direct GeWin
//! under the default price read at 1x, 2x, 3x the budget. Label set = A + B + direct at 1x (`label_set`; plan gate: its best
//! >= direct, asserted; reported vs direct at equal total budget). Every kept point is replayed from the root. `labels <n_fights> <seeds> <budget>`; FIGHTS= as `finders`; LINES=<dir> writes
//! sampled frontier lines (seed 0) as oracle scripts; OUT=<file> writes every kept point as JSON lines.
mod common;
use common::{eval_fights, mean_se, replay, replayed, write_line};
use rayon::prelude::*;
use serde_json::json;
use std::io::Write;
use sts2env::exact::finders::{free_price as free, label_run, LabelRun, GAINED};
use sts2env::exact::{End, Front, Point, Price, Root};

#[derive(Clone, Copy, PartialEq, Debug)]
enum Kind {
    Forbid,
    Free,
    Subset(u16),
    Direct,
    /// Potions free on another seed: restart noise for the subset count.
    Control,
}

struct Run {
    fi: usize,
    s: u64,
    kind: Kind,
    /// At the budget (direct: 1x).
    front: Front,
    /// Direct: replayed value at 1x, 2x, 3x the budget.
    v: Vec<f32>,
    /// Whether the line behind each of `v` wins.
    won_at: Vec<bool>,
    secs: f64,
}

fn adds<'a>(b: &'a Front, a: &Front, relics: bool) -> Vec<&'a Point> {
    b.pts.iter().filter(|q| !q.out.dead() && !a.covers(&q.out, relics)).collect()
}

fn won(f: &Front) -> bool {
    f.pts.iter().any(|q| q.out.end == End::Win)
}

fn pooled(fs: &[&Front], p: &Price) -> Front {
    let mut o = Front::default();
    fs.iter().for_each(|f| o.merge(f, p));
    o
}

fn best(fs: &[&Front], p: &Price) -> f32 {
    fs.iter().flat_map(|f| f.pts.iter()).map(|q| q.out.price(p)).fold(p.loss, f32::max)
}

fn run(fights: &[(usize, serde_json::Value, sts2sim::Combat)], fi: usize, s: u64, kind: Kind, budget: u64, t: &std::time::Instant) -> Run {
    let (idx, _, cx) = &fights[fi];
    let seed = ((*idx as u64) << 8 | s + if kind == Kind::Control { 128 } else { 0 }) + 1;
    let t0 = std::time::Instant::now();
    let (lr, marks) = match kind {
        Kind::Direct => (LabelRun::Direct, vec![budget, 2 * budget, 3 * budget]),
        Kind::Forbid => (LabelRun::Forbid, vec![budget]),
        Kind::Free | Kind::Control => (LabelRun::Free, vec![budget]),
        Kind::Subset(m) => (LabelRun::Subset(m), vec![budget]),
    };
    let p = if kind == Kind::Direct { Price::default() } else { free() };
    let (found, mut ends) = label_run(cx, lr, &marks, seed);
    let front = ends.fronts.swap_remove(0);
    for q in &front.pts {
        assert_eq!(replay(cx, &q.line, &p).0, q.out, "fight {idx} {kind:?} s{s}: kept point differs from its replay");
    }
    let (v, won_at): (Vec<f32>, Vec<bool>) = found
        .iter()
        .map(|r| {
            let rv = replayed(cx, &r.line, &p).0;
            assert_eq!(rv, r.value, "fight {idx}: reported value differs from the replay");
            (rv, !r.line.is_empty() && replay(cx, &r.line, &p).0.end == End::Win)
        })
        .unzip();
    let f = &front;
    println!(
        "job f{idx} s{s} {kind:?} v {v:?} front {} no-relic {} evicted {} win {} timeout {} at {:.0}s ({:.1}s)",
        f.pts.len(),
        f.no_relic_front().len(),
        f.evicted,
        won(f),
        f.pts.iter().any(|q| q.out.end == End::Timeout),
        t.elapsed().as_secs_f64(),
        t0.elapsed().as_secs_f64()
    );
    Run { fi, s, kind, front, v, won_at, secs: t0.elapsed().as_secs_f64() }
}

fn frac(per_fight: &[Vec<bool>], keep: &dyn Fn(usize) -> bool) -> String {
    let xs: Vec<f64> = per_fight.iter().enumerate().filter(|(fi, v)| keep(*fi) && !v.is_empty()).map(|(_, v)| v.iter().filter(|&&b| b).count() as f64 / v.len() as f64).collect();
    if xs.is_empty() {
        return "n/a".into();
    }
    let (m, se) = mean_se(&xs);
    format!("{m:.3} +- {se:.3} ({} fights)", xs.len())
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    // STALL=<steps>: label runs stop once won and not improved for that many steps (`Hook::stall`)
    if let Ok(x) = std::env::var("STALL") {
        sts2env::exact::finders::LABEL_STALL.store(x.parse().unwrap(), std::sync::atomic::Ordering::Relaxed);
    }
    let n: usize = args.first().map_or(100, |a| a.parse().unwrap());
    let seeds: u64 = args.get(1).map_or(5, |a| a.parse().unwrap());
    let budget: u64 = args.get(2).map_or(1_280_000, |a| a.parse().unwrap());
    let only: Vec<u64> = std::env::var("FIGHTS").map_or(vec![], |s| s.split(',').filter(|x| !x.is_empty()).map(|x| x.parse().unwrap()).collect());
    let fights = eval_fights(n, &only, 0, "");
    let nf = fights.len();
    let dummy: Vec<bool> = fights.iter().map(|f| f.1["encounter"].as_str().unwrap_or("").contains("BATTLEWORN_DUMMY")).collect();
    let roots: Vec<Root> = fights.iter().map(|f| Root::of(&f.2)).collect();
    let k_of = |fi: usize| roots[fi].pots.iter().filter(|&&p| p != u16::MAX).count();
    let mut jobs: Vec<(usize, u64, Kind)> = Vec::new();
    for fi in 0..nf {
        for s in 0..seeds {
            jobs.extend([(fi, s, Kind::Direct), (fi, s, Kind::Forbid), (fi, s, Kind::Free)]);
        }
    }
    jobs.sort_by_key(|j| j.2 != Kind::Direct);
    println!("{nf} fights x {seeds} seeds, budget {budget}: {} jobs (direct at 1x, 2x, 3x)", jobs.len());
    let t = std::time::Instant::now();
    let mut runs: Vec<Run> = jobs.par_iter().map(|&(fi, s, k)| run(&fights, fi, s, k, budget, &t)).collect();
    let phase1 = t.elapsed().as_secs_f64();
    let get = |runs: &[Run], fi: usize, s: u64, k: Kind| runs.iter().position(|r| r.fi == fi && r.s == s && r.kind == k).unwrap();

    // Subsets where B adds a root-potion-spending point A does not cover (relic-blind) and >= 2 root potions.
    let mut sub_jobs = Vec::new();
    for fi in 0..nf {
        let slots: Vec<usize> = (0..roots[fi].pots.len()).filter(|&k| roots[fi].pots[k] != u16::MAX).collect();
        if slots.len() < 2 {
            continue;
        }
        let all: u16 = slots.iter().fold(0, |m, &k| m | 1 << k);
        for s in 0..seeds {
            let (a, b) = (&runs[get(&runs, fi, s, Kind::Forbid)].front, &runs[get(&runs, fi, s, Kind::Free)].front);
            if !adds(b, a, false).iter().any(|q| q.out.pots_gone() > 0) {
                continue;
            }
            let mut masks: Vec<u16> = slots.iter().flat_map(|&k| [1 << k, all & !(1 << k)]).filter(|&m| m != 0 && m != all).collect();
            masks.sort_unstable();
            masks.dedup();
            sub_jobs.extend(masks.into_iter().map(|m| (fi, s, Kind::Subset(m | GAINED))));
            sub_jobs.push((fi, s, Kind::Control));
        }
    }
    println!("phase 1 {phase1:.0} s; {} subset runs", sub_jobs.len());
    let t2 = std::time::Instant::now();
    runs.extend(sub_jobs.par_iter().map(|&(fi, s, k)| run(&fights, fi, s, k, budget, &t)).collect::<Vec<_>>());
    let phase2 = t2.elapsed().as_secs_f64();

    let dp = Price::default();
    let fp = free();
    // per fight, one entry per seed
    let mut pot_add = [vec![vec![]; nf], vec![vec![]; nf]];
    // the label set (A + B + direct) holds a root-potion-spending point A does not cover (relic-blind, relic axis)
    let mut set_add = [vec![vec![]; nf], vec![vec![]; nf]];
    let (mut noise_b, mut noise_a) = (vec![vec![]; nf], vec![vec![]; nf]);
    let (mut won_ab, mut won_a) = (vec![vec![]; nf], vec![vec![]; nf]);
    let mut matter = [0usize; 10];
    let mut sizes: Vec<[usize; 6]> = Vec::new(); // A, B, direct (relics, relic-blind)
    let mut pool_sizes: Vec<[usize; 4]> = Vec::new(); // A + B, label set
    let (mut d1, mut d2, mut d3) = (vec![vec![]; nf], vec![vec![]; nf], vec![vec![]; nf]);
    let (mut below2, mut below3) = (0, 0);
    let mut below: Vec<(f32, u32, u32, bool, bool)> = Vec::new();
    let mut a_spent = 0;
    let mut nopot_diff = 0;
    let mut evicted = 0;
    let mut out_file = std::env::var("OUT").ok().map(|p| std::io::BufWriter::new(std::fs::File::create(p).unwrap()));
    let lines_dir = std::env::var("LINES").ok();
    let mut written = 0;
    for r in &runs {
        evicted += r.front.evicted;
        if let Some(w) = out_file.as_mut() {
            for q in &r.front.pts {
                let o = &q.out;
                let rec = json!({"fight": fights[r.fi].0, "seed": r.s, "kind": format!("{:?}", r.kind), "steps": q.steps, "end": format!("{:?}", o.end),
                    "hp": o.hp, "max_hp_delta": o.max_hp_delta, "gold_delta": o.gold_delta, "pots_root": o.pots_root, "pots_kept": o.pots_kept,
                    "cards_held": o.cards_held, "upgrades": o.upgrades, "growth": o.growth, "dummy": o.dummy, "relics": o.relics, "len": q.line.len(), "v": o.price(if r.kind == Kind::Direct { &dp } else { &fp })});
                writeln!(w, "{rec}").unwrap();
            }
        }
    }
    for fi in 0..nf {
        let (idx, sj, cx) = &fights[fi];
        for s in 0..seeds {
            let a = &runs[get(&runs, fi, s, Kind::Forbid)].front;
            let b = &runs[get(&runs, fi, s, Kind::Free)].front;
            let d = &runs[get(&runs, fi, s, Kind::Direct)];
            for (rel, slot) in pot_add.iter_mut().enumerate() {
                slot[fi].push(adds(b, a, rel == 1).iter().any(|q| q.out.pots_gone() > 0));
            }
            let pa = adds(b, a, false);
            noise_b[fi].push(pa.iter().any(|q| q.out.pots_gone() == 0));
            noise_a[fi].push(adds(a, b, false).iter().any(|q| q.out.pots_gone() == 0));
            let m = pa.iter().filter(|q| q.out.pots_gone() > 0).fold(0u16, |m, q| m | (q.out.pots_root & !q.out.pots_kept));
            matter[m.count_ones() as usize] += (m != 0) as usize;
            won_ab[fi].push(won(a) || won(b));
            won_a[fi].push(won(a));
            a_spent += a.pts.iter().any(|q| q.out.pots_gone() > 0) as usize;
            if k_of(fi) == 0 && (a.pts.len() != b.pts.len() || best(&[a], &fp) != best(&[b], &fp)) {
                nopot_diff += 1;
            }
            let df = &d.front;
            sizes.push([a.pts.len(), a.no_relic_front().len(), b.pts.len(), b.no_relic_front().len(), df.pts.len(), df.no_relic_front().len()]);
            let ab = pooled(&[a, b], &fp);
            let set = pooled(&[a, b, df], &fp);
            pool_sizes.push([ab.pts.len(), ab.no_relic_front().len(), set.pts.len(), set.no_relic_front().len()]);
            for (rel, slot) in set_add.iter_mut().enumerate() {
                slot[fi].push(adds(&set, a, rel == 1).iter().any(|q| q.out.pots_gone() > 0));
            }
            let (pb, ps) = (best(&[a, b], &dp), best(&[&set], &dp));
            assert!(ps >= d.v[0], "fight {idx} s{s}: label set best {ps} < direct {}", d.v[0]);
            d1[fi].push((ps - d.v[0]) as f64);
            d2[fi].push((pb - d.v[1]) as f64);
            d3[fi].push((ps - d.v[2]) as f64);
            below2 += (pb < d.v[1]) as usize;
            below3 += (ps < d.v[2]) as usize;
            if ps < d.v[2] {
                let gone = |q: Option<&Point>| q.map_or(0, |q| q.out.pots_gone());
                let pq = set.best(&dp);
                let dq = d.front.best(&dp);
                below.push((d.v[2] - ps, gone(pq), gone(dq), pq.map_or(false, |q| q.out.end == End::Win), d.won_at[2]));
            }
            if let (Some(dir), 0) = (&lines_dir, s) {
                let mut w = |name: String, q: &Point| {
                    write_line(dir, &name, sj, cx, &q.line);
                    written += 1;
                };
                if let Some(q) = a.best(&dp).filter(|q| q.out.end == End::Win) {
                    w(format!("forbid_{idx}"), q);
                }
                if let Some(q) = pa.iter().filter(|q| q.out.pots_gone() > 0).max_by(|x, y| x.out.price(&dp).total_cmp(&y.out.price(&dp))) {
                    w(format!("potions_{idx}"), q);
                }
                if dummy[fi] {
                    for (nm, f) in [("forbid", a), ("free", b)] {
                        if let Some(q) = f.pts.iter().find(|q| q.out.end == End::Win) {
                            w(format!("dummykill_{nm}_{idx}"), q);
                        }
                        if let Some(q) = f.pts.iter().find(|q| q.out.end == End::Timeout) {
                            w(format!("dummytimeout_{nm}_{idx}"), q);
                        }
                    }
                }
                if a.best(&dp).is_some_and(|q| q.out.dead()) {
                    w(format!("notwon_forbid_{idx}"), a.best(&dp).unwrap());
                }
            }
        }
    }
    let all = |_: usize| true;
    println!("== {nf} fights x {seeds} seeds, budget {budget}; se over fights; adds = a B point no A point is weakly above");
    println!("B adds a root-potion-spending point, relic-blind: all {} | >= 1 root potion {} | won (A or B) {} | won by A {} | not Dummy {}",
        frac(&pot_add[0], &all), frac(&pot_add[0], &|fi| k_of(fi) > 0), frac_won(&pot_add[0], &won_ab), frac_won(&pot_add[0], &won_a), frac(&pot_add[0], &|fi| !dummy[fi]));
    println!("  with the relic axis (saved relic properties): all {} | won (A or B) {}", frac(&pot_add[1], &all), frac_won(&pot_add[1], &won_ab));
    println!("label set (A + B + direct) adds a root-potion-spending point over A: relic-blind {} | relic axis {}", frac(&set_add[0], &all), frac(&set_add[1], &all));
    println!("search noise (relic-blind, all root potions kept): B point A misses {} | A point B misses {}", frac(&noise_b, &all), frac(&noise_a, &all));
    println!("root potions spent by B's adding points (upper bound on those that matter): {:?} (index = count; (fight, seed) with any {})", &matter[1..4], matter.iter().sum::<usize>());
    println!("root potions per fight: {:?}", (0..4).map(|k| (0..nf).filter(|&fi| k_of(fi) == k).count()).collect::<Vec<_>>());
    println!("A ends with a root potion gone (auto-consumed): {a_spent} (fight, seed); fights with no root potions where A and B fronts differ: {nopot_diff}");
    let stat = |xs: Vec<usize>| {
        let mut v = xs.clone();
        v.sort_unstable();
        format!("mean {:.1} median {} p90 {} max {}", v.iter().sum::<usize>() as f64 / v.len() as f64, v[v.len() / 2], v[v.len() * 9 / 10], v[v.len() - 1])
    };
    let col = |v: &[[usize; 6]], i: usize| stat(v.iter().map(|x| x[i]).collect());
    println!("set sizes per run: A {} / relic-blind {} | B {} / relic-blind {} | direct {} / relic-blind {}", col(&sizes, 0), col(&sizes, 1), col(&sizes, 2), col(&sizes, 3), col(&sizes, 4), col(&sizes, 5));
    println!("pooled A + B per (fight, seed): {} / relic-blind {} | label set A + B + direct {} / relic-blind {}; points evicted by the cap {evicted}", stat(pool_sizes.iter().map(|x| x[0]).collect()),
        stat(pool_sizes.iter().map(|x| x[1]).collect()), stat(pool_sizes.iter().map(|x| x[2]).collect()), stat(pool_sizes.iter().map(|x| x[3]).collect()));
    // pooled over seeds per fight
    let mut seed_pool = vec![];
    let mut seed_pool_sz = vec![];
    for fi in 0..nf {
        let fa: Vec<&Front> = (0..seeds).map(|s| &runs[get(&runs, fi, s, Kind::Forbid)].front).collect();
        let fb: Vec<&Front> = (0..seeds).map(|s| &runs[get(&runs, fi, s, Kind::Free)].front).collect();
        let (pa, pb) = (pooled(&fa, &fp), pooled(&fb, &fp));
        seed_pool.push(vec![adds(&pb, &pa, false).iter().any(|q| q.out.pots_gone() > 0)]);
        let all_p = pooled(&[&pa, &pb], &fp);
        seed_pool_sz.push([all_p.pts.len(), all_p.no_relic_front().len()]);
    }
    println!("pooled over {seeds} seeds per fight: B adds a potion-spending point {} | set size {} / relic-blind {}", frac(&seed_pool, &all),
        stat(seed_pool_sz.iter().map(|x| x[0]).collect()), stat(seed_pool_sz.iter().map(|x| x[1]).collect()));
    let gate = |d: &[Vec<f64>]| {
        let xs: Vec<f64> = d.iter().map(|v| v.iter().sum::<f64>() / v.len() as f64).collect();
        let (m, se) = mean_se(&xs);
        format!("{m:+.4} +- {se:.4}")
    };
    println!("gate (default price): label set best - direct at {budget}: {} (>= 0 asserted per (fight, seed)) | equal total budget: set - direct at {}: {} ({below3} (fight, seed) below) | A + B - direct at {}: {} ({below2} below)",
        gate(&d1), 3 * budget, gate(&d3), 2 * budget, gate(&d2));
    {
        let mut sh: Vec<f32> = below.iter().map(|x| x.0).collect();
        sh.sort_by(f32::total_cmp);
        let c = |f: &dyn Fn(&(f32, u32, u32, bool, bool)) -> bool| below.iter().filter(|x| f(x)).count();
        if !sh.is_empty() {
            println!("set below direct at {}: shortfall median {:.4} p90 {:.4} max {:.4}; root potions spent set best < direct {} = {} > {}; win set / direct: both {} only direct {} only set {} neither {}", 3 * budget, sh[sh.len() / 2], sh[sh.len() * 9 / 10], sh[sh.len() - 1],
                c(&|x| x.1 < x.2), c(&|x| x.1 == x.2), c(&|x| x.1 > x.2), c(&|x| x.3 && x.4), c(&|x| !x.3 && x.4), c(&|x| x.3 && !x.4), c(&|x| !x.3 && !x.4));
        }
    }
    for fi in (0..nf).filter(|&fi| dummy[fi]) {
        let cnt = |k: Kind, e: End| (0..seeds).filter(|&s| runs[get(&runs, fi, s, k)].front.pts.iter().any(|q| q.out.end == e)).count();
        let dk = (0..seeds).filter(|&s| runs[get(&runs, fi, s, Kind::Direct)].won_at[0]).count();
        println!("Dummy f{} {}: kill A {}/{seeds} B {}/{seeds} direct@{budget} {dk}/{seeds}; time-out kept A {} B {}", fights[fi].0, fights[fi].1["encounter"].as_str().unwrap(),
            cnt(Kind::Forbid, End::Win), cnt(Kind::Free, End::Win), cnt(Kind::Forbid, End::Timeout), cnt(Kind::Free, End::Timeout));
    }
    // subsets, with one unconstrained control run per group on another seed (restart noise)
    let mut groups: Vec<(usize, u64)> = sub_jobs.iter().map(|j| (j.0, j.1)).collect();
    groups.dedup();
    let pot = |f: &Front, ab: &Front| -> [bool; 2] {
        let v = adds(f, ab, false);
        [v.iter().any(|q| q.out.pots_gone() > 0), v.iter().any(|q| q.out.pots_gone() == 0)]
    };
    let (mut sub_add, mut ctl_add, mut sub_add_rel) = ([0; 2], [0; 2], 0);
    let (mut need_runs, mut need_pot) = (Vec::new(), Vec::new());
    for &(fi, s) in &groups {
        let a = &runs[get(&runs, fi, s, Kind::Forbid)].front;
        let b = &runs[get(&runs, fi, s, Kind::Free)].front;
        let ab = pooled(&[a, b], &fp);
        let ctl = &runs[get(&runs, fi, s, Kind::Control)].front;
        let group: Vec<&Run> = runs.iter().filter(|r| r.fi == fi && r.s == s && matches!(r.kind, Kind::Forbid | Kind::Free | Kind::Subset(_))).collect();
        for r in group.iter().filter(|r| matches!(r.kind, Kind::Subset(_))) {
            let x = pot(&r.front, &ab);
            (0..2).for_each(|i| sub_add[i] += x[i] as usize);
            sub_add_rel += !adds(&r.front, &ab, true).is_empty() as usize;
        }
        let x = pot(ctl, &ab);
        (0..2).for_each(|i| ctl_add[i] += x[i] as usize);
        // a run is needed if it holds a point (a root-potion-spending point) no other run of the group covers (relic-blind)
        let (mut need, mut needp) = (0, 0);
        for (i, r) in group.iter().enumerate() {
            let others = pooled(&group.iter().enumerate().filter(|(j, _)| *j != i).map(|(_, g)| &g.front).collect::<Vec<_>>(), &fp);
            let x = pot(&r.front, &others);
            need += (x[0] || x[1]) as usize;
            needp += x[0] as usize;
        }
        need_runs.push(need);
        need_pot.push(needp);
        if let (Some(dir), 0) = (&lines_dir, s) {
            for r in group.iter().filter(|r| matches!(r.kind, Kind::Subset(_))) {
                if let Some(q) = adds(&r.front, &ab, false).first() {
                    let Kind::Subset(m) = r.kind else { unreachable!() };
                    write_line(dir, &format!("subset_{}_{:x}", fights[fi].0, m & !GAINED), &fights[fi].1, &fights[fi].2, &q.line);
                    written += 1;
                }
            }
        }
    }
    let nsub = sub_jobs.iter().filter(|j| matches!(j.2, Kind::Subset(_))).count();
    println!("subsets: {} (fight, seed) groups, {nsub} runs; runs adding a point A + B miss (relic-blind): potion-spending {} / no root potion spent {} ({sub_add_rel} any, with relics) | control (potions free, other seed, {} runs): {} / {}",
        groups.len(), sub_add[0], sub_add[1], groups.len(), ctl_add[0], ctl_add[1]);
    let st = |v: Vec<usize>| if v.is_empty() { "n/a".to_string() } else { stat(v) };
    println!("runs of A, B, subsets holding a point no other covers, per group: any {} | potion-spending {}", st(need_runs), st(need_pot));
    let secs = |k: &dyn Fn(Kind) -> bool| runs.iter().filter(|r| k(r.kind)).map(|r| r.secs).sum::<f64>();
    println!("cost: phase 1 {phase1:.0} s wall, phase 2 {phase2:.0} s wall; thread-seconds A {:.0} B {:.0} direct (to {}) {:.0} subsets {:.0} control {:.0}",
        secs(&|k| k == Kind::Forbid), secs(&|k| k == Kind::Free), 3 * budget, secs(&|k| k == Kind::Direct), secs(&|k| matches!(k, Kind::Subset(_))), secs(&|k| k == Kind::Control));
    if lines_dir.is_some() {
        println!("{written} oracle lines written");
    }
}

fn frac_won(x: &[Vec<bool>], won: &[Vec<bool>]) -> String {
    let sel: Vec<Vec<bool>> = x.iter().zip(won).map(|(v, w)| v.iter().zip(w).filter(|(_, &w)| w).map(|(&b, _)| b).collect()).collect();
    frac(&sel, &|_| true)
}
