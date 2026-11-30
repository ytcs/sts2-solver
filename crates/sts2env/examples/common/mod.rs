//! Shared by the finder examples: eval fights seeded as the game seeds them (scenario seed string, so lines replay in the
//! oracle), line replay, oracle scripts.
#![allow(dead_code)]
use serde_json::{json, Value};
use sts2env::exact::objective::end_of;
use sts2env::exact::{Outcome, Price, Root};
use sts2sim::state::Stage;
use sts2sim::types::NO;
use sts2sim::{Action, Combat};

/// `data/train/eval.json` fights (index, scenario json, root state): the first `n` that convert, filtered by eval index
/// (`only`, empty = all), first index `from`, and an encounter substring to skip (empty = none).
pub fn eval_fights(n: usize, only: &[u64], from: usize, skip: &str) -> Vec<(usize, Value, Combat)> {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../data/train/eval.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    v.as_array()
        .unwrap()
        .iter()
        .enumerate()
        .filter(|(i, sj)| (only.is_empty() || only.contains(&(*i as u64))) && *i >= from && (skip.is_empty() || !sj["encounter"].as_str().unwrap_or("").contains(skip)))
        .filter_map(|(i, sj)| Some((i, sj.clone(), combat_of(sj)?)))
        .take(n)
        .collect()
}

/// The fight a scenario json describes (`None`: it does not convert).
pub fn combat_of(sj: &Value) -> Option<Combat> {
    let (sc, ex) = sts2diff::convert::scenario_ex(sj).ok()?;
    sc.validate().ok()?;
    Combat::try_new_with(&sc, &ex).ok()
}

/// `line` replayed from `cx`: its end vector and end state (an empty line: a loss at the root).
pub fn replay(cx: &Combat, line: &[Action], p: &Price) -> (Outcome, Combat) {
    let mut c = cx.clone();
    if line.is_empty() {
        return (Outcome::default(), c);
    }
    for &a in line {
        assert!(end_of(&c, p).is_none() && c.step(a), "line does not replay");
    }
    let e = end_of(&c, p).expect("line ends the fight");
    (Outcome::of(&c, &Root::of(cx), e), c)
}

/// `replay`'s price under `p`.
pub fn replayed(cx: &Combat, line: &[Action], p: &Price) -> (f32, Combat) {
    let (o, c) = replay(cx, line, p);
    (if line.is_empty() { p.loss } else { o.price(p) }, c)
}

fn target(c: &Combat, t: u8) -> Result<Value, String> {
    if t == NO {
        return Ok(Value::Null);
    }
    c.enemies.iter().position(|&e| e == t).map(|i| json!(i)).ok_or_else(|| "ally target".to_string())
}

/// The oracle script of `line`: picks in the game's option order, one `choose` per decision.
pub fn script(cx: &Combat, line: &[Action]) -> Result<Vec<Value>, String> {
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

/// Writes `line` as the oracle scenario `dir/name.scenario.json` (the fight's scenario with a `script`).
pub fn write_line(dir: &str, name: &str, sj: &Value, cx: &Combat, line: &[Action]) {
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
}

pub fn mean_se(xs: &[f64]) -> (f64, f64) {
    let n = xs.len() as f64;
    let m = xs.iter().sum::<f64>() / n;
    let var = xs.iter().map(|x| (x - m).powi(2)).sum::<f64>() / (n - 1.0).max(1.0);
    (m, (var / n).sqrt())
}
