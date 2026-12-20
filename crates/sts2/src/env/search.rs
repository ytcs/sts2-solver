use rayon::prelude::*;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use crate::engine::{with_look_cache, ActionBuf, LookCache, ACTION_SPACE, LOOK_CACHE_ENTRIES};
use crate::observe::OBS_SIZE;
use crate::engine::{DamageResult, HKind, HistEntry, HistLog, HIST_CAP};
use crate::hooks::{CardPlay, Me};
use crate::state::{ArrowSlot, AutoQueue, Card, Creature, Decision, DecisionSource, History, MonsterState, Orb, PlayAmount, PlayCtx, PlayStep, PlayerState, Potion, PotionCtx, Power, Relic, RemovedPower, Replay, RngSet, RunGains, Stage, SuspPass};
use crate::types::Outcome;
use crate::util::ArrayVec;
use crate::{Action, Combat, Scenario, ScenarioExtras};

use super::{EnvError, OUTCOME_LOSS, OUTCOME_OVERFLOW, OUTCOME_TIMEOUT, OUTCOME_TRUNCATED, OUTCOME_UNIMPLEMENTED, OUTCOME_WIN, WORKER_STACK};

const NONE: u32 = u32::MAX;
pub const MAX_M: usize = 16;

pub const HEAD_BIN: i32 = 2;
pub const HEAD_NB: usize = 75;
pub const HEAD_NC: usize = HEAD_NB + 1;
pub const POT: usize = crate::state::MAX_POTIONS;
pub const EXTRA_GLOBAL_W: usize = 6;
pub const WORTH_EXTRA: usize = EXTRA_GLOBAL_W + 2 * super::N_SETUP_RELICS;

#[derive(Clone, Copy, Debug)]
pub struct Worth {
    pub table: bool,
    pub u: [f32; HEAD_NC],
    // added to u on a win per root potion still in its slot (potions priced by a later fight)
    pub pot: [[f32; HEAD_NC]; POT],
    pub has_pot: bool,
    // macro extras (global resource weights + setup-relic target bonuses)
    pub global_w: [f32; EXTRA_GLOBAL_W],
    pub relic_tgt: [f32; super::N_SETUP_RELICS],
    pub relic_bonus: [f32; super::N_SETUP_RELICS],
    pub has_extra: bool,
}

impl Worth {
    pub fn linear() -> Worth {
        Worth {
            table: false,
            u: [0.0; HEAD_NC],
            pot: [[0.0; HEAD_NC]; POT],
            has_pot: false,
            global_w: [0.0; EXTRA_GLOBAL_W],
            relic_tgt: [0.0; super::N_SETUP_RELICS],
            relic_bonus: [0.0; super::N_SETUP_RELICS],
            has_extra: false,
        }
    }
}

fn held(cx: &Combat, root: &Root) -> [bool; POT] {
    let now = pot_ids(cx);
    let mut o = [false; POT];
    for k in 0..POT {
        o[k] = root.pots[k] != u16::MAX && now[k] == root.pots[k];
    }
    o
}

fn pot_bonus(w: &Worth, held: &[bool; POT], class: usize) -> f32 {
    (0..POT).filter(|&k| held[k]).map(|k| w.pot[k][class]).sum()
}

fn end_class(hp: i32) -> usize {
    ((hp.max(0) + HEAD_BIN - 1) / HEAD_BIN).clamp(1, HEAD_NB as i32) as usize
}

fn pot_ids(cx: &Combat) -> [u16; POT] {
    let mut o = [u16::MAX; POT];
    for (k, p) in cx.player.potions.iter().enumerate().take(POT) {
        if let Some(p) = p {
            o[k] = p.id;
        }
    }
    o
}

// The root's run state the line-end costs compare against (unknown fields cost nothing).
#[derive(Clone, Copy, Debug)]
struct Root {
    pots: [u16; POT],
    gold: i32,
    mhp: i32,
    scen: u32,
    exact: super::outcome::Root,
}

impl Default for Root {
    fn default() -> Self {
        Root {
            pots: [u16::MAX; POT],
            gold: i32::MIN,
            mhp: i32::MIN,
            scen: 0,
            exact: super::outcome::Root { pots: [u16::MAX; POT], gold: 0, max_hp: 0, upgrades: 0, growth: 0, enchant_inc: 0 },
        }
    }
}

fn root_of(cx: &Combat, scen: u32, exact: super::outcome::Root) -> Root {
    Root { pots: pot_ids(cx), gold: cx.gold, mhp: cx.cr(crate::state::PLAYER).max_hp, scen, exact }
}

// Objective units: per root potion gone from its slot, per card a monster alive or escaped holds (returned only if it dies), per gold lost, per max HP lost.
fn spent_cost(cx: &Combat, root: &Root, cfg: &SearchCfg) -> f32 {
    let mut c = 0.0;
    if cfg.pot_cost != 0.0 {
        let now = pot_ids(cx);
        c += cfg.pot_cost * (0..POT).filter(|&k| root.pots[k] != u16::MAX && now[k] != root.pots[k]).count() as f32;
    }
    if cfg.stolen_cost != 0.0 {
        let held: i32 = cx.creatures.iter().skip(1).filter(|m| !m.is_dead()).map(|m| m.power_amount(crate::ids::power::SWIPE_POWER)).sum::<i32>()
            + cx.cards_escaped as i32;
        c += cfg.stolen_cost * held as f32;
    }
    if cfg.gold_cost != 0.0 && root.gold != i32::MIN {
        c += cfg.gold_cost * (root.gold - cx.gold).max(0) as f32;
    }
    if cfg.maxhp_cost != 0.0 && root.mhp != i32::MIN {
        c += cfg.maxhp_cost * (root.mhp - cx.cr(crate::state::PLAYER).max_hp).max(0) as f32;
    }
    c
}

fn end_score(cx: &Combat, oc: i8, r: f32, w: &Worth, root: &Root) -> f32 {
    if !w.table {
        return r;
    }
    match oc {
        // a worth table values the run state after the fight, which a time-out shares with a win (rewards are outside it)
        OUTCOME_WIN | OUTCOME_TIMEOUT => {
            let c = end_class(cx.cr(0).hp);
            let mut s = w.u[c] + if w.has_pot { pot_bonus(w, &held(cx, root), c) } else { 0.0 };
            if w.has_extra {
                let (_, res, goals) = super::EpisodeDetails::of(cx, &root.exact, oc);
                s += w.global_w[0] * res.pots_gained as f32
                    + w.global_w[1] * res.max_hp_delta as f32
                    + w.global_w[2] * res.gold_delta as f32
                    + w.global_w[3] * res.cards_lost as f32
                    + w.global_w[4] * res.deck_gain as f32
                    + w.global_w[5] * res.extra_rewards as f32;
                for k in 0..super::N_SETUP_RELICS {
                    if goals.relic_val[k] >= 0 && (goals.relic_val[k] as f32 - w.relic_tgt[k]).abs() < 0.5 {
                        s += w.relic_bonus[k];
                    }
                }
            }
            s
        }
        OUTCOME_LOSS => w.u[0],
        _ => 0.0,
    }
}

// A won fight cannot end above `ceiling` HP: win mass above it is valued at the ceiling, so no leaf beats winning now.
fn hp_ceiling(cx: &Combat, gain: Option<i32>) -> i32 {
    gain.map_or(i32::MAX, |g| cx.cr(0).hp.saturating_add(g))
}

fn leaf_value(r: &[f32], max_hp: i32, ceiling: i32, cfg: &SearchCfg, w: &Worth, held: &[bool; POT]) -> f32 {
    if r.len() == 1 {
        return r[0];
    }
    let p = &r[..HEAD_NC];
    let extra = if r.len() > HEAD_NC { r[HEAD_NC] } else { 0.0 };
    if w.table {
        let top = if ceiling == i32::MAX { HEAD_NB } else { end_class(ceiling) };
        let mut v = 0.0f32;
        for b in 0..HEAD_NC {
            v += p[b] * w.u[b.min(top)];
        }
        if w.has_pot {
            for b in 1..HEAD_NC {
                v += p[b] * pot_bonus(w, held, b.min(top));
            }
        }
        v + extra
    } else {
        let mx = max_hp.max(1) as f32;
        let half = (HEAD_BIN as f32 - 1.0) / 2.0;
        let top = ceiling as f32;
        let mut v = p[0] * cfg.loss;
        for (b, &pb) in p.iter().enumerate().skip(1) {
            let c = (b as f32 * HEAD_BIN as f32 - half).min(top);
            v += pb * (cfg.win + cfg.hp_bonus * (c / mx).min(1.0));
        }
        v + extra
    }
}

#[derive(Clone, Copy, Debug)]
pub struct SearchCfg {
    pub m: usize,
    pub k: usize,
    pub roll_cap: u32,
    pub leaf_turns: u32,
    pub max_steps: u32,
    pub win: f32,
    pub loss: f32,
    pub hp_bonus: f32,
    pub turn_cap: u32,
    pub val_w: usize,
    pub cover: bool,
    pub futures: usize,
    // DIAGNOSTIC ONLY: futures copy the true state (hidden information); never set for live play.
    pub clairvoyant: bool,
    pub exact: ExactCfg,
    pub hp_cap: bool,
    pub pot_cost: f32,
    pub stolen_cost: f32,
    pub gold_cost: f32,
    pub maxhp_cost: f32,
    // play-out moves from this many player turns after the root on take the policy's most likely move instead of a draw
    pub greedy_from: u32,
    // if < 1.0 and top-1 root policy prob >= conf_skip, skip search rollouts and play top-1 immediately
    pub conf_skip: f32,
    // 2-stage Sequential Halving (CRN paired-world racing + Round-1 leaf_turns=1) + exact_turn safe-win guard
    pub sh: bool,
    // Guard conf_skip against lethal/low-HP potion holding and inject playable potions when cover=false
    pub force_potions: bool,
}

#[derive(Clone, Copy, Debug)]
pub struct ExactCfg {
    pub on: bool,
    pub loss: f32,
    pub tie: f32,
    pub dets: usize,
    pub cap: usize,
}

impl Default for ExactCfg {
    fn default() -> ExactCfg {
        ExactCfg { on: false, loss: -0.9, tie: 0.0, dets: 8, cap: 5000 }
    }
}

impl Default for SearchCfg {
    fn default() -> SearchCfg {
        SearchCfg {
            m: 3,
            k: 8,
            roll_cap: 120,
            leaf_turns: 2,
            max_steps: 300,
            win: 1.0,
            loss: -1.0,
            hp_bonus: 0.5,
            turn_cap: 0,
            val_w: 1,
            cover: false,
            futures: 0,
            clairvoyant: false,
            exact: ExactCfg::default(),
            hp_cap: false,
            pot_cost: 0.0,
            stolen_cost: 0.0,
            gold_cost: 0.0,
            maxhp_cost: 0.0,
            greedy_from: u32::MAX,
            conf_skip: 1.0,
            sh: false,
            force_potions: false,
        }
    }
}

// the game's "infinite" HP (Waterfall Giant about to blow: SetMaxAndCurrentHp 999999999) is no HP to remove
const INFINITE_HP: i32 = 1_000_000;

#[derive(Clone, Copy, Debug, Default)]
pub struct JobResult {
    pub scen: u32,
    pub outcome: i8,
    pub hp_lost: f32,
    pub hp_end: f32,
    pub len: u32,
    pub done: bool,
    pub hp_end_abs: i32,
    pub pot_kept: u16,
    pub dealt: f32,
    pub details: super::EpisodeDetails,
}

#[derive(Clone, Copy, Debug)]
pub struct MoveRec {
    pub action: u16,
    pub searched: bool,
    pub opts: [u16; MAX_M],
    pub p: [f32; MAX_M],
    pub q: [f32; MAX_M],
    pub legal: [bool; MAX_M],
    pub exact: bool,
}

