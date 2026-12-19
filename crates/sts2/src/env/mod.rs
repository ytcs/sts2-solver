pub mod outcome;
pub mod search;

use rayon::prelude::*;
use crate::engine::ACTION_SPACE;
use crate::state::{RngSet, Stage};
use crate::ScenarioExtras;
use crate::types::Outcome;
use crate::{Action, Combat, Scenario};

pub use crate::engine::ACTION_SPACE as ACTIONS;
pub use crate::observe::OBS_SIZE as OBS;
pub use crate::scenario::ScenarioError;

pub trait ScenarioSource: Send + Sync {
    fn sample(&self, env: usize, episode_seed: u64) -> Scenario;

    fn pick(&self, _env: usize, _episode_seed: u64) -> Option<&Scenario> {
        None
    }

    fn extras(&self, _env: usize, _episode_seed: u64) -> Option<&ScenarioExtras> {
        None
    }

    fn index(&self, _env: usize, _episode_seed: u64) -> u32 {
        0
    }

    fn validate(&self) -> Result<(), ScenarioError> {
        Ok(())
    }
}

pub struct FixedScenario(pub Scenario);
impl ScenarioSource for FixedScenario {
    fn sample(&self, _env: usize, episode_seed: u64) -> Scenario {
        let mut s = self.0.clone();
        s.run_seed = episode_seed;
        s.rng = RngSet::from_run_seed(episode_seed);
        s
    }
    fn pick(&self, _env: usize, _episode_seed: u64) -> Option<&Scenario> {
        Some(&self.0)
    }
    fn validate(&self) -> Result<(), ScenarioError> {
        self.0.validate()
    }
}

pub struct PoolScenario(Vec<Scenario>, Vec<ScenarioExtras>);
impl PoolScenario {
    pub fn with_extras(v: Vec<(Scenario, ScenarioExtras)>) -> PoolScenario {
        assert!(!v.is_empty());
        let (s, e) = v.into_iter().unzip();
        PoolScenario(s, e)
    }

    fn idx(&self, episode_seed: u64) -> usize {
        (episode_seed >> 17) as usize % self.0.len()
    }
}
impl ScenarioSource for PoolScenario {
    fn sample(&self, _env: usize, episode_seed: u64) -> Scenario {
        let mut s = self.0[self.idx(episode_seed)].clone();
        s.run_seed = episode_seed;
        s.rng = RngSet::from_run_seed(episode_seed);
        s
    }
    fn pick(&self, _env: usize, episode_seed: u64) -> Option<&Scenario> {
        Some(&self.0[self.idx(episode_seed)])
    }
    fn index(&self, _env: usize, episode_seed: u64) -> u32 {
        self.idx(episode_seed) as u32
    }
    fn extras(&self, _env: usize, episode_seed: u64) -> Option<&ScenarioExtras> {
        Some(&self.1[self.idx(episode_seed)])
    }
    fn validate(&self) -> Result<(), ScenarioError> {
        self.0.iter().try_for_each(|s| s.validate())
    }
}

pub struct RoundRobinScenario(Vec<Scenario>, Vec<ScenarioExtras>);
impl RoundRobinScenario {
    pub fn with_extras(v: Vec<(Scenario, ScenarioExtras)>) -> RoundRobinScenario {
        assert!(!v.is_empty());
        let (s, e) = v.into_iter().unzip();
        RoundRobinScenario(s, e)
    }
}
impl ScenarioSource for RoundRobinScenario {
    fn sample(&self, env: usize, episode_seed: u64) -> Scenario {
        let mut s = self.0[env % self.0.len()].clone();
        s.run_seed = episode_seed;
        s.rng = RngSet::from_run_seed(episode_seed);
        s
    }
    fn pick(&self, env: usize, _episode_seed: u64) -> Option<&Scenario> {
        Some(&self.0[env % self.0.len()])
    }
    fn extras(&self, env: usize, _episode_seed: u64) -> Option<&ScenarioExtras> {
        Some(&self.1[env % self.0.len()])
    }
    fn index(&self, env: usize, _episode_seed: u64) -> u32 {
        (env % self.0.len()) as u32
    }
    fn validate(&self) -> Result<(), ScenarioError> {
        self.0.iter().try_for_each(|s| s.validate())
    }
}

#[derive(Clone, Copy, Debug)]
pub struct RewardConfig {
    pub win: f32,
    pub loss: f32,
    pub hp_bonus: f32,
    pub turn_cap: u32,
}

pub const OUTCOME_ONGOING: i8 = 0;
pub const OUTCOME_WIN: i8 = 1;
pub const OUTCOME_LOSS: i8 = -1;
pub const OUTCOME_TRUNCATED: i8 = 2;
pub const OUTCOME_UNIMPLEMENTED: i8 = 3;
pub const OUTCOME_OVERFLOW: i8 = 4;
/// The game's time-out (`ran_out_of_time`, Battleworn Dummy): survived, no reward; valued as a win without `win`.
pub const OUTCOME_TIMEOUT: i8 = 5;

#[inline]
pub fn looped(cx: &Combat) -> bool {
    cx.overflow & crate::state::ov::LOOP != 0
}

/// Observed combat-controllable persistent relics: `(relic_id, period)`.
/// `period > 1`: cyclic counter (`counter.rem_euclid(period)`); `period == 0`: binary flag (`flag(0)` as 0/1).
pub const N_SETUP_RELICS: usize = 11;
pub const SETUP_RELICS: [(u16, i32); N_SETUP_RELICS] = [
    (crate::ids::relic::PEN_NIB, 10),
    (crate::ids::relic::NUNCHAKU, crate::content::gen_relics::nunchaku::CARDS),
    (crate::ids::relic::TUNING_FORK, crate::content::gen_relics::tuning_fork::CARDS),
    (crate::ids::relic::IRON_CLUB, crate::content::gen_relics::iron_club::CARDS),
    (crate::ids::relic::JOSS_PAPER, crate::content::gen_relics::joss_paper::EXHAUST_AMOUNT),
    (crate::ids::relic::GALACTIC_DUST, crate::content::gen_relics::galactic_dust::STARS),
    (crate::ids::relic::HAPPY_FLOWER, crate::content::gen_relics::happy_flower::TURNS),
    (crate::ids::relic::FAKE_HAPPY_FLOWER, crate::content::gen_relics::fake_happy_flower::TURNS),
    (crate::ids::relic::PENDULUM, crate::content::gen_relics::pendulum::TURNS),
    (crate::ids::relic::POLLINOUS_CORE, crate::content::gen_relics::pollinous_core::TURNS),
    (crate::ids::relic::LIZARD_TAIL, 0),
];

/// Per-slot potion survival masks and persistent setup-relic end values (`-1` = relic not owned).
#[derive(Clone, Copy, Debug)]
pub struct EpisodeGoals {
    pub pots_root: u16,
    pub pots_kept: u16,
    pub relic_val: [i32; N_SETUP_RELICS],
}

