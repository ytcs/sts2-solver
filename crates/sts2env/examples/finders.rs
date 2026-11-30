//! Finder bake-off on `data/train/eval.json`, fights seeded as the game seeds them (scenario seed string, so every line
//! replays in the oracle). Each (fight, finder, seed) is one run to the last mark, read at every mark; `ge-nrpa` runs once
//! per combo mark. Every reported value is the replay of its line from the root.
//! `finders <n_fights> <seeds> <marks,..> [combo_marks,..]`; env FIGHTS=i,j,.. (eval indices) restricts the fights,
//! USE=name,.. restricts the finders, LINES=<dir> writes each won fight's best line as an oracle scenario with a script. Threads from RAYON_NUM_THREADS.
use rayon::prelude::*;
use serde_json::{json, Value};
use sts2env::exact::finders::{end_kind, find_at, Ends, Finder};
use sts2env::exact::objective::end_of;
use sts2env::exact::{Outcome, Price, Root};
use sts2sim::state::{Stage, PLAYER};
use sts2sim::types::NO;
use sts2sim::{Action, Combat};

const FINDERS: [(&str, Finder); 4] = [
    ("random", Finder::Random),
    ("nrpa", Finder::Nrpa { level: 2, iters: 32 }),
    ("go-explore", Finder::GoExplore { explore: 20 }),
    ("ge-win", Finder::GeWin { explore: 20, level: 2, iters: 32 }),
];
const COMBO: Finder = Finder::GeNrpa { explore: 20, level: 2, iters: 32 };
// Aggregate steps/s on 16 threads measured on these finders (random 2.0M, NRPA 1.5M, Go-Explore 0.9M).
const RATE: f64 = 1.3e6;

fn replayed(cx: &Combat, line: &[Action], p: &Price) -> (f32, Combat) {
    let mut c = cx.clone();
    if line.is_empty() {
        return (p.loss, c);
    }
    for &a in line {
        assert!(end_of(&c, p).is_none() && c.step(a), "line does not replay");
    }
    let e = end_of(&c, p).expect("line ends the fight");
    (Outcome::of(&c, &Root::of(cx), e).price(p), c)
}

fn target(c: &Combat, t: u8) -> Result<Value, String> {
    if t == NO {
        return Ok(Value::Null);
    }
    c.enemies.iter().position(|&e| e == t).map(|i| json!(i)).ok_or_else(|| "ally target".to_string())
}

/// The oracle script of `line`: picks in the game's option order, one `choose` per decision.
fn script(cx: &Combat, line: &[Action]) -> Result<Vec<Value>, String> {
    let mut c = cx.clone();
    let mut out = Vec::new();
    let mut open: Option<Vec<u8>> = None;
    for &a in line {
        match a {
            Action::Pick { idx } => {
                let d = c.decision.as_ref().ok_or("pick without a decision")?;
                open.get_or_insert_with(Vec::new).push(c.decision_view(d)[idx as usize]);
            }
            Action::Confirm => {
                open.get_or_insert_with(Vec::new);
            }
            Action::EndTurn => out.push(json!({"end_turn": true})),
            Action::PlayCard { hand_pos, target: t } => out.push(json!({"play": {"hand_pos": hand_pos, "target": target(&c, t)?}})),
            Action::UsePotion { slot, target: t } => out.push(json!({"use_potion": {"slot": slot, "target": target(&c, t)?}})),
            Action::DiscardPotion { .. } => return Err("potion discard".into()),
        }
        let seq = c.decision_seq;
        assert!(c.step(a));
        if open.is_some() && (c.stage != Stage::AwaitChoice || c.decision_seq != seq) {
            out.push(json!({"choose": open.take()}));
        }
    }
    Ok(out)
}

struct Job {
    fight: usize,
    finder: usize,
    /// Combo mark; 0 for a finder run.
    mark: u64,
    /// One value per mark (finders) or one (combo).
    v: Vec<f32>,
    line: Vec<Action>,
    ends: Ends,
}