impl MoveRec {
    fn forced(action: u16) -> MoveRec {
        MoveRec { action, searched: false, opts: [0; MAX_M], p: [0.0; MAX_M], q: [0.0; MAX_M], legal: [false; MAX_M], exact: false }
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct SearchStats {
    pub root_decisions: u64,
    pub searched: u64,
    pub forced_root: u64,
    pub conf_skipped: u64,
    pub sim_steps: u64,
    pub forced_sim: u64,
    pub policy_rows: u64,
    pub value_rows: u64,
    pub forks: u64,
    pub illegal: u64,
    pub panics: u64,
    pub end_turn: u64,
    pub end_term: u64,
    pub end_cap: u64,
    pub end_stuck: u64,
    pub end_loop: u64,
    pub fight_loops: u64,
    pub lead_branch: u64,
    pub lead_clean: u64,
    pub lead_prefix_steps: u64,
    pub carried: u64,
    pub lead_first_unclean: u64,
    pub cy_step: u64,
    pub cy_legal: u64,
    pub cy_obs: u64,
    pub cy_fork: u64,
    pub cy_main: u64,
    pub cy_endturn: u64,
    pub n_endturn: u64,
    pub cover_actions: u64,
    pub cover_classes: u64,
    pub cover_capped: u64,
    pub ex_triggered: u64,
    pub ex_done: u64,
    pub ex_capped: u64,
    pub ex_changed: u64,
    pub ex_states: u64,
    pub ex_rows: u64,
    pub ex_rolls: u64,
    pub cy_exact: u64,
    pub cap_roots: u64,
    pub cap_skipped: u64,
}

#[inline(always)]
fn tsc() -> u64 {
    #[cfg(target_arch = "x86_64")]
    // SAFETY: rdtsc has no preconditions.
    unsafe {
        core::arch::x86_64::_rdtsc()
    }
    #[cfg(not(target_arch = "x86_64"))]
    {
        0
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum SimSt {
    Idle,
    Pol(u32),
    Val(u32),
    Done,
}

struct Sim {
    cx: Combat,
    st: SimSt,
    start_turn: i32,
    est: f32,
    steps: u32,
    rng: u64,
    pots0: Root,
}

#[derive(Clone, Copy, PartialEq, Debug)]
enum RootSt {
    Idle,
    Pol(u32),
    Searching,
    Exact,
}

struct Block {
    main: Combat,
    sims: Vec<Sim>,
    st: RootSt,
    job: u32,
    steps: u32,
    hp0: f32,
    scen: u32,
    rng: u64,
    pot_start: [u16; POT],
    exact_root: super::outcome::Root,
    foe_hp: [i32; crate::state::MAX_CREATURES],
    dealt: i64,
    foe0: i64,
    opts: [i32; MAX_M],
    ok: [bool; MAX_M],
    probs: [f32; MAX_M],
    qs: [f32; MAX_M],
    lead: [bool; MAX_M],
    lead_acts: [Vec<u16>; MAX_M],
    carry: Option<(Vec<u16>, f32)>,
    known: [bool; MAX_M],
    kc: usize,
    ks: Vec<u64>,
    todo: Vec<(usize, SimSt)>,
    log: Vec<MoveRec>,
    stats: SearchStats,
    look: Option<Box<LookCache>>,
    ex: Option<Box<Exact>>,
    gain: Option<i32>,
    sh_stage: u8,
    sh_active: [bool; MAX_M],
    sh_slot: [u8; MAX_M],
    sh_opt: [u8; MAX_M],
    sh_k2: usize,
}

struct SendPtr<T>(*mut T);
unsafe impl<T> Send for SendPtr<T> {}
unsafe impl<T> Sync for SendPtr<T> {}
impl<T> Clone for SendPtr<T> {
    fn clone(&self) -> Self {
        SendPtr(self.0)
    }
}
impl<T> Copy for SendPtr<T> {}

struct Out {
    obs: SendPtr<f32>,
    pol_mask: SendPtr<u8>,
    pol_kind: SendPtr<u8>,
    // Play-out moves are sampled with this uniform from the play-out's own stream: job seeds fix every play-out.
    pol_u: SendPtr<f32>,
    val_kind: SendPtr<u8>,
    pol_scen: SendPtr<u32>,
    val_scen: SendPtr<u32>,
    n_pol: AtomicUsize,
    n_val: AtomicUsize,
    shared: usize,
    used: AtomicUsize,
}

impl Out {
    fn val_obs_row(&self, r: usize) -> usize {
        self.shared - 1 - r
    }

    fn take_shared(&self) {
        let u = self.used.fetch_add(1, Ordering::Relaxed);
        assert!(u < self.shared, "shared request buffer too small");
    }
}

struct Inputs<'a> {
    pol: &'a [f32],
    val: &'a [f32],
}

struct Shared<'a> {
    cfg: SearchCfg,
    exact_budget: usize,
    scen: &'a [(Scenario, ScenarioExtras)],
    worth: &'a [Worth],
    starts: &'a [Option<Combat>],
    jobs: &'a [(u32, u64)],
    next_job: AtomicUsize,
    results: SendPtr<JobResult>,
    logs: SendPtr<Vec<MoveRec>>,
    record: bool,
}

fn slots(cfg: &SearchCfg) -> usize {
    let mk = cfg.m * cfg.k;
    if cfg.futures > 0 {
        mk.min(cfg.futures.max(cfg.m))
    } else {
        mk
    }
}

fn splitmix(s: &mut u64) -> u64 {
    *s = s.wrapping_add(0x9E3779B97F4A7C15);
    let mut z = *s;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58476D1CE4E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D049BB133111EB);
    z ^ (z >> 31)
}

fn terminal(cx: &Combat, steps: u32, max_steps: u32, cfg: &SearchCfg) -> Option<(i8, f32)> {
    if cx.missing.is_some() {
        Some((OUTCOME_UNIMPLEMENTED, 0.0))
    } else if super::looped(cx) {
        Some((OUTCOME_LOSS, cfg.loss))
    } else if cx.overflow != 0 {
        Some((OUTCOME_OVERFLOW, 0.0))
    } else if cx.stage == Stage::Over {
        let me = cx.cr(0);
        match cx.outcome {
            Outcome::Victory if !cx.ran_out_of_time => {
                let frac = me.hp as f32 / me.max_hp.max(1) as f32;
                Some((OUTCOME_WIN, cfg.win + cfg.hp_bonus * frac))
            }
            Outcome::Victory => Some((OUTCOME_TIMEOUT, cfg.hp_bonus * (me.hp as f32 / me.max_hp.max(1) as f32))),
            _ => Some((OUTCOME_LOSS, cfg.loss)),
        }
    } else if cfg.turn_cap > 0 && cx.player.turn_number > cfg.turn_cap as i32 {
        Some((OUTCOME_LOSS, cfg.loss))
    } else if steps >= max_steps {
        Some((OUTCOME_TRUNCATED, 0.0))
    } else {
        None
    }
}

pub fn forced_action(cx: &Combat, buf: &ActionBuf) -> Option<Action> {
    if buf.len() == 1 {
        return Some(buf[0]);
    }
    if cx.stage == Stage::AwaitChoice {
        if let Some(d) = &cx.decision {
            if d.selected.len() == d.max as usize && buf.iter().any(|a| matches!(a, Action::Confirm)) {
                return Some(Action::Confirm);
            }
        }
    }
    None
}

#[allow(clippy::too_many_arguments)]
fn write_row(cx: &mut Combat, buf: &ActionBuf, playable: Option<u16>, obs: SendPtr<f32>, mask: Option<SendPtr<u8>>, row: usize) {
    // SAFETY: `row` is unique (atomic counter) and below capacity; rows hold `OBS_SIZE` / `ACTION_SPACE` entries.
    let o = unsafe { std::slice::from_raw_parts_mut(obs.0.add(row * OBS_SIZE), OBS_SIZE) };
    cx.observe_ex(o, playable);
    if let Some(m) = mask {
        let m = unsafe { std::slice::from_raw_parts_mut(m.0.add(row * ACTION_SPACE), ACTION_SPACE) };
        m.fill(0);
        for a in buf.iter() {
            m[a.index()] = 1;
        }
    }
    cx.sync_overflow();
}

#[inline]
fn hi_cap_bit(cx: &Combat) -> u8 {
    let hi = cx.enemies.len() > 4 || cx.player.draw.len() > 32 || cx.player.discard.len() > 32 || cx.player.exhaust.len() > 32;
    (hi as u8) << 2
}

fn pol_row(out: &Out, sim: bool, cx: &Combat, u: f32, scen: u32) -> usize {
    let kind = sim as u8 | ((cx.decision.is_some() as u8) << 1) | hi_cap_bit(cx);
    out.take_shared();
    let r = out.n_pol.fetch_add(1, Ordering::Relaxed);
    // SAFETY: row `r` is owned by the caller (unique counter value) and below the capacity.
    unsafe {
        *out.pol_kind.0.add(r) = kind;
        *out.pol_u.0.add(r) = u;
        if !out.pol_scen.0.is_null() {
            *out.pol_scen.0.add(r) = scen;
        }
    }
    r
}

fn unit(s: &mut u64) -> f32 {
    ((splitmix(s) >> 40) as f32 + 0.5) / (1u64 << 24) as f32
}

const ROLL_SALT: u64 = 0x5DEE_CE66_D1CE_4E5B;

fn val_row(out: &Out, cx: &Combat, scen: u32) -> usize {
    out.take_shared();
    let r = out.n_val.fetch_add(1, Ordering::Relaxed);
    // SAFETY: as in `pol_row`.
    unsafe {
        *out.val_kind.0.add(r) = ((cx.decision.is_some() as u8) << 1) | hi_cap_bit(cx);
        if !out.val_scen.0.is_null() {
            *out.val_scen.0.add(r) = scen;
        }
    }
    r
}

// Changes whenever a step consumes hidden information: a shared prefix must branch before such a step.
fn hidden_sig(cx: &Combat) -> ([i32; 9], u64) {
    let mut h = 0xcbf29ce484222325u64;
    for &x in cx.player.draw.as_slice() {
        h = (h ^ x as u64).wrapping_mul(0x100000001b3);
    }
    (rng_counters(&cx.rng), h)
}

fn rng_counters(r: &RngSet) -> [i32; 9] {
    [r.shuffle, r.combat_card_generation, r.combat_potion_generation, r.combat_card_selection, r.combat_energy_costs, r.combat_targets, r.monster_ai, r.niche, r.combat_orbs].map(|x| x.counter)
}

fn shows_draw_pile(cx: &Combat) -> bool {
    matches!(&cx.decision, Some(d) if matches!(d.source, crate::state::DecisionSource::Pile(crate::types::PileType::Draw)))
}

#[inline(never)]
#[allow(clippy::too_many_arguments)]
fn sim_run(sim: &mut Sim, mut act: Action, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats, mut scratch: Option<&mut Combat>, mut acts: Option<&mut Vec<u16>>) -> Option<Action> {
    loop {
        let sig0 = if let Some(sc) = scratch.as_deref_mut() {
            sc.clone_from(&sim.cx);
            Some(hidden_sig(&sim.cx))
        } else {
            None
        };
        let t0 = tsc();
        let ok = sim.cx.step(act);
        let dt = tsc() - t0;
        st.cy_step += dt;
        if matches!(act, Action::EndTurn) {
            st.cy_endturn += dt;
            st.n_endturn += 1;
        }
        sim.steps += 1;
        st.sim_steps += 1;
        if let Some(sig0) = sig0 {
            if ok && (hidden_sig(&sim.cx) != sig0 || shows_draw_pile(&sim.cx)) {
                sim.steps -= 1;
                return Some(act);
            }
        }
        if let Some(v) = acts.as_deref_mut() {
            v.push(act.index() as u16);
        }
        if !ok {
            st.illegal += 1;
            sim.est += if w.table { w.u[0] } else { cfg.loss };
            sim.st = SimSt::Done;
            return None;
        }
        if let Some((oc, r)) = terminal(&sim.cx, 0, u32::MAX, cfg) {
            sim.est += end_score(&sim.cx, oc, r, w, &sim.pots0) - spent_cost(&sim.cx, &sim.pots0, cfg);
            sim.st = SimSt::Done;
            st.end_term += 1;
            st.end_loop += super::looped(&sim.cx) as u64;
            return None;
        }
        let capped = sim.steps >= cfg.roll_cap;
        let turns = (sim.cx.player.turn_number - sim.start_turn) as i64;
        // With exact on, a play-out runs up to SETTLE_TURNS past the horizon while a death is pending: the value head does not see the HP behind it.
        let at_leaf = turns >= cfg.leaf_turns as i64 && !(cfg.exact.on && turns < (cfg.leaf_turns + SETTLE_TURNS) as i64 && sim.cx.death_pending());
        if at_leaf || (capped && w.table) {
            let t0 = tsc();
            let row = val_row(out, &sim.cx, sim.pots0.scen);
            let buf = ActionBuf::new();
            write_row(&mut sim.cx, &buf, None, out.obs, None, out.val_obs_row(row));
            st.cy_obs += tsc() - t0;
            st.value_rows += 1;
            sim.est -= spent_cost(&sim.cx, &sim.pots0, cfg);
            if at_leaf {
                st.end_turn += 1;
            } else {
                st.end_cap += 1;
            }
            sim.st = SimSt::Val(row as u32);
            return None;
        }
        if capped {
            sim.st = SimSt::Done;
            st.end_cap += 1;
            return None;
        }
        match sim_next(sim, cfg, out, st) {
            Some(a) => act = a,
            None => return None,
        }
    }
}

const SETTLE_TURNS: u32 = 2;

// An exact leaf's play-out takes the policy's most likely moves: one sample per world, so a max over lines does not select play-out luck.
fn roll_cfg(cfg: &SearchCfg) -> SearchCfg {
    SearchCfg { greedy_from: 0, ..*cfg }
}

// The play-out's next move: a forced one, else a policy row is requested (None, also when stuck).
fn sim_next(sim: &mut Sim, cfg: &SearchCfg, out: &Out, st: &mut SearchStats) -> Option<Action> {
    let mut buf = ActionBuf::new();
    let mut playable = 0u16;
    let t0 = tsc();
    sim.cx.legal_actions_ex(&mut buf, &mut playable);
    st.cy_legal += tsc() - t0;
    if buf.is_empty() {
        sim.st = SimSt::Done;
        st.end_stuck += 1;
        return None;
    }
    if let Some(a) = forced_action(&sim.cx, &buf) {
        st.forced_sim += 1;
        return Some(a);
    }
    let t0 = tsc();
    let u = unit(&mut sim.rng);
    let u = if (sim.cx.player.turn_number - sim.start_turn) as i64 >= cfg.greedy_from as i64 { -1.0 } else { u };
    let row = pol_row(out, true, &sim.cx, u, sim.pots0.scen);
    write_row(&mut sim.cx, &buf, Some(playable), out.obs, Some(out.pol_mask), row);
    st.cy_obs += tsc() - t0;
    st.policy_rows += 1;
    sim.st = SimSt::Pol(row as u32);
    None
}

fn idle_sim(cx: &Combat) -> Sim {
    Sim { cx: cx.clone(), st: SimSt::Idle, start_turn: 0, est: 0.0, steps: 0, rng: 0, pots0: Root::default() }
}

#[inline]
fn det_future(cx: &mut Combat, cfg: &SearchCfg, ks: &[u64], f: usize) {
    if cfg.clairvoyant {
        return;
    }
    cx.determinize_strat(ks[0], ks[f], f, ks.len());
}

impl Block {
    fn new(sc: &Scenario, ex: &ScenarioExtras, cfg: &SearchCfg) -> Result<Block, EnvError> {
        let main = Combat::try_new_with(sc, ex)?;
        let exact_root = super::outcome::Root::of(&main);
        let eager = if cfg.cover || cfg.futures > 0 { 0 } else { cfg.m * cfg.k };
        let sims = (0..eager).map(|_| idle_sim(&main)).collect();
        Ok(Block {
            main,
            sims,
            st: RootSt::Idle,
            job: NONE,
            steps: 0,
            hp0: 0.0,
            scen: 0,
            rng: 0,
            pot_start: [u16::MAX; POT],
            exact_root,
            foe_hp: [0; crate::state::MAX_CREATURES],
            dealt: 0,
            foe0: 0,
            opts: [0; MAX_M],
            ok: [false; MAX_M],
            probs: [0.0; MAX_M],
            qs: [0.0; MAX_M],
            lead: [false; MAX_M],
            lead_acts: Default::default(),
            carry: None,
            known: [false; MAX_M],
            kc: cfg.k,
            ks: Vec::new(),
            todo: Vec::new(),
            log: Vec::new(),
            stats: SearchStats::default(),
            look: Some(Box::new(LookCache::new(LOOK_CACHE_ENTRIES))),
            ex: None,
            gain: None,
            sh_stage: 0,
            sh_active: [true; MAX_M],
            sh_slot: core::array::from_fn(|i| i as u8),
            sh_opt: core::array::from_fn(|i| i as u8),
            sh_k2: 0,
        })
    }