impl Default for EpisodeGoals {
    fn default() -> EpisodeGoals {
        EpisodeGoals { pots_root: 0, pots_kept: 0, relic_val: [-1; N_SETUP_RELICS] }
    }
}

pub const DETAILS_COLS: usize = 16 + N_SETUP_RELICS + crate::state::MAX_POTIONS + 4;

/// Full lossless combat-end readback for Stage 6 macro (shared by `BatchEnv` and `SearchEngine`).
#[derive(Clone, Copy, Debug)]
pub struct EpisodeDetails {
    pub pots_spent: i32,
    pub pots_gained: i32,
    pub max_hp_delta: i32,
    pub gold_delta: i32,
    pub cards_lost: i32,
    pub upgrades: i32,
    pub growth: i32,
    pub enchant_inc: i32,
    pub hunt: u8,
    pub grimoire: u8,
    pub dummy: u8,
    pub lava_lamp: u8,
    pub pet_hp: i32,
    pub lizard_used: u8,
    pub pots_root: u16,
    pub pots_kept: u16,
    pub relic_val: [i32; N_SETUP_RELICS],
    pub pots_end: [i32; crate::state::MAX_POTIONS],
    pub lost_chunks: [u32; 4],
    pub byrdpip_swoops: i32,
}

impl Default for EpisodeDetails {
    fn default() -> EpisodeDetails {
        EpisodeDetails {
            pots_spent: 0, pots_gained: 0, max_hp_delta: 0, gold_delta: 0, cards_lost: 0,
            upgrades: 0, growth: 0, enchant_inc: 0, hunt: 0, grimoire: 0, dummy: 0,
            lava_lamp: 0, pet_hp: 0, lizard_used: 0, pots_root: 0, pots_kept: 0,
            relic_val: [-1; N_SETUP_RELICS],
            pots_end: [-1; crate::state::MAX_POTIONS],
            lost_chunks: [0; 4],
            byrdpip_swoops: -1,
        }
    }
}

impl EpisodeDetails {
    pub fn of(cx: &Combat, root: &outcome::Root, oc: i8) -> (EpisodeDetails, EpisodeResources, EpisodeGoals) {
        let end_kind = match oc {
            OUTCOME_WIN => outcome::End::Win,
            OUTCOME_TIMEOUT => outcome::End::Timeout,
            OUTCOME_LOSS => outcome::End::Loss,
            _ => outcome::End::Abort,
        };
        let eo = outcome::Outcome::of(cx, root, end_kind);
        let pots_gained = (0..crate::state::MAX_POTIONS)
            .filter(|&k| eo.pots_end[k] != u16::MAX && (eo.pots_kept & (1 << k)) == 0)
            .count() as i32;
        let gold_delta = eo.gold_delta + eo.royalties + eo.heist;
        let mut relic_val = [-1i32; N_SETUP_RELICS];
        let mut byrdpip_swoops = -1i32;
        for r in cx.player.relics.iter() {
            if r.id == crate::ids::relic::BYRDPIP {
                byrdpip_swoops = r.counter;
            }
            for (k, &(rid, period)) in SETUP_RELICS.iter().enumerate() {
                if r.id == rid {
                    relic_val[k] = if period > 1 { r.counter.rem_euclid(period) } else { i32::from(r.flag(0)) };
                }
            }
        }
        let mut pots_end = [-1i32; crate::state::MAX_POTIONS];
        for (k, &pid) in eo.pots_end.iter().enumerate() {
            if pid != u16::MAX {
                pots_end[k] = pid as i32;
            }
        }
        let lost_chunks = [
            (eo.lost & 0xF_FFFF) as u32,
            ((eo.lost >> 20) & 0xF_FFFF) as u32,
            ((eo.lost >> 40) & 0xF_FFFF) as u32,
            ((eo.lost >> 60) & 0xF_FFFF) as u32,
        ];
        let det = EpisodeDetails {
            pots_spent: eo.pots_gone() as i32,
            pots_gained,
            max_hp_delta: eo.max_hp_delta,
            gold_delta,
            cards_lost: eo.cards_held,
            upgrades: eo.upgrades,
            growth: eo.growth,
            enchant_inc: eo.enchant_inc,
            hunt: eo.hunt,
            grimoire: eo.grimoire,
            dummy: eo.dummy,
            lava_lamp: u8::from(eo.lava_lamp),
            pet_hp: eo.pet_hp,
            lizard_used: u8::from(eo.lizard_used),
            pots_root: eo.pots_root,
            pots_kept: eo.pots_kept,
            relic_val,
            pots_end,
            lost_chunks,
            byrdpip_swoops,
        };
        let res = EpisodeResources {
            pots_spent: det.pots_spent,
            pots_gained: det.pots_gained,
            max_hp_delta: det.max_hp_delta,
            gold_delta: det.gold_delta,
            cards_lost: det.cards_lost,
            deck_gain: eo.upgrades + eo.growth + eo.enchant_inc,
            extra_rewards: eo.hunt as i32 + eo.grimoire as i32 + i32::from(eo.dummy > 0),
            lizard_used: i32::from(eo.lizard_used),
        };
        let goals = EpisodeGoals { pots_root: eo.pots_root, pots_kept: eo.pots_kept, relic_val };
        (det, res, goals)
    }

    pub fn write_row(&self, row: &mut [f32]) {
        row[0] = self.pots_spent as f32;
        row[1] = self.pots_gained as f32;
        row[2] = self.max_hp_delta as f32;
        row[3] = self.gold_delta as f32;
        row[4] = self.cards_lost as f32;
        row[5] = self.upgrades as f32;
        row[6] = self.growth as f32;
        row[7] = self.enchant_inc as f32;
        row[8] = self.hunt as f32;
        row[9] = self.grimoire as f32;
        row[10] = self.dummy as f32;
        row[11] = self.lava_lamp as f32;
        row[12] = self.pet_hp as f32;
        row[13] = self.lizard_used as f32;
        row[14] = self.pots_root as f32;
        row[15] = self.pots_kept as f32;
        let off_sr = 16;
        for (j, &v) in self.relic_val.iter().enumerate() {
            row[off_sr + j] = v as f32;
        }
        let off_pot = off_sr + N_SETUP_RELICS;
        for (j, &v) in self.pots_end.iter().enumerate() {
            row[off_pot + j] = v as f32;
        }
        let off_lost = off_pot + crate::state::MAX_POTIONS;
        for (j, &v) in self.lost_chunks.iter().enumerate() {
            row[off_lost + j] = v as f32;
        }
    }
}