fn mean_se(xs: &[f64]) -> (f64, f64) {
    let n = xs.len() as f64;
    let m = xs.iter().sum::<f64>() / n;
    let var = xs.iter().map(|x| (x - m).powi(2)).sum::<f64>() / (n - 1.0).max(1.0);
    (m, (var / n).sqrt())
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let n: usize = args.first().map_or(100, |a| a.parse().unwrap());
    let seeds: u64 = args.get(1).map_or(5, |a| a.parse().unwrap());
    let list = |s: Option<&String>| -> Vec<u64> { s.map_or(vec![], |s| s.split(',').filter(|x| !x.is_empty()).map(|x| x.parse().unwrap()).collect()) };
    let marks = list(args.get(2));
    let combo = list(args.get(3));
    let only: Vec<u64> = list(std::env::var("FIGHTS").ok().as_ref());
    let use_f = std::env::var("USE").unwrap_or_default();
    let from: usize = std::env::var("FROM").map_or(0, |s| s.parse().unwrap());
    let skip = std::env::var("EXCLUDE").unwrap_or_default();
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../data/train/eval.json");
    let v: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let fights: Vec<(usize, Value, Combat)> = v
        .as_array()
        .unwrap()
        .iter()
        .enumerate()
        .filter(|(i, sj)| (only.is_empty() || only.contains(&(*i as u64))) && *i >= from && (skip.is_empty() || !sj["encounter"].as_str().unwrap_or("").contains(&skip)))
        .filter_map(|(i, sj)| {
            let (sc, ex) = sts2diff::convert::scenario_ex(sj).ok()?;
            sc.validate().ok()?;
            Some((i, sj.clone(), Combat::try_new_with(&sc, &ex).ok()?))
        })
        .take(n)
        .collect();
    let p = Price::default();
    let mut jobs: Vec<(usize, usize, u64, u64)> = Vec::new();
    for fi in 0..fights.len() {
        for s in 0..seeds {
            for f in (0..FINDERS.len()).filter(|&f| use_f.is_empty() || use_f.split(',').any(|n| n == FINDERS[f].0)) {
                jobs.push((fi, f, s, 0));
            }
            for &m in &combo {
                jobs.push((fi, FINDERS.len(), s, m));
            }
        }
    }
    let total: f64 = jobs.iter().map(|j| if j.1 < FINDERS.len() { *marks.last().unwrap() } else { j.3 } as f64).sum();
    println!("{} fights x {seeds} seeds, marks {marks:?}, combo {combo:?}: {} jobs, {:.2e} sim steps, estimate {:.0} min", fights.len(), jobs.len(), total, total / RATE / 60.0);
    jobs.sort_by_key(|j| std::cmp::Reverse(if j.1 < FINDERS.len() { *marks.last().unwrap() } else { j.3 }));
    let t = std::time::Instant::now();
    let done: Vec<Job> = jobs
        .par_iter()
        .map(|&(fi, f, s, m)| {
            let (idx, _, cx) = &fights[fi];
            let seed = (*idx as u64) << 8 | s;
            let (fd, ms) = if f < FINDERS.len() { (FINDERS[f].1, marks.as_slice()) } else { (COMBO, std::slice::from_ref(&m)) };
            let (found, ends) = find_at(cx, fd, &p, ms, seed + 1);
            let v: Vec<f32> = found
                .iter()
                .map(|r| {
                    let rv = replayed(cx, &r.line, &p).0;
                    assert_eq!(rv, r.value, "fight {idx}: reported value differs from the replay");
                    rv
                })
                .collect();
            let name = if f < FINDERS.len() { FINDERS[f].0.to_string() } else { format!("ge-nrpa@{m}") };
            println!("job f{idx} {name} s{s} v {v:?} ends {:?} closest {:?} missing {:?} at {:.0}s", ends.n, ends.closest, ends.missing, t.elapsed().as_secs_f64());
            Job { fight: fi, finder: f, mark: m, v, line: found.last().unwrap().line.clone(), ends }
        })
        .collect();
    println!("{} jobs in {:.0} s", done.len(), t.elapsed().as_secs_f64());
    let nf = fights.len();
    // per fight, seed-averaged value and win rate of a column (finder at mark k, or combo at mark m)
    let col = |f: usize, pick: &dyn Fn(&Job) -> Option<f32>| -> Vec<(f64, f64)> {
        (0..nf)
            .map(|fi| {
                let vs: Vec<f32> = done.iter().filter(|j| j.fight == fi && j.finder == f).filter_map(pick).collect();
                (vs.iter().map(|&x| x as f64).sum::<f64>() / vs.len() as f64, vs.iter().filter(|&&x| x > 0.0).count() as f64 / vs.len() as f64)
            })
            .collect()
    };
    let mut cols: Vec<(String, Vec<(f64, f64)>)> = Vec::new();
    for (f, (name, _)) in FINDERS.iter().enumerate() {
        if !done.iter().any(|j| j.finder == f) {
            continue;
        }
        for (k, m) in marks.iter().enumerate() {
            cols.push((format!("{name}@{m}"), col(f, &|j: &Job| Some(j.v[k]))));
        }
    }
    for &m in &combo {
        let nm = format!("ge-nrpa@{m}");
        cols.push((nm, col(FINDERS.len(), &|j: &Job| (j.mark == m).then(|| j.v[0]))));
    }
    println!("column: wins (seed-mean, of {nf}) | mean value +- se over fights");
    for (name, c) in &cols {
        let w: f64 = c.iter().map(|x| x.1).sum();
        let (m, se) = mean_se(&c.iter().map(|x| x.0).collect::<Vec<_>>());
        println!("{name:<20} wins {w:>6.1} | value {m:.4} +- {se:.4}");
    }
    let get = |nm: &str| cols.iter().find(|c| c.0 == nm).map(|c| &c.1);
    let pair = |a: &str, b: &str| {
        let (Some(x), Some(y)) = (get(a), get(b)) else { return };
        let dw: Vec<f64> = x.iter().zip(y).map(|(p, q)| p.1 - q.1).collect();
        let (mw, sw) = mean_se(&dw);
        let both: Vec<f64> = x.iter().zip(y).filter(|(p, q)| p.1 == 1.0 && q.1 == 1.0).map(|(p, q)| p.0 - q.0).collect();
        let (mh, sh) = mean_se(&both);
        println!("{a} - {b}: wins {:+.2} +- {:.2} fights | value on {} fights both always win {mh:+.4} +- {sh:.4}", mw * nf as f64, sw * nf as f64, both.len());
    };
    for &m in &marks {
        pair(&format!("nrpa@{m}"), &format!("go-explore@{m}"));
        pair(&format!("nrpa@{m}"), &format!("random@{m}"));
        pair(&format!("go-explore@{m}"), &format!("random@{m}"));
    }
    for &m in &marks {
        pair(&format!("ge-win@{m}"), &format!("go-explore@{m}"));
        pair(&format!("ge-win@{m}"), &format!("ge-nrpa@{m}"));
    }
    for &m in &combo {
        pair(&format!("ge-nrpa@{m}"), &format!("nrpa@{m}"));
        pair(&format!("ge-nrpa@{m}"), &format!("go-explore@{m}"));
    }
    // per fight and column at its last budget: seeds won, value spread over the winning seeds
    let last = *marks.last().unwrap();
    let mut seed_cols: Vec<(String, usize, u64)> = FINDERS.iter().enumerate().filter(|(f, _)| done.iter().any(|j| j.finder == *f)).map(|(f, (n, _))| (format!("{n}@{last}"), f, 0)).collect();
    seed_cols.extend(combo.iter().map(|&m| (format!("ge-nrpa@{m}"), FINDERS.len(), m)));
    for (name, f, m) in &seed_cols {
        let (mut always, mut never, mut spread) = (0, 0, Vec::new());
        let mut split = Vec::new();
        for (fi, (idx, _, _)) in fights.iter().enumerate() {
            let vs: Vec<f32> = done.iter().filter(|j| j.fight == fi && j.finder == *f && j.mark == *m).map(|j| *j.v.last().unwrap()).collect();
            let wins: Vec<f32> = vs.iter().copied().filter(|&x| x > 0.0).collect();
            if wins.len() == vs.len() {
                always += 1;
                spread.push((wins.iter().fold(f32::MIN, |a, &b| a.max(b)) - wins.iter().fold(f32::MAX, |a, &b| a.min(b))) as f64);
            } else if wins.is_empty() {
                never += 1;
            } else {
                split.push(format!("f{idx} {}/{}", wins.len(), vs.len()));
            }
        }
        let (ms, _) = mean_se(&spread);
        let mx = spread.iter().fold(0.0f64, |a, &b| a.max(b));
        println!("{name}: won by every seed {always}, by none {never}, split {} [{}] | value spread on always-won: mean {ms:.4} max {mx:.4}", split.len(), split.join(", "));
    }
    for (name, _) in FINDERS {
        for w in marks.windows(2) {
            pair(&format!("{name}@{}", w[1]), &format!("{name}@{}", w[0]));
        }
    }
    let lines_dir = std::env::var("LINES").ok();
    let names = ["win", "death", "timeout", "turn-cap", "loop", "missing", "overflow"];
    let mut lost = 0;
    for (fi, (idx, sj, cx)) in fights.iter().enumerate() {
        let mine: Vec<&Job> = done.iter().filter(|j| j.fight == fi).collect();
        let best = mine.iter().max_by(|a, b| a.v.last().unwrap().total_cmp(b.v.last().unwrap())).unwrap();
        let (bv, end) = replayed(cx, &best.line, &p);
        let write = |name: String, line: &[Action]| {
            let Some(dir) = &lines_dir else { return };
            let mut sc = sj.clone();
            sc.as_object_mut().unwrap().remove("policy");
            match script(cx, line) {
                Ok(s) => {
                    sc["script"] = Value::Array(s);
                    sc["name"] = json!(name);
                    std::fs::write(format!("{dir}/{name}.scenario.json"), serde_json::to_string(&sc).unwrap()).unwrap();
                }
                Err(e) => println!("{name}: no oracle script ({e})"),
            }
        };
        if bv > 0.0 {
            write(format!("line_{idx}"), &best.line);
            continue;
        }
        lost += 1;
        write(format!("lost_{idx}"), &best.line);
        if let Some(j) = mine.iter().filter(|j| j.ends.closest.is_some()).min_by_key(|j| j.ends.closest.unwrap().0) {
            write(format!("closest_{idx}"), &j.ends.closest_line);
        }
        let mut tally = [0u64; 7];
        let mut closest: Option<(i32, i32)> = None;
        let mut missing = None;
        for j in &mine {
            (0..7).for_each(|k| tally[k] += j.ends.n[k]);
            closest = match (closest, j.ends.closest) {
                (Some(a), Some(b)) => Some(if b.0 < a.0 { b } else { a }),
                (a, b) => a.or(b),
            };
            missing = missing.or(j.ends.missing);
        }
        let kind = if best.line.is_empty() { "no line".to_string() } else { format!("{:?}", end_kind(&end, &p).unwrap()) };
        let enemy_left: i32 = end.enemies.iter().map(|&e| end.cr(e).hp.max(0)).sum();
        let tl: Vec<String> = (0..7).filter(|&k| tally[k] > 0).map(|k| format!("{} {}", names[k], tally[k])).collect();
        let miss = missing.map(|(k, id)| format!(" missing {k:?} {}", match k {
            sts2sim::hooks::Kind::Card if id != u16::MAX => sts2sim::ids::card::NAMES[id as usize].to_string(),
            sts2sim::hooks::Kind::Power if id != u16::MAX => sts2sim::ids::power::NAMES[id as usize].to_string(),
            sts2sim::hooks::Kind::Relic => sts2sim::ids::relic::NAMES[id as usize].to_string(),
            sts2sim::hooks::Kind::Potion => sts2sim::ids::potion::NAMES[id as usize].to_string(),
            sts2sim::hooks::Kind::Monster => sts2sim::ids::monster::NAMES[id as usize].to_string(),
            _ => id.to_string(),
        })).unwrap_or_default();
        println!(
            "not won f{idx} at budget {last}: best line {kind} turn {} player hp {} enemy hp left {enemy_left} (start {}) | all ends: {} | closest enemy hp {:?}{miss}",
            end.player.turn_number,
            end.cr(PLAYER).hp,
            cx.enemies.iter().map(|&e| cx.cr(e).hp).sum::<i32>(),
            tl.join(", "),
            closest
        );
    }
    println!("{lost} of {nf} fights not won by any run at budget {last}");
}