    fn start_job(&mut self, sh: &Shared) -> bool {
        let j = sh.next_job.fetch_add(1, Ordering::Relaxed);
        if j >= sh.jobs.len() {
            self.st = RootSt::Idle;
            self.job = NONE;
            return false;
        }
        let (si, seed) = sh.jobs[j];
        let (sc, ex) = &sh.scen[si as usize];
        if let Some(Some(c)) = sh.starts.get(si as usize) {
            self.main.clone_from(c);
        } else if self.main.reset_validated(sc, ex, seed, RngSet::from_run_seed_fast(seed)).is_err() {
            self.main.overflow |= crate::state::ov::SCENARIO;
        }
        self.job = j as u32;
        self.carry = None;
        self.steps = 0;
        self.scen = si;
        let me = self.main.cr(0);
        self.hp0 = me.hp as f32 / me.max_hp.max(1) as f32;
        self.pot_start = pot_ids(&self.main);
        self.exact_root = super::outcome::Root::of(&self.main);
        self.dealt = 0;
        self.foe0 = 0;
        for i in 0..self.foe_hp.len() {
            let foe = !self.main.allies.iter().any(|&a| a as usize == i);
            let m = &self.main.creatures[i];
            self.foe_hp[i] = if foe { m.hp.max(0) } else { 0 };
            self.foe0 += self.foe_hp[i] as i64;
        }
        self.rng = seed ^ 0xA5A5_5A5A_1234_8765;
        true
    }

    fn record(&mut self, sh: &Shared, outcome: i8) {
        let me = self.main.cr(0);
        let alive = outcome == OUTCOME_WIN || outcome == OUTCOME_TIMEOUT;
        let end_frac = if alive { me.hp as f32 / me.max_hp.max(1) as f32 } else { 0.0 };
        let hp_end_abs = if alive { me.hp } else { 0 };
        let now = pot_ids(&self.main);
        let pot_kept = (0..POT).filter(|&k| self.pot_start[k] != u16::MAX && now[k] == self.pot_start[k]).fold(0u16, |b, k| b | 1 << k);
        let dealt = self.dealt as f32 / self.foe0.max(1) as f32;
        let (details, _, _) = super::EpisodeDetails::of(&self.main, &self.exact_root, outcome);
        let r = JobResult { scen: self.scen, outcome, hp_lost: self.hp0 - end_frac, hp_end: end_frac, len: self.steps, done: true, hp_end_abs, pot_kept, dealt, details };
        // SAFETY: every job index is taken by exactly one block (atomic counter), so this entry is written once and by this task only.
        unsafe { *sh.results.0.add(self.job as usize) = r };
        if sh.record {
            // SAFETY: as above, one writer per job.
            unsafe { *sh.logs.0.add(self.job as usize) = std::mem::take(&mut self.log) };
        }
    }

    fn main_act(&mut self, act: Action, sh: &Shared, rec: Option<MoveRec>) -> bool {
        if sh.record {
            self.log.push(rec.unwrap_or_else(|| MoveRec::forced(act.index() as u16)));
        }
        if let Some((v, _)) = self.carry.as_mut() {
            if v.first() == Some(&(act.index() as u16)) {
                v.remove(0);
                if v.is_empty() {
                    self.carry = None;
                }
            } else {
                self.carry = None;
            }
        }
        let t0 = tsc();
        let ok = self.main.step(act);
        self.stats.cy_main += tsc() - t0;
        for i in 0..self.foe_hp.len() {
            if self.main.allies.iter().any(|&a| a as usize == i) {
                continue;
            }
            let hp = self.main.creatures[i].hp.max(0);
            if hp >= INFINITE_HP {
                continue;
            }
            self.dealt += (self.foe_hp[i] - hp).max(0) as i64;
            self.foe0 += (hp - self.foe_hp[i]).max(0) as i64;
            self.foe_hp[i] = hp;
        }
        self.steps += 1;
        let mut end = terminal(&self.main, self.steps, sh.cfg.max_steps, &sh.cfg).map(|t| t.0);
        if !ok {
            self.stats.illegal += 1;
            end = Some(OUTCOME_TRUNCATED);
        }
        if let Some(oc) = end {
            self.stats.fight_loops += super::looped(&self.main) as u64;
            self.record(sh, oc);
            return !self.start_job(sh);
        }
        false
    }

    fn root_next(&mut self, sh: &Shared, out: &Out) {
        if self.job == NONE && !self.start_job(sh) {
            self.st = RootSt::Idle;
            return;
        }
        loop {
            let mut buf = ActionBuf::new();
            let mut playable = 0u16;
            self.main.legal_actions_ex(&mut buf, &mut playable);
            if buf.is_empty() {
                let looped = super::looped(&self.main);
                self.stats.fight_loops += looped as u64;
                self.record(sh, if looped { OUTCOME_LOSS } else { OUTCOME_TRUNCATED });
                if !self.start_job(sh) {
                    self.st = RootSt::Idle;
                    return;
                }
            } else if let Some(a) = forced_action(&self.main, &buf) {
                self.stats.forced_root += 1;
                if self.main_act(a, sh, None) {
                    self.st = RootSt::Idle;
                    return;
                }
            } else {
                let row = pol_row(out, false, &self.main, 0.5, self.scen);
                write_row(&mut self.main, &buf, Some(playable), out.obs, Some(out.pol_mask), row);
                self.stats.policy_rows += 1;
                self.st = RootSt::Pol(row as u32);
                return;
            }
        }
    }

    fn move_rec(&self, action: i32, searched: bool, sh: &Shared) -> Option<MoveRec> {
        if !sh.record {
            return None;
        }
        let mut r = MoveRec::forced(action as u16);
        r.searched = searched;
        for j in 0..sh.cfg.m {
            r.opts[j] = self.opts[j] as u16;
            r.p[j] = self.probs[j];
            r.legal[j] = self.ok[j];
            r.q[j] = if searched && self.ok[j] { self.qs[j] } else { f32::NAN };
        }
        Some(r)
    }

    fn on_root_policy(&mut self, inp: &Inputs, row: usize, sh: &Shared, out: &Out) {
        let cfg = &sh.cfg;
        let m = cfg.m;
        let stride = 2 * m + 1;
        let r = &inp.pol[row * stride..(row + 1) * stride];
        let n_legal = if cfg.cover {
            self.cover_opts(r, m)
        } else {
            let mut n = 0;
            for j in 0..m {
                self.opts[j] = r[j] as i32;
                let p = r[m + j];
                self.probs[j] = p;
                self.ok[j] = p > 0.0;
                n += self.ok[j] as usize;
            }
            if cfg.force_potions && n > 1 && n < MAX_M && self.main.player.potions.iter().any(|p| p.is_some()) {
                let p_cr = self.main.cr(0);
                if self.probs[0] < 0.95 || p_cr.hp * 2 <= p_cr.max_hp || p_cr.hp <= 25 {
                    let mut lbuf = ActionBuf::new();
                    self.main.legal_actions(&mut lbuf);
                    let mut added = 0;
                    for &a in lbuf.iter() {
                        if matches!(a, Action::UsePotion { .. }) {
                            let idx = a.index() as i32;
                            if !self.opts[..n].contains(&idx) && n < MAX_M {
                                self.opts[n] = idx;
                                self.probs[n] = 1e-4;
                                self.ok[n] = true;
                                n += 1;
                                added += 1;
                                if added >= 2 {
                                    break;
                                }
                            }
                        }
                    }
                }
            }
            n
        };
        self.stats.root_decisions += 1;
        let mut conf_skip = n_legal > 1 && cfg.conf_skip < 1.0 && self.ok[0] && self.probs[0] >= cfg.conf_skip;
        if conf_skip && cfg.force_potions && self.main.player.potions.iter().any(|p| p.is_some()) {
            let p_cr = self.main.cr(0);
            let is_end = Action::from_index(self.opts[0] as usize) == Some(Action::EndTurn);
            if p_cr.hp * 3 <= p_cr.max_hp || p_cr.hp <= 20 || (is_end && p_cr.hp * 2 <= p_cr.max_hp) {
                conf_skip = false;
            }
        }
        if n_legal <= 1 || conf_skip {
            if conf_skip {
                self.stats.conf_skipped += 1;
            }
            let a = Action::from_index(self.opts[0] as usize);
            let rec = self.move_rec(self.opts[0], false, sh);
            let finished = match a {
                Some(a) => self.main_act(a, sh, rec),
                None => {
                    self.stats.illegal += 1;
                    self.record(sh, OUTCOME_TRUNCATED);
                    !self.start_job(sh)
                }
            };
            if finished {
                self.st = RootSt::Idle;
            } else {
                self.root_next(sh, out);
            }
            return;
        }
        self.stats.searched += 1;
        self.gain = if cfg.hp_cap { self.main.hp_gain_bound() } else { None };
        if cfg.hp_cap {
            self.stats.cap_roots += self.gain.is_some() as u64;
            self.stats.cap_skipped += self.gain.is_none() as u64;
        }
        let k_full = if cfg.futures > 0 { (cfg.futures / n_legal).clamp(1, cfg.k) } else { cfg.k };
        let use_sh = cfg.sh && n_legal >= 4 && k_full >= 4;
        let (k, run_cfg) = if use_sh {
            let k1 = (k_full / 2).clamp(2, 3);
            let n_keep = ((n_legal + 1) / 2).clamp(2, 4);
            let s2_budget = if cfg.futures > 0 { (cfg.futures / 2).max(n_keep * (k1 + 2)) } else { n_keep * cfg.k };
            self.sh_stage = 1;
            self.sh_active = self.ok;
            self.sh_k2 = (s2_budget / n_keep).clamp(k1 + 2, cfg.k);
            (k1, SearchCfg { leaf_turns: 1.min(cfg.leaf_turns), ..*cfg })
        } else {
            self.sh_stage = 0;
            self.sh_active = self.ok;
            self.sh_k2 = k_full;
            (k_full, *cfg)
        };
        self.kc = k;
        for i in 0..MAX_M {
            self.sh_slot[i] = i as u8;
            self.sh_opt[i] = i as u8;
        }
        let need = (0..m).filter(|&j| self.ok[j]).last().map_or(0, |j| j + 1) * k;
        while self.sims.len() < need {
            self.sims.push(idle_sim(&self.main));
        }
        self.ks.clear();
        for _ in 0..k {
            let x = splitmix(&mut self.rng);
            self.ks.push(x);
        }
        let turn = self.main.player.turn_number;
        let lead = k >= 2;
        let w = &sh.worth[self.scen as usize];
        for j in 0..m {
            self.lead[j] = false;
            self.known[j] = false;
            self.lead_acts[j].clear();
            if self.ok[j] {
                if let Some((v, q)) = &self.carry {
                    if v.first() == Some(&(self.opts[j] as u16)) {
                        self.known[j] = true;
                        self.qs[j] = *q;
                        self.stats.carried += 1;
                    }
                }
            }
            if !self.ok[j] || self.known[j] {
                for s in self.sims.iter_mut().skip(j * k).take(k) {
                    s.st = SimSt::Idle;
                }
                continue;
            }
            let Some(first) = Action::from_index(self.opts[j] as usize) else {
                for kk in 0..k {
                    let sim = &mut self.sims[j * k + kk];
                    sim.st = SimSt::Done;
                    sim.est = run_cfg.loss;
                }
                continue;
            };
            self.start_option(j, j, first, lead, &run_cfg, w, out, turn);
        }
        self.st = RootSt::Searching;
        self.try_finish_search(sh, out);
    }

    fn cover_opts(&mut self, r: &[f32], m: usize) -> usize {
        let mut buf = ActionBuf::new();
        self.main.legal_actions(&mut buf);
        let ranked = (0..m).filter(|&j| r[m + j] > 0.0).filter_map(|j| Action::from_index(r[j] as usize).map(|a| (a, r[m + j])));
        let mut cls: ArrayVec<(Action, f32), 256> = ArrayVec::new();
        for (a, p) in ranked.chain(buf.iter().map(|&a| (a, 0.0))) {
            if matches!(a, Action::DiscardPotion { .. }) || !buf.contains(a) {
                continue;
            }
            match cls.as_mut_slice().iter_mut().find(|c| self.main.interchangeable(c.0, a)) {
                Some(c) => c.1 += p,
                None => cls.push((a, p)),
            }
        }
        cls.as_mut_slice().sort_by(|x, y| y.1.total_cmp(&x.1));
        self.stats.cover_actions += buf.iter().filter(|a| !matches!(a, Action::DiscardPotion { .. })).count() as u64;
        self.stats.cover_classes += cls.len() as u64;
        self.stats.cover_capped += (cls.len() > m) as u64;
        let n = cls.len().min(m);
        for j in 0..m {
            let (a, p) = if j < n { (cls[j].0.index() as i32, cls[j].1) } else { (0, 0.0) };
            self.opts[j] = a;
            self.probs[j] = p;
            self.ok[j] = j < n;
        }
        n
    }

    #[allow(clippy::too_many_arguments)]
    fn start_option(&mut self, j: usize, slot: usize, first: Action, lead: bool, cfg: &SearchCfg, w: &Worth, out: &Out, turn: i32) {
        let (base, c) = (slot * self.kc, self.kc);
        let n_now = if lead { 1 } else { c };
        let pots0 = root_of(&self.main, self.scen, self.exact_root);
        for kk in 0..c {
            let sim = &mut self.sims[base + kk];
            sim.pots0 = pots0;
            if kk >= n_now {
                sim.st = SimSt::Idle;
                continue;
            }
            let t0 = tsc();
            sim.cx.clone_from(&self.main);
            det_future(&mut sim.cx, cfg, &self.ks, kk);
            self.stats.cy_fork += tsc() - t0;
            sim.start_turn = turn;
            sim.est = 0.0;
            sim.steps = 0;
            sim.rng = self.ks[kk] ^ ROLL_SALT;
            self.stats.forks += 1;
        }
        if lead {
            self.lead[j] = true;
            self.lead_run(j, slot, first, cfg, w, out);
        } else {
            for kk in 0..c {
                sim_run(&mut self.sims[base + kk], first, cfg, w, out, &mut self.stats, None, None);
            }
        }
    }