struct Slot {
    cx: Combat,
    steps: u32,
    episode: u64,
    scen: u32,
    hp0: f32,
    root: outcome::Root,
    last: EpisodeInfo,
    last_res: EpisodeResources,
    last_goals: EpisodeGoals,
    last_details: EpisodeDetails,
}

#[derive(Clone, Copy, Default, Debug)]
pub struct EpisodeInfo {
    pub scen: u32,
    pub hp_lost: f32,
    pub hp_end: f32,
    pub len: u32,
    pub hp_end_abs: i32,
    pub max_hp_end: i32,
    pub turns: i32,
}

/// Macro-relevant resource deltas at episode end (measured against the fight's root state via `outcome::Outcome::of`).
#[derive(Clone, Copy, Default, Debug)]
pub struct EpisodeResources {
    pub pots_spent: i32,
    pub pots_gained: i32,
    pub max_hp_delta: i32,
    pub gold_delta: i32,
    pub cards_lost: i32,
    pub deck_gain: i32,
    pub extra_rewards: i32,
    pub lizard_used: i32,
}

#[derive(Debug)]
pub enum EnvError {
    Scenario(ScenarioError),
    Pool(String),
    Buffer(&'static str),
}
impl From<ScenarioError> for EnvError {
    fn from(e: ScenarioError) -> EnvError {
        EnvError::Scenario(e)
    }
}

const WORKER_STACK: usize = 32 << 20;

static ENV_POOL: std::sync::OnceLock<Result<rayon::ThreadPool, String>> = std::sync::OnceLock::new();

pub struct BatchEnv {
    slots: Vec<Slot>,
    source: Box<dyn ScenarioSource>,
    reward_cfg: RewardConfig,
    max_steps: u32,
    base_seed: u64,
    auto_reset: bool,
    pool: &'static rayon::ThreadPool,
}

pub struct StepOut<'a> {
    pub obs: &'a mut [f32],
    pub mask: &'a mut [u8],
    pub reward: &'a mut [f32],
    pub done: &'a mut [u8],
    pub outcome: &'a mut [i8],
    pub illegal: &'a mut [u8],
}

fn start_episode(source: &dyn ScenarioSource, env: usize, episode_seed: u64, cx: &mut Combat) {
    let default_ex = crate::ScenarioExtras::default();
    let ex = source.extras(env, episode_seed).unwrap_or(&default_ex);
    let r = match source.pick(env, episode_seed) {
        Some(sc) => cx.reset_validated(sc, ex, episode_seed, RngSet::from_run_seed_fast(episode_seed)),
        None => {
            let sc = source.sample(env, episode_seed);
            match sc.validate() {
                Ok(()) => cx.reset_validated(&sc, ex, sc.run_seed, sc.rng),
                Err(e) => Err(e),
            }
        }
    };
    if r.is_err() {
        cx.overflow |= crate::state::ov::SCENARIO;
    }
}

#[inline(never)]
#[allow(clippy::too_many_arguments)]
fn step_one(
    cfg: RewardConfig,
    max_steps: u32,
    base: u64,
    auto_reset: bool,
    source: &dyn ScenarioSource,
    env: usize,
    slot: &mut Slot,
    a: i32,
    obs: &mut [f32],
    mask: &mut [u8],
    reward: &mut f32,
    done: &mut u8,
    outcome: &mut i8,
    illegal: &mut u8,
) {
    *reward = 0.0;
    *done = 0;
    *outcome = OUTCOME_ONGOING;
    *illegal = 0;
    if a < 0 {
        return;
    }
    let ok = match Action::from_index(a as usize) {
        Some(act) => slot.cx.step(act),
        None => false,
    };
    if !ok {
        *illegal = 1;
    } else {
        slot.steps += 1;
    }
    let mut end = None;
    if slot.cx.missing.is_some() {
        end = Some((OUTCOME_UNIMPLEMENTED, 0.0));
    } else if looped(&slot.cx) {
        end = Some((OUTCOME_LOSS, cfg.loss));
    } else if slot.cx.overflow != 0 {
        end = Some((OUTCOME_OVERFLOW, 0.0));
    } else if slot.cx.stage == Stage::Over {
        let c = &slot.cx;
        let me = c.cr(0);
        match c.outcome {
            Outcome::Victory if !c.ran_out_of_time => end = Some((OUTCOME_WIN, cfg.win + cfg.hp_bonus * me.hp as f32 / me.max_hp.max(1) as f32)),
            Outcome::Victory => end = Some((OUTCOME_TIMEOUT, cfg.hp_bonus * me.hp as f32 / me.max_hp.max(1) as f32)),
            _ => end = Some((OUTCOME_LOSS, cfg.loss)),
        }
    } else if cfg.turn_cap > 0 && slot.cx.player.turn_number > cfg.turn_cap as i32 {
        end = Some((OUTCOME_LOSS, cfg.loss));
    } else if slot.steps >= max_steps {
        end = Some((OUTCOME_TRUNCATED, 0.0));
    }
    if let Some((oc, r)) = end {
        *done = 1;
        *outcome = oc;
        *reward += r;
        let me = slot.cx.cr(0);
        let alive = oc == OUTCOME_WIN || oc == OUTCOME_TIMEOUT;
        let end_frac = if alive { me.hp as f32 / me.max_hp.max(1) as f32 } else { 0.0 };
        let (det, res, goals) = EpisodeDetails::of(&slot.cx, &slot.root, oc);
        slot.last = EpisodeInfo { scen: slot.scen, hp_lost: slot.hp0 - end_frac, hp_end: end_frac, len: slot.steps, hp_end_abs: if alive { me.hp } else { 0 },
                                  max_hp_end: me.max_hp, turns: slot.cx.player.turn_number };
        slot.last_res = res;
        slot.last_goals = goals;
        slot.last_details = det;
        if !auto_reset {
            return;
        }
        slot.episode += 1;
        slot.steps = 0;
        let seed = BatchEnv::episode_seed(base, env, slot.episode);
        start_episode(source, env, seed, &mut slot.cx);
        slot.scen = source.index(env, seed);
        slot.hp0 = slot.cx.cr(0).hp as f32 / slot.cx.cr(0).max_hp.max(1) as f32;
        slot.root = outcome::Root::of(&slot.cx);
    }
    write_obs_mask(&mut slot.cx, obs, mask);
}

