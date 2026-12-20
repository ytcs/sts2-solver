use numpy::{PyArray1, PyArray2, PyArrayMethods, PyReadonlyArray1, PyReadonlyArray2, PyReadwriteArray1, PyReadwriteArray2};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
mod macro_py;
mod sim;
use sts2::env::{BatchEnv, CombatQueue, PoolScenario, RewardConfig, RoundRobinScenario, StepOut, StreamingCombatQueue};

fn parse_scenarios(py: Python<'_>, scenarios_json: &[String], validate: bool) -> PyResult<Vec<(sts2::Scenario, sts2::ScenarioExtras)>> {
    use rayon::prelude::*;
    let parsed: Vec<Result<(sts2::Scenario, sts2::ScenarioExtras), String>> = py.detach(|| {
        scenarios_json
            .par_iter()
            .map(|s| {
                let v: serde_json::Value = serde_json::from_str(s).map_err(|e| e.to_string())?;
                let (sc, ex) = sts2::diff::convert::scenario_ex(&v)?;
                if validate {
                    sc.validate().map_err(|e| format!("scenario uses unported content: {e:?}"))?;
                }
                Ok((sc, ex))
            })
            .collect()
    });
    parsed.into_iter().map(|r| r.map_err(PyValueError::new_err)).collect()
}

#[pyclass]
struct BatchEnvPy {
    env: BatchEnv,
}

#[pymethods]
impl BatchEnvPy {
    #[new]
    #[pyo3(signature = (n_envs, scenarios_json, seed, max_steps, win, loss, hp_bonus, round_robin=false, turn_cap=0, auto_reset=true))]
    #[allow(clippy::too_many_arguments)]
    fn new(py: Python<'_>, n_envs: usize, scenarios_json: Vec<String>, seed: u64, max_steps: u32, win: f32, loss: f32, hp_bonus: f32, round_robin: bool, turn_cap: u32, auto_reset: bool) -> PyResult<Self> {
        let scs = parse_scenarios(py, &scenarios_json, true)?;
        let cfg = RewardConfig { win, loss, hp_bonus, turn_cap };
        if scs.is_empty() {
            return Err(PyValueError::new_err("no scenarios"));
        }
        let source: Box<dyn sts2::env::ScenarioSource> = if round_robin { Box::new(RoundRobinScenario::with_extras(scs)) } else { Box::new(PoolScenario::with_extras(scs)) };
        let mut env = BatchEnv::try_new(n_envs, source, cfg, max_steps, seed)
            .map_err(|e| PyValueError::new_err(format!("cannot create the env: {e:?}")))?;
        env.set_auto_reset(auto_reset);
        Ok(BatchEnvPy { env })
    }