    fn lead_run(&mut self, j: usize, slot: usize, act: Action, cfg: &SearchCfg, w: &Worth, out: &Out) {
        let (base, k) = (slot * self.kc, self.kc);
        let branch = {
            let (head, tail) = self.sims.split_at_mut(base + k - 1);
            let scratch = &mut tail[0];
            let lead = &mut head[base];
            sim_run(lead, act, cfg, w, out, &mut self.stats, Some(&mut scratch.cx), Some(&mut self.lead_acts[j]))
        };
        match branch {
            Some(a) => {
                self.stats.lead_branch += 1;
                self.lead_acts[j].push(a.index() as u16);
                self.stats.lead_prefix_steps += self.sims[base].steps as u64;
                self.stats.lead_first_unclean += (self.sims[base].steps == 0) as u64;
                let (est, steps, start_turn) = {
                    let l = &self.sims[base];
                    (l.est, l.steps, l.start_turn)
                };
                for kk in 0..k - 1 {
                    let (head, tail) = self.sims.split_at_mut(base + k - 1);
                    head[base + kk].cx.clone_from(&tail[0].cx);
                }
                for kk in 0..k {
                    let sim = &mut self.sims[base + kk];
                    let t0 = tsc();
                    det_future(&mut sim.cx, cfg, &self.ks, kk);
                    self.stats.cy_fork += tsc() - t0;
                    self.stats.forks += 1;
                    sim.est = est;
                    sim.steps = steps;
                    sim.start_turn = start_turn;
                    sim.rng = self.ks[kk] ^ ROLL_SALT ^ (steps as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15);
                    sim_run(sim, a, cfg, w, out, &mut self.stats, None, None);
                }
                self.lead[j] = false;
            }
            None => {
                if self.sims[base].st == SimSt::Done {
                    self.lead_finish(j, slot, k);
                }
            }
        }
    }

    fn lead_finish(&mut self, j: usize, slot: usize, k: usize) {
        let base = slot * k;
        let est = self.sims[base].est;
        for kk in 1..k {
            let sim = &mut self.sims[base + kk];
            sim.est = est;
            sim.st = SimSt::Done;
        }
        self.lead[j] = false;
        self.stats.lead_clean += 1;
    }

    fn try_finish_search(&mut self, sh: &Shared, out: &Out) {
        let cfg = &sh.cfg;
        if self.sims.iter().any(|s| matches!(s.st, SimSt::Pol(_) | SimSt::Val(_))) {
            return;
        }
        let (m, k) = (cfg.m, self.kc);
        if self.sh_stage == 1 {
            // Stage-1 Sequential Halving screening finished: score all options on shared CRN worlds, prune losers, expand top half!
            let mut scored: ArrayVec<(usize, f32), MAX_M> = ArrayVec::new();
            for j in 0..m {
                if !self.ok[j] {
                    continue;
                }
                let s = self.sh_slot[j] as usize;
                let q = if self.known[j] { self.qs[j] } else { self.sims[s * k..(s + 1) * k].iter().map(|s| s.est).sum::<f32>() / k as f32 };
                self.qs[j] = q;
                scored.push((j, q));
            }
            scored.as_mut_slice().sort_by(|a, b| b.1.total_cmp(&a.1));
            let best1 = scored[0].0;
            // Conservative paired-world early stop + certainty mop-up / hopeless-loss Stage-2 skip
            let w_cur = &sh.worth[self.scen as usize];
            let (lo, hi_u) = if w_cur.table {
                (w_cur.u[0], w_cur.u.iter().copied().fold(f32::NEG_INFINITY, f32::max))
            } else {
                (cfg.loss, cfg.win + cfg.hp_bonus)
            };
            let span = (hi_u - lo).max(1e-3);
            let margin = if w_cur.table {
                0.45 * (span / (cfg.win + cfg.hp_bonus - cfg.loss)).max(0.05)
            } else {
                0.45
            };
            // Account for root potion + owned setup-relic bonuses so shadow-priced tables never trigger mop_up on sloppy wins
            let root_pot_hi: f32 = if w_cur.table && w_cur.has_pot {
                let r0 = root_of(&self.main, self.scen, self.exact_root);
                (0..POT).filter(|&p| r0.pots[p] != u16::MAX).map(|p| w_cur.pot[p][HEAD_NB]).sum()
            } else {
                0.0
            };
            let root_sr_hi: f32 = if w_cur.table && w_cur.has_extra {
                let (_, _, g0) = super::EpisodeDetails::of(&self.main, &self.exact_root, OUTCOME_WIN);
                (0..super::N_SETUP_RELICS).filter(|&k| g0.relic_val[k] >= 0).map(|k| w_cur.relic_bonus[k].max(0.0)).sum()
            } else {
                0.0
            };
            let hi = hi_u + root_pot_hi + root_sr_hi;
            let has_pos_global = w_cur.table && w_cur.has_extra && w_cur.global_w.iter().any(|&gw| gw > 1e-4);
            let b_slot = self.sh_slot[best1] as usize;
            let mop_up = !has_pos_global && !self.known[best1] && best1 == 0 && (0..k).all(|f| self.sims[b_slot * k + f].est >= hi - 0.025 * span);
            let hopeless = scored.iter().all(|&(j, _)| {
                if self.known[j] {
                    self.qs[j] <= lo + 0.02 * span
                } else {
                    let sj = self.sh_slot[j] as usize;
                    (0..k).all(|f| self.sims[sj * k + f].est <= lo + 0.02 * span)
                }
            });
            let mut early_done = best1 == 0 && self.probs[0] >= 0.65 && !self.known[best1];
            if early_done && !mop_up {
                for &(j, _) in scored.iter().skip(1) {
                    if self.known[j] {
                        if self.qs[best1] - self.qs[j] <= margin {
                            early_done = false;
                            break;
                        }
                    } else {
                        let sj = self.sh_slot[j] as usize;
                        for f in 0..k {
                            if self.sims[b_slot * k + f].est - self.sims[sj * k + f].est <= margin {
                                early_done = false;
                                break;
                            }
                        }
                        if !early_done {
                            break;
                        }
                    }
                }
            }
            if early_done || mop_up || hopeless {
                self.sh_stage = 0;
                for s in self.sims.iter_mut() {
                    s.st = SimSt::Idle;
                }
                // On mop_up (guaranteed near-full-HP win), skip Exact too; on hopeless, STILL let Exact hunt for survival!
                if !mop_up && cfg.exact.on && self.blind(best1, &sh.cfg, w_cur) {
                    self.ex_start(best1, sh, out);
                    return;
                }
                self.play_searched(best1, sh, out);
                return;
            }
            let n_keep = ((scored.len() + 1) / 2).clamp(2, 4);
            self.sh_active = [false; MAX_M];
            for &(j, _) in scored.iter().take(n_keep) {
                self.sh_active[j] = true;
            }
            if self.ok[0] {
                self.sh_active[0] = true; // always protect top-1 policy prior into Stage 2
            }
            // Clear stale Stage-1 qs on pruned options so ExIt d_q and blind() never compare Stage-1 vs Stage-2 values!
            for j in 0..m {
                if self.ok[j] && !self.sh_active[j] {
                    self.qs[j] = f32::NAN;
                }
            }
            // Pack active Stage-2 options into compact slots `0..n_surv` (4x less RAM & better cache locality!)
            let mut n_surv = 0usize;
            for j in 0..m {
                if self.sh_active[j] && !self.known[j] {
                    self.sh_slot[j] = n_surv as u8;
                    self.sh_opt[n_surv] = j as u8;
                    n_surv += 1;
                }
            }
            let k2 = self.sh_k2.min(slots(cfg) / n_surv.max(1)).max(2);
            self.sh_stage = 2;
            self.kc = k2;
            let need = n_surv * k2;
            while self.sims.len() < need {
                self.sims.push(idle_sim(&self.main));
            }
            for s in self.sims.iter_mut() {
                s.st = SimSt::Idle;
            }
            self.ks.clear();
            for _ in 0..k2 {
                let x = splitmix(&mut self.rng);
                self.ks.push(x);
            }
            let turn = self.main.player.turn_number;
            let lead = k2 >= 2;
            let w = &sh.worth[self.scen as usize];
            for j in 0..m {
                self.lead[j] = false;
                self.lead_acts[j].clear();
                if !self.sh_active[j] || self.known[j] {
                    continue;
                }
                let s = self.sh_slot[j] as usize;
                let Some(first) = Action::from_index(self.opts[j] as usize) else {
                    for kk in 0..k2 {
                        let sim = &mut self.sims[s * k2 + kk];
                        sim.st = SimSt::Done;
                        sim.est = cfg.loss;
                    }
                    continue;
                };
                self.start_option(j, s, first, lead, cfg, w, out, turn);
            }
            // Recurse once in case all Stage-2 sims terminated immediately without needing GPU rows
            self.try_finish_search(sh, out);
            return;
        }
        let mut best = 0usize;
        let mut best_q = f32::NEG_INFINITY;
        let mut q0 = f32::NEG_INFINITY;
        let stage2 = self.sh_stage == 2;
        self.sh_stage = 0;
        for j in 0..m {
            if !self.ok[j] {
                continue;
            }
            if stage2 && !self.sh_active[j] {
                continue;
            }
            let s = self.sh_slot[j] as usize;
            let q = if self.known[j] { self.qs[j] } else { self.sims[s * k..(s + 1) * k].iter().map(|s| s.est).sum::<f32>() / k as f32 };
            self.qs[j] = q;
            if j == 0 {
                q0 = q;
            }
            if q > best_q {
                best_q = q;
                best = j;
            }
        }
        if best != 0 && self.sh_active[0] && best_q - q0 <= 0.0 {
            best = 0;
        }
        for s in self.sims.iter_mut() {
            s.st = SimSt::Idle;
        }
        if cfg.exact.on && self.blind(best, &sh.cfg, &sh.worth[self.scen as usize]) {
            self.ex_start(best, sh, out);
            return;
        }
        self.play_searched(best, sh, out);
    }

    fn play_searched(&mut self, best: usize, sh: &Shared, out: &Out) {
        let rec = self.move_rec(self.opts[best], true, sh);
        if !self.known[best] {
            self.carry = if self.lead_acts[best].first() == Some(&(self.opts[best] as u16)) { Some((std::mem::take(&mut self.lead_acts[best]), self.qs[best])) } else { None };
        }
        self.play_root(Action::from_index(self.opts[best] as usize), rec, sh, out);
    }

    fn play_root(&mut self, act: Option<Action>, rec: Option<MoveRec>, sh: &Shared, out: &Out) {
        let finished = match act {
            Some(a) => self.main_act(a, sh, rec),
            None => {
                self.stats.illegal += 1;
                self.record(sh, OUTCOME_TRUNCATED);
                !self.start_job(sh)
            }
        };
        if finished {
            self.st = RootSt::Idle;
        } else {
            self.root_next(sh, out);
        }
    }

    fn recover(&mut self, sh: &Shared, out: &Out) {
        eprintln!("search engine: panic while playing job {} (scenario {}, seed {:#x}, {} moves played); the fight is aborted", self.job, self.scen, sh.jobs.get(self.job as usize).map(|j| j.1).unwrap_or(0), self.steps);
        if sh.record {
            eprintln!("  moves so far: {:?}", self.log.iter().map(|m| m.action).collect::<Vec<_>>());
        }
        self.stats.panics += 1;
        for s in self.sims.iter_mut() {
            s.st = SimSt::Idle;
        }
        self.lead = [false; MAX_M];
        self.ex = None;
        if self.job != NONE {
            self.record(sh, OUTCOME_OVERFLOW);
            self.job = NONE;
        }
        self.st = RootSt::Idle;
        if self.start_job(sh) {
            self.root_next(sh, out);
        }
    }