impl BatchEnv {
    pub fn try_new(n: usize, source: Box<dyn ScenarioSource>, reward_cfg: RewardConfig, max_steps: u32, base_seed: u64) -> Result<BatchEnv, EnvError> {
        source.validate()?;
        let pool = ENV_POOL
            .get_or_init(|| {
                rayon::ThreadPoolBuilder::new()
                    .stack_size(WORKER_STACK)
                    .thread_name(|i| format!("sts2-env-{i}"))
                    .build()
                    .map_err(|e| e.to_string())
            })
            .as_ref()
            .map_err(|e| EnvError::Pool(e.clone()))?;
        let slots: Result<Vec<Slot>, ScenarioError> = pool.install(|| {
            (0..n)
                .into_par_iter()
                .map(|i| {
                    let episode = Self::episode_seed(base_seed, i, 0);
                    let sc = source.sample(i, episode);
                    let default_ex = ScenarioExtras::default();
                    let cx = Combat::try_new_with(&sc, source.extras(i, episode).unwrap_or(&default_ex))?;
                    let hp0 = cx.cr(0).hp as f32 / cx.cr(0).max_hp.max(1) as f32;
                    let root = outcome::Root::of(&cx);
                    Ok(Slot { cx, steps: 0, episode: 0, scen: source.index(i, episode), hp0, root, last: EpisodeInfo::default(), last_res: EpisodeResources::default(), last_goals: EpisodeGoals::default(), last_details: EpisodeDetails::default() })
                })
                .collect()
        });
        Ok(BatchEnv { slots: slots?, source, reward_cfg, max_steps, base_seed, auto_reset: true, pool })
    }

    pub fn set_auto_reset(&mut self, auto_reset: bool) {
        self.auto_reset = auto_reset;
    }

    #[inline]
    fn episode_seed(base: u64, env: usize, episode: u64) -> u64 {
        let mut z = base ^ (env as u64).wrapping_mul(0x9E3779B97F4A7C15) ^ episode.wrapping_mul(0xBF58476D1CE4E5B9);
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58476D1CE4E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D049BB133111EB);
        z ^ (z >> 31)
    }

    pub fn len(&self) -> usize {
        self.slots.len()
    }

    pub fn is_empty(&self) -> bool {
        self.slots.is_empty()
    }

    pub fn episode_info(&self, out: &mut [EpisodeInfo]) {
        for (o, s) in out.iter_mut().zip(self.slots.iter()) {
            *o = s.last;
        }
    }

    pub fn episode_resources(&self, out: &mut [EpisodeResources]) {
        for (o, s) in out.iter_mut().zip(self.slots.iter()) {
            *o = s.last_res;
        }
    }

    pub fn episode_goals(&self, out: &mut [EpisodeGoals]) {
        for (o, s) in out.iter_mut().zip(self.slots.iter()) {
            *o = s.last_goals;
        }
    }

    pub fn episode_details(&self, out: &mut [EpisodeDetails]) {
        for (o, s) in out.iter_mut().zip(self.slots.iter()) {
            *o = s.last_details;
        }
    }

    pub fn observe_all(&mut self, obs: &mut [f32], mask: &mut [u8]) -> Result<(), EnvError> {
        let n = self.slots.len();
        let osz = OBS;
        if obs.len() < n * osz {
            return Err(EnvError::Buffer("obs buffer shorter than n_envs * obs_size"));
        }
        if mask.len() < n * ACTION_SPACE {
            return Err(EnvError::Buffer("mask buffer shorter than n_envs * ACTION_SPACE"));
        }
        let slots = &mut self.slots;
        self.pool.install(|| {
            slots
                .par_iter_mut()
                .zip(obs[..n * osz].par_chunks_mut(osz))
                .zip(mask[..n * ACTION_SPACE].par_chunks_mut(ACTION_SPACE))
                .for_each(|((s, o), m)| observe_one(s, o, m));
        });
        Ok(())
    }

    pub fn step(&mut self, actions: &[i32], out: StepOut) -> Result<(), EnvError> {
        let n = self.slots.len();
        if actions.len() < n {
            return Err(EnvError::Buffer("actions shorter than n_envs"));
        }
        let osz = OBS;
        if out.obs.len() < n * osz {
            return Err(EnvError::Buffer("obs buffer shorter than n_envs * obs_size"));
        }
        if out.mask.len() < n * ACTION_SPACE {
            return Err(EnvError::Buffer("mask buffer shorter than n_envs * ACTION_SPACE"));
        }
        if out.reward.len() < n || out.done.len() < n || out.outcome.len() < n || out.illegal.len() < n {
            return Err(EnvError::Buffer("reward / done / outcome / illegal shorter than n_envs"));
        }
        let cfg = self.reward_cfg;
        let max_steps = self.max_steps;
        let base = self.base_seed;
        let auto_reset = self.auto_reset;
        let source = &*self.source;
        let slots = &mut self.slots;
        self.pool.install(|| {
            slots
                .par_iter_mut()
                .enumerate()
                .zip(actions[..n].par_iter())
                .zip(out.obs[..n * osz].par_chunks_mut(osz))
                .zip(out.mask[..n * ACTION_SPACE].par_chunks_mut(ACTION_SPACE))
                .zip(out.reward[..n].par_iter_mut())
                .zip(out.done[..n].par_iter_mut())
                .zip(out.outcome[..n].par_iter_mut())
                .zip(out.illegal[..n].par_iter_mut())
                .for_each(|((((((((env, slot), &a), obs), mask), reward), done), outcome), illegal)| {
                    step_one(cfg, max_steps, base, auto_reset, source, env, slot, a, obs, mask, reward, done, outcome, illegal)
                });
        });
        Ok(())
    }

    pub fn shape_meta(&self, dec_rows: &mut [i32]) -> [i32; 3] {
        let mut max_e: usize = 1;
        let mut max_l: usize = 1;
        let mut n_dec: usize = 0;
        let dcap = dec_rows.len();
        for (k, s) in self.slots.iter().enumerate() {
            let ne = s.cx.enemies.len();
            if ne > max_e {
                max_e = ne;
            }
            let nl = s.cx.player.draw.len().max(s.cx.player.discard.len()).max(s.cx.player.exhaust.len());
            if nl > max_l {
                max_l = nl;
            }
            if s.cx.decision.is_some() {
                if n_dec < dcap {
                    dec_rows[n_dec] = k as i32;
                }
                n_dec += 1;
            }
        }
        [max_e as i32, max_l as i32, n_dec as i32]
    }
}

/// The first observation of every scenario under a seed, equal to `BatchEnv` with a round-robin source of n = len envs, then `observe_all`.
pub struct FightStarts {
    source: RoundRobinScenario,
    n: usize,
    pool: &'static rayon::ThreadPool,
}

static STARTS_POOL: std::sync::OnceLock<Result<rayon::ThreadPool, String>> = std::sync::OnceLock::new();

impl FightStarts {
    pub fn try_new(scs: Vec<(Scenario, ScenarioExtras)>) -> Result<FightStarts, EnvError> {
        if scs.is_empty() {
            return Err(EnvError::Buffer("no scenarios"));
        }
        let n = scs.len();
        let source = RoundRobinScenario::with_extras(scs);
        source.validate()?;
        let pool = STARTS_POOL
            .get_or_init(|| {
                rayon::ThreadPoolBuilder::new().stack_size(WORKER_STACK).thread_name(|i| format!("sts2-starts-{i}")).build().map_err(|e| e.to_string())
            })
            .as_ref()
            .map_err(|e| EnvError::Pool(e.clone()))?;
        Ok(FightStarts { source, n, pool })
    }