    fn observe_all(&mut self, py: Python<'_>, mut obs: PyReadwriteArray2<f32>, mut mask: PyReadwriteArray2<u8>) -> PyResult<()> {
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let env = &mut self.env;
        py.detach(|| env.observe_all(o, m)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    #[allow(clippy::too_many_arguments)]
    fn step(
        &mut self,
        py: Python<'_>,
        actions: PyReadonlyArray1<i32>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut reward: PyReadwriteArray1<f32>,
        mut done: PyReadwriteArray1<u8>,
        mut outcome: PyReadwriteArray1<i8>,
        mut illegal: PyReadwriteArray1<u8>,
    ) -> PyResult<()> {
        let a = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let r = reward.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let d = done.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let oc = outcome.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let il = illegal.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let env = &mut self.env;
        py.detach(|| env.step(a, StepOut { obs: o, mask: m, reward: r, done: d, outcome: oc, illegal: il })).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    fn shape_meta(&self, mut dec_rows: PyReadwriteArray1<i32>) -> PyResult<(i32, i32, i32)> {
        let dr = dec_rows.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let [me, ml, nd] = self.env.shape_meta(dr);
        Ok((me, ml, nd))
    }

    fn episode_info(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let n = self.env.len();
        if o.len() < n * 7 {
            return Err(PyValueError::new_err("buffer shorter than n_envs * 7"));
        }
        let mut info = vec![sts2::env::EpisodeInfo::default(); n];
        self.env.episode_info(&mut info);
        for (k, i) in info.iter().enumerate() {
            o[k * 7..k * 7 + 7].copy_from_slice(&[i.scen as f32, i.hp_lost, i.hp_end, i.len as f32, i.hp_end_abs as f32, i.max_hp_end as f32, i.turns as f32]);
        }
        Ok(())
    }

    fn episode_resources(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let n = self.env.len();
        if o.len() < n * 8 {
            return Err(PyValueError::new_err("buffer shorter than n_envs * 8"));
        }
        let mut res = vec![sts2::env::EpisodeResources::default(); n];
        self.env.episode_resources(&mut res);
        for (k, r) in res.iter().enumerate() {
            o[k * 8..k * 8 + 8].copy_from_slice(&[
                r.pots_spent as f32,
                r.pots_gained as f32,
                r.max_hp_delta as f32,
                r.gold_delta as f32,
                r.cards_lost as f32,
                r.deck_gain as f32,
                r.extra_rewards as f32,
                r.lizard_used as f32,
            ]);
        }
        Ok(())
    }

    fn episode_goals(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let n = self.env.len();
        let w = 2 + sts2::env::N_SETUP_RELICS;
        if o.len() < n * w {
            return Err(PyValueError::new_err("buffer shorter than n_envs * (2 + N_SETUP_RELICS)"));
        }
        let mut goals = vec![sts2::env::EpisodeGoals::default(); n];
        self.env.episode_goals(&mut goals);
        for (k, g) in goals.iter().enumerate() {
            let row = &mut o[k * w..(k + 1) * w];
            row[0] = g.pots_root as f32;
            row[1] = g.pots_kept as f32;
            for (j, &v) in g.relic_val.iter().enumerate() {
                row[2 + j] = v as f32;
            }
        }
        Ok(())
    }

    fn episode_details(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let n = self.env.len();
        let w = sts2::env::DETAILS_COLS;
        if o.len() < n * w {
            return Err(PyValueError::new_err("buffer shorter than n_envs * DETAILS_COLS"));
        }
        let mut det = vec![sts2::env::EpisodeDetails::default(); n];
        self.env.episode_details(&mut det);
        for (k, d) in det.iter().enumerate() {
            d.write_row(&mut o[k * w..(k + 1) * w]);
        }
        Ok(())
    }
}

#[pyclass]
struct FightStartsPy {
    starts: sts2::env::FightStarts,
}

#[pymethods]
impl FightStartsPy {
    #[new]
    fn new(py: Python<'_>, scenarios_json: Vec<String>) -> PyResult<Self> {
        let scs = parse_scenarios(py, &scenarios_json, true)?;
        let starts = sts2::env::FightStarts::try_new(scs).map_err(|e| PyValueError::new_err(format!("cannot create the fight starts: {e:?}")))?;
        Ok(FightStartsPy { starts })
    }

    fn __len__(&self) -> usize {
        self.starts.len()
    }

    fn observe(&self, py: Python<'_>, seed: u64, mut obs: PyReadwriteArray2<f32>, mut mask: PyReadwriteArray2<u8>) -> PyResult<()> {
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let st = &self.starts;
        py.detach(|| st.observe(seed, o, m)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    fn observe_shuffles_into(&self, py: Python<'_>, seeds: Vec<u64>, mut obs: PyReadwriteArray2<f32>) -> PyResult<()> {
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let st = &self.starts;
        py.detach(|| st.observe_shuffles_into(&seeds, o)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }
}

fn parse_worth_rows(wa: &PyReadonlyArray2<f32>, n_scen: usize) -> PyResult<Vec<sts2::env::search::Worth>> {
    use sts2::env::search::{Worth, EXTRA_GLOBAL_W, HEAD_NC, POT, WORTH_EXTRA};
    let w = wa.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
    let width_base = 1 + HEAD_NC * (1 + POT);
    let width_ext = width_base + WORTH_EXTRA;
    let width = wa.as_array().ncols();
    if (width != width_base && width != width_ext) || w.len() != n_scen * width {
        return Err(PyValueError::new_err(format!("worth must be [n_scenarios, {width_base}] or [n_scenarios, {width_ext}]")));
    }
    let has_ext_cols = width == width_ext;
    Ok((0..n_scen)
        .map(|i| {
            let r = &w[i * width..(i + 1) * width];
            let mut x = Worth::linear();
            x.table = r[0] != 0.0;
            x.u.copy_from_slice(&r[1..1 + HEAD_NC]);
            for kp in 0..POT {
                x.pot[kp].copy_from_slice(&r[1 + HEAD_NC * (1 + kp)..1 + HEAD_NC * (2 + kp)]);
            }
            x.has_pot = x.pot.iter().flatten().any(|&v| v != 0.0);
            if has_ext_cols {
                let off = width_base;
                x.global_w.copy_from_slice(&r[off..off + EXTRA_GLOBAL_W]);
                let nr = sts2::env::N_SETUP_RELICS;
                x.relic_tgt.copy_from_slice(&r[off + EXTRA_GLOBAL_W..off + EXTRA_GLOBAL_W + nr]);
                x.relic_bonus.copy_from_slice(&r[off + EXTRA_GLOBAL_W + nr..off + EXTRA_GLOBAL_W + 2 * nr]);
                x.has_extra = x.global_w.iter().any(|&v| v != 0.0) || x.relic_bonus.iter().any(|&v| v != 0.0);
            }
            x
        })
        .collect())
}

#[pyclass]
struct SearchEnginePy {
    eng: sts2::env::search::SearchEngine,
}

#[pymethods]
impl SearchEnginePy {
    #[new]
    #[pyo3(signature = (scenarios_json, job_scen, job_seed, n_roots, m, k, roll_cap, max_steps, win, loss, hp_bonus, threads, record=false, starts=None, leaf_turns=1, turn_cap=0, val_w=1, worth=None, clairvoyant=false, cover=false, futures=0, exact=false, ex_loss=-0.9, ex_tie=0.0, ex_dets=8, ex_cap=5000, hp_cap=false, pot_cost=0.0, greedy_from=u32::MAX, stolen_cost=0.0, gold_cost=0.0, maxhp_cost=0.0, conf_skip=1.0, sh=false, force_potions=false))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        scenarios_json: Vec<String>,
        job_scen: PyReadonlyArray1<u32>,
        job_seed: PyReadonlyArray1<u64>,
        n_roots: usize,
        m: usize,
        k: usize,
        roll_cap: u32,
        max_steps: u32,
        win: f32,
        loss: f32,
        hp_bonus: f32,
        threads: usize,
        record: bool,
        starts: Option<Vec<Option<PyRef<'_, sim::Sim>>>>,
        leaf_turns: u32,
        turn_cap: u32,
        val_w: usize,
        worth: Option<PyReadonlyArray2<f32>>,
        // DIAGNOSTIC ONLY: sees hidden information; never for live play.
        clairvoyant: bool,
        cover: bool,
        futures: usize,
        exact: bool,
        ex_loss: f32,
        ex_tie: f32,
        ex_dets: usize,
        ex_cap: usize,
        hp_cap: bool,
        pot_cost: f32,
        greedy_from: u32,
        stolen_cost: f32,
        gold_cost: f32,
        maxhp_cost: f32,
        conf_skip: f32,
        sh: bool,
        force_potions: bool,
    ) -> PyResult<Self> {
        let scs = parse_scenarios(py, &scenarios_json, true)?;
        let e = |x: numpy::NotContiguousError| PyValueError::new_err(x.to_string());
        let jobs: Vec<(u32, u64)> = job_scen.as_slice().map_err(e)?.iter().copied().zip(job_seed.as_slice().map_err(e)?.iter().copied()).collect();
        let cfg = sts2::env::search::SearchCfg { m, k, roll_cap, leaf_turns, max_steps, win, loss, hp_bonus, turn_cap, val_w, cover, futures, clairvoyant, exact: sts2::env::search::ExactCfg { on: exact, loss: ex_loss, tie: ex_tie, dets: ex_dets, cap: ex_cap }, hp_cap, pot_cost, stolen_cost, gold_cost, maxhp_cost, greedy_from, conf_skip, sh, force_potions };
        let starts: Vec<Option<sts2::Combat>> = starts.unwrap_or_default().into_iter().map(|o| o.map(|s| s.cx.clone())).collect();
        let n_scen = scs.len();
        let mut eng = sts2::env::search::SearchEngine::new_with_starts(scs, starts, jobs, n_roots, cfg, threads, record).map_err(|e| PyValueError::new_err(format!("cannot create the search engine: {e:?}")))?;
        if let Some(wa) = worth {
            use sts2::env::search::{Worth, EXTRA_GLOBAL_W, HEAD_NC, POT, WORTH_EXTRA};
            let w = wa.as_slice().map_err(e)?;
            let width_base = 1 + HEAD_NC * (1 + POT);
            let width_ext = width_base + WORTH_EXTRA;
            let width = wa.as_array().ncols();
            if (width != width_base && width != width_ext) || w.len() != n_scen * width {
                return Err(PyValueError::new_err(format!("worth must be [n_scenarios, {width_base}] or [n_scenarios, {width_ext}]")));
            }
            let has_ext_cols = width == width_ext;
            let ws = (0..n_scen)
                .map(|i| {
                    let r = &w[i * width..(i + 1) * width];
                    let mut x = Worth::linear();
                    x.table = r[0] != 0.0;
                    x.u.copy_from_slice(&r[1..1 + HEAD_NC]);
                    for k in 0..POT {
                        x.pot[k].copy_from_slice(&r[1 + HEAD_NC * (1 + k)..1 + HEAD_NC * (2 + k)]);
                    }
                    x.has_pot = x.pot.iter().flatten().any(|&v| v != 0.0);
                    if has_ext_cols {
                        let off = width_base;
                        x.global_w.copy_from_slice(&r[off..off + EXTRA_GLOBAL_W]);
                        let nr = sts2::env::N_SETUP_RELICS;
                        x.relic_tgt.copy_from_slice(&r[off + EXTRA_GLOBAL_W..off + EXTRA_GLOBAL_W + nr]);
                        x.relic_bonus.copy_from_slice(&r[off + EXTRA_GLOBAL_W + nr..off + EXTRA_GLOBAL_W + 2 * nr]);
                        x.has_extra = x.global_w.iter().any(|&v| v != 0.0) || x.relic_bonus.iter().any(|&v| v != 0.0);
                    }
                    x
                })
                .collect();
            eng.set_worth(ws).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
        }
        Ok(SearchEnginePy { eng })
    }

    #[staticmethod]
    #[pyo3(signature = (macro_env, idxs, n_roots, m, k, roll_cap, max_steps, win, loss, hp_bonus, threads, record=false, leaf_turns=1, turn_cap=0, val_w=1, worth=None, cover=false, futures=0, exact=false, ex_loss=-0.9, ex_tie=0.0, ex_dets=8, ex_cap=5000, hp_cap=false, pot_cost=0.0, greedy_from=u32::MAX, stolen_cost=0.0, gold_cost=0.0, maxhp_cost=0.0, conf_skip=1.0, sh=false, force_potions=true))]
    #[allow(clippy::too_many_arguments)]
    fn from_macro(
        py: Python<'_>,
        macro_env: &macro_py::BatchMacroEnvPy,
        idxs: Vec<usize>,
        n_roots: usize,
        m: usize,
        k: usize,
        roll_cap: u32,
        max_steps: u32,
        win: f32,
        loss: f32,
        hp_bonus: f32,
        threads: usize,
        record: bool,
        leaf_turns: u32,
        turn_cap: u32,
        val_w: usize,
        worth: Option<PyReadonlyArray2<f32>>,
        cover: bool,
        futures: usize,
        exact: bool,
        ex_loss: f32,
        ex_tie: f32,
        ex_dets: usize,
        ex_cap: usize,
        hp_cap: bool,
        pot_cost: f32,
        greedy_from: u32,
        stolen_cost: f32,
        gold_cost: f32,
        maxhp_cost: f32,
        conf_skip: f32,
        sh: bool,
        force_potions: bool,
    ) -> PyResult<Self> {
        let built = py.detach(|| macro_env.inner.build_combats(&idxs));
        let n_scen = built.len();
        let mut scs = Vec::with_capacity(n_scen);
        let mut jobs = Vec::with_capacity(n_scen);
        for (pos, (_ei, _k, _a, _bp, seed, sc, ex)) in built.into_iter().enumerate() {
            scs.push((sc, ex));
            jobs.push((pos as u32, seed));
        }
        let cfg = sts2::env::search::SearchCfg {
            m, k, roll_cap, leaf_turns, max_steps, win, loss, hp_bonus, turn_cap, val_w,
            cover, futures, clairvoyant: false,
            exact: sts2::env::search::ExactCfg { on: exact, loss: ex_loss, tie: ex_tie, dets: ex_dets, cap: ex_cap },
            hp_cap, pot_cost, stolen_cost, gold_cost, maxhp_cost, greedy_from, conf_skip, sh, force_potions,
        };
        let mut eng = sts2::env::search::SearchEngine::new_with_starts(scs, Vec::new(), jobs, n_roots, cfg, threads, record)
            .map_err(|e| PyValueError::new_err(format!("cannot create search engine from macro: {e:?}")))?;
        if let Some(wa) = worth {
            let ws = parse_worth_rows(&wa, n_scen)?;
            eng.set_worth(ws).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
        }
        Ok(SearchEnginePy { eng })
    }

    #[staticmethod]
    #[pyo3(signature = (n_roots, m, k, roll_cap, max_steps, win, loss, hp_bonus, threads, leaf_turns=2, turn_cap=0, val_w=1, cover=false, futures=0, exact=false, ex_loss=-0.9, ex_tie=0.0, ex_dets=8, ex_cap=5000, hp_cap=false, pot_cost=0.0, greedy_from=u32::MAX, stolen_cost=0.0, gold_cost=0.0, maxhp_cost=0.0, conf_skip=1.0, sh=false, force_potions=true))]
    #[allow(clippy::too_many_arguments)]
    fn streaming(
        n_roots: usize,
        m: usize,
        k: usize,
        roll_cap: u32,
        max_steps: u32,
        win: f32,
        loss: f32,
        hp_bonus: f32,
        threads: usize,
        leaf_turns: u32,
        turn_cap: u32,
        val_w: usize,
        cover: bool,
        futures: usize,
        exact: bool,
        ex_loss: f32,
        ex_tie: f32,
        ex_dets: usize,
        ex_cap: usize,
        hp_cap: bool,
        pot_cost: f32,
        greedy_from: u32,
        stolen_cost: f32,
        gold_cost: f32,
        maxhp_cost: f32,
        conf_skip: f32,
        sh: bool,
        force_potions: bool,
    ) -> PyResult<Self> {
        let cfg = sts2::env::search::SearchCfg {
            m, k, roll_cap, leaf_turns, max_steps, win, loss, hp_bonus, turn_cap, val_w,
            cover, futures, clairvoyant: false,
            exact: sts2::env::search::ExactCfg { on: exact, loss: ex_loss, tie: ex_tie, dets: ex_dets, cap: ex_cap },
            hp_cap, pot_cost, stolen_cost, gold_cost, maxhp_cost, greedy_from, conf_skip, sh, force_potions,
        };
        let eng = sts2::env::search::SearchEngine::new_streaming(n_roots, cfg, threads)
            .map_err(|e| PyValueError::new_err(format!("cannot create streaming search engine: {e:?}")))?;
        Ok(SearchEnginePy { eng })
    }

    #[pyo3(signature = (macro_env, idxs, worth=None))]
    fn enqueue_from_macro(
        &mut self,
        py: Python<'_>,
        macro_env: &macro_py::BatchMacroEnvPy,
        idxs: Vec<usize>,
        worth: Option<PyReadonlyArray2<f32>>,
    ) -> PyResult<usize> {
        if idxs.is_empty() {
            return Ok(0);
        }
        let n = idxs.len();
        let ws = match worth {
            Some(wa) => parse_worth_rows(&wa, n)?,
            None => vec![sts2::env::search::Worth::linear(); n],
        };
        let built = py.detach(|| macro_env.inner.build_combats(&idxs));
        let items: Vec<_> = built
            .into_iter()
            .zip(ws)
            .map(|((ei, _k, _a, _bp, seed, sc, ex), w)| (ei, seed, sc, ex, w))
            .collect();
        let eng = &mut self.eng;
        py.detach(|| eng.enqueue(items)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    #[allow(clippy::type_complexity)]
    fn drain_done<'py>(&mut self, py: Python<'py>) -> PyResult<(Vec<usize>, Bound<'py, PyArray1<i8>>, Bound<'py, PyArray1<i32>>, Bound<'py, PyArray2<f32>>)> {
        let done = self.eng.drain_done();
        let n = done.len();
        let w = sts2::env::DETAILS_COLS;
        let mut eis = Vec::with_capacity(n);
        let mut ocs = Vec::with_capacity(n);
        let mut hps = Vec::with_capacity(n);
        let mut det = vec![0.0f32; n * w];
        for (i, (ei, r)) in done.into_iter().enumerate() {
            eis.push(ei);
            ocs.push(r.outcome);
            hps.push(r.hp_end_abs);
            r.details.write_row(&mut det[i * w..(i + 1) * w]);
        }
        let det_arr = PyArray1::from_vec(py, det).reshape([n, w])?;
        Ok((eis, PyArray1::from_vec(py, ocs), PyArray1::from_vec(py, hps), det_arr))
    }

    fn active_count(&self) -> usize {
        self.eng.active_count()
    }

    fn scen_len(&self) -> usize {
        self.eng.scen_len()
    }

    fn clear_streaming(&mut self) {
        self.eng.clear_streaming();
    }

    fn finished(&self) -> bool {
        self.eng.finished()
    }

    fn shared_rows(&self) -> usize {
        self.eng.shared_rows()
    }

    #[pyo3(signature = (obs, mask, pol_kind, pol_u, val_kind, pol=None, val=None, pol_scen=None, val_scen=None))]
    #[allow(clippy::too_many_arguments)]
    fn advance_shared(
        &mut self,
        py: Python<'_>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut pol_kind: PyReadwriteArray1<u8>,
        mut pol_u: PyReadwriteArray1<f32>,
        mut val_kind: PyReadwriteArray1<u8>,
        pol: Option<PyReadonlyArray2<f32>>,
        val: Option<PyReadonlyArray1<f32>>,
        mut pol_scen: Option<PyReadwriteArray1<u32>>,
        mut val_scen: Option<PyReadwriteArray1<u32>>,
    ) -> PyResult<(usize, usize)> {
        let er = |x: numpy::NotContiguousError| PyValueError::new_err(x.to_string());
        let o = obs.as_slice_mut().map_err(er)?;
        let pm = mask.as_slice_mut().map_err(er)?;
        let pk = pol_kind.as_slice_mut().map_err(er)?;
        let pu = pol_u.as_slice_mut().map_err(er)?;
        let vk = val_kind.as_slice_mut().map_err(er)?;
        let pa = match &pol {
            Some(p) => Some(p.as_slice().map_err(er)?),
            None => None,
        };
        let va = match &val {
            Some(v) => Some(v.as_slice().map_err(er)?),
            None => None,
        };
        let ps = match &mut pol_scen {
            Some(s) => Some(s.as_slice_mut().map_err(er)?),
            None => None,
        };
        let vs = match &mut val_scen {
            Some(s) => Some(s.as_slice_mut().map_err(er)?),
            None => None,
        };
        let eng = &mut self.eng;
        py.detach(|| eng.advance_shared_scen(pa, va, o, pm, pk, pu, vk, ps, vs)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    fn results(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let w = out.as_array().ncols();
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let r = self.eng.results();
        if !(6..=9).contains(&w) || o.len() < r.len() * w {
            return Err(PyValueError::new_err("buffer must be [n_jobs, 6..9]"));
        }
        for (k, j) in r.iter().enumerate() {
            let row = [j.scen as f32, j.outcome as f32, j.hp_lost, j.hp_end, j.len as f32, j.done as u8 as f32, j.hp_end_abs as f32, j.pot_kept as f32, j.dealt];
            o[k * w..k * w + w].copy_from_slice(&row[..w]);
        }
        Ok(())
    }

    fn job_details(&self, mut out: PyReadwriteArray2<f32>) -> PyResult<()> {
        let w = sts2::env::DETAILS_COLS;
        let ncols = out.as_array().ncols();
        let o = out.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let r = self.eng.results();
        if ncols != w || o.len() < r.len() * w {
            return Err(PyValueError::new_err("buffer must be [n_jobs, DETAILS_COLS]"));
        }
        for (k, j) in r.iter().enumerate() {
            j.details.write_row(&mut o[k * w..(k + 1) * w]);
        }
        Ok(())
    }

    #[allow(clippy::type_complexity)]
    fn moves<'py>(&self, py: Python<'py>, job: usize) -> PyResult<Bound<'py, pyo3::types::PyTuple>> {
        use numpy::{PyArray1, PyArrayMethods};
        let mv = self.eng.moves(job);
        let m = sts2::env::search::MAX_M;
        let a: Vec<i32> = mv.iter().map(|x| x.action as i32).collect();
        let sr: Vec<u8> = mv.iter().map(|x| x.searched as u8).collect();
        let opts: Vec<i32> = mv.iter().flat_map(|x| x.opts.iter().map(|&o| o as i32)).collect();
        let p: Vec<f32> = mv.iter().flat_map(|x| x.p.iter().copied()).collect();
        let q: Vec<f32> = mv.iter().flat_map(|x| x.q.iter().copied()).collect();
        let lg: Vec<u8> = mv.iter().flat_map(|x| x.legal.iter().map(|&b| b as u8)).collect();
        let ex: Vec<u8> = mv.iter().map(|x| x.exact as u8).collect();
        let n = mv.len();
        let t = pyo3::types::PyTuple::new(
            py,
            [
                PyArray1::from_vec(py, a).into_any(),
                PyArray1::from_vec(py, sr).into_any(),
                PyArray1::from_vec(py, opts).reshape([n, m])?.into_any(),
                PyArray1::from_vec(py, p).reshape([n, m])?.into_any(),
                PyArray1::from_vec(py, q).reshape([n, m])?.into_any(),
                PyArray1::from_vec(py, lg).reshape([n, m])?.into_any(),
                PyArray1::from_vec(py, ex).into_any(),
            ],
        )?;
        Ok(t)
    }

    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, pyo3::types::PyDict>> {
        let s = self.eng.stats();
        let d = pyo3::types::PyDict::new(py);
        d.set_item("root_decisions", s.root_decisions)?;
        d.set_item("searched", s.searched)?;
        d.set_item("forced_root", s.forced_root)?;
        d.set_item("conf_skipped", s.conf_skipped)?;
        d.set_item("sim_steps", s.sim_steps)?;
        d.set_item("forced_sim", s.forced_sim)?;
        d.set_item("policy_rows", s.policy_rows)?;
        d.set_item("value_rows", s.value_rows)?;
        d.set_item("forks", s.forks)?;
        d.set_item("illegal", s.illegal)?;
        d.set_item("panics", s.panics)?;
        d.set_item("end_turn", s.end_turn)?;
        d.set_item("end_term", s.end_term)?;
        d.set_item("end_cap", s.end_cap)?;
        d.set_item("end_stuck", s.end_stuck)?;
        d.set_item("end_loop", s.end_loop)?;
        d.set_item("fight_loops", s.fight_loops)?;
        d.set_item("lead_branch", s.lead_branch)?;
        d.set_item("lead_clean", s.lead_clean)?;
        d.set_item("carried", s.carried)?;
        d.set_item("lead_prefix_steps", s.lead_prefix_steps)?;
        d.set_item("lead_first_unclean", s.lead_first_unclean)?;
        d.set_item("cy_step", s.cy_step)?;
        d.set_item("cy_legal", s.cy_legal)?;
        d.set_item("cy_obs", s.cy_obs)?;
        d.set_item("cy_fork", s.cy_fork)?;
        d.set_item("cy_main", s.cy_main)?;
        d.set_item("cy_endturn", s.cy_endturn)?;
        d.set_item("n_endturn", s.n_endturn)?;
        d.set_item("cover_actions", s.cover_actions)?;
        d.set_item("cover_classes", s.cover_classes)?;
        d.set_item("cover_capped", s.cover_capped)?;
        d.set_item("ex_triggered", s.ex_triggered)?;
        d.set_item("ex_done", s.ex_done)?;
        d.set_item("ex_capped", s.ex_capped)?;
        d.set_item("ex_changed", s.ex_changed)?;
        d.set_item("ex_states", s.ex_states)?;
        d.set_item("ex_rows", s.ex_rows)?;
        d.set_item("ex_rolls", s.ex_rolls)?;
        d.set_item("cy_exact", s.cy_exact)?;
        d.set_item("cap_roots", s.cap_roots)?;
        d.set_item("cap_skipped", s.cap_skipped)?;
        Ok(d)
    }
}

#[pyfunction]
fn replay<'py>(py: Python<'py>, scenario_json: &str, seed: u64, actions: PyReadonlyArray1<i32>) -> PyResult<(Bound<'py, numpy::PyArray2<f32>>, Bound<'py, numpy::PyArray2<u8>>)> {
    use numpy::{PyArray1, PyArrayMethods};
    let osz = sts2::env::OBS;
    let v: serde_json::Value = serde_json::from_str(scenario_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    let scen = sts2::diff::convert::scenario_ex(&v).map_err(PyValueError::new_err)?;
    let acts: Vec<u16> = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?.iter().map(|&a| a as u16).collect();
    let n = acts.len() + 1;
    let mut obs = vec![0f32; n * osz];
    let mut mask = vec![0u8; n * sts2::env::ACTIONS];
    sts2::env::search::replay(&scen, seed, &acts, &mut obs, &mut mask).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
    Ok((PyArray1::from_vec(py, obs).reshape([n, osz])?, PyArray1::from_vec(py, mask).reshape([n, sts2::env::ACTIONS])?))
}

/// `starts[s]`: scenario s's fights begin at this root (a copy), not at the fight start (rl/exit.py `root`).
#[pyfunction]
#[pyo3(signature = (scenarios, scen, seeds, actions, off, steps, soff, starts=None))]
#[allow(clippy::too_many_arguments)]
fn replay_rows<'py>(py: Python<'py>, scenarios: Vec<String>, scen: Vec<u32>, seeds: Vec<u64>, actions: PyReadonlyArray1<i32>, off: Vec<usize>,
                    steps: Vec<u32>, soff: Vec<usize>, starts: Option<Vec<Option<PyRef<'_, sim::Sim>>>>) -> PyResult<(Bound<'py, numpy::PyArray2<f32>>, Bound<'py, numpy::PyArray2<u8>>)> {
    use numpy::PyArrayMethods;
    use rayon::prelude::*;
    let o = sts2::env::OBS;
    let parsed = parse_scenarios(py, &scenarios, false)?;
    let starts: Vec<Option<Box<sts2::Combat>>> = match starts {
        Some(v) if v.len() != parsed.len() => return Err(PyValueError::new_err("replay_rows: starts must list one entry per scenario")),
        Some(v) => v.into_iter().map(|s| s.map(|s| Box::new(s.cx.clone()))).collect(),
        None => (0..parsed.len()).map(|_| None).collect(),
    };
    let acts: Vec<u16> = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?.iter().map(|&a| a as u16).collect();
    let a = sts2::env::ACTIONS;
    let n = seeds.len();
    if scen.len() < n || off.len() <= n || soff.len() <= n || soff[n] > steps.len() || off[n] > acts.len() || scen.iter().take(n).any(|&s| s as usize >= parsed.len()) {
        return Err(PyValueError::new_err("replay_rows: scen / off / soff do not match the fights"));
    }
    let r = soff[n] - soff[0];
    let obs_arr = numpy::PyArray2::<f32>::zeros(py, [r, o], false);
    let mask_arr = numpy::PyArray2::<u8>::zeros(py, [r, a], false);
    {
        // SAFETY: both arrays were just created here and are not shared with Python code while it runs
        let (obs, mask) = unsafe { (obs_arr.as_slice_mut().expect("contiguous"), mask_arr.as_slice_mut().expect("contiguous")) };
        let mut parts = Vec::with_capacity(n);
        let (mut ro, mut rm) = (obs, mask);
        for i in 0..n {
            let k = soff[i + 1].checked_sub(soff[i]).ok_or_else(|| PyValueError::new_err("replay_rows: soff must not decrease"))?;
            let (ho, to) = std::mem::take(&mut ro).split_at_mut(k * o);
            let (hm, tm) = std::mem::take(&mut rm).split_at_mut(k * a);
            (ro, rm) = (to, tm);
            parts.push((i, ho, hm));
        }
        let res: Result<(), String> = py.detach(|| {
            parts.into_par_iter().try_for_each(|(i, ho, hm)| {
                let fa = acts.get(off[i]..off[i + 1]).ok_or_else(|| format!("fight {i}: bad action offsets"))?;
                let (sc, st) = (&parsed[scen[i] as usize], &starts[scen[i] as usize]);
                let r = match st {
                    Some(root) => sts2::env::search::replay_steps_from(&mut root.clone(), fa, &steps[soff[i]..soff[i + 1]], ho, hm),
                    None => sts2::env::search::replay_steps(sc, seeds[i], fa, &steps[soff[i]..soff[i + 1]], ho, hm),
                };
                r.map_err(|e| format!("fight {i}: {e:?}"))
            })
        });
        res.map_err(PyValueError::new_err)?;
    }
    Ok((obs_arr, mask_arr))
}

#[pyfunction]
fn obs_size() -> usize {
    sts2::env::OBS
}

#[pyfunction]
fn action_space() -> usize {
    sts2::env::ACTIONS
}


#[pyfunction]
fn names(py: Python<'_>) -> PyResult<Bound<'_, pyo3::types::PyDict>> {
    use sts2::ids;
    let d = pyo3::types::PyDict::new(py);
    d.set_item("head_nc", sts2::env::search::HEAD_NC)?;
    d.set_item("worth_pot", sts2::env::search::POT)?;
    d.set_item("worth_extra", sts2::env::search::WORTH_EXTRA)?;
    d.set_item("head_bin", sts2::env::search::HEAD_BIN)?;
    d.set_item("max_m", sts2::env::search::MAX_M)?;
    d.set_item("setup_relics", sts2::env::SETUP_RELICS.to_vec())?;
    d.set_item("card", ids::card::NAMES.to_vec())?;
    d.set_item("power", ids::power::NAMES.to_vec())?;
    d.set_item("relic", ids::relic::NAMES.to_vec())?;
    d.set_item("potion", ids::potion::NAMES.to_vec())?;
    d.set_item("monster", ids::monster::NAMES.to_vec())?;
    d.set_item("encounter", ids::encounter::NAMES.to_vec())?;
    d.set_item("enchantment", ids::enchantment::NAMES.to_vec())?;
    d.set_item("affliction", ids::affliction::NAMES.to_vec())?;
    d.set_item("orb", ids::orb::NAMES.to_vec())?;
    Ok(d)
}

#[pyfunction]
fn layout(py: Python<'_>) -> PyResult<Bound<'_, pyo3::types::PyDict>> {
    use pyo3::types::{PyDict, PyList};
    let d = PyDict::new(py);
    let secs = PyList::empty(py);
    for (name, off, size) in sts2::observe::layout() {
        secs.append((name, off, size))?;
    }
    d.set_item("sections", secs)?;
    let c = PyDict::new(py);
    for (name, v) in sts2::observe::layout_consts() {
        c.set_item(name, v)?;
    }
    d.set_item("consts", c)?;
    Ok(d)
}

#[pyclass]
struct CombatQueuePy {
    q: CombatQueue,
}

#[pymethods]
impl CombatQueuePy {
    #[new]
    #[pyo3(signature = (scenarios_json, n_slots, seed=0, max_steps=300, turn_cap=0))]
    fn new(py: Python<'_>, scenarios_json: Vec<String>, n_slots: usize, seed: u64, max_steps: u32, turn_cap: u32) -> PyResult<Self> {
        let scs = parse_scenarios(py, &scenarios_json, true)?;
        let q = CombatQueue::try_new(scs, n_slots, seed, max_steps, turn_cap)
            .map_err(|e| PyValueError::new_err(format!("cannot create combat queue: {e:?}")))?;
        Ok(CombatQueuePy { q })
    }

    fn n_slots(&self) -> usize {
        self.q.n_slots()
    }

    fn n_jobs(&self) -> usize {
        self.q.n_jobs()
    }

    fn reset(
        &mut self,
        py: Python<'_>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut slot_job: PyReadwriteArray1<i32>,
    ) -> PyResult<usize> {
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sj = slot_job.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let q = &mut self.q;
        py.detach(|| q.reset(o, m, sj)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    fn step(
        &mut self,
        py: Python<'_>,
        actions: PyReadonlyArray1<i32>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut slot_job: PyReadwriteArray1<i32>,
    ) -> PyResult<usize> {
        let a = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sj = slot_job.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let q = &mut self.q;
        py.detach(|| q.step(a, o, m, sj)).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }

    fn results(
        &self,
        mut outcomes: PyReadwriteArray1<i8>,
        mut hp_ends: PyReadwriteArray1<i32>,
        mut details: PyReadwriteArray2<f32>,
        mut ehp0: PyReadwriteArray1<f32>,
        mut min_ehp: PyReadwriteArray1<f32>,
    ) -> PyResult<()> {
        let oc = outcomes.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let hp = hp_ends.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let dt = details.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let e0 = ehp0.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let em = min_ehp.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        self.q.results(oc, hp, dt, e0, em).map_err(|e| PyValueError::new_err(format!("{e:?}")))
    }
}

#[pyclass]
struct StreamingCombatQueuePy {
    q: StreamingCombatQueue,
}

#[pymethods]
impl StreamingCombatQueuePy {
    #[new]
    #[pyo3(signature = (n_slots=256, max_steps=300, turn_cap=0))]
    fn new(n_slots: usize, max_steps: u32, turn_cap: u32) -> PyResult<Self> {
        let q = StreamingCombatQueue::try_new(n_slots, max_steps, turn_cap)
            .map_err(|e| PyValueError::new_err(format!("cannot create streaming combat queue: {e:?}")))?;
        Ok(StreamingCombatQueuePy { q })
    }

    fn n_slots(&self) -> usize {
        self.q.n_slots()
    }

    fn active_count(&self) -> usize {
        self.q.active_count()
    }

    fn completed_count(&self) -> usize {
        self.q.completed_count()
    }

    fn clear(&mut self) {
        self.q.clear();
    }

    fn enqueue(
        &mut self,
        py: Python<'_>,
        scenarios_json: Vec<String>,
        job_ids: PyReadonlyArray1<i32>,
        seeds: PyReadonlyArray1<u64>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut slot_job: PyReadwriteArray1<i32>,
        mut dec_rows: PyReadwriteArray1<i32>,
    ) -> PyResult<(i32, i32, i32, i32, i32)> {
        let jids = job_ids.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sds = seeds.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        if scenarios_json.len() != jids.len() || scenarios_json.len() != sds.len() {
            return Err(PyValueError::new_err("scenarios_json, job_ids, seeds length mismatch"));
        }
        let scs = parse_scenarios(py, &scenarios_json, true)?;
        let items: Vec<_> = scs.into_iter().zip(jids.iter().copied()).zip(sds.iter().copied())
            .map(|(((sc, ex), jid), sd)| (jid, sd, sc, ex))
            .collect();
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sj = slot_job.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let dr = dec_rows.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let q = &mut self.q;
        let meta = py.detach(|| q.enqueue(items, o, m, sj, dr)).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
        Ok((meta[0], meta[1], meta[2], meta[3], meta[4]))
    }

    fn enqueue_from_macro(
        &mut self,
        py: Python<'_>,
        macro_env: &macro_py::BatchMacroEnvPy,
        idxs: Vec<usize>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut slot_job: PyReadwriteArray1<i32>,
        mut dec_rows: PyReadwriteArray1<i32>,
    ) -> PyResult<(i32, i32, i32, i32, i32)> {
        let built = py.detach(|| macro_env.inner.build_combats(&idxs));
        let items: Vec<_> = built.into_iter().map(|(ei, _k, _a, _bp, sd, sc, ex)| (ei as i32, sd, sc, ex)).collect();
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sj = slot_job.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let dr = dec_rows.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let q = &mut self.q;
        let meta = py.detach(|| q.enqueue(items, o, m, sj, dr)).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
        Ok((meta[0], meta[1], meta[2], meta[3], meta[4]))
    }

    fn step(
        &mut self,
        py: Python<'_>,
        actions: PyReadonlyArray1<i32>,
        mut obs: PyReadwriteArray2<f32>,
        mut mask: PyReadwriteArray2<u8>,
        mut slot_job: PyReadwriteArray1<i32>,
        mut dec_rows: PyReadwriteArray1<i32>,
    ) -> PyResult<(i32, i32, i32, i32, i32)> {
        let a = actions.as_slice().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let o = obs.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let m = mask.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let sj = slot_job.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let dr = dec_rows.as_slice_mut().map_err(|e| PyValueError::new_err(e.to_string()))?;
        let q = &mut self.q;
        let meta = py.detach(|| q.step(a, o, m, sj, dr)).map_err(|e| PyValueError::new_err(format!("{e:?}")))?;
        Ok((meta[0], meta[1], meta[2], meta[3], meta[4]))
    }

    fn drain_done<'py>(
        &mut self,
        py: Python<'py>,
    ) -> PyResult<(
        Bound<'py, numpy::PyArray1<i32>>,
        Bound<'py, numpy::PyArray1<i8>>,
        Bound<'py, numpy::PyArray1<i32>>,
        Bound<'py, numpy::PyArray2<f32>>,
        Bound<'py, numpy::PyArray1<f32>>,
        Bound<'py, numpy::PyArray1<f32>>,
    )> {
        use numpy::PyArrayMethods;
        let done = self.q.drain_done();
        let n = done.len();
        let w = sts2::env::DETAILS_COLS;
        let mut jids = vec![0i32; n];
        let mut ocs = vec![0i8; n];
        let mut hps = vec![0i32; n];
        let mut det = vec![0f32; n * w];
        let mut e0 = vec![1f32; n];
        let mut em = vec![1f32; n];
        for (k, (jid, oc, hp, d, a0, am)) in done.into_iter().enumerate() {
            jids[k] = jid;
            ocs[k] = oc;
            hps[k] = hp;
            d.write_row(&mut det[k * w..(k + 1) * w]);
            e0[k] = a0;
            em[k] = am;
        }
        let det_arr = numpy::PyArray1::from_vec(py, det).reshape([n, w])?;
        Ok((
            numpy::PyArray1::from_vec(py, jids),
            numpy::PyArray1::from_vec(py, ocs),
            numpy::PyArray1::from_vec(py, hps),
            det_arr,
            numpy::PyArray1::from_vec(py, e0),
            numpy::PyArray1::from_vec(py, em),
        ))
    }
}

#[pymodule]
fn _sts2(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<BatchEnvPy>()?;
    m.add_class::<CombatQueuePy>()?;
    m.add_class::<StreamingCombatQueuePy>()?;
    m.add_class::<SearchEnginePy>()?;
    m.add_class::<FightStartsPy>()?;
    m.add_class::<macro_py::BatchMacroEnvPy>()?;
    m.add_class::<macro_py::ProbeMetaBatchPy>()?;
    m.add_class::<sim::Sim>()?;
    m.add("BatchEnv", m.getattr("BatchEnvPy")?)?;
    m.add("CombatQueue", m.getattr("CombatQueuePy")?)?;
    m.add("StreamingCombatQueue", m.getattr("StreamingCombatQueuePy")?)?;
    m.add_function(wrap_pyfunction!(obs_size, m)?)?;
    m.add_function(wrap_pyfunction!(replay, m)?)?;
    m.add_function(wrap_pyfunction!(replay_rows, m)?)?;
    m.add_function(wrap_pyfunction!(action_space, m)?)?;
    m.add_function(wrap_pyfunction!(layout, m)?)?;
    m.add_function(wrap_pyfunction!(names, m)?)?;
    m.add_function(wrap_pyfunction!(macro_py::macro_consts, m)?)?;
    Ok(())
}
