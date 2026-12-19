pub mod data;
pub mod encode;
pub mod env;
pub mod map;
pub mod relics;

use rayon::prelude::*;
use serde_json::Value;

use crate::env::{EpisodeDetails, OUTCOME_WIN};
use crate::scenario::{Scenario, ScenarioExtras};

pub use data::*;
pub use encode::*;
pub use env::{CombatKind, MacroCard, MacroOption, MacroRunEnv, Stage, MAX_OPTIONS, MICRO_GLOB_DIM};

/// Multi-threaded Rayon batch of `MacroRunEnv`s with `<1 µs` Afterstate & CRN branching and zero-JSON combat handoff.
pub struct BatchMacroEnv {
    pub envs: Vec<MacroRunEnv>,
    pub single_boss: bool,
}

impl BatchMacroEnv {
    pub fn new(n_envs: usize, seed: u64, char_idx: Option<usize>, single_boss: bool) -> BatchMacroEnv {
        let envs = (0..n_envs)
            .into_par_iter()
            .map(|i| MacroRunEnv::new(seed.wrapping_add((i as u64).wrapping_mul(0x9E37_79B9_7F4A_7C15)), char_idx, single_boss))
            .collect();
        BatchMacroEnv { envs, single_boss }
    }

    pub fn len(&self) -> usize {
        self.envs.len()
    }

    pub fn is_empty(&self) -> bool {
        self.envs.is_empty()
    }

    pub fn reset_indices(&mut self, idxs: &[usize], seeds: &[u64], chars: &[i32]) {
        for ((&i, &sd), &ch) in idxs.iter().zip(seeds.iter()).zip(chars.iter()) {
            if i < self.envs.len() {
                let c_opt = if ch >= 0 { Some(ch as usize) } else { None };
                self.envs[i].reset(sd, c_opt);
            }
        }
    }

    pub fn reset_from_snapshots(&mut self, idxs: &[usize], snaps: &[Value], seeds: &[u64]) {
        for ((&i, sn), &sd) in idxs.iter().zip(snaps.iter()).zip(seeds.iter()) {
            if i < self.envs.len() {
                self.envs[i].reset_from_snapshot(sn, sd);
            }
        }
    }

    /// Step selected decision-stage envs in parallel on Rayon; auto-resolves Fur Coat free wins.
    pub fn step_indices(&mut self, idxs: &[usize], actions: &[i32]) {
        // Group disjoint indices or step directly if full/ordered
        if idxs.len() == self.envs.len() && idxs.iter().enumerate().all(|(k, &v)| k == v) {
            self.envs.par_iter_mut().zip(actions.par_iter()).for_each(|(e, &a)| {
                e.step(a.max(0) as usize);
                while e.stage == Stage::Combat && !e.done && e.pending_combat.as_ref().is_some_and(|p| p.fur_coat) {
                    let det = EpisodeDetails { pots_end: pots_to_i32(&e.potions), ..Default::default() };
                    e.apply_combat_result(OUTCOME_WIN, e.hp, &det);
                }
            });
        } else {
            for (&i, &a) in idxs.iter().zip(actions.iter()) {
                if i < self.envs.len() {
                    let e = &mut self.envs[i];
                    e.step(a.max(0) as usize);
                    while e.stage == Stage::Combat && !e.done && e.pending_combat.as_ref().is_some_and(|p| p.fur_coat) {
                        let det = EpisodeDetails { pots_end: pots_to_i32(&e.potions), ..Default::default() };
                        e.apply_combat_result(OUTCOME_WIN, e.hp, &det);
                    }
                }
            }
        }
    }

    pub fn set_micro_feats(&mut self, idxs: &[usize], vecs: &[[f32; MICRO_GLOB_DIM]]) {
        for (&i, v) in idxs.iter().zip(vecs.iter()) {
            if i < self.envs.len() {
                self.envs[i].micro_glob = *v;
            }
        }
    }

    /// Return indices of envs currently waiting on a decision / combat / done.
    pub fn stages(&self) -> (Vec<usize>, Vec<usize>, Vec<usize>) {
        let mut dec = Vec::new();
        let mut comb = Vec::new();
        let mut done = Vec::new();
        for (i, e) in self.envs.iter().enumerate() {
            match e.stage {
                Stage::Decision => dec.push(i),
                Stage::Combat => comb.push(i),
                Stage::Done => done.push(i),
            }
        }
        (dec, comb, done)
    }

    pub fn encode_indices(&self, idxs: &[usize]) -> MacroObsFlat {
        let refs: Vec<&MacroRunEnv> = idxs.iter().map(|&i| &self.envs[i]).collect();
        encode_batch(&refs)
    }

    pub fn encode_oracle_indices(&self, idxs: &[usize]) -> (PredLiteFlat, Vec<ProbeMeta>) {
        let refs: Vec<&MacroRunEnv> = idxs.iter().map(|&i| &self.envs[i]).collect();
        encode_oracle_probes(&refs)
    }

    /// Fork deterministic afterstates `s'_a` for every legal option of each env in `idxs` (`<1 µs/afterstate`!).
    /// Returns `(afterstate_envs, parent_pos, opt_idx)` so caller can evaluate `CombatOracle(s'_a)` + `V_macro(s'_a)`.
    pub fn fork_afterstates(&self, idxs: &[usize]) -> (Vec<MacroRunEnv>, Vec<usize>, Vec<usize>) {
        let mut states = Vec::with_capacity(idxs.len() * 6);
        let mut parents = Vec::with_capacity(idxs.len() * 6);
        let mut opt_idxs = Vec::with_capacity(idxs.len() * 6);
        for (pos, &ei) in idxs.iter().enumerate() {
            let e = &self.envs[ei];
            if e.stage != Stage::Decision {
                continue;
            }
            for oi in 0..e.options.len() {
                let mut c = e.clone();
                c.step(oi);
                states.push(c);
                parents.push(pos);
                opt_idxs.push(oi);
            }
        }
        (states, parents, opt_idxs)
    }

    /// Build direct zero-JSON Rust `(Scenario, ScenarioExtras)` for all combat-stage envs in `idxs`.
    pub fn build_combats(&self, idxs: &[usize]) -> Vec<(usize, u8, u8, u8, u64, Scenario, ScenarioExtras)> {
        idxs.par_iter().filter_map(|&i| {
            let e = &self.envs[i];
            let pc = e.pending_combat.as_ref()?;
            let (sc, ex) = e.to_combat_scenario(Some(pc.encounter), Some(e.act), Some(e.floor), Some(e.hp), None, pc.seed);
            Some((i, pc.kind as u8, e.act, e.boss_phase, pc.seed, sc, ex))
        }).collect()
    }

    pub fn apply_combat_results(&mut self, idxs: &[usize], outcomes: &[i8], hp_ends: &[i32], details: &[EpisodeDetails]) {
        for (((&i, &oc), &hp), det) in idxs.iter().zip(outcomes.iter()).zip(hp_ends.iter()).zip(details.iter()) {
            if i < self.envs.len() {
                self.envs[i].apply_combat_result(oc, hp, det);
            }
        }
    }
}

fn pots_to_i32(pots: &[u16]) -> [i32; crate::state::MAX_POTIONS] {
    let mut out = [-1i32; crate::state::MAX_POTIONS];
    for (k, &p) in pots.iter().take(crate::state::MAX_POTIONS).enumerate() {
        out[k] = p as i32;
    }
    out
}