    #[inline(never)]
    fn advance(&mut self, inp: Option<&Inputs>, sh: &Shared, out: &Out) {
        let m = sh.cfg.m;
        let stride = 2 * m + 1;
        match self.st {
            RootSt::Idle => {
                if self.job == NONE && sh.next_job.load(Ordering::Relaxed) < sh.jobs.len() {
                    self.root_next(sh, out);
                }
            }
            RootSt::Pol(row) => {
                if let Some(inp) = inp {
                    self.on_root_policy(inp, row as usize, sh, out);
                }
            }
            RootSt::Searching => {
                let Some(inp) = inp else { return };
                let cfg = if self.sh_stage == 1 {
                    SearchCfg { leaf_turns: 1.min(sh.cfg.leaf_turns), ..sh.cfg }
                } else {
                    sh.cfg
                };
                let w = &sh.worth[self.scen as usize];
                let (vw, k, gain) = (cfg.val_w, self.kc, self.gain);
                let mut todo = std::mem::take(&mut self.todo);
                todo.clear();
                todo.extend((0..self.sims.len()).filter(|&i| matches!(self.sims[i].st, SimSt::Pol(_) | SimSt::Val(_))).map(|i| (i, self.sims[i].st)));
                for &(idx, waiting) in todo.iter() {
                    match waiting {
                        SimSt::Pol(row) => {
                            let r = row as usize * stride;
                            let slot = idx / k;
                            let j = self.sh_opt[slot] as usize;
                            let is_lead = self.lead[j] && idx == slot * k;
                            let a = inp.pol[r + 2 * m] as i32;
                            match Action::from_index(a as usize) {
                                Some(act) => {
                                    if is_lead {
                                        self.lead_run(j, slot, act, &cfg, w, out);
                                    } else {
                                        sim_run(&mut self.sims[idx], act, &cfg, w, out, &mut self.stats, None, None);
                                    }
                                }
                                None => {
                                    self.stats.illegal += 1;
                                    self.sims[idx].st = SimSt::Done;
                                }
                            }
                        }
                        SimSt::Val(row) => {
                            let sim = &mut self.sims[idx];
                            let r = row as usize * vw;
                            sim.est += leaf_value(&inp.val[r..r + vw], sim.cx.cr(0).max_hp, hp_ceiling(&sim.cx, gain), &cfg, w, &held(&sim.cx, &sim.pots0));
                            sim.st = SimSt::Done;
                            let slot = idx / k;
                            let j = self.sh_opt[slot] as usize;
                            if self.lead[j] && idx == slot * k {
                                self.lead_finish(j, slot, k);
                            }
                        }
                        _ => {}
                    }
                }
                self.todo = todo;
                self.try_finish_search(sh, out);
            }
            RootSt::Exact => {
                if let Some(inp) = inp {
                    self.ex_answer(inp, sh, out);
                    self.ex_continue(sh, out);
                }
            }
        }
    }
}

const MAX_DEPTH: usize = 64;
const EXACT_SALT: u64 = 0x3C6E_F372_FE94_F82B;
const X_LEAF: u8 = 0;
const X_INNER: u8 = 1;
const X_CHANCE: u8 = 2;

// Leaf: v sums n samples. Inner: max over kids. Chance (a move that reveals hidden information): mean over the determinized worlds.
struct XNode {
    kind: u8,
    v: f32,
    n: u32,
    kids: Vec<u32>,
}

struct XFrame {
    node: u32,
    world: u32,
    cx: Box<Combat>,
    acts: Vec<Action>,
    next: usize,
}

#[derive(Default)]
struct Exact {
    nodes: Vec<XNode>,
    index: HashMap<u64, u32>,
    stack: Vec<XFrame>,
    pending: Vec<(u32, u32, i32, i32, [bool; POT])>,
    root: Vec<(Action, u32)>,
    ks: Vec<u64>,
    turn: i32,
    best: usize,
    gain: Option<i32>,
    pots0: Root,
    // leaves played on to the sampled search's horizon: (leaf node, play-out waiting on a row)
    rolls: Vec<(u32, Sim)>,
    n_rolls: u64,
    roll: bool,
    redo: bool,
    deaths0: u16,
    // Spare states: a copy is `clone_from` into one (live state only) instead of a full `Combat` memcpy.
    pool: Vec<Box<Combat>>,
}

struct Fx(u64);

impl Fx {
    fn add(&mut self, x: u64) {
        self.0 = (self.0.rotate_left(5) ^ x).wrapping_mul(0x517C_C1B7_2722_0A95);
    }
}

impl Fx {
    fn me(&mut self, m: &Me) {
        let Me { kind, owner, idx, id, amount } = m;
        self.add(*kind as u64 | (*owner as u64) << 8 | (*idx as u64) << 16 | (*id as u64) << 32);
        self.add(*amount as u32 as u64);
    }
    fn susp(&mut self, s: &SuspPass) {
        let SuspPass { bit, me, pos, full, rest } = s;
        self.add(*bit as u64 | (*pos as u64) << 32 | (*full as u64) << 40);
        self.me(me);
        self.add(rest.len() as u64);
        for m in rest.iter() {
            self.me(m);
        }
    }
    fn dmg(&mut self, d: &DamageResult) {
        let DamageResult { receiver, unblocked, overkill, killed, blocked, block_broken, fully_blocked, hit } = d;
        self.add(*receiver as u64 | (*killed as u64) << 8 | (*block_broken as u64) << 9 | (*fully_blocked as u64) << 10 | (*hit as u64) << 16);
        self.add(*unblocked as u32 as u64 | (*overkill as u32 as u64) << 32);
        self.add(*blocked as u32 as u64);
    }
    fn power(&mut self, p: &Power) {
        let Power { id, uid, amount, amount_on_turn_start, aux, applier, skip_next_tick } = p;
        self.add(*id as u64 | (*uid as u64) << 16 | (*applier as u64) << 32 | (*skip_next_tick as u64) << 40);
        self.add(*amount as u32 as u64 | (*amount_on_turn_start as u32 as u64) << 32);
        self.add(*aux as u32 as u64);
    }
    fn slice<T: Copy + Into<u64>>(&mut self, xs: &[T]) {
        self.add(xs.len() as u64);
        for &x in xs {
            self.add(x.into());
        }
    }
    // Order-free.
    fn set(&mut self, xs: &[u8]) {
        let mut t = 0u64;
        for &x in xs {
            let mut s = x as u64;
            t = t.wrapping_add(splitmix(&mut s));
        }
        self.add(xs.len() as u64);
        self.add(t);
    }
}

// Every field of the live state that can reach play (stale container slots excluded): equal keys play identically,
// up to the two canonical forms below. A new field of a destructured struct fails to compile here until it is hashed.
fn state_key(cx: &Combat, clairvoyant: bool, h: &mut Fx) {
    let Combat {
        character,
        ascension,
        rng,
        round,
        side,
        in_progress,
        is_starting,
        pending_loss,
        stage,
        outcome,
        creatures,
        allies,
        enemies,
        next_power_uid,
        removed_powers,
        listen,
        listen_cards,
        player,
        cards,
        n_cards,
        hist,
        play_stack,
        potion_ctx,
        decision,
        choice,
        hook_ctx,
        draw_resume,
        drawing_hand,
        draw_depth,
        draw_nosuspend,
        hook_shuffle,
        strat_possible,
        replay,
        hook_after,
        turn_cont,
        susp,
        draw_pass,
        enemy_cont,
        end_turn_resume,
        missing,
        overflow,
        work: _,
        work_limit: _,
        hook_depth,
        step_turns,
        player_hooks_active,
        escaped,
        ran_out_of_time,
        cards_escaped,
        extra_turn,
        dmg_card,
        dmg_result,
        attack_results,
        attack_hit_sizes,
        attack_unblocked_hits,
        attack_player_hits,
        autoplay_stack,
        hist_log,
        decision_seq,
        deck_enchant_inc,
        deck_upgrade,
        deck_len,
        play_serial,
        gold,
        act,
        end_turn_requested,
        room_type,
        deck_upgradable,
        cur_power_card,
        auto_select,
        held_deaths,
        total_floor,
        run,
    } = cx;
    for c in rng_counters(rng) {
        h.add(c as u32 as u64);
    }
    h.add(rng.non_combat_generation.counter as u32 as u64);
    h.add(*character as u64 | (*ascension as u64) << 8 | (*side as u64) << 16 | (*in_progress as u64) << 24 | (*is_starting as u64) << 25 | (*pending_loss as u64) << 26 | (*stage as u64) << 28 | (*outcome as u64) << 32 | (*round as u32 as u64) << 40);
    for (i, c) in creatures.iter().enumerate().filter(|(_, c)| c.active) {
        let Creature { active: _, side, is_player, is_pet, in_combat, hp, max_hp, block, owner, slot, powers, secondary, is_attacking, monster, pristine } = c;
        h.add(i as u64 | (*side as u64) << 4 | (*is_player as u64) << 8 | (*is_pet as u64) << 9 | (*in_combat as u64) << 10 | (*secondary as u64) << 11 | (*is_attacking as u64) << 12 | (*owner as u64) << 16 | (*slot as u64) << 24 | (*pristine as u64) << 32);
        h.add(*hp as u32 as u64 | (*max_hp as u32 as u64) << 32);
        h.add(*block as u32 as u64 | (powers.len() as u64) << 32);
        for p in powers.iter() {
            h.power(p);
        }
        let MonsterState { id, cur_state, next_move, performed_first, spawned_this_turn, is_performing, log, log_len, ever_logged, performed_once, performed, stun_follow_up, stunned, stun_performed, stun_move, vars } = monster;
        h.add(*id as u64 | (*cur_state as u64) << 16 | (*next_move as u64) << 24 | (*performed_first as u64) << 32 | (*spawned_this_turn as u64) << 33 | (*is_performing as u64) << 34 | (*stunned as u64) << 35 | (*stun_performed as u64) << 36 | (*stun_follow_up as u64) << 40 | (*log_len as u64) << 48);
        h.add(u64::from_le_bytes(*log));
        h.add(*ever_logged);
        h.add(*performed_once);
        h.add(u32::from_le_bytes(*performed) as u64);
        h.add(stun_move.map_or(0, |f| f as usize as u64));
        for v in vars {
            h.add(*v as u32 as u64);
        }
    }
    h.slice(allies.as_slice());
    h.slice(enemies.as_slice());
    h.add(*next_power_uid as u64 | (removed_powers.len() as u64) << 16);
    for r in removed_powers.iter() {
        let RemovedPower { owner, p } = r;
        h.add(*owner as u64);
        h.power(p);
    }
    for m in [listen, listen_cards] {
        for w in m.0 {
            h.add(w);
        }
    }
    let PlayerState { energy, max_energy, stars, turn_number, phase, hand, draw, discard, exhaust, play, relics, potions, potion_slots, orbs, orb_slots, next_orb_uid, effect_depth, arrows, arrow_seq, known_top } = player;
    h.add(*energy as u32 as u64 | (*max_energy as u32 as u64) << 32);
    h.add(*stars as u32 as u64 | (*turn_number as u32 as u64) << 32);
    h.add(*phase as u64 | (*potion_slots as u64) << 8 | (*orb_slots as u64) << 16 | (*next_orb_uid as u64) << 24 | (*effect_depth as u64) << 40 | (*arrow_seq as u64) << 48);
    h.add(*known_top as u64);
    h.slice(hand.as_slice());
    h.slice(draw.as_slice());
    h.slice(play.as_slice());
    // Exhaust order is play order for Eidolon's autoplay.
    h.slice(exhaust.as_slice());
    // Canonical form 1: discard order reaches play only as the input order of a hidden-RNG shuffle or pick (reshuffle
    // sorts first; random selections) or as the order cards move to the hand (Dredge, Neow's Fury, All for One). Kept
    // ordered for a clairvoyant search, where the RNG is real.
    if clairvoyant {
        h.slice(discard.as_slice());
    } else {
        h.set(discard.as_slice());
    }
    h.add(relics.len() as u64);
    for r in relics.iter() {
        let Relic { id, counter, flags, aux } = r;
        h.add(*id as u64 | (*flags as u64) << 16 | (*counter as u32 as u64) << 32);
        h.add(*aux as u32 as u64);
    }
    for p in potions {
        h.add(p.map_or(u64::MAX, |Potion { id }| id as u64));
    }
    h.add(orbs.len() as u64);
    for o in orbs.iter() {
        let Orb { kind, uid, val } = o;
        h.add(*kind as u64 | (*uid as u64) << 16 | (*val as u32 as u64) << 32);
    }
    h.add(arrows.len() as u64);
    for a in arrows.iter() {
        let ArrowSlot { status, impaled, detached, seq } = a;
        h.add(*status as u64 | (*impaled as u64) << 8 | (*detached as u64) << 16 | (*seq as u64) << 32);
    }
    h.add(*n_cards as u64);
    for k in &cards[..*n_cards as usize] {
        let Card { id, pile, upgrade, flags, kw_add, kw_remove, kw_out_add, kw_out_remove, enchant, enchant_amount, enchant_status, enchant_aux, affliction, affliction_amount, base_replay, cost_base, x_value, mods, star_mods, counter, dmg_bonus, deck_idx, dupe_of, dampen_saved } = k;
        h.add(*id as u64 | (*pile as u64) << 16 | (*upgrade as u64) << 24 | (*flags as u64) << 32 | (*kw_add as u64) << 40 | (*kw_remove as u64) << 48 | (*kw_out_add as u64) << 56);
        h.add(*kw_out_remove as u64 | (*enchant as u64) << 8 | (*enchant_amount as u16 as u64) << 16 | (*enchant_status as u64) << 32 | (*enchant_aux as u16 as u64) << 40);
        h.add(*affliction as u64 | (*affliction_amount as u16 as u64) << 8 | (*base_replay as u64) << 24 | (*cost_base as u8 as u64) << 32 | (*x_value as u16 as u64) << 40);
        h.add(*dmg_bonus as u32 as u64 | (counter[0] as u16 as u64) << 32 | (counter[1] as u16 as u64) << 48);
        h.add(*deck_idx as u64 | (*dupe_of as u64) << 8 | (*dampen_saved as u64) << 16 | (mods.len() as u64) << 24 | (star_mods.len() as u64) << 32);
        // `CostMod` keeps its bits private: hashed through every accessor.
        for m in mods.iter().chain(star_mods.iter()) {
            h.add(m.amount as u8 as u64 | (m.relative() as u64) << 8 | (m.reduce_only() as u64) << 9 | (m.expire() as u64) << 16);
        }
    }
    let History { cards_played_this_turn, attacks_played_this_turn, skills_played_this_turn, cards_exhausted_this_turn, cards_finished_this_turn, attacks_finished_this_turn, skills_finished_this_turn, shivs_finished_this_turn, melody_started_this_turn, finished_cards, play_amounts } = hist;
    for x in [cards_played_this_turn, attacks_played_this_turn, skills_played_this_turn, cards_exhausted_this_turn, cards_finished_this_turn, attacks_finished_this_turn, skills_finished_this_turn, shivs_finished_this_turn] {
        h.add(*x as u16 as u64);
    }
    h.add(*melody_started_this_turn as u64);
    for w in finished_cards {
        h.add(*w);
    }
    h.add(play_amounts.len() as u64);
    for e in play_amounts.iter() {
        let PlayAmount { uid, card, amount } = e;
        h.add(*uid as u64 | (*card as u64) << 16 | (*amount as u32 as u64) << 32);
    }
    h.add(play_stack.len() as u64);
    for p in play_stack.iter() {
        let PlayCtx { play, step, count, result, hook_resume } = p;
        let CardPlay { serial, card, target, is_auto, play_index, play_count, result_pile, energy_spent, stars_spent, energy_value } = play;
        h.add(*serial as u64 | (*card as u64) << 16 | (*target as u64) << 24 | (*is_auto as u64) << 32 | (*play_index as u64) << 40 | (*play_count as u64) << 48 | (*result_pile as u64) << 56);
        h.add(*energy_spent as u32 as u64 | (*stars_spent as u32 as u64) << 32);
        h.add(*energy_value as u32 as u64);
        let st = match step {
            PlayStep::Before => 0,
            PlayStep::OnPlay(i) => 0x100 | *i as u64,
            PlayStep::After => 1,
            PlayStep::AfterHooks => 2,
        };
        h.add(st | (*count as u64) << 16 | (result.pile as u64) << 24 | (result.pos as u64) << 32);
        match hook_resume {
            Some(s) => h.susp(s),
            None => h.add(u64::MAX),
        }
    }
    h.add(potion_ctx.map_or(u64::MAX, |PotionCtx { potion, target, phase }| potion as u64 | (target as u64) << 16 | (phase as u64) << 24));
    match decision {
        Some(d) => {
            let Decision { source, min, max, cands, selected, confirm_required, can_skip, purpose } = d;
            let src = match source {
                DecisionSource::Hand => 0,
                DecisionSource::Pile(p) => 0x100 | *p as u64,
                DecisionSource::Options => 1,
            };
            h.add(src | (*min as u64) << 16 | (*max as u64) << 24 | (*confirm_required as u64) << 32 | (*can_skip as u64) << 33 | (*purpose as u64) << 40);
            h.slice(cands.as_slice());
            h.slice(selected.as_slice());
            // Parameter registers: written right before each listener call / prompt answer that reads them, so dead
            // at AwaitAction (no hook or prompt in flight) and live only under a prompt.
            h.slice(choice.cards.as_slice());
            h.add(*dmg_card as u64 | (*attack_unblocked_hits as u64) << 8 | (*attack_player_hits as u64) << 16 | (*cur_power_card as u64) << 24);
            h.dmg(dmg_result);
            h.add(attack_results.len() as u64);
            for d in attack_results.iter() {
                h.dmg(d);
            }
            h.slice(attack_hit_sizes.as_slice());
        }
        None => h.add(u64::MAX),
    }
    for x in [hook_ctx, hook_after] {
        match x {
            Some((m, b)) => {
                h.me(m);
                h.add(*b as u64);
            }
            None => h.add(u64::MAX),
        }
    }
    h.add(draw_resume.map_or(u64::MAX, |(n, b)| n as u32 as u64 | (b as u64) << 32));
    h.add(*drawing_hand as u64 | (*draw_depth as u64) << 8 | (*draw_nosuspend as u64) << 16 | (*hook_shuffle as u64) << 24 | (*strat_possible as u64) << 25 | (*turn_cont as u64) << 32 | (*hook_depth as u64) << 40);
    match replay {
        Some(r) => {
            let Replay { s0, action, answers, pos, at_prompt, done, capture } = &**r;
            state_key(s0, clairvoyant, h);
            h.add(action.index() as u64 | (*pos as u64) << 16 | (*at_prompt as u64) << 24 | (*done as u64) << 25);
            h.add(answers.len() as u64);
            for a in answers.iter() {
                h.slice(a.as_slice());
            }
            match capture {
                Some(c) => state_key(c, clairvoyant, h),
                None => h.add(u64::MAX),
            }
        }
        None => h.add(u64::MAX),
    }
    h.add(susp.len() as u64);
    for s in susp.iter() {
        h.susp(s);
    }
    h.add(draw_pass.map_or(u64::MAX, |(c, b)| c as u64 | (b as u64) << 8));
    match enemy_cont {
        Some((l, a, b)) => {
            h.slice(l.as_slice());
            h.add(*a as u64 | (*b as u64) << 8);
        }
        None => h.add(u64::MAX),
    }
    match end_turn_resume {
        Some(m) => h.me(m),
        None => h.add(u64::MAX),
    }
    h.add(missing.map_or(u64::MAX, |(k, i)| k as u64 | (i as u64) << 8));
    h.add(*overflow as u64 | (*step_turns as u64) << 16 | (*player_hooks_active as u64) << 32 | (*escaped as u64) << 40 | (*ran_out_of_time as u64) << 48 | (*extra_turn as u64) << 49 | (*end_turn_requested as u64) << 50 | (*auto_select as u64) << 51 | (*cards_escaped as u64) << 56);
    h.add(*act as u64 | (*room_type as u64) << 8 | (*deck_len as u64) << 16 | (*held_deaths as u64) << 32);
    h.add(autoplay_stack.len() as u64);
    for q in autoplay_stack.iter() {
        let AutoQueue { cards, force_exhaust, sly, plain, owner } = q;
        h.slice(cards.as_slice());
        h.add(*force_exhaust as u64 | (*sly as u64) << 1 | (*plain as u64) << 2 | (*owner as u8 as u64) << 8);
    }
    let HistLog { entries: _, n, total, ethereal_finished, player_hits_taken, generated_by_player, lightning_channeled, sadness_generated_by_player } = hist_log;
    // Entries before this turn are a prefix shared by every state of one search (append-only; same `n` at the turn start).
    h.add(*n as u64);
    h.add(hist_turn_key(cx));
    for x in total {
        h.add(*x as u64);
    }
    h.add(*ethereal_finished as u64 | (*player_hits_taken as u64) << 16 | (*generated_by_player as u64) << 32 | (*lightning_channeled as u64) << 48);
    h.add(*sadness_generated_by_player as u64 | (*decision_seq as u64) << 16 | (*play_serial as u64) << 48);
    let d = *deck_len as usize;
    for (a, b) in deck_enchant_inc[..d].iter().zip(&deck_upgrade[..d]) {
        h.add(*a as u64 | (*b as u64) << 8);
    }
    h.add(*deck_upgradable as u64);
    h.add((*deck_upgradable >> 64) as u64);
    h.add(*gold as u32 as u64 | (*total_floor as u32 as u64) << 32);
    let RunGains { encounter, hunt, grimoire, royalties, heist, merc_stole, fat_escaped, spawned, lost, returned } = run;
    h.add(*encounter as u64 | (*hunt as u64) << 16 | (*grimoire as u64) << 24 | (*merc_stole as u64) << 32 | (*fat_escaped as u64) << 33);
    h.add(*royalties as u32 as u64 | (*heist as u32 as u64) << 32);
    for x in [*spawned, *lost, *returned] {
        h.add(x as u64);
        h.add((x >> 64) as u64);
    }
}

// Canonical form 2: this turn's log entries as a multiset (every reader counts, sums or tests them; `set_affliction`
// rewrites the newest stale `CardAfflicted` entry, read only as counts by actor and value). Play serials
// (`BlockGained.id`, `CardPlayStarted.val`) are labels read only by equality, with each other and with the running play's:
// each is hashed as the multiset of its entries.
fn hist_turn_key(cx: &Combat) -> u64 {
    let live = (!cx.play_stack.is_empty()).then_some(cx.play_serial);
    let mut es: ArrayVec<(u32, u64), HIST_CAP> = ArrayVec::new();
    for e in cx.hist_this_turn_iter() {
        let HistEntry { kind, side, flags, props, round: _, turn: _, actor, other, card, aux, id, val } = *e;
        let (serial, id, val) = match kind {
            HKind::BlockGained => (Some(id), 0, val),
            HKind::CardPlayStarted => (Some(val as u16), id, 0),
            _ => (None, id, val),
        };
        let mut b = kind as u64 | (side as u64) << 8 | (flags as u64) << 16 | (props as u64) << 24 | (actor as u64) << 32 | (other as u64) << 40 | (card as u64) << 48 | (aux as u64) << 56;
        let mut b = splitmix(&mut b) ^ (id as u64 | (val as u16 as u64) << 16);
        let g = match serial {
            Some(s) if Some(s) != live => s as u32,
            Some(_) => u32::MAX - 1,
            None => u32::MAX,
        };
        es.push((g, splitmix(&mut b)));
    }
    let es = es.as_mut_slice();
    es.sort_unstable();
    let mut total = 0u64;
    let mut i = 0;
    while i < es.len() {
        let g = es[i].0;
        let j = i + es[i..].iter().take_while(|e| e.0 == g).count();
        let tag = if g >= u32::MAX - 1 { g as u64 } else { es[i..j].iter().fold(0u64, |a, e| a.wrapping_add(e.1)) };
        for e in &es[i..j] {
            let mut x = e.1 ^ tag.rotate_left(17);
            total = total.wrapping_add(splitmix(&mut x));
        }
        i = j;
    }
    total
}

fn det_world(ks: &[u64], cx: &mut Combat, cfg: &SearchCfg, d: usize) {
    if cfg.clairvoyant {
        return;
    }
    cx.determinize_strat(ks[0], ks[d], d, ks.len());
}

impl Exact {
    fn reset(&mut self) {
        self.nodes.clear();
        self.index.clear();
        for f in self.stack.drain(..) {
            self.pool.push(f.cx);
        }
        self.pending.clear();
        self.root.clear();
        self.ks.clear();
        self.rolls.clear();
        self.n_rolls = 0;
        self.roll = false;
        self.redo = false;
    }