    pub fn len(&self) -> usize {
        self.n
    }

    pub fn is_empty(&self) -> bool {
        self.n == 0
    }

    pub fn observe(&self, seed: u64, obs: &mut [f32], mask: &mut [u8]) -> Result<(), EnvError> {
        let (n, osz) = (self.n, OBS);
        if obs.len() < n * osz || mask.len() < n * ACTION_SPACE {
            return Err(EnvError::Buffer("obs / mask buffer shorter than n * size"));
        }
        let source = &self.source;
        self.pool.install(|| {
            obs[..n * osz]
                .par_chunks_mut(osz)
                .zip(mask[..n * ACTION_SPACE].par_chunks_mut(ACTION_SPACE))
                .enumerate()
                .try_for_each(|(i, (o, m))| {
                    let episode = BatchEnv::episode_seed(seed, i, 0);
                    let sc = source.sample(i, episode);
                    let mut cx = Combat::try_new_with(&sc, &source.1[i])?;
                    write_obs_mask(&mut cx, o, m);
                    Ok(())
                })
        })
    }

    pub fn observe_shuffles_into(&self, seeds: &[u64], obs: &mut [f32]) -> Result<(), EnvError> {
        let (n, sh, osz) = (self.n, seeds.len(), OBS);
        let total = n * sh;
        if total == 0 {
            return Ok(());
        }
        if obs.len() < total * osz {
            return Err(EnvError::Buffer("obs buffer shorter than shuffles * n * OBS"));
        }
        let source = &self.source;
        self.pool.install(|| {
            obs[..total * osz]
                .par_chunks_mut(osz)
                .enumerate()
                .try_for_each(|(row, o)| {
                    let s_idx = row / n;
                    let i = row - s_idx * n;
                    let episode = BatchEnv::episode_seed(seeds[s_idx], i, 0);
                    let sc = source.sample(i, episode);
                    let mut cx = Combat::try_new_with(&sc, &source.1[i])?;
                    let mut buf = crate::engine::ActionBuf::new();
                    let mut playable = 0u16;
                    cx.legal_actions_ex(&mut buf, &mut playable);
                    cx.observe_ex(o, Some(playable));
                    cx.sync_overflow();
                    Ok(())
                })
        })
    }
}

#[inline(never)]
fn observe_one(s: &mut Slot, obs: &mut [f32], mask: &mut [u8]) {
    write_obs_mask(&mut s.cx, obs, mask);
}

pub(crate) fn write_obs_mask(cx: &mut Combat, obs: &mut [f32], mask: &mut [u8]) {
    let mut buf = crate::engine::ActionBuf::new();
    let mut playable = 0u16;
    cx.legal_actions_ex(&mut buf, &mut playable);
    cx.observe_ex(obs, Some(playable));
    mask[..ACTION_SPACE].fill(0);
    for a in buf.iter() {
        mask[a.index()] = 1;
    }
    cx.sync_overflow();
}

#[inline]
fn sum_enemy_hp(cx: &Combat) -> f32 {
    let mut s = 0.0f32;
    for &e in cx.enemies.iter() {
        let cr = cx.cr(e);
        if cr.is_alive() && cr.hp > 0 {
            s += (cr.hp as f32).min(20000.0);
        }
    }
    s
}

#[inline]
fn check_end(cx: &Combat, steps: u32, max_steps: u32, turn_cap: u32) -> Option<i8> {
    if cx.missing.is_some() {
        Some(OUTCOME_UNIMPLEMENTED)
    } else if looped(cx) {
        Some(OUTCOME_LOSS)
    } else if cx.overflow != 0 {
        Some(OUTCOME_OVERFLOW)
    } else if cx.stage == Stage::Over {
        match cx.outcome {
            Outcome::Victory if !cx.ran_out_of_time => Some(OUTCOME_WIN),
            Outcome::Victory => Some(OUTCOME_TIMEOUT),
            _ => Some(OUTCOME_LOSS),
        }
    } else if turn_cap > 0 && cx.player.turn_number > turn_cap as i32 {
        Some(OUTCOME_LOSS)
    } else if steps >= max_steps {
        Some(OUTCOME_TRUNCATED)
    } else {
        None
    }
}

struct QueueSlot {
    cx: Combat,
    root: outcome::Root,
    job: i32,
    steps: u32,
    ehp0: f32,
    min_ehp: f32,
    done_buf: Vec<(usize, i8, i32, EpisodeDetails, f32, f32)>,
}

/// Queue-draining batched combat runner with in-Rust forced-single-action auto-skip.
/// Keeps `n_slots` active fights continuously full until all `n_jobs` scenarios finish,
/// eliminating wave-barrier tail-drain and wasted forced-action GPU/Python roundtrips.
pub struct CombatQueue {
    scs: Vec<(Scenario, ScenarioExtras)>,
    slots: Vec<QueueSlot>,
    next_job: std::sync::atomic::AtomicUsize,
    max_steps: u32,
    turn_cap: u32,
    base_seed: u64,
    pool: &'static rayon::ThreadPool,
    out_outcome: Vec<i8>,
    out_hp_end: Vec<i32>,
    out_details: Vec<EpisodeDetails>,
    out_ehp0: Vec<f32>,
    out_min_ehp: Vec<f32>,
}

impl CombatQueue {
    pub fn try_new(scs: Vec<(Scenario, ScenarioExtras)>, n_slots: usize, seed: u64, max_steps: u32, turn_cap: u32) -> Result<CombatQueue, EnvError> {
        if scs.is_empty() {
            return Err(EnvError::Buffer("no scenarios"));
        }
        for (sc, _) in &scs {
            sc.validate()?;
        }
        let n_jobs = scs.len();
        let m = n_slots.max(1).min(n_jobs);
        let pool = ENV_POOL
            .get_or_init(|| {
                rayon::ThreadPoolBuilder::new()
                    .stack_size(WORKER_STACK)
                    .thread_name(|i| format!("sts2-env-{i}"))
                    .build()
                    .map_err(|e| e.to_string())
            })
            .as_ref()
            .map_err(|e| EnvError::Pool(e.clone()))?;
        let slots: Result<Vec<QueueSlot>, ScenarioError> = pool.install(|| {
            (0..m)
                .into_par_iter()
                .map(|i| {
                    let ep = BatchEnv::episode_seed(seed, i, 0);
                    let mut sc = scs[i].0.clone();
                    sc.run_seed = ep;
                    sc.rng = RngSet::from_run_seed_fast(ep);
                    let cx = Combat::try_new_with(&sc, &scs[i].1)?;
                    let root = outcome::Root::of(&cx);
                    let ehp0 = sum_enemy_hp(&cx).max(1.0);
                    Ok(QueueSlot { cx, root, job: i as i32, steps: 0, ehp0, min_ehp: ehp0, done_buf: Vec::new() })
                })
                .collect()
        });
        Ok(CombatQueue {
            scs,
            slots: slots?,
            next_job: std::sync::atomic::AtomicUsize::new(m),
            max_steps,
            turn_cap,
            base_seed: seed,
            pool,
            out_outcome: vec![OUTCOME_LOSS; n_jobs],
            out_hp_end: vec![0; n_jobs],
            out_details: vec![EpisodeDetails::default(); n_jobs],
            out_ehp0: vec![1.0; n_jobs],
            out_min_ehp: vec![1.0; n_jobs],
        })
    }

