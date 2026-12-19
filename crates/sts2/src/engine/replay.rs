use crate::state::*;
use crate::util::ArrayVec;

use super::Action;

pub enum ReplayAnswer {
    Cards(ArrayVec<CardIdx, 16>),
    Captured,
    Unavailable,
}

impl Combat {
    pub(crate) fn step_replayed(&mut self, a: Action) -> bool {
        if self.replay.as_ref().is_some_and(|r| r.at_prompt) {
            if !matches!(a, Action::Pick { .. } | Action::Confirm) {
                return false;
            }
            let ok = self.step_inner(a);
            if ok && self.replay.as_ref().is_some_and(|r| r.done) {
                return self.replay_rerun();
            }
            return ok;
        }
        self.run_replayed(a, ArrayVec::new())
    }

    fn run_replayed(&mut self, a: Action, answers: ArrayVec<ArrayVec<u8, 16>, 6>) -> bool {
        debug_assert!(self.replay.is_none());
        let mut rp = match REPLAYS.with(|p| p.borrow_mut().pop()) {
            Some(mut b) => {
                b.s0.clone_from(self);
                (b.action, b.answers, b.pos, b.at_prompt, b.done) = (a, answers, 0, false, false);
                b
            }
            None => Box::new(Replay { s0: self.clone(), action: a, answers, pos: 0, at_prompt: false, done: false, capture: None }),
        };
        debug_assert!(rp.capture.is_none());
        self.replay = Some(rp);
        let ok = self.step_inner(a);
        rp = self.replay.take().unwrap();
        match rp.capture.take() {
            Some(mut s1) => {
                crate::util::take_overflow();
                rp.at_prompt = true;
                rp.pos = 0;
                s1.replay = Some(rp);
                core::mem::swap(self, &mut *s1);
                recycle_combat(s1);
                true
            }
            None => {
                recycle_replay(rp);
                ok
            }
        }
    }

    fn replay_rerun(&mut self) -> bool {
        let mut rp = self.replay.take().unwrap();
        let sel = self.decision.as_ref().map(|d| d.selected).unwrap_or_default();
        rp.answers.push(sel);
        core::mem::swap(self, &mut rp.s0);
        let (action, answers) = (rp.action, rp.answers);
        recycle_replay(rp);
        self.run_replayed(action, answers)
    }

    pub fn replay_prompt(&mut self) -> ReplayAnswer {
        let Some(rp) = self.replay.as_mut() else { return ReplayAnswer::Unavailable };
        if rp.at_prompt {
            return ReplayAnswer::Unavailable;
        }
        let Some(d) = self.decision.as_ref() else { return ReplayAnswer::Unavailable };
        if (rp.pos as usize) < rp.answers.len() {
            let ans = rp.answers[rp.pos as usize];
            rp.pos += 1;
            let mut cards = ArrayVec::new();
            for &i in ans.iter() {
                let Some(&c) = d.cands.as_slice().get(i as usize) else { return ReplayAnswer::Unavailable };
                cards.push(c);
            }
            self.decision = None;
            return ReplayAnswer::Cards(cards);
        }
        if rp.capture.is_none() {
            self.sync_overflow();
            let held = self.replay.take();
            let mut s1 = boxed_combat(self);
            self.replay = held;
            s1.stage = Stage::AwaitChoice;
            self.replay.as_mut().unwrap().capture = Some(s1);
        }
        self.decision = None;
        ReplayAnswer::Captured
    }
}

// Recycled snapshot boxes: a `Combat` (~26 KB) is past the Windows low-fragmentation heap, so a fresh box per replayed step
// serialises every thread on the process heap lock (a fight that generates a Stratagem: x16 threads 3.7x slower per job than pooled).
thread_local! {
    static REPLAYS: core::cell::RefCell<Vec<Box<Replay>>> = const { core::cell::RefCell::new(Vec::new()) };
    static COMBATS: core::cell::RefCell<Vec<Box<Combat>>> = const { core::cell::RefCell::new(Vec::new()) };
}
const POOL_CAP: usize = 32;

pub(crate) fn boxed_combat(src: &Combat) -> Box<Combat> {
    match COMBATS.with(|p| p.borrow_mut().pop()) {
        Some(mut b) => {
            (*b).clone_from(src);
            b
        }
        None => Box::new(src.clone()),
    }
}

pub(crate) fn recycle_combat(mut b: Box<Combat>) {
    if let Some(r) = b.replay.take() {
        recycle_replay(r);
    }
    COMBATS.with(|p| {
        let mut p = p.borrow_mut();
        if p.len() < POOL_CAP {
            p.push(b);
        }
    });
}

pub(crate) fn boxed_replay(src: &Replay) -> Box<Replay> {
    match REPLAYS.with(|p| p.borrow_mut().pop()) {
        Some(mut b) => {
            (*b).clone_from(src);
            b
        }
        None => Box::new(src.clone()),
    }
}

pub(crate) fn recycle_replay(mut b: Box<Replay>) {
    if let Some(c) = b.capture.take() {
        recycle_combat(c);
    }
    if let Some(r) = b.s0.replay.take() {
        recycle_replay(r);
    }
    REPLAYS.with(|p| {
        let mut p = p.borrow_mut();
        if p.len() < POOL_CAP {
            p.push(b);
        }
    });
}

/// `dst.clone_from(src)` through the pools.
pub(crate) fn clone_replay_from(dst: &mut Option<Box<Replay>>, src: &Option<Box<Replay>>) {
    match (dst.as_mut(), src) {
        (Some(d), Some(s)) => (**d).clone_from(s),
        (None, Some(s)) => *dst = Some(boxed_replay(s)),
        (Some(_), None) => recycle_replay(dst.take().unwrap()),
        (None, None) => {}
    }
}

impl Clone for Replay {
    fn clone(&self) -> Replay {
        Replay { s0: self.s0.clone(), action: self.action, answers: self.answers, pos: self.pos, at_prompt: self.at_prompt, done: self.done, capture: self.capture.as_deref().map(boxed_combat) }
    }

    fn clone_from(&mut self, src: &Replay) {
        self.s0.clone_from(&src.s0);
        (self.action, self.answers, self.pos, self.at_prompt, self.done) = (src.action, src.answers, src.pos, src.at_prompt, src.done);
        match (self.capture.as_mut(), &src.capture) {
            (Some(d), Some(s)) => (**d).clone_from(s),
            (None, Some(s)) => self.capture = Some(boxed_combat(s)),
            (Some(_), None) => recycle_combat(self.capture.take().unwrap()),
            (None, None) => {}
        }
    }
}
