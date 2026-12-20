use numpy::{IntoPyArray, PyArray1, PyArrayMethods, PyReadonlyArray1, PyReadonlyArray2};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use sts2::env::EpisodeDetails;
use sts2::macro_run::{
    self, build_shadow_specs, encode_batch, encode_batch_overrides, encode_oracle_probes,
    pack_micro_vecs, BatchMacroEnv, MacroObsFlat, PredLiteFlat, ProbeMeta, BASE_GLOBAL_DIM,
    GLOBAL_DIM, MAX_DECK_UNIQ, MAX_OPTIONS, MAX_RELIC_TOK, MAX_REM_ELITES, MICRO_GLOB_DIM,
    N_EVENTS_DIM, PL_DECK_SLOTS, PL_REL_SLOTS, PL_SCALAR_DIM,
};
use sts2::macro_run::map::{MAP_COLS, MAX_MAP_ROWS, MAX_MAP_TOK};
use sts2::state::MAX_POTIONS;

fn obs_to_pydict<'py>(py: Python<'py>, o: MacroObsFlat) -> PyResult<Bound<'py, PyDict>> {
    let n = o.n;
    let d = PyDict::new(py);
    d.set_item("char_id", PyArray1::from_vec(py, o.char_id))?;
    d.set_item("act_id", PyArray1::from_vec(py, o.act_id))?;
    d.set_item("glob", PyArray1::from_vec(py, o.glob).reshape([n, GLOBAL_DIM])?)?;
    d.set_item("boss_id", PyArray1::from_vec(py, o.boss_id).reshape([n, 2])?)?;
    d.set_item("rem_elite_id", PyArray1::from_vec(py, o.rem_elite_id).reshape([n, MAX_REM_ELITES])?)?;
    d.set_item("elig_events", PyArray1::from_vec(py, o.elig_events).reshape([n, N_EVENTS_DIM])?)?;
    d.set_item("deck_cid", PyArray1::from_vec(py, o.deck_cid).reshape([n, MAX_DECK_UNIQ])?)?;
    d.set_item("deck_upg", PyArray1::from_vec(py, o.deck_upg).reshape([n, MAX_DECK_UNIQ])?)?;
    d.set_item("deck_enc", PyArray1::from_vec(py, o.deck_enc).reshape([n, MAX_DECK_UNIQ])?)?;
    d.set_item("deck_cnt", PyArray1::from_vec(py, o.deck_cnt).reshape([n, MAX_DECK_UNIQ])?)?;
    d.set_item("deck_grow", PyArray1::from_vec(py, o.deck_grow).reshape([n, MAX_DECK_UNIQ])?)?;
    d.set_item("rel_id", PyArray1::from_vec(py, o.rel_id).reshape([n, MAX_RELIC_TOK])?)?;
    d.set_item("rel_val", PyArray1::from_vec(py, o.rel_val).reshape([n, MAX_RELIC_TOK])?)?;
    d.set_item("pot_id", PyArray1::from_vec(py, o.pot_id).reshape([n, MAX_POTIONS])?)?;
    d.set_item("map_room", PyArray1::from_vec(py, o.map_room).reshape([n, MAX_MAP_ROWS, MAP_COLS])?)?;
    d.set_item("map_edges", PyArray1::from_vec(py, o.map_edges).reshape([n, MAX_MAP_ROWS, MAP_COLS, 3])?)?;
    d.set_item("map_cur", PyArray1::from_vec(py, o.map_cur).reshape([n, 2])?)?;
    d.set_item("map_tok_rc", PyArray1::from_vec(py, o.map_tok_rc).reshape([n, MAX_MAP_TOK, 2])?)?;
    d.set_item("map_tok_mask", PyArray1::from_vec(py, o.map_tok_mask).reshape([n, MAX_MAP_TOK])?)?;
    d.set_item("opt_kind", PyArray1::from_vec(py, o.opt_kind).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_cid", PyArray1::from_vec(py, o.opt_cid).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_upg", PyArray1::from_vec(py, o.opt_upg).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_enc_id", PyArray1::from_vec(py, o.opt_enc_id).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_rid", PyArray1::from_vec(py, o.opt_rid).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_pid", PyArray1::from_vec(py, o.opt_pid).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_eid", PyArray1::from_vec(py, o.opt_eid).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_nums", PyArray1::from_vec(py, o.opt_nums).reshape([n, MAX_OPTIONS, 6])?)?;
    d.set_item("opt_mask", PyArray1::from_vec(py, o.opt_mask).reshape([n, MAX_OPTIONS])?)?;
    d.set_item("opt_map_rc", PyArray1::from_vec(py, o.opt_map_rc).reshape([n, MAX_OPTIONS, 2])?)?;
    d.set_item("opt_is_map", PyArray1::from_vec(py, o.opt_is_map).reshape([n, MAX_OPTIONS])?)?;
    Ok(d)
}