    pub fn n_slots(&self) -> usize {
        self.slots.len()
    }

    pub fn n_jobs(&self) -> usize {
        self.scs.len()
    }

    #[inline(never)]
    fn advance_until_choice(
        slot: &mut QueueSlot,
        scs: &[(Scenario, ScenarioExtras)],
        next_job: &std::sync::atomic::AtomicUsize,
        base_seed: u64,
        max_steps: u32,
        turn_cap: u32,
        obs: &mut [f32],
        mask: &mut [u8],
    ) {
        let mut buf = crate::engine::ActionBuf::new();
        let n_jobs = scs.len();
        loop {
            if slot.job < 0 {
                return;
            }
            if let Some(oc) = check_end(&slot.cx, slot.steps, max_steps, turn_cap) {
                let alive = oc == OUTCOME_WIN || oc == OUTCOME_TIMEOUT;
                let hp_end = if alive { slot.cx.cr(0).hp } else { 0 };
                let (det, _, _) = EpisodeDetails::of(&slot.cx, &slot.root, oc);
                slot.done_buf.push((slot.job as usize, oc, hp_end, det, slot.ehp0, slot.min_ehp));
                let nj = next_job.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                if nj >= n_jobs {
                    slot.job = -1;
                    return;
                }
                let ep = BatchEnv::episode_seed(base_seed, nj, 0);
                if slot.cx.reset_validated(&scs[nj].0, &scs[nj].1, ep, RngSet::from_run_seed_fast(ep)).is_err() {
                    slot.cx.overflow |= crate::state::ov::SCENARIO;
                }
                slot.root = outcome::Root::of(&slot.cx);
                slot.job = nj as i32;
                slot.steps = 0;
                slot.ehp0 = sum_enemy_hp(&slot.cx).max(1.0);
                slot.min_ehp = slot.ehp0;
                continue;
            }
            let cur_ehp = sum_enemy_hp(&slot.cx);
            if cur_ehp < slot.min_ehp {
                slot.min_ehp = cur_ehp;
            }
            buf.clear();
            let mut playable = 0u16;
            slot.cx.legal_actions_ex(&mut buf, &mut playable);
            if buf.len() == 1 && slot.steps < max_steps {
                let only_a = buf.as_slice()[0];
                if slot.cx.step(only_a) {
                    slot.steps += 1;
                    continue;
                }
            }
            slot.cx.observe_ex(obs, Some(playable));
            mask[..ACTION_SPACE].fill(0);
            for a in buf.iter() {
                mask[a.index()] = 1;
            }
            slot.cx.sync_overflow();
            return;
        }
    }

    fn flush_done(&mut self) {
        for s in &mut self.slots {
            for (ji, oc, hp, det, ehp0, min_ehp) in s.done_buf.drain(..) {
                self.out_outcome[ji] = oc;
                self.out_hp_end[ji] = hp;
                self.out_details[ji] = det;
                self.out_ehp0[ji] = ehp0;
                self.out_min_ehp[ji] = min_ehp;
            }
        }
    }

    pub fn reset(&mut self, obs: &mut [f32], mask: &mut [u8], slot_job: &mut [i32]) -> Result<usize, EnvError> {
        let m = self.slots.len();
        let osz = OBS;
        if obs.len() < m * osz || mask.len() < m * ACTION_SPACE || slot_job.len() < m {
            return Err(EnvError::Buffer("CombatQueue buffer too small"));
        }
        let scs = &self.scs;
        let next_job = &self.next_job;
        let base_seed = self.base_seed;
        let max_steps = self.max_steps;
        let turn_cap = self.turn_cap;
        let slots = &mut self.slots;
        self.pool.install(|| {
            slots
                .par_iter_mut()
                .zip(obs[..m * osz].par_chunks_mut(osz))
                .zip(mask[..m * ACTION_SPACE].par_chunks_mut(ACTION_SPACE))
                .zip(slot_job[..m].par_iter_mut())
                .for_each(|(((slot, o), mk), sj)| {
                    Self::advance_until_choice(slot, scs, next_job, base_seed, max_steps, turn_cap, o, mk);
                    *sj = slot.job;
                });
        });
        self.flush_done();
        Ok(slot_job[..m].iter().filter(|&&j| j >= 0).count())
    }

    pub fn step(&mut self, actions: &[i32], obs: &mut [f32], mask: &mut [u8], slot_job: &mut [i32]) -> Result<usize, EnvError> {
        let m = self.slots.len();
        let osz = OBS;
        if actions.len() < m || obs.len() < m * osz || mask.len() < m * ACTION_SPACE || slot_job.len() < m {
            return Err(EnvError::Buffer("CombatQueue buffer too small"));
        }
        let scs = &self.scs;
        let next_job = &self.next_job;
        let base_seed = self.base_seed;
        let max_steps = self.max_steps;
        let turn_cap = self.turn_cap;
        let slots = &mut self.slots;
        self.pool.install(|| {
            slots
                .par_iter_mut()
                .zip(actions[..m].par_iter())
                .zip(obs[..m * osz].par_chunks_mut(osz))
                .zip(mask[..m * ACTION_SPACE].par_chunks_mut(ACTION_SPACE))
                .zip(slot_job[..m].par_iter_mut())
                .for_each(|((((slot, &a), o), mk), sj)| {
                    if slot.job < 0 || a < 0 {
                        *sj = slot.job;
                        return;
                    }
                    if let Some(act) = Action::from_index(a as usize) {
                        if slot.cx.step(act) {
                            slot.steps += 1;
                        }
                    }
                    Self::advance_until_choice(slot, scs, next_job, base_seed, max_steps, turn_cap, o, mk);
                    *sj = slot.job;
                });
        });
        self.flush_done();
        Ok(slot_job[..m].iter().filter(|&&j| j >= 0).count())
    }

