//! OPTIMISTIC key (possibly unsound: finders and measurement only, never a proof): discard as a sorted multiset, history ring
//! suffix as a multiset, CardIdx / power uid / orb uid / play serial relabelled.
use std::collections::HashMap;
use sts2sim::engine::{HKind, HIST_CAP};
use sts2sim::state::DecisionSource;
use sts2sim::types::NO;
use sts2sim::Combat;

pub fn ring_positions(c: &Combat) -> Vec<usize> {
    let n = c.hist_log.n as usize;
    let len = n.min(HIST_CAP);
    let t = c.player.turn_number;
    let mut v: Vec<usize> = (n - len..n).rev().map(|i| i % HIST_CAP).take_while(|&i| c.hist_log.entries[i].turn as i32 >= t - 1).collect();
    v.reverse();
    v
}

pub fn canon(cx: &Combat) -> Box<Combat> {
    let mut c = Box::new(cx.clone());
    canon_into(cx, &mut c);
    c
}

pub fn canon_into(cx: &Combat, c: &mut Combat) {
    c.clone_from(cx);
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
}

thread_local! {
    static SCRATCH: std::cell::RefCell<Option<Box<Combat>>> = const { std::cell::RefCell::new(None) };
}

pub fn optimistic(cx: &Combat) -> u128 {
    SCRATCH.with(|s| {
        let mut s = s.borrow_mut();
        let c = s.get_or_insert_with(|| Box::new(cx.clone()));
        canon_into(cx, c);
        super::key(c)
    })
}