fn pl_to_pydict<'py>(py: Python<'py>, pl: PredLiteFlat) -> PyResult<Bound<'py, PyDict>> {
    let n = pl.n;
    let d = PyDict::new(py);
    d.set_item("deck_cid", PyArray1::from_vec(py, pl.deck_cid).reshape([n, PL_DECK_SLOTS])?)?;
    d.set_item("deck_upg", PyArray1::from_vec(py, pl.deck_upg).reshape([n, PL_DECK_SLOTS])?)?;
    d.set_item("deck_enc", PyArray1::from_vec(py, pl.deck_enc).reshape([n, PL_DECK_SLOTS])?)?;
    d.set_item("deck_cnt", PyArray1::from_vec(py, pl.deck_cnt).reshape([n, PL_DECK_SLOTS])?)?;
    d.set_item("rel_id", PyArray1::from_vec(py, pl.rel_id).reshape([n, PL_REL_SLOTS])?)?;
    d.set_item("pot_id", PyArray1::from_vec(py, pl.pot_id).reshape([n, MAX_POTIONS])?)?;
    d.set_item("enc_id", PyArray1::from_vec(py, pl.enc_id))?;
    d.set_item("char_id", PyArray1::from_vec(py, pl.char_id))?;
    d.set_item("scal", PyArray1::from_vec(py, pl.scal).reshape([n, PL_SCALAR_DIM])?)?;
    d.set_item("hps", PyArray1::from_vec(py, pl.hps))?;
    d.set_item("max_hps", PyArray1::from_vec(py, pl.max_hps))?;
    Ok(d)
}

#[pyclass(name = "ProbeMetaBatch")]
pub struct ProbeMetaBatchPy {
    metas: Vec<ProbeMeta>,
}

#[pymethods]
impl ProbeMetaBatchPy {
    fn pack_micro<'py>(
        &self,
        py: Python<'py>,
        p_win: PyReadonlyArray1<'py, f32>,
        hp_loss: PyReadonlyArray1<'py, f32>,
    ) -> PyResult<Bound<'py, numpy::PyArray2<f32>>> {
        let pw = p_win.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let hl = hp_loss.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let vecs = pack_micro_vecs(pw, hl, &self.metas);
        let n = vecs.len();
        let flat: Vec<f32> = vecs.into_iter().flat_map(|v| v.into_iter()).collect();
        PyArray1::from_vec(py, flat).reshape([n, MICRO_GLOB_DIM]).map_err(Into::into)
    }
}

#[pyclass(name = "BatchMacroEnv")]
pub struct BatchMacroEnvPy {
    pub inner: BatchMacroEnv,
}

#[pymethods]
impl BatchMacroEnvPy {
    #[new]
    #[pyo3(signature = (n_envs, seed=1, char_idx=None, single_boss=false))]
    fn new(n_envs: usize, seed: u64, char_idx: Option<usize>, single_boss: bool) -> Self {
        BatchMacroEnvPy { inner: BatchMacroEnv::new(n_envs, seed, char_idx, single_boss) }
    }

    fn __len__(&self) -> usize {
        self.inner.len()
    }

    fn reset_indices(
        &mut self,
        idxs: Vec<usize>,
        seeds: Vec<u64>,
        chars: Vec<i32>,
    ) {
        self.inner.reset_indices(&idxs, &seeds, &chars);
    }

    fn reset_from_snapshots(&mut self, idxs: Vec<usize>, snaps_json: Vec<String>, seeds: Vec<u64>) -> PyResult<()> {
        let mut snaps = Vec::with_capacity(snaps_json.len());
        for s in snaps_json {
            let v: serde_json::Value = serde_json::from_str(&s).map_err(|e| PyValueError::new_err(e.to_string()))?;
            snaps.push(v);
        }
        self.inner.reset_from_snapshots(&idxs, &snaps, &seeds);
        Ok(())
    }