    fn rolled(&mut self) {
        let (ks, turn, best, gain, pots0, deaths0) = (std::mem::take(&mut self.ks), self.turn, self.best, self.gain, self.pots0, self.deaths0);
        self.reset();
        (self.ks, self.turn, self.best, self.gain, self.pots0, self.deaths0, self.roll) = (ks, turn, best, gain, pots0, deaths0, true);
    }

    fn copy_of(pool: &mut Vec<Box<Combat>>, src: &Combat) -> Box<Combat> {
        match pool.pop() {
            Some(mut b) => {
                (*b).clone_from(src);
                b
            }
            None => Box::new(src.clone()),
        }
    }

    fn leaf(&mut self, v: f32, n: u32) -> u32 {
        self.nodes.push(XNode { kind: X_LEAF, v, n, kids: Vec::new() });
        (self.nodes.len() - 1) as u32
    }

    fn score(&mut self, node: u32, cx: &mut Combat, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats) {
        let cost = spent_cost(cx, &self.pots0, cfg);
        if let Some((oc, r)) = terminal(cx, 0, u32::MAX, cfg) {
            self.nodes[node as usize].v += end_score(cx, oc, r, w, &self.pots0) - cost;
            return;
        }
        // The value net does not see the HP behind an enemy's death (Test Subject's revives, Waterfall Giant's explosion): a leaf
        // before the death outvalues one after it. When a line crosses or leaves such a death pending, every leaf is played on.
        if cfg.leaf_turns > 1 && !self.roll && (cx.held_deaths != self.deaths0 || cx.death_pending()) {
            self.redo = true;
            return;
        }
        if self.roll {
            let mut s = self.ks[0] ^ ROLL_SALT ^ EXACT_SALT ^ self.n_rolls.wrapping_mul(0x9E37_79B9_7F4A_7C15);
            self.n_rolls += 1;
            let mut sim = Sim { cx: cx.clone(), st: SimSt::Idle, start_turn: self.turn, est: 0.0, steps: 0, rng: splitmix(&mut s), pots0: self.pots0 };
            st.ex_rolls += 1;
            if let Some(a) = sim_next(&mut sim, &roll_cfg(cfg), out, st) {
                sim_run(&mut sim, a, &roll_cfg(cfg), w, out, st, None, None);
            }
            self.roll_wait(node, sim);
            return;
        }
        self.nodes[node as usize].v -= cost;
        let row = val_row(out, cx, self.pots0.scen);
        write_row(cx, &ActionBuf::new(), None, out.obs, None, out.val_obs_row(row));
        self.pending.push((row as u32, node, cx.cr(0).max_hp, hp_ceiling(cx, self.gain), held(cx, &self.pots0)));
        st.value_rows += 1;
        st.ex_rows += 1;
    }

    fn roll_wait(&mut self, node: u32, sim: Sim) {
        if matches!(sim.st, SimSt::Pol(_) | SimSt::Val(_)) {
            self.rolls.push((node, sim));
        } else {
            self.nodes[node as usize].v += sim.est;
        }
    }

    // Answers the play-outs' rows; each still running requests its next row.
    fn roll_answer(&mut self, inp: &Inputs, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats) {
        let stride = 2 * cfg.m + 1;
        for (node, mut sim) in std::mem::take(&mut self.rolls) {
            match sim.st {
                SimSt::Pol(row) => match Action::from_index(inp.pol[row as usize * stride + 2 * cfg.m] as usize) {
                    Some(a) => {
                        sim_run(&mut sim, a, &roll_cfg(cfg), w, out, st, None, None);
                    }
                    None => {
                        st.illegal += 1;
                        sim.st = SimSt::Done;
                    }
                },
                SimSt::Val(row) => {
                    let r = row as usize * cfg.val_w;
                    sim.est += leaf_value(&inp.val[r..r + cfg.val_w], sim.cx.cr(0).max_hp, hp_ceiling(&sim.cx, self.gain), cfg, w, &held(&sim.cx, &sim.pots0));
                    sim.st = SimSt::Done;
                }
                _ => {}
            }
            self.roll_wait(node, sim);
        }
    }

    fn end_turn(&mut self, node: u32, mut cx: Box<Combat>, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats) {
        if cx.step(Action::EndTurn) {
            self.score(node, &mut cx, cfg, w, out, st);
        } else {
            st.illegal += 1;
            self.nodes[node as usize].v += if w.table { w.u[0] } else { cfg.loss };
        }
        self.pool.push(cx);
    }

    // None: over the state cap or the depth cap.
    fn add(&mut self, mut cx: Box<Combat>, world: u32, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats) -> Option<u32> {
        if terminal(&cx, 0, u32::MAX, cfg).is_some() || cx.player.turn_number != self.turn {
            let id = self.leaf(0.0, 1);
            self.score(id, &mut cx, cfg, w, out, st);
            self.pool.push(cx);
            return Some(id);
        }
        let mut h = Fx(world as u64);
        state_key(&cx, cfg.clairvoyant, &mut h);
        let k = h.0;
        if let Some(&id) = self.index.get(&k) {
            self.pool.push(cx);
            return Some(id);
        }
        let cap = if self.roll { cfg.exact.cap.min(256) } else { cfg.exact.cap };
        if self.index.len() >= cap || self.stack.len() >= MAX_DEPTH {
            self.pool.push(cx);
            return None;
        }
        let mut buf = ActionBuf::new();
        cx.legal_actions(&mut buf);
        let view = cx.decision.as_ref().map(|d| (cx.decision_view(d), d));
        // A selection is enumerated as a set: picks only add candidates, in increasing order.
        let adds = |idx: u8| {
            view.as_ref().is_none_or(|(v, d)| v.get(idx as usize).is_some_and(|i| d.selected.len() < d.max as usize && d.selected.iter().all(|&s| s < i)))
        };
        let mut acts: Vec<Action> = Vec::new();
        for &a in buf.iter() {
            let skip = match a {
                Action::DiscardPotion { .. } => true,
                Action::Pick { idx } => !adds(idx),
                _ => false,
            };
            if !skip && !acts.iter().any(|&b| cx.interchangeable(b, a)) {
                acts.push(a);
            }
        }
        let id = self.nodes.len() as u32;
        self.index.insert(k, id);
        st.ex_states += 1;
        if acts.is_empty() && !buf.is_empty() {
            self.nodes.push(XNode { kind: X_INNER, v: f32::NEG_INFINITY, n: 0, kids: Vec::new() });
        } else if acts.is_empty() {
            self.nodes.push(XNode { kind: X_LEAF, v: 0.0, n: 1, kids: Vec::new() });
        } else {
            self.nodes.push(XNode { kind: X_INNER, v: f32::NEG_INFINITY, n: 0, kids: Vec::new() });
            self.stack.push(XFrame { node: id, world, cx, acts, next: 0 });
        }
        Some(id)
    }