    pub fn results(&self, outcomes: &mut [i8], hp_ends: &mut [i32], details: &mut [f32], ehp0: &mut [f32], min_ehp: &mut [f32]) -> Result<(), EnvError> {
        let n = self.scs.len();
        if outcomes.len() < n || hp_ends.len() < n || details.len() < n * DETAILS_COLS || ehp0.len() < n || min_ehp.len() < n {
            return Err(EnvError::Buffer("CombatQueue results buffer too small"));
        }
        outcomes[..n].copy_from_slice(&self.out_outcome);
        hp_ends[..n].copy_from_slice(&self.out_hp_end);
        ehp0[..n].copy_from_slice(&self.out_ehp0);
        min_ehp[..n].copy_from_slice(&self.out_min_ehp);
        for (k, d) in self.out_details.iter().enumerate() {
            d.write_row(&mut details[k * DETAILS_COLS..(k + 1) * DETAILS_COLS]);
        }
        Ok(())
    }
}

/// Persistent streaming queue-draining combat runner with Rust active-slot compaction and in-Rust `(E, L, dec_rows)`.
/// Keeps `0..active` contiguous and pinned across waves so `enqueue()` / `step()` / `drain_done()` have
/// zero wave-barrier tail-drains, zero per-wave reallocations, and zero Python `np.take` / `_obs_caps`.
pub struct StreamingCombatQueue {
    n_slots: usize,
    max_steps: u32,
    turn_cap: u32,
    pool: &'static rayon::ThreadPool,
    slots: Vec<QueueSlot>,
    active: usize,
    pending: std::sync::Mutex<std::collections::VecDeque<(i32, u64, Scenario, ScenarioExtras)>>,
    completed: Vec<(i32, i8, i32, EpisodeDetails, f32, f32)>,
}

impl StreamingCombatQueue {
    pub fn try_new(n_slots: usize, max_steps: u32, turn_cap: u32) -> Result<StreamingCombatQueue, EnvError> {
        let pool = ENV_POOL
            .get_or_init(|| {
                rayon::ThreadPoolBuilder::new()
                    .stack_size(WORKER_STACK)
                    .thread_name(|i| format!("sts2-env-{i}"))
                    .build()
                    .map_err(|e| e.to_string())
            })
            .as_ref()
            .map_err(|e| EnvError::Pool(e.clone()))?;
        Ok(StreamingCombatQueue {
            n_slots: n_slots.max(1),
            max_steps,
            turn_cap,
            pool,
            slots: Vec::with_capacity(n_slots.max(1)),
            active: 0,
            pending: std::sync::Mutex::new(std::collections::VecDeque::new()),
            completed: Vec::new(),
        })
    }

    pub fn n_slots(&self) -> usize {
        self.n_slots
    }

    pub fn active_count(&self) -> usize {
        self.active
    }

    pub fn completed_count(&self) -> usize {
        self.completed.len()
    }

    #[inline(never)]
    fn advance_stream(
        slot: &mut QueueSlot,
        pending: &std::sync::Mutex<std::collections::VecDeque<(i32, u64, Scenario, ScenarioExtras)>>,
        max_steps: u32,
        turn_cap: u32,
        obs: &mut [f32],
        mask: &mut [u8],
    ) {
        let mut buf = crate::engine::ActionBuf::new();
        loop {
            if slot.job < 0 {
                return;
            }
            if let Some(oc) = check_end(&slot.cx, slot.steps, max_steps, turn_cap) {
                let alive = oc == OUTCOME_WIN || oc == OUTCOME_TIMEOUT;
                let hp_end = if alive { slot.cx.cr(0).hp } else { 0 };
                let (det, _, _) = EpisodeDetails::of(&slot.cx, &slot.root, oc);
                slot.done_buf.push((slot.job as usize, oc, hp_end, det, slot.ehp0, slot.min_ehp));
                let next_item = {
                    let mut q = pending.lock().unwrap();
                    q.pop_front()
                };
                let Some((jid, seed, sc, ex)) = next_item else {
                    slot.job = -1;
                    return;
                };
                let ep = BatchEnv::episode_seed(seed, jid as usize, 0);
                if slot.cx.reset_validated(&sc, &ex, ep, RngSet::from_run_seed_fast(ep)).is_err() {
                    slot.cx.overflow |= crate::state::ov::SCENARIO;
                }
                slot.root = outcome::Root::of(&slot.cx);
                slot.job = jid;
                slot.steps = 0;
                slot.ehp0 = sum_enemy_hp(&slot.cx).max(1.0);
                slot.min_ehp = slot.ehp0;
                continue;
            }
            let cur_ehp = sum_enemy_hp(&slot.cx);
            if cur_ehp < slot.min_ehp {
                slot.min_ehp = cur_ehp;
            }
            buf.clear();
            let mut playable = 0u16;
            slot.cx.legal_actions_ex(&mut buf, &mut playable);
            if buf.len() == 1 && slot.steps < max_steps {
                let only_a = buf.as_slice()[0];
                if slot.cx.step(only_a) {
                    slot.steps += 1;
                    continue;
                }
            }
            slot.cx.observe_ex(obs, Some(playable));
            mask[..ACTION_SPACE].fill(0);
            for a in buf.iter() {
                mask[a.index()] = 1;
            }
            slot.cx.sync_overflow();
            return;
        }
    }

    fn flush_compact_meta(
        &mut self,
        end_idx: usize,
        obs: &mut [f32],
        mask: &mut [u8],
        slot_job: &mut [i32],
        dec_rows: &mut [i32],
    ) -> [i32; 5] {
        let osz = OBS;
        for s in self.slots[..end_idx].iter_mut() {
            for (ji, oc, hp, det, ehp0, min_ehp) in s.done_buf.drain(..) {
                self.completed.push((ji as i32, oc, hp, det, ehp0, min_ehp));
            }
        }
        // Swap-compact dead slots (job < 0) to back so [0..active] is always 100% contiguous
        let mut ac = end_idx;
        let mut i = 0;
        while i < ac {
            if self.slots[i].job < 0 {
                ac -= 1;
                if i < ac {
                    self.slots.swap(i, ac);
                    let src_o = ac * osz;
                    let dst_o = i * osz;
                    obs.copy_within(src_o..src_o + osz, dst_o);
                    let src_m = ac * ACTION_SPACE;
                    let dst_m = i * ACTION_SPACE;
                    mask.copy_within(src_m..src_m + ACTION_SPACE, dst_m);
                }
            } else {
                i += 1;
            }
        }
        self.active = ac;
        let mut max_e: usize = 1;
        let mut max_l: usize = 1;
        let mut n_dec: usize = 0;
        let dcap = dec_rows.len();
        for (k, s) in self.slots[..ac].iter().enumerate() {
            slot_job[k] = s.job;
            let ne = s.cx.enemies.len();
            if ne > max_e {
                max_e = ne;
            }
            let nl = s.cx.player.draw.len().max(s.cx.player.discard.len()).max(s.cx.player.exhaust.len());
            if nl > max_l {
                max_l = nl;
            }
            if s.cx.decision.is_some() {
                if n_dec < dcap {
                    dec_rows[n_dec] = k as i32;
                }
                n_dec += 1;
            }
        }
        [ac as i32, self.completed.len() as i32, max_e as i32, max_l as i32, n_dec as i32]
    }