    fn step_indices(&mut self, py: Python<'_>, idxs: Vec<usize>, actions: PyReadonlyArray1<i32>) -> PyResult<()> {
        let acts = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let inner = &mut self.inner;
        py.detach(|| inner.step_indices(&idxs, acts));
        Ok(())
    }

    fn set_micro_feats(&mut self, idxs: Vec<usize>, vecs: PyReadonlyArray2<f32>) -> PyResult<()> {
        let arr = vecs.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        if vecs.as_array().ncols() != MICRO_GLOB_DIM || arr.len() < idxs.len() * MICRO_GLOB_DIM {
            return Err(PyValueError::new_err("micro_feats must be [len(idxs), 10]"));
        }
        let mut rows = Vec::with_capacity(idxs.len());
        for k in 0..idxs.len() {
            let mut v = [0.0f32; MICRO_GLOB_DIM];
            v.copy_from_slice(&arr[k * MICRO_GLOB_DIM..(k + 1) * MICRO_GLOB_DIM]);
            rows.push(v);
        }
        self.inner.set_micro_feats(&idxs, &rows);
        Ok(())
    }

    fn stages(&self) -> (Vec<usize>, Vec<usize>, Vec<usize>) {
        self.inner.stages()
    }

    fn encode_indices<'py>(&self, py: Python<'py>, idxs: Vec<usize>) -> PyResult<Bound<'py, PyDict>> {
        let inner = &self.inner;
        let flat = py.detach(|| inner.encode_indices(&idxs));
        obs_to_pydict(py, flat)
    }

    fn encode_oracle_probes<'py>(&self, py: Python<'py>, idxs: Vec<usize>) -> PyResult<(Bound<'py, PyDict>, ProbeMetaBatchPy)> {
        let inner = &self.inner;
        let (pl, metas) = py.detach(|| inner.encode_oracle_indices(&idxs));
        Ok((pl_to_pydict(py, pl)?, ProbeMetaBatchPy { metas }))
    }

    fn encode_pending_combats<'py>(&self, py: Python<'py>, idxs: Vec<usize>) -> PyResult<Bound<'py, PyDict>> {
        let inner = &self.inner;
        let pl = py.detach(|| inner.encode_pending_combats(&idxs));
        pl_to_pydict(py, pl)
    }

    /// Fork all deterministic afterstates `s'_a` in Rust (`<1 µs/afterstate`) and return
    /// `(obs_dict, oracle_probes_dict, probe_meta, parent_pos, opt_idx, done_flags, won_flags)`.
    #[allow(clippy::type_complexity)]
    fn fork_afterstates<'py>(
        &self,
        py: Python<'py>,
        idxs: Vec<usize>,
    ) -> PyResult<(
        Bound<'py, PyDict>,
        Bound<'py, PyDict>,
        ProbeMetaBatchPy,
        Bound<'py, PyArray1<i32>>,
        Bound<'py, PyArray1<i32>>,
        Bound<'py, PyArray1<bool>>,
        Bound<'py, PyArray1<bool>>,
    )> {
        let inner = &self.inner;
        let (obs_f, pl_f, metas, parents, opts, dones, wons) = py.detach(|| {
            let (states, parents, opts) = inner.fork_afterstates(&idxs);
            let refs: Vec<&macro_run::MacroRunEnv> = states.iter().collect();
            let obs_f = encode_batch(&refs);
            let (pl_f, metas) = encode_oracle_probes(&refs);
            let dones: Vec<bool> = states.iter().map(|s| s.done).collect();
            let wons: Vec<bool> = states.iter().map(|s| s.won).collect();
            let p_i32: Vec<i32> = parents.into_iter().map(|x| x as i32).collect();
            let o_i32: Vec<i32> = opts.into_iter().map(|x| x as i32).collect();
            (obs_f, pl_f, metas, p_i32, o_i32, dones, wons)
        });
        Ok((
            obs_to_pydict(py, obs_f)?,
            pl_to_pydict(py, pl_f)?,
            ProbeMetaBatchPy { metas },
            parents.into_pyarray(py),
            opts.into_pyarray(py),
            dones.into_pyarray(py),
            wons.into_pyarray(py),
        ))
    }

    /// Build fixed shadow-pricing counterfactual batch directly in Rust (zero Python loops).
    #[allow(clippy::type_complexity)]
    fn encode_shadow<'py>(
        &self,
        py: Python<'py>,
        idxs: Vec<usize>,
        fast: bool,
    ) -> PyResult<(
        Option<Bound<'py, PyDict>>,
        Vec<(usize, u8, u8)>,
        Vec<u8>,
        Vec<u8>,
    )> {
        let inner = &self.inner;
        let (obs_opt, meta, flags, n_pots) = py.detach(|| {
            let refs: Vec<&macro_run::MacroRunEnv> = idxs.iter().map(|&i| &inner.envs[i]).collect();
            let (owners, ovs, meta, flags, n_pots) = build_shadow_specs(&refs, fast);
            let obs_opt = if owners.is_empty() {
                None
            } else {
                Some(encode_batch_overrides(&refs, &owners, &ovs))
            };
            (obs_opt, meta, flags, n_pots)
        });
        let py_obs = match obs_opt {
            Some(o) => Some(obs_to_pydict(py, o)?),
            None => None,
        };
        Ok((py_obs, meta, flags, n_pots))
    }

    /// Return combat summary metadata + compact telemetry per env for eval/autopsy.
    fn summary<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let n = self.inner.len();
        let mut won = Vec::with_capacity(n);
        let mut done = Vec::with_capacity(n);
        let mut act = Vec::with_capacity(n);
        let mut floor = Vec::with_capacity(n);
        let mut boss_phase = Vec::with_capacity(n);
        let mut char_id = Vec::with_capacity(n);
        let mut hp = Vec::with_capacity(n);
        let mut max_hp = Vec::with_capacity(n);
        let mut gold = Vec::with_capacity(n);
        let mut n_relics = Vec::with_capacity(n);
        let mut n_deck = Vec::with_capacity(n);
        let mut n_upgs = Vec::with_capacity(n);
        let mut n_pots = Vec::with_capacity(n);
        let mut screen = Vec::with_capacity(n);
        let mut n_opts = Vec::with_capacity(n);
        for e in &self.inner.envs {
            won.push(e.won);
            done.push(e.done);
            act.push(e.act);
            floor.push(e.floor);
            boss_phase.push(e.boss_phase);
            char_id.push(e.char_idx as u8);
            hp.push(e.hp);
            max_hp.push(e.max_hp);
            gold.push(e.gold);
            n_relics.push(e.relics.len() as u16);
            n_deck.push(e.deck.len() as u16);
            n_upgs.push(e.deck.iter().filter(|c| c.upgrade > 0).count() as u16);
            n_pots.push(e.potions.len() as u8);
            screen.push(e.screen);
            n_opts.push(e.options.len() as u8);
        }
        let d = PyDict::new(py);
        d.set_item("won", won.into_pyarray(py))?;
        d.set_item("done", done.into_pyarray(py))?;
        d.set_item("act", act.into_pyarray(py))?;
        d.set_item("floor", floor.into_pyarray(py))?;
        d.set_item("boss_phase", boss_phase.into_pyarray(py))?;
        d.set_item("char_id", char_id.into_pyarray(py))?;
        d.set_item("hp", hp.into_pyarray(py))?;
        d.set_item("max_hp", max_hp.into_pyarray(py))?;
        d.set_item("gold", gold.into_pyarray(py))?;
        d.set_item("n_relics", n_relics.into_pyarray(py))?;
        d.set_item("n_deck", n_deck.into_pyarray(py))?;
        d.set_item("n_upgs", n_upgs.into_pyarray(py))?;
        d.set_item("n_pots", n_pots.into_pyarray(py))?;
        d.set_item("screen", screen.into_pyarray(py))?;
        d.set_item("n_opts", n_opts.into_pyarray(py))?;
        Ok(d)
    }

    /// Apply combat results from `StreamingCombatQueue` / `SearchEngine` details rows directly into `BatchMacroEnv`.
    fn apply_combat_rows(
        &mut self,
        idxs: Vec<usize>,
        outcomes: PyReadonlyArray1<i8>,
        hp_ends: PyReadonlyArray1<i32>,
        details: PyReadonlyArray2<f32>,
    ) -> PyResult<()> {
        let ocs = outcomes.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let hps = hp_ends.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let det_s = details.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let ncols = details.as_array().ncols();
        let n_sr = sts2::env::N_SETUP_RELICS;
        let off_pot = 16 + n_sr;
        let off_lost = off_pot + MAX_POTIONS;
        let mut dets = Vec::with_capacity(idxs.len());
        for k in 0..idxs.len() {
            let r = &det_s[k * ncols..(k + 1) * ncols];
            let mut d = EpisodeDetails {
                pots_spent: r[0].round() as i32,
                pots_gained: r[1].round() as i32,
                max_hp_delta: r[2].round() as i32,
                gold_delta: r[3].round() as i32,
                cards_lost: r[4].round() as i32,
                upgrades: r[5].round() as i32,
                growth: r[6].round() as i32,
                enchant_inc: r[7].round() as i32,
                hunt: r[8].round().max(0.0) as u8,
                grimoire: r[9].round().max(0.0) as u8,
                dummy: r[10].round().max(0.0) as u8,
                lava_lamp: (r[11] > 0.5) as u8,
                pet_hp: r[12].round() as i32,
                lizard_used: (r[13] > 0.5) as u8,
                pots_root: r[14].round().max(0.0) as u16,
                pots_kept: r[15].round().max(0.0) as u16,
                ..Default::default()
            };
            for j in 0..n_sr {
                if 16 + j < ncols {
                    d.relic_val[j] = r[16 + j].round() as i32;
                }
            }
            for j in 0..MAX_POTIONS {
                if off_pot + j < ncols {
                    d.pots_end[j] = r[off_pot + j].round() as i32;
                }
            }
            for j in 0..4 {
                if off_lost + j < ncols {
                    d.lost_chunks[j] = r[off_lost + j].round().max(0.0) as u32;
                }
            }
            dets.push(d);
        }
        self.inner.apply_combat_results(&idxs, ocs, hps, &dets);
        Ok(())
    }

    /// Fork a new `BatchMacroEnv` holding `B * K * M` paired Common-Random-Number branches in Rust (`<1 µs/branch`!).
    fn fork_crn(&self, root_idxs: Vec<usize>, cand_lists: Vec<Vec<usize>>, shared_seeds: Vec<Vec<u64>>) -> Self {
        let mut branches = Vec::new();
        for ((&ri, cands), seeds) in root_idxs.iter().zip(cand_lists.iter()).zip(shared_seeds.iter()) {
            let base = &self.inner.envs[ri];
            for &ai in cands {
                for &sd in seeds {
                    let mut c = base.clone();
                    c.rng = sd ^ 0x9E37_79B9_7F4A_7C15;
                    c.step(ai);
                    branches.push(c);
                }
            }
        }
        BatchMacroEnvPy { inner: BatchMacroEnv { envs: branches, single_boss: self.inner.single_boss } }
    }

    /// Enqueue pending combats from `idxs` DIRECTLY into a `StreamingCombatQueue` (ZERO JSON!).
    fn pending_combat_meta(&self, idxs: Vec<usize>) -> Vec<(usize, u8, u8, u8)> {
        idxs.iter().filter_map(|&i| {
            let e = self.inner.envs.get(i)?;
            let pc = e.pending_combat.as_ref()?;
            Some((i, pc.kind as u8, e.act, e.boss_phase))
        }).collect()
    }
}

#[pyfunction]
pub fn macro_consts(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("BASE_GLOBAL_DIM", BASE_GLOBAL_DIM)?;
    d.set_item("MICRO_GLOB_DIM", MICRO_GLOB_DIM)?;
    d.set_item("GLOBAL_DIM", GLOBAL_DIM)?;
    d.set_item("MAX_DECK_UNIQ", MAX_DECK_UNIQ)?;
    d.set_item("MAX_RELIC_TOK", MAX_RELIC_TOK)?;
    d.set_item("MAX_OPTIONS", MAX_OPTIONS)?;
    d.set_item("MAX_MAP_ROWS", MAX_MAP_ROWS)?;
    d.set_item("MAP_COLS", MAP_COLS)?;
    d.set_item("MAX_MAP_TOK", MAX_MAP_TOK)?;
    d.set_item("N_EVENTS_DIM", N_EVENTS_DIM)?;
    d.set_item("CHARACTERS", macro_run::CHAR_NAMES.to_vec())?;
    d.set_item("ACT_NAMES", macro_run::ACT_NAMES.to_vec())?;
    Ok(d)
}