    // Some(true): every line enumerated; Some(false): paused at the row budget; None: capped.
    fn run(&mut self, cfg: &SearchCfg, w: &Worth, out: &Out, st: &mut SearchStats, budget: usize) -> Option<bool> {
        let dets = self.ks.len();
        loop {
            if self.redo {
                return Some(self.pending.is_empty());
            }
            let Some(f) = self.stack.last_mut() else { return Some(true) };
            let chance = self.nodes[f.node as usize].kind == X_CHANCE;
            if f.next == if chance { dets } else { f.acts.len() } {
                if let Some(f) = self.stack.pop() {
                    self.pool.push(f.cx);
                }
                continue;
            }
            if self.pending.len() + self.rolls.len() + dets > budget {
                return Some(false);
            }
            let (node, world, i) = (f.node, f.world, f.next);
            f.next += 1;
            let a = f.acts[if chance { 0 } else { i }];
            if chance {
                let mut c = Self::copy_of(&mut self.pool, &f.cx);
                det_world(&self.ks, &mut c, cfg, i);
                if c.step(a) {
                    let kid = self.add(c, i as u32, cfg, w, out, st)?;
                    self.nodes[node as usize].kids.push(kid);
                } else {
                    self.pool.push(c);
                }
                continue;
            }
            let kid = if matches!(a, Action::EndTurn) {
                let leaf = self.leaf(0.0, if world == NONE { dets as u32 } else { 1 });
                if world == NONE {
                    for d in 0..dets {
                        let mut e = Self::copy_of(&mut self.pool, &self.stack.last().expect("the expanding frame").cx);
                        det_world(&self.ks, &mut e, cfg, d);
                        self.end_turn(leaf, e, cfg, w, out, st);
                    }
                } else {
                    let c = Self::copy_of(&mut self.pool, &self.stack.last().expect("the expanding frame").cx);
                    self.end_turn(leaf, c, cfg, w, out, st);
                }
                leaf
            } else {
                let mut c = Self::copy_of(&mut self.pool, &f.cx);
                let sig = if world == NONE { hidden_sig(&c) } else { ([0; 9], 0) };
                if !c.step(a) {
                    self.pool.push(c);
                    continue;
                }
                if world == NONE && (hidden_sig(&c) != sig || shows_draw_pile(&c)) {
                    let id = self.nodes.len() as u32;
                    self.nodes.push(XNode { kind: X_CHANCE, v: f32::NEG_INFINITY, n: 0, kids: Vec::new() });
                    let pre = Self::copy_of(&mut self.pool, &self.stack.last().expect("the expanding frame").cx);
                    self.pool.push(c);
                    self.stack.push(XFrame { node: id, world: NONE, cx: pre, acts: vec![a], next: 0 });
                    id
                } else {
                    self.add(c, world, cfg, w, out, st)?
                }
            };
            self.nodes[node as usize].kids.push(kid);
            if node == 0 {
                self.root.push((a, kid));
            }
        }
    }

    fn values(&mut self) {
        for n in self.nodes.iter_mut().filter(|n| n.kind == X_LEAF) {
            n.v /= n.n.max(1) as f32;
        }
        for _ in 0..=self.nodes.len() {
            let mut changed = false;
            for i in (0..self.nodes.len()).rev() {
                let n = &self.nodes[i];
                if n.kind == X_LEAF || n.kids.is_empty() {
                    continue;
                }
                let it = n.kids.iter().map(|&k| self.nodes[k as usize].v);
                let v = if n.kind == X_INNER { it.fold(f32::NEG_INFINITY, f32::max) } else { it.sum::<f32>() / n.kids.len() as f32 };
                if v > self.nodes[i].v {
                    self.nodes[i].v = v;
                    changed = true;
                }
            }
            if !changed {
                break;
            }
        }
    }
}

impl Block {
    fn blind(&self, best: usize, cfg: &SearchCfg, w: &Worth) -> bool {
        let (b, mut second, mut n) = (self.qs[best], f32::NEG_INFINITY, 0);
        for j in (0..cfg.m).filter(|&j| self.ok[j] && self.qs[j].is_finite()) {
            n += 1;
            if j != best {
                second = second.max(self.qs[j]);
            }
        }
        let (lo, scale) = if w.table {
            let mx = w.u.iter().copied().fold(f32::NEG_INFINITY, f32::max);
            (w.u[0], (mx - w.u[0]) / (cfg.win + cfg.hp_bonus - cfg.loss))
        } else {
            (cfg.loss, 1.0)
        };
        let tie_ok = if cfg.sh || cfg.conf_skip < 1.0 {
            let safe_win = lo + (cfg.win + 0.35 * cfg.hp_bonus - cfg.loss) * scale;
            b < safe_win && (b - second <= cfg.exact.tie * scale)
        } else {
            b - second <= cfg.exact.tie * scale
        };
        n >= 2 && (b <= lo + (cfg.exact.loss - cfg.loss) * scale || tie_ok)
    }

    fn ex_start(&mut self, best: usize, sh: &Shared, out: &Out) {
        let t0 = tsc();
        let cfg = &sh.cfg;
        self.stats.ex_triggered += 1;
        let mut ex = self.ex.take().unwrap_or_default();
        ex.reset();
        let mut s = self.ks.first().copied().unwrap_or(self.rng) ^ EXACT_SALT;
        let dets = cfg.exact.dets.clamp(1, slots(cfg));
        ex.ks.extend((0..dets).map(|_| splitmix(&mut s)));
        ex.turn = self.main.player.turn_number;
        ex.best = best;
        ex.gain = self.gain;
        ex.pots0 = root_of(&self.main, self.scen, self.exact_root);
        ex.deaths0 = self.main.held_deaths;
        let root = Exact::copy_of(&mut ex.pool, &self.main);
        let ok = ex.add(root, NONE, cfg, &sh.worth[self.scen as usize], out, &mut self.stats) == Some(0);
        self.stats.cy_exact += tsc() - t0;
        self.ex = Some(ex);
        if !ok {
            self.stats.ex_capped += 1;
            self.play_searched(best, sh, out);
            return;
        }
        self.st = RootSt::Exact;
        self.ex_continue(sh, out);
    }

    fn ex_answer(&mut self, inp: &Inputs, sh: &Shared, out: &Out) {
        let Some(ex) = self.ex.as_mut() else { return };
        let (vw, w) = (sh.cfg.val_w, &sh.worth[self.scen as usize]);
        for &(row, node, max_hp, ceiling, ref hd) in ex.pending.iter() {
            let r = row as usize * vw;
            ex.nodes[node as usize].v += leaf_value(&inp.val[r..r + vw], max_hp, ceiling, &sh.cfg, w, hd);
        }
        ex.pending.clear();
        let t0 = tsc();
        ex.roll_answer(inp, &sh.cfg, w, out, &mut self.stats);
        self.stats.cy_exact += tsc() - t0;
    }

    fn ex_continue(&mut self, sh: &Shared, out: &Out) {
        let t0 = tsc();
        let cfg = &sh.cfg;
        let mut ex = self.ex.take().expect("exact search state");
        let w = &sh.worth[self.scen as usize];
        let mut r = ex.run(cfg, w, out, &mut self.stats, sh.exact_budget);
        if ex.redo && r == Some(true) {
            ex.rolled();
            if ex.ks.len() > 4 {
                ex.ks.truncate(4);
            }
            let root = Exact::copy_of(&mut ex.pool, &self.main);
            r = match ex.add(root, NONE, cfg, w, out, &mut self.stats) {
                Some(0) => ex.run(cfg, w, out, &mut self.stats, sh.exact_budget),
                _ => None,
            };
        }
        if r == Some(false) || (r == Some(true) && !(ex.pending.is_empty() && ex.rolls.is_empty())) {
            self.stats.cy_exact += tsc() - t0;
            self.ex = Some(ex);
            return;
        }
        let best = ex.best;
        let pick = if r.is_some() { self.ex_pick(&mut ex, best, cfg.m) } else { None };
        ex.pending.clear();
        ex.rolls.clear();
        self.stats.cy_exact += tsc() - t0;
        self.ex = Some(ex);
        let Some((a, v, rank)) = pick else {
            self.stats.ex_capped += 1;
            self.play_searched(best, sh, out);
            return;
        };
        self.stats.ex_done += 1;
        self.stats.ex_changed += (rank != 0) as u64;
        if rank > MAX_M {
            let j = (0..cfg.m).find(|&j| !self.ok[j]).unwrap_or(cfg.m - 1);
            self.opts[j] = a.index() as i32;
            self.ok[j] = true;
            self.probs[j] = 0.0;
            self.qs[j] = v;
        }
        let rec = self.move_rec(a.index() as i32, true, sh).map(|mut r| {
            r.exact = true;
            r
        });
        self.carry = None;
        self.play_root(Some(a), rec, sh, out);
    }

    // The best first move (ties: the searched choice, then the candidates' order); writes each candidate's exact value into `qs`.
    fn ex_pick(&mut self, ex: &mut Exact, best: usize, m: usize) -> Option<(Action, f32, usize)> {
        ex.values();
        let main = &self.main;
        let opt = |j: usize| if self.ok[j] { Action::from_index(self.opts[j] as usize) } else { None };
        let same = |j: usize, a: Action| opt(j).is_some_and(|o| main.interchangeable(o, a));
        let rank = |a: Action| if same(best, a) { 0 } else { (0..m).find(|&j| same(j, a)).map_or(MAX_M + 1, |j| j + 1) };
        let mut pick: Option<(Action, f32, usize)> = None;
        for &(a, k) in ex.root.iter() {
            let (v, r) = (ex.nodes[k as usize].v, rank(a));
            if pick.is_none_or(|(_, pv, pr)| v > pv || (v == pv && r < pr)) {
                pick = Some((a, v, r));
            }
        }
        let qs: Vec<f32> = (0..m).map(|j| ex.root.iter().find(|&&(a, _)| same(j, a)).map_or(f32::NAN, |&(_, k)| ex.nodes[k as usize].v)).collect();
        for (j, q) in qs.into_iter().enumerate() {
            if self.ok[j] {
                self.qs[j] = q;
            }
        }
        pick
    }
}

static SEARCH_POOLS: std::sync::OnceLock<std::sync::Mutex<std::collections::HashMap<usize, &'static rayon::ThreadPool>>> = std::sync::OnceLock::new();

fn shared_search_pool(threads: usize) -> Result<&'static rayon::ThreadPool, EnvError> {
    let n = threads.max(1);
    let mut map = SEARCH_POOLS.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new())).lock().unwrap();
    if let Some(&p) = map.get(&n) {
        return Ok(p);
    }
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(n)
        .stack_size(WORKER_STACK)
        .thread_name(|i| format!("sts2-search-{i}"))
        .build()
        .map_err(|e| EnvError::Pool(e.to_string()))?;
    let leaked: &'static rayon::ThreadPool = Box::leak(Box::new(pool));
    map.insert(n, leaked);
    Ok(leaked)
}

pub struct SearchEngine {
    cfg: SearchCfg,
    n_roots: usize,
    scen: Vec<(Scenario, ScenarioExtras)>,
    worth: Vec<Worth>,
    starts: Vec<Option<Combat>>,
    jobs: Vec<(u32, u64)>,
    job_tags: Vec<usize>,
    drained: Vec<bool>,
    drain_lo: usize,
    blocks: Vec<Block>,
    results: Vec<JobResult>,
    logs: Vec<Vec<MoveRec>>,
    record: bool,
    next_job: usize,
    pool: &'static rayon::ThreadPool,
    started: bool,
}

impl SearchEngine {
    pub fn new(scen: Vec<(Scenario, ScenarioExtras)>, jobs: Vec<(u32, u64)>, n_roots: usize, cfg: SearchCfg, threads: usize, record: bool) -> Result<SearchEngine, EnvError> {
        Self::new_with_starts(scen, Vec::new(), jobs, n_roots, cfg, threads, record)
    }

    pub fn new_with_starts(scen: Vec<(Scenario, ScenarioExtras)>, starts: Vec<Option<Combat>>, jobs: Vec<(u32, u64)>, n_roots: usize, cfg: SearchCfg, threads: usize, record: bool) -> Result<SearchEngine, EnvError> {
        if scen.is_empty() || cfg.m == 0 || cfg.m > MAX_M || cfg.k == 0 || !(cfg.val_w == 1 || cfg.val_w == HEAD_NC || cfg.val_w == HEAD_NC + 1) {
            return Err(EnvError::Buffer("bad search configuration"));
        }
        if jobs.iter().any(|&(s, _)| s as usize >= scen.len()) {
            return Err(EnvError::Buffer("job refers to an unknown scenario"));
        }
        for (s, _) in &scen {
            s.validate()?;
        }
        let pool = shared_search_pool(threads)?;
        let n = n_roots.min(jobs.len()).max(1);
        let blocks: Result<Vec<Block>, EnvError> = pool.install(|| (0..n).into_par_iter().map(|_| Block::new(&scen[0].0, &scen[0].1, &cfg)).collect());
        let results = vec![JobResult::default(); jobs.len()];
        let logs = if record { vec![Vec::new(); jobs.len()] } else { Vec::new() };
        let worth = vec![Worth::linear(); scen.len()];
        let n_jobs = jobs.len();
        Ok(SearchEngine {
            cfg, n_roots: n, scen, worth, starts, jobs,
            job_tags: Vec::new(), drained: vec![false; n_jobs], drain_lo: 0,
            blocks: blocks?, results, logs, record, next_job: 0, pool, started: false,
        })
    }