    pub fn enqueue(
        &mut self,
        items: Vec<(i32, u64, Scenario, ScenarioExtras)>,
        obs: &mut [f32],
        mask: &mut [u8],
        slot_job: &mut [i32],
        dec_rows: &mut [i32],
    ) -> Result<[i32; 5], EnvError> {
        let osz = OBS;
        if obs.len() < self.n_slots * osz || mask.len() < self.n_slots * ACTION_SPACE || slot_job.len() < self.n_slots {
            return Err(EnvError::Buffer("StreamingCombatQueue buffer too small"));
        }
        {
            let mut q = self.pending.lock().unwrap();
            for it in items {
                q.push_back(it);
            }
        }
        let free = self.n_slots.saturating_sub(self.active);
        let mut to_load = Vec::with_capacity(free);
        if free > 0 {
            let mut q = self.pending.lock().unwrap();
            while to_load.len() < free {
                if let Some(it) = q.pop_front() {
                    to_load.push(it);
                } else {
                    break;
                }
            }
        }
        let n_load = to_load.len();
        if n_load > 0 {
            let start = self.active;
            let end = start + n_load;
            // Grow slots vector up to `end` if needed
            let existing = self.slots.len();
            let reuse_end = end.min(existing);
            let n_reuse = reuse_end.saturating_sub(start);
            let mut load_iter = to_load.into_iter();
            let reuse_items: Vec<_> = load_iter.by_ref().take(n_reuse).collect();
            let new_items: Vec<_> = load_iter.collect();

            let pending = &self.pending;
            let max_steps = self.max_steps;
            let turn_cap = self.turn_cap;

            if n_reuse > 0 {
                let slots_slice = &mut self.slots[start..reuse_end];
                let obs_slice = &mut obs[start * osz..reuse_end * osz];
                let mask_slice = &mut mask[start * ACTION_SPACE..reuse_end * ACTION_SPACE];
                self.pool.install(|| {
                    slots_slice
                        .par_iter_mut()
                        .zip(reuse_items.into_par_iter())
                        .zip(obs_slice.par_chunks_mut(osz))
                        .zip(mask_slice.par_chunks_mut(ACTION_SPACE))
                        .for_each(|(((slot, (jid, seed, sc, ex)), o), mk)| {
                            let ep = BatchEnv::episode_seed(seed, jid as usize, 0);
                            if slot.cx.reset_validated(&sc, &ex, ep, RngSet::from_run_seed_fast(ep)).is_err() {
                                slot.cx.overflow |= crate::state::ov::SCENARIO;
                            }
                            slot.root = outcome::Root::of(&slot.cx);
                            slot.job = jid;
                            slot.steps = 0;
                            slot.ehp0 = sum_enemy_hp(&slot.cx).max(1.0);
                            slot.min_ehp = slot.ehp0;
                            Self::advance_stream(slot, pending, max_steps, turn_cap, o, mk);
                        });
                });
            }
            if !new_items.is_empty() {
                let new_start = reuse_end;
                let obs_slice = &mut obs[new_start * osz..end * osz];
                let mask_slice = &mut mask[new_start * ACTION_SPACE..end * ACTION_SPACE];
                let created: Result<Vec<QueueSlot>, ScenarioError> = self.pool.install(|| {
                    new_items
                        .into_par_iter()
                        .zip(obs_slice.par_chunks_mut(osz))
                        .zip(mask_slice.par_chunks_mut(ACTION_SPACE))
                        .map(|(((jid, seed, mut sc, ex), o), mk)| {
                            let ep = BatchEnv::episode_seed(seed, jid as usize, 0);
                            sc.run_seed = ep;
                            sc.rng = RngSet::from_run_seed_fast(ep);
                            let cx = Combat::try_new_with(&sc, &ex)?;
                            let root = outcome::Root::of(&cx);
                            let ehp0 = sum_enemy_hp(&cx).max(1.0);
                            let mut slot = QueueSlot { cx, root, job: jid, steps: 0, ehp0, min_ehp: ehp0, done_buf: Vec::new() };
                            Self::advance_stream(&mut slot, pending, max_steps, turn_cap, o, mk);
                            Ok(slot)
                        })
                        .collect()
                });
                self.slots.extend(created?);
            }
            return Ok(self.flush_compact_meta(end, obs, mask, slot_job, dec_rows));
        }
        Ok(self.flush_compact_meta(self.active, obs, mask, slot_job, dec_rows))
    }

    pub fn step(
        &mut self,
        actions: &[i32],
        obs: &mut [f32],
        mask: &mut [u8],
        slot_job: &mut [i32],
        dec_rows: &mut [i32],
    ) -> Result<[i32; 5], EnvError> {
        let ac = self.active;
        if ac == 0 {
            return Ok([0, self.completed.len() as i32, 1, 1, 0]);
        }
        let osz = OBS;
        if actions.len() < ac || obs.len() < self.n_slots * osz || mask.len() < self.n_slots * ACTION_SPACE || slot_job.len() < self.n_slots {
            return Err(EnvError::Buffer("StreamingCombatQueue buffer too small"));
        }
        let pending = &self.pending;
        let max_steps = self.max_steps;
        let turn_cap = self.turn_cap;
        let slots_slice = &mut self.slots[..ac];
        let obs_slice = &mut obs[..ac * osz];
        let mask_slice = &mut mask[..ac * ACTION_SPACE];
        self.pool.install(|| {
            slots_slice
                .par_iter_mut()
                .zip(actions[..ac].par_iter())
                .zip(obs_slice.par_chunks_mut(osz))
                .zip(mask_slice.par_chunks_mut(ACTION_SPACE))
                .for_each(|(((slot, &a), o), mk)| {
                    if slot.job < 0 || a < 0 {
                        return;
                    }
                    if let Some(act) = Action::from_index(a as usize) {
                        if slot.cx.step(act) {
                            slot.steps += 1;
                        }
                    }
                    Self::advance_stream(slot, pending, max_steps, turn_cap, o, mk);
                });
        });
        Ok(self.flush_compact_meta(ac, obs, mask, slot_job, dec_rows))
    }

    pub fn drain_done(&mut self) -> Vec<(i32, i8, i32, EpisodeDetails, f32, f32)> {
        std::mem::take(&mut self.completed)
    }

    pub fn clear(&mut self) {
        self.active = 0;
        self.pending.lock().unwrap().clear();
        self.completed.clear();
        for s in &mut self.slots {
            s.job = -1;
            s.done_buf.clear();
        }
    }
}