    /// Persistent streaming search engine for continuous macro-combat pipelining (zero wave barriers!).
    pub fn new_streaming(n_roots: usize, cfg: SearchCfg, threads: usize) -> Result<SearchEngine, EnvError> {
        if cfg.m == 0 || cfg.m > MAX_M || cfg.k == 0 || !(cfg.val_w == 1 || cfg.val_w == HEAD_NC || cfg.val_w == HEAD_NC + 1) {
            return Err(EnvError::Buffer("bad search configuration"));
        }
        let pool = shared_search_pool(threads)?;
        let cap_roots = n_roots.max(1);
        Ok(SearchEngine {
            cfg, n_roots: cap_roots,
            scen: Vec::with_capacity(cap_roots * 2),
            worth: Vec::with_capacity(cap_roots * 2),
            starts: Vec::new(),
            jobs: Vec::with_capacity(cap_roots * 2),
            job_tags: Vec::with_capacity(cap_roots * 2),
            drained: Vec::with_capacity(cap_roots * 2),
            drain_lo: 0,
            blocks: Vec::with_capacity(cap_roots),
            results: Vec::with_capacity(cap_roots * 2),
            logs: Vec::new(),
            record: false,
            next_job: 0,
            pool,
            started: false,
        })
    }

    pub fn enqueue(&mut self, items: Vec<(usize, u64, Scenario, ScenarioExtras, Worth)>) -> Result<usize, EnvError> {
        if items.is_empty() {
            return Ok(0);
        }
        if self.cfg.val_w == 1 && items.iter().any(|(_, _, _, _, w)| w.table) {
            return Err(EnvError::Buffer("a worth table needs the outcome head's value rows (val_w > 1)"));
        }
        let added = items.len();
        for (tag, seed, sc, ex, w) in items {
            let si = self.scen.len() as u32;
            self.scen.push((sc, ex));
            self.worth.push(w);
            self.jobs.push((si, seed));
            self.results.push(JobResult::default());
            self.job_tags.push(tag);
            self.drained.push(false);
        }
        let busy = self.blocks.iter().filter(|b| b.st != RootSt::Idle).count();
        let queued = self.jobs.len().saturating_sub(self.next_job);
        let want = (busy + queued).min(self.n_roots);
        if self.blocks.len() < want && !self.scen.is_empty() {
            let need = want - self.blocks.len();
            let (sc0, ex0) = &self.scen[0];
            let cfg = self.cfg;
            let new_blocks: Result<Vec<Block>, EnvError> = self.pool.install(|| {
                (0..need).into_par_iter().map(|_| Block::new(sc0, ex0, &cfg)).collect()
            });
            self.blocks.extend(new_blocks?);
        }
        Ok(added)
    }

    pub fn drain_done(&mut self) -> Vec<(usize, JobResult)> {
        let mut out = Vec::new();
        for j in self.drain_lo..self.results.len() {
            if self.results[j].done && !self.drained[j] {
                self.drained[j] = true;
                let tag = self.job_tags.get(j).copied().unwrap_or(j);
                out.push((tag, self.results[j]));
            }
        }
        while self.drain_lo < self.drained.len() && self.drained[self.drain_lo] {
            self.drain_lo += 1;
        }
        if self.drain_lo == self.jobs.len() && self.blocks.iter().all(|b| b.st == RootSt::Idle) {
            self.scen.clear();
            self.worth.clear();
            self.jobs.clear();
            self.results.clear();
            self.job_tags.clear();
            self.drained.clear();
            self.next_job = 0;
            self.drain_lo = 0;
        }
        out
    }

    pub fn active_count(&self) -> usize {
        (self.drain_lo..self.results.len()).filter(|&j| !self.drained[j]).count()
    }

    pub fn scen_len(&self) -> usize {
        self.scen.len()
    }

    pub fn clear_streaming(&mut self) {
        for b in self.blocks.iter_mut() {
            b.st = RootSt::Idle;
            b.job = NONE;
            b.ex = None;
            b.carry = None;
            for s in b.sims.iter_mut() {
                s.st = SimSt::Idle;
            }
        }
        self.scen.clear();
        self.worth.clear();
        self.jobs.clear();
        self.results.clear();
        self.job_tags.clear();
        self.drained.clear();
        self.next_job = 0;
        self.drain_lo = 0;
        self.started = false;
    }

    pub fn set_worth(&mut self, worth: Vec<Worth>) -> Result<(), EnvError> {
        if worth.len() != self.scen.len() {
            return Err(EnvError::Buffer("one worth per scenario"));
        }
        if self.started {
            return Err(EnvError::Buffer("set_worth after the first advance"));
        }
        if self.cfg.val_w == 1 && worth.iter().any(|w| w.table) {
            return Err(EnvError::Buffer("a worth table needs the outcome head's value rows (val_w > 1)"));
        }
        self.worth = worth;
        Ok(())
    }

    pub fn moves(&self, job: usize) -> &[MoveRec] {
        self.logs.get(job).map(|v| v.as_slice()).unwrap_or(&[])
    }

    pub fn results(&self) -> &[JobResult] {
        &self.results
    }

    pub fn stats(&self) -> SearchStats {
        let mut t = SearchStats::default();
        for b in &self.blocks {
            let s = b.stats;
            t.root_decisions += s.root_decisions;
            t.searched += s.searched;
            t.forced_root += s.forced_root;
            t.conf_skipped += s.conf_skipped;
            t.sim_steps += s.sim_steps;
            t.forced_sim += s.forced_sim;
            t.policy_rows += s.policy_rows;
            t.value_rows += s.value_rows;
            t.forks += s.forks;
            t.illegal += s.illegal;
            t.panics += s.panics;
            t.end_turn += s.end_turn;
            t.end_term += s.end_term;
            t.end_cap += s.end_cap;
            t.end_stuck += s.end_stuck;
            t.end_loop += s.end_loop;
            t.fight_loops += s.fight_loops;
            t.lead_branch += s.lead_branch;
            t.lead_clean += s.lead_clean;
            t.lead_prefix_steps += s.lead_prefix_steps;
            t.carried += s.carried;
            t.lead_first_unclean += s.lead_first_unclean;
            t.cy_step += s.cy_step;
            t.cy_legal += s.cy_legal;
            t.cy_obs += s.cy_obs;
            t.cy_fork += s.cy_fork;
            t.cy_main += s.cy_main;
            t.cy_endturn += s.cy_endturn;
            t.n_endturn += s.n_endturn;
            t.cover_actions += s.cover_actions;
            t.cover_classes += s.cover_classes;
            t.cover_capped += s.cover_capped;
            t.ex_triggered += s.ex_triggered;
            t.ex_done += s.ex_done;
            t.ex_capped += s.ex_capped;
            t.ex_changed += s.ex_changed;
            t.ex_states += s.ex_states;
            t.ex_rows += s.ex_rows;
            t.ex_rolls += s.ex_rolls;
            t.cy_exact += s.cy_exact;
            t.cap_roots += s.cap_roots;
            t.cap_skipped += s.cap_skipped;
        }
        t
    }

    pub fn finished(&self) -> bool {
        self.started && self.blocks.iter().all(|b| b.st == RootSt::Idle)
    }

    pub fn shared_rows(&self) -> usize {
        let raw = self.n_roots.max(self.blocks.len()) * (slots(&self.cfg) + 1);
        if self.cfg.exact.on { raw.max(512) } else { raw }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn advance_shared(&mut self, pol: Option<&[f32]>, val: Option<&[f32]>, obs: &mut [f32], mask: &mut [u8], pol_kind: &mut [u8], pol_u: &mut [f32], val_kind: &mut [u8]) -> Result<(usize, usize), EnvError> {
        self.advance_shared_scen(pol, val, obs, mask, pol_kind, pol_u, val_kind, None, None)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn advance_shared_scen(
        &mut self,
        pol: Option<&[f32]>,
        val: Option<&[f32]>,
        obs: &mut [f32],
        mask: &mut [u8],
        pol_kind: &mut [u8],
        pol_u: &mut [f32],
        val_kind: &mut [u8],
        pol_scen: Option<&mut [u32]>,
        val_scen: Option<&mut [u32]>,
    ) -> Result<(usize, usize), EnvError> {
        let cap = self.shared_rows();
        if obs.len() < cap * OBS_SIZE || mask.len() < cap * ACTION_SPACE || pol_kind.len() < cap || pol_u.len() < cap || val_kind.len() < cap {
            return Err(EnvError::Buffer("request buffers too small, see SearchEngine::shared_rows"));
        }
        let pol_scen_ptr = match pol_scen {
            Some(s) => {
                if s.len() < cap {
                    return Err(EnvError::Buffer("pol_scen buffer too small"));
                }
                s.as_mut_ptr()
            }
            None => std::ptr::null_mut(),
        };
        let val_scen_ptr = match val_scen {
            Some(s) => {
                if s.len() < cap {
                    return Err(EnvError::Buffer("val_scen buffer too small"));
                }
                s.as_mut_ptr()
            }
            None => std::ptr::null_mut(),
        };
        let out = Out {
            obs: SendPtr(obs.as_mut_ptr()),
            pol_mask: SendPtr(mask.as_mut_ptr()),
            pol_kind: SendPtr(pol_kind.as_mut_ptr()),
            pol_u: SendPtr(pol_u.as_mut_ptr()),
            val_kind: SendPtr(val_kind.as_mut_ptr()),
            pol_scen: SendPtr(pol_scen_ptr),
            val_scen: SendPtr(val_scen_ptr),
            n_pol: AtomicUsize::new(0),
            n_val: AtomicUsize::new(0),
            shared: cap,
            used: AtomicUsize::new(0),
        };
        if let Some(v) = val {
            if v.len() % self.cfg.val_w != 0 {
                return Err(EnvError::Buffer("value answers are not a whole number of rows of val_w floats"));
            }
        }
        let inp = match (pol, val) {
            (Some(p), Some(v)) => Some(Inputs { pol: p, val: v }),
            (None, None) => None,
            _ => return Err(EnvError::Buffer("answers missing")),
        };
        if inp.is_none() && self.blocks.iter().any(|b| b.st != RootSt::Idle) {
            return Err(EnvError::Buffer("answers missing"));
        }
        self.started = true;
        let remaining_jobs = self.jobs.len().saturating_sub(self.next_job);
        let n_busy = self.blocks.iter().filter(|b| b.st != RootSt::Idle).count();
        let n_idle = self.blocks.len() - n_busy;
        let max_active = n_busy + n_idle.min(remaining_jobs);
        // Only expand exact_budget on true straggler tails (max_active <= 2) so one Exact block never stalls the Rayon barrier!
        let exact_budget = if max_active == 0 || max_active > 2 {
            slots(&self.cfg)
        } else {
            (cap / max_active).saturating_sub(1).max(slots(&self.cfg)).min(256)
        };
        let sh = Shared { cfg: self.cfg, exact_budget, scen: &self.scen, worth: &self.worth, starts: &self.starts, jobs: &self.jobs, next_job: AtomicUsize::new(self.next_job), results: SendPtr(self.results.as_mut_ptr()), logs: SendPtr(self.logs.as_mut_ptr()), record: self.record };
        let blocks = &mut self.blocks;
        let step_block = |b: &mut Block| {
            let mut look = b.look.take().expect("the root's look-ahead cache");
            with_look_cache(&mut look, || {
                if std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| b.advance(inp.as_ref(), &sh, &out))).is_err() {
                    b.recover(&sh, &out);
                }
            });
            b.look = Some(look);
        };
        if max_active <= 1 {
            for b in blocks.iter_mut() {
                if b.st != RootSt::Idle || remaining_jobs > 0 {
                    step_block(b);
                }
            }
        } else {
            self.pool.install(|| {
                blocks.par_iter_mut().for_each(step_block);
            });
        }
        self.next_job = sh.next_job.load(Ordering::Relaxed).min(self.jobs.len());
        Ok((out.n_pol.load(Ordering::Relaxed), out.n_val.load(Ordering::Relaxed)))
    }
}

pub fn replay(scen: &(Scenario, ScenarioExtras), seed: u64, actions: &[u16], obs: &mut [f32], mask: &mut [u8]) -> Result<usize, EnvError> {
    let osz = OBS_SIZE;
    scen.0.validate()?;
    let mut cx = Combat::try_new_with(&scen.0, &scen.1)?;
    cx.reset_validated(&scen.0, &scen.1, seed, RngSet::from_run_seed_fast(seed)).map_err(EnvError::Scenario)?;
    let n = actions.len() + 1;
    if obs.len() < n * osz || mask.len() < n * ACTION_SPACE {
        return Err(EnvError::Buffer("replay buffers too small"));
    }
    for i in 0..n {
        super::write_obs_mask(&mut cx, &mut obs[i * osz..(i + 1) * osz], &mut mask[i * ACTION_SPACE..(i + 1) * ACTION_SPACE]);
        if i < actions.len() {
            match Action::from_index(actions[i] as usize) {
                Some(a) if cx.step(a) => {}
                _ => return Err(EnvError::Buffer("the recorded action is not legal: the replay diverged")),
            }
        }
    }
    Ok(n)
}

pub fn replay_steps(scen: &(Scenario, ScenarioExtras), seed: u64, actions: &[u16], steps: &[u32], obs: &mut [f32], mask: &mut [u8]) -> Result<(), EnvError> {
    scen.0.validate()?;
    let mut cx = Combat::try_new_with(&scen.0, &scen.1)?;
    cx.reset_validated(&scen.0, &scen.1, seed, RngSet::from_run_seed_fast(seed)).map_err(EnvError::Scenario)?;
    replay_steps_from(&mut cx, actions, steps, obs, mask)
}

pub fn replay_steps_from(cx: &mut Combat, actions: &[u16], steps: &[u32], obs: &mut [f32], mask: &mut [u8]) -> Result<(), EnvError> {
    let osz = OBS_SIZE;
    if obs.len() < steps.len() * osz || mask.len() < steps.len() * ACTION_SPACE {
        return Err(EnvError::Buffer("replay buffers too small"));
    }
    if steps.iter().any(|&t| t as usize > actions.len()) {
        return Err(EnvError::Buffer("a requested step is past the fight's end"));
    }
    let mut order: Vec<usize> = (0..steps.len()).collect();
    order.sort_by_key(|&k| steps[k]);
    let mut next = 0;
    for i in 0..=actions.len() {
        while next < order.len() && steps[order[next]] as usize == i {
            let k = order[next];
            super::write_obs_mask(cx, &mut obs[k * osz..(k + 1) * osz], &mut mask[k * ACTION_SPACE..(k + 1) * ACTION_SPACE]);
            next += 1;
        }
        if i < actions.len() {
            match Action::from_index(actions[i] as usize) {
                Some(a) if cx.step(a) => {}
                _ => return Err(EnvError::Buffer("the recorded action is not legal: the replay diverged")),
            }
        }
    }
    Ok(())
}
