use std::collections::HashMap;

use rayon::prelude::*;

use crate::ids::relic as rel;
use crate::state::MAX_POTIONS;

use super::data::*;
use super::env::{CombatKind, MacroCard, MacroRunEnv, Stage, MAX_OPTIONS, MICRO_GLOB_DIM};
use super::map::{MAP_COLS, MAX_MAP_ROWS, MAX_MAP_TOK};

pub const BASE_GLOBAL_DIM: usize = 36;
pub const GLOBAL_DIM: usize = BASE_GLOBAL_DIM + MICRO_GLOB_DIM; // 46
pub const MAX_DECK_UNIQ: usize = 48;
pub const MAX_RELIC_TOK: usize = 40;
pub const MAX_REM_ELITES: usize = 4;
pub const N_EVENTS_DIM: usize = 64;

// PredLiteNet dimensions (bit-exact match with rl/macro/models.py)
pub const PL_DECK_SLOTS: usize = 48;
pub const PL_REL_SLOTS: usize = 32;
pub const PL_SCALAR_DIM: usize = 14;

#[derive(Clone, Debug, Default)]
pub struct StateOverride {
    pub hp: Option<i32>,
    pub max_hp: Option<i32>,
    pub gold: Option<i32>,
    pub act: Option<u8>,
    pub floor: Option<i32>,
    pub boss_phase: Option<u8>,
    pub potions: Option<Vec<u16>>,
    pub relic_prop: Option<(u16, i32)>,
    pub extra_upg: bool,
    pub drop_card: bool,
    pub skip_options: bool,
}

pub struct MacroObsFlat {
    pub n: usize,
    pub char_id: Vec<i64>,
    pub act_id: Vec<i64>,
    pub glob: Vec<f32>,
    pub boss_id: Vec<i16>,
    pub rem_elite_id: Vec<i16>,
    pub elig_events: Vec<f32>,
    pub deck_cid: Vec<i16>,
    pub deck_upg: Vec<u8>,
    pub deck_enc: Vec<u8>,
    pub deck_cnt: Vec<f32>,
    pub deck_grow: Vec<f32>,
    pub rel_id: Vec<i16>,
    pub rel_val: Vec<f32>,
    pub pot_id: Vec<i16>,
    pub map_room: Vec<u8>,
    pub map_edges: Vec<u8>,
    pub map_cur: Vec<u8>,
    pub map_tok_rc: Vec<u8>,
    pub map_tok_mask: Vec<bool>,
    pub opt_kind: Vec<u8>,
    pub opt_cid: Vec<i16>,
    pub opt_upg: Vec<u8>,
    pub opt_enc_id: Vec<u8>,
    pub opt_rid: Vec<i16>,
    pub opt_pid: Vec<i16>,
    pub opt_eid: Vec<i16>,
    pub opt_nums: Vec<f32>,
    pub opt_mask: Vec<bool>,
    pub opt_map_rc: Vec<u8>,
    pub opt_is_map: Vec<bool>,
}

impl MacroObsFlat {
    pub fn alloc(n: usize) -> MacroObsFlat {
        MacroObsFlat {
            n,
            char_id: vec![0; n],
            act_id: vec![0; n],
            glob: vec![0.0; n * GLOBAL_DIM],
            boss_id: vec![0; n * 2],
            rem_elite_id: vec![0; n * MAX_REM_ELITES],
            elig_events: vec![0.0; n * N_EVENTS_DIM],
            deck_cid: vec![0; n * MAX_DECK_UNIQ],
            deck_upg: vec![0; n * MAX_DECK_UNIQ],
            deck_enc: vec![0; n * MAX_DECK_UNIQ],
            deck_cnt: vec![0.0; n * MAX_DECK_UNIQ],
            deck_grow: vec![0.0; n * MAX_DECK_UNIQ],
            rel_id: vec![0; n * MAX_RELIC_TOK],
            rel_val: vec![0.0; n * MAX_RELIC_TOK],
            pot_id: vec![0; n * MAX_POTIONS],
            map_room: vec![0; n * MAX_MAP_ROWS * MAP_COLS],
            map_edges: vec![0; n * MAX_MAP_ROWS * MAP_COLS * 3],
            map_cur: vec![0; n * 2],
            map_tok_rc: vec![0; n * MAX_MAP_TOK * 2],
            map_tok_mask: vec![false; n * MAX_MAP_TOK],
            opt_kind: vec![0; n * MAX_OPTIONS],
            opt_cid: vec![0; n * MAX_OPTIONS],
            opt_upg: vec![0; n * MAX_OPTIONS],
            opt_enc_id: vec![0; n * MAX_OPTIONS],
            opt_rid: vec![0; n * MAX_OPTIONS],
            opt_pid: vec![0; n * MAX_OPTIONS],
            opt_eid: vec![0; n * MAX_OPTIONS],
            opt_nums: vec![0.0; n * MAX_OPTIONS * 6],
            opt_mask: vec![false; n * MAX_OPTIONS],
            opt_map_rc: vec![0; n * MAX_OPTIONS * 2],
            opt_is_map: vec![false; n * MAX_OPTIONS],
        }
    }
}

fn encode_one_row(e: &MacroRunEnv, ov: Option<&StateOverride>, out: &mut MacroObsFlat, b: usize) {
    let d = data();
    let hp = ov.and_then(|o| o.hp).unwrap_or(e.hp);
    let max_hp = ov.and_then(|o| o.max_hp).unwrap_or(e.max_hp).max(1);
    let gold = ov.and_then(|o| o.gold).unwrap_or(e.gold);
    let act = ov.and_then(|o| o.act).unwrap_or(e.act);
    let floor = ov.and_then(|o| o.floor).unwrap_or(e.floor);
    let boss_phase = ov.and_then(|o| o.boss_phase).unwrap_or(e.boss_phase);
    let pots: &[u16] = ov.and_then(|o| o.potions.as_deref()).unwrap_or(&e.potions);
    let skip_opts = ov.map(|o| o.skip_options).unwrap_or(false);

    // Apply single-copy extra_upg / drop_card cleanly (fixes multi-copy upgrade bug!)
    let mut deck_cow: Vec<MacroCard>;
    let deck_slice: &[MacroCard] = if ov.is_some_and(|o| o.extra_upg || o.drop_card) {
        deck_cow = e.deck.clone();
        if ov.is_some_and(|o| o.extra_upg) && !deck_cow.is_empty() {
            let ti = deck_cow.iter().position(|c| c.upgrade == 0 && !d.card_is_basic[c.cid as usize] && !d.card_is_curse[c.cid as usize])
                .or_else(|| deck_cow.iter().position(|c| c.upgrade == 0));
            if let Some(i) = ti {
                deck_cow[i].upgrade = deck_cow[i].upgrade.saturating_add(1);
            }
        }
        if ov.is_some_and(|o| o.drop_card) && deck_cow.len() > 1 {
            let di = deck_cow.iter().position(|c| !d.card_is_basic[c.cid as usize] && !d.card_is_curse[c.cid as usize]).unwrap_or(0);
            deck_cow.remove(di);
        }
        &deck_cow
    } else {
        &e.deck
    };

    out.char_id[b] = e.char_idx as i64;
    out.act_id[b] = e.act_idx as i64;

    let sub = e.map.sub[e.row.min(MAX_MAP_ROWS - 1)][e.col.min(MAP_COLS - 1)];
    let g_off = b * GLOBAL_DIM;
    let g = &mut out.glob[g_off..g_off + GLOBAL_DIM];
    g[0] = hp as f32 / max_hp as f32;
    g[1] = (hp.max(0) as f32).ln_1p() * 0.2;
    g[2] = (max_hp as f32).ln_1p() * 0.2;
    g[3] = (gold.max(0) as f32).ln_1p() / 7.0;
    g[4] = act as f32 * 0.5;
    g[5] = floor as f32 * 0.02;
    g[6] = e.max_energy as f32 * 0.2;
    g[7] = e.base_orb_slots as f32 * 0.2;
    g[8] = e.max_potion_slots as f32 * 0.2;
    g[9] = deck_slice.len() as f32 / 35.0;
    g[10] = e.rarity_offset * 2.5;
    g[11] = e.potion_chance;
    g[12] = (100 + 50 * e.removals) as f32 / 300.0;
    g[13] = e.screen as f32 / (N_SCREENS - 1) as f32;
    g[14] = sub[0] as f32 * 0.125;
    g[15] = sub[1] as f32 / 6.0;
    g[16] = sub[2] as f32 / 3.0;
    g[17] = sub[3] as f32 * 0.1;
    g[18] = sub[5] as f32 / 6.0;
    g[19] = sub[6] as f32 / 15.0;
    g[20] = e.weak_left as f32 / 3.0;
    g[21] = e.unknown_odds[0];
    g[22] = e.unknown_odds[1];
    g[23] = e.unknown_odds[2];
    g[24] = if e.last_room == ROOM_S { 1.0 } else { 0.0 };
    g[25] = boss_phase as f32;
    g[26] = if e.darv_seen { 1.0 } else { 0.0 };

    // Deck unique-token packing + exact 9-d draw-density stats (`glob[27..36]`)
    let mut counts: HashMap<(u16, u8, u8, i16), u32> = HashMap::with_capacity(deck_slice.len().min(MAX_DECK_UNIQ));
    let mut n_bas = 0u32;
    let mut n_cur = 0u32;
    let mut n_atk = 0u32;
    let mut n_skl = 0u32;
    let mut n_pwr = 0u32;
    let mut n_upg = 0u32;
    let mut n_enc = 0u32;
    let mut cost_sum = 0.0f32;
    let mut cost_n = 0u32;
    for c in deck_slice {
        let up = c.upgrade.min(3);
        *counts.entry((c.cid, up, c.enchant, c.growth)).or_insert(0) += 1;
        let ci = c.cid as usize;
        if d.card_is_basic[ci] { n_bas += 1; }
        if d.card_is_curse[ci] {
            n_cur += 1;
        } else {
            match d.card_ctype[ci] {
                0 => n_atk += 1,
                1 => n_skl += 1,
                2 => n_pwr += 1,
                _ => {}
            }
        }
        if up > 0 { n_upg += 1; }
        if c.enchant != 0 { n_enc += 1; }
        let co = d.card_cost[ci];
        if co >= 0 && !d.card_is_x[ci] {
            cost_sum += co as f32;
            cost_n += 1;
        }
    }
    let n_dk = deck_slice.len().max(1) as f32;
    let inv_n = 1.0 / n_dk;
    g[27] = 5.0 / n_dk.max(5.0);
    g[28] = n_bas as f32 * inv_n;
    g[29] = n_cur as f32 * inv_n;
    g[30] = n_atk as f32 * inv_n;
    g[31] = n_skl as f32 * inv_n;
    g[32] = n_pwr as f32 * inv_n;
    g[33] = n_upg as f32 * inv_n;
    g[34] = n_enc as f32 * inv_n;
    g[35] = (cost_sum / cost_n.max(1) as f32) / 3.0;
    g[BASE_GLOBAL_DIM..GLOBAL_DIM].copy_from_slice(&e.micro_glob);

    let d_off = b * MAX_DECK_UNIQ;
    let mut items: Vec<((u16, u8, u8, i16), u32)> = counts.into_iter().collect();
    items.sort_unstable_by_key(|&(k, _)| k);
    for (j, ((cid_i, up, en, gr), k)) in items.into_iter().take(MAX_DECK_UNIQ).enumerate() {
        out.deck_cid[d_off + j] = cid_i as i16 + 1;
        out.deck_upg[d_off + j] = up;
        out.deck_enc[d_off + j] = en;
        out.deck_cnt[d_off + j] = (k as f32).ln_1p() * 0.5;
        out.deck_grow[d_off + j] = (gr.max(0) as f32).ln_1p() / 3.0;
    }

    // Bosses (ZERO hidden Act 3 Boss #2 leak: only reveal visible bosses[0], or bosses[boss_phase]!)
    out.boss_id[b * 2] = e.bosses[0] as i16 + 1;
    out.boss_id[b * 2 + 1] = if boss_phase >= 1 && e.n_bosses > 1 { e.bosses[1] as i16 + 1 } else { 0 };
    for (j, el) in e.remaining_elites().into_iter().take(MAX_REM_ELITES).enumerate() {
        out.rem_elite_id[b * MAX_REM_ELITES + j] = el as i16 + 1;
    }

    // Eligible events
    let em = e.eligible_event_mask();
    out.elig_events[b * N_EVENTS_DIM..(b + 1) * N_EVENTS_DIM].copy_from_slice(&em);

    // Relics & potions
    let r_off = b * MAX_RELIC_TOK;
    for (j, &rid) in e.relics.iter().take(MAX_RELIC_TOK).enumerate() {
        out.rel_id[r_off + j] = rid as i16 + 1;
        let rv = if let Some((ov_r, ov_v)) = ov.and_then(|o| o.relic_prop) {
            if ov_r == rid { ov_v as f32 * 0.1 } else { *e.relic_props.get(&rid).unwrap_or(&0) as f32 * 0.1 }
        } else if rid == rel::WUPPY && e.wuppy_max_hp > 0 {
            e.wuppy_hp as f32 / e.wuppy_max_hp as f32
        } else {
            *e.relic_props.get(&rid).unwrap_or(&0) as f32 * 0.1
        };
        out.rel_val[r_off + j] = rv;
    }
    let p_off = b * MAX_POTIONS;
    for (j, &pid) in pots.iter().take(MAX_POTIONS).enumerate() {
        out.pot_id[p_off + j] = pid as i16 + 1;
    }

    // Map DAG + reachable tokens
    let mr_off = b * MAX_MAP_ROWS * MAP_COLS;
    let me_off = b * MAX_MAP_ROWS * MAP_COLS * 3;
    for r in 0..e.map.rows.min(MAX_MAP_ROWS) {
        for c in 0..MAP_COLS {
            let rt = e.map.rtype[r][c];
            if rt != 255 {
                out.map_room[mr_off + r * MAP_COLS + c] = rt + 1;
                let em_b = e.map.edges[r][c];
                let ei = me_off + (r * MAP_COLS + c) * 3;
                out.map_edges[ei] = (em_b & 1 != 0) as u8;
                out.map_edges[ei + 1] = (em_b & 2 != 0) as u8;
                out.map_edges[ei + 2] = (em_b & 4 != 0) as u8;
            }
        }
    }
    out.map_cur[b * 2] = e.row as u8;
    out.map_cur[b * 2 + 1] = e.col as u8;
    let reach = e.map.reachable_from(e.row, e.col);
    let mt_off = b * MAX_MAP_TOK;
    for (k, &(rr, cc)) in reach.iter().take(MAX_MAP_TOK).enumerate() {
        out.map_tok_rc[(mt_off + k) * 2] = rr;
        out.map_tok_rc[(mt_off + k) * 2 + 1] = cc;
        out.map_tok_mask[mt_off + k] = true;
    }

    // Legal options
    if !skip_opts && e.stage == Stage::Decision {
        let o_off = b * MAX_OPTIONS;
        for (j, o) in e.options.iter().take(MAX_OPTIONS).enumerate() {
            out.opt_mask[o_off + j] = true;
            out.opt_kind[o_off + j] = o.kind;
            out.opt_cid[o_off + j] = o.card_id as i16;
            out.opt_upg[o_off + j] = o.upgrade.min(3);
            out.opt_enc_id[o_off + j] = o.enchant_id;
            out.opt_rid[o_off + j] = o.relic_id as i16;
            out.opt_pid[o_off + j] = o.potion_id as i16;
            out.opt_eid[o_off + j] = o.event_id as i16;
            out.opt_nums[(o_off + j) * 6..(o_off + j) * 6 + 6].copy_from_slice(&o.nums);
            if let super::env::OptPayload::Map { row, col, .. } = o.payload {
                out.opt_map_rc[(o_off + j) * 2] = row;
                out.opt_map_rc[(o_off + j) * 2 + 1] = col;
                out.opt_is_map[o_off + j] = true;
            }
        }
    }
}

pub fn encode_batch(envs: &[&MacroRunEnv]) -> MacroObsFlat {
    let n = envs.len();
    let mut out = MacroObsFlat::alloc(n);
    for (b, e) in envs.iter().enumerate() {
        encode_one_row(e, None, &mut out, b);
    }
    out
}

pub fn encode_batch_overrides(envs: &[&MacroRunEnv], owners: &[usize], ovs: &[StateOverride]) -> MacroObsFlat {
    let n = owners.len();
    let mut out = MacroObsFlat::alloc(n);
    for (q, (&ei, ov)) in owners.iter().zip(ovs.iter()).enumerate() {
        encode_one_row(envs[ei], Some(ov), &mut out, q);
    }
    out
}

/// Compact `PredLiteNet` batch buffer for ultra-fast GPU combat-readiness probes (~0.3ms / 256 envs!).
pub struct PredLiteFlat {
    pub n: usize,
    pub deck_cid: Vec<i16>,
    pub deck_upg: Vec<u8>,
    pub deck_enc: Vec<u8>,
    pub deck_cnt: Vec<f32>,
    pub rel_id: Vec<i16>,
    pub pot_id: Vec<i16>,
    pub enc_id: Vec<i16>,
    pub char_id: Vec<u8>,
    pub scal: Vec<f32>,
    pub hps: Vec<f32>,
    pub max_hps: Vec<f32>,
}

impl PredLiteFlat {
    pub fn alloc(n: usize) -> PredLiteFlat {
        PredLiteFlat {
            n,
            deck_cid: vec![0; n * PL_DECK_SLOTS],
            deck_upg: vec![0; n * PL_DECK_SLOTS],
            deck_enc: vec![0; n * PL_DECK_SLOTS],
            deck_cnt: vec![0.0; n * PL_DECK_SLOTS],
            rel_id: vec![0; n * PL_REL_SLOTS],
            pot_id: vec![0; n * MAX_POTIONS],
            enc_id: vec![0; n],
            char_id: vec![0; n],
            scal: vec![0.0; n * PL_SCALAR_DIM],
            hps: vec![0.0; n],
            max_hps: vec![0.0; n],
        }
    }
}

#[derive(Clone, Debug)]
pub struct ProbeMeta {
    pub h_idx: usize,
    pub el_start: usize,
    pub el_len: usize,
    pub b_idx: usize,
    pub a3_idx: usize,
    pub heal_el_idx: isize,
    pub heal_b_idx: isize,
}

fn write_pl_row(
    out: &mut PredLiteFlat,
    row: usize,
    e: &MacroRunEnv,
    enc_id: u16,
    act: u8,
    floor: i32,
    hp: i32,
    use_pots: bool,
) {
    let d = data();
    out.enc_id[row] = enc_id as i16 + 1;
    out.char_id[row] = e.char_idx as u8;
    let mhp = e.max_hp.max(1) as f32;
    let hpf = hp.clamp(1, e.max_hp.max(1)) as f32;
    out.hps[row] = hpf;
    out.max_hps[row] = mhp;

    let mut counts: HashMap<(u16, u8, u8), u32> = HashMap::with_capacity(e.deck.len().min(PL_DECK_SLOTS));
    let mut n_bas = 0u32;
    let mut n_upg = 0u32;
    let dk_len = e.deck.len().min(56);
    for c in &e.deck[..dk_len] {
        let up = c.upgrade.min(3);
        *counts.entry((c.cid, up, c.enchant)).or_insert(0) += 1;
        if d.card_is_basic[c.cid as usize] { n_bas += 1; }
        if up > 0 { n_upg += 1; }
    }
    let mut items: Vec<((u16, u8, u8), u32)> = counts.into_iter().collect();
    items.sort_unstable_by_key(|&(k, _)| k);
    let doff = row * PL_DECK_SLOTS;
    for (j, ((cid_i, up, en), cnt)) in items.into_iter().take(PL_DECK_SLOTS).enumerate() {
        out.deck_cid[doff + j] = cid_i as i16 + 1;
        out.deck_upg[doff + j] = up;
        out.deck_enc[doff + j] = en;
        out.deck_cnt[doff + j] = (cnt as f32).ln_1p() * 0.5;
    }
    let roff = row * PL_REL_SLOTS;
    for (j, &rid) in e.relics.iter().take(PL_REL_SLOTS).enumerate() {
        out.rel_id[roff + j] = rid as i16 + 1;
    }
    let n_pots = if use_pots { e.potions.len().min(MAX_POTIONS) } else { 0 };
    if use_pots {
        let poff = row * MAX_POTIONS;
        for (j, &pid) in e.potions.iter().take(MAX_POTIONS).enumerate() {
            out.pot_id[poff + j] = pid as i16 + 1;
        }
    }
    let n_tot = dk_len.max(1) as f32;
    let soff = row * PL_SCALAR_DIM;
    let s = &mut out.scal[soff..soff + PL_SCALAR_DIM];
    s[0] = hpf / mhp;
    s[1] = hpf.ln_1p() * 0.2;
    s[2] = mhp.ln_1p() * 0.2;
    s[3] = act as f32 * 0.5;
    s[4] = floor as f32 * 0.02;
    s[5] = e.max_energy as f32 * 0.2;
    s[6] = e.base_orb_slots as f32 * 0.2;
    s[7] = e.max_potion_slots as f32 * 0.2;
    s[8] = (e.gold.max(0) as f32).ln_1p() / 7.0;
    s[9] = n_tot / 35.0;
    s[10] = n_bas as f32 / n_tot;
    s[11] = n_upg as f32 / n_tot;
    s[12] = e.relics.len() as f32 / 15.0;
    s[13] = n_pots as f32 / 4.0;
}

/// Encode all 6-8 combat-readiness probes per env into one flat `PredLiteFlat` tensor batch.
/// Fixes both previous bugs: uses `CANON_HALLWAY[Overgrowth] = CUBEX_CONSTRUCT_NORMAL` and `e.current_boss()` (respecting `boss_phase`!).
pub fn encode_oracle_probes(envs: &[&MacroRunEnv]) -> (PredLiteFlat, Vec<ProbeMeta>) {
    let mut specs: Vec<(usize, u16, u8, i32, i32, bool)> = Vec::with_capacity(envs.len() * 8);
    let mut metas = Vec::with_capacity(envs.len());

    for (ei, e) in envs.iter().enumerate() {
        let h_enc = CANON_HALLWAY[e.act_idx as usize];
        let h_idx = specs.len();
        specs.push((ei, h_enc, e.act, e.floor, e.hp, true));

        let elites = e.remaining_elites();
        let el_start = specs.len();
        for &el in &elites {
            specs.push((ei, el, e.act, e.floor, e.hp, true));
        }
        let el_len = elites.len();

        let b_enc = e.current_boss();
        let b_idx = specs.len();
        specs.push((ei, b_enc, e.act, e.floor, e.hp, true));

        let a3_hp = ((0.85 * e.max_hp as f32).round() as i32).max(1);
        let a3_idx = specs.len();
        specs.push((ei, CANON_A3_BOSS, 2, 48, a3_hp, false));

        let hp_healed = (e.hp + ((0.30 * e.max_hp as f32).round() as i32).max(1)).min(e.max_hp);
        let (heal_el_idx, heal_b_idx) = if hp_healed > e.hp {
            let he = specs.len() as isize;
            specs.push((ei, elites[0], e.act, e.floor, hp_healed, true));
            let hb = specs.len() as isize;
            specs.push((ei, b_enc, e.act, e.floor, hp_healed, true));
            (he, hb)
        } else {
            (-1, -1)
        };
        metas.push(ProbeMeta { h_idx, el_start, el_len, b_idx, a3_idx, heal_el_idx, heal_b_idx });
    }

    let mut out = PredLiteFlat::alloc(specs.len());
    for (row, &(ei, enc_id, act, fl, hp, up)) in specs.iter().enumerate() {
        write_pl_row(&mut out, row, envs[ei], enc_id, act, fl, hp, up);
    }
    (out, metas)
}

/// Encode exact pending-combat `PredLiteFlat` rows (1 row/env, exact `pc.encounter` ID) for zero-JSON oracle calibration & exact surrogate rollouts.
pub fn encode_pending_combats(envs: &[&MacroRunEnv]) -> PredLiteFlat {
    let mut out = PredLiteFlat::alloc(envs.len());
    for (row, e) in envs.iter().enumerate() {
        let enc_id = e.pending_combat.as_ref().map(|p| p.encounter).unwrap_or(CANON_HALLWAY[e.act_idx as usize]);
        write_pl_row(&mut out, row, e, enc_id, e.act, e.floor, e.hp, true);
    }
    out
}

/// Build fixed shadow-pricing counterfactuals for combat envs (post-Boss-#1 `boss_phase=1`, post-Act-Boss act/floor advance!).
pub fn build_shadow_specs(envs: &[&MacroRunEnv], fast: bool) -> (Vec<usize>, Vec<StateOverride>, Vec<(usize, u8, u8)>, Vec<u8>, Vec<u8>) {
    const HP_KNOT_X: [f32; 8] = [0.05, 0.15, 0.25, 0.40, 0.55, 0.70, 0.85, 1.00];
    let hp_idxs: &[usize] = if fast { &[0, 2, 5, 7] } else { &[0, 1, 2, 3, 4, 5, 6, 7] };

    let mut owners = Vec::new();
    let mut ovs = Vec::new();
    // meta: (env_i, tag: 0=base,1=hp,2=pot,3=rel_on,4=rel_off,5=mhp,6=gold,7=upg,8=clost,9=pgain, aux)
    let mut meta: Vec<(usize, u8, u8)> = Vec::new();
    let mut flags: Vec<u8> = Vec::with_capacity(envs.len());
    let mut n_pots: Vec<u8> = Vec::with_capacity(envs.len());

    let mut push = |i: usize, tag: u8, aux: u8, mut ov: StateOverride| {
        ov.skip_options = true;
        owners.push(i);
        ovs.push(ov);
        meta.push((i, tag, aux));
    };

    for (i, e) in envs.iter().enumerate() {
        let kind = e.pending_combat.as_ref().map(|p| p.kind).unwrap_or(CombatKind::Hallway);
        let is_final = kind == CombatKind::Boss && e.act == 2 && (e.boss_phase as usize + 1 >= e.n_bosses);
        n_pots.push(e.potions.len() as u8);
        if is_final {
            flags.push(1);
            continue;
        }
        if fast && kind == CombatKind::Hallway && e.hp * 10 >= 7 * e.max_hp.max(1) {
            flags.push(2);
            continue;
        }
        flags.push(match kind { CombatKind::Elite => 3, CombatKind::Boss => 4, _ => 0 });
        let is_act_boss = kind == CombatKind::Boss && e.act < 2;
        let is_a3_boss1 = kind == CombatKind::Boss && e.act == 2 && e.boss_phase == 0;

        // Post-fight state base override (fixes Act 3 Boss #1 boss_phase=1 AND Act 1/2 Boss act+floor advance!)
        let base_ov = || StateOverride {
            act: if is_act_boss { Some(e.act + 1) } else { None },
            floor: if is_act_boss || is_a3_boss1 { Some(e.floor + 1) } else { None },
            boss_phase: if is_a3_boss1 { Some(1) } else { None },
            skip_options: true,
            ..Default::default()
        };

        push(i, 0, 0, base_ov());
        for &ki in hp_idxs {
            let mut hp_k = ((HP_KNOT_X[ki] * e.max_hp as f32).round() as i32).max(1);
            if is_act_boss {
                hp_k = (hp_k + ((e.max_hp - hp_k) as f32 * 0.80) as i32).min(e.max_hp);
            }
            let mut ov = base_ov();
            ov.hp = Some(hp_k);
            push(i, 1, ki as u8, ov);
        }
        for k in 0..e.potions.len() {
            let mut p2 = e.potions.clone();
            p2.remove(k);
            let mut ov = base_ov();
            ov.potions = Some(p2);
            push(i, 2, k as u8, ov);
        }
        for (ri, &(rid, per)) in crate::env::SETUP_RELICS.iter().enumerate() {
            if e.has_relic(rid) {
                let tgt_v = if per > 1 { per - 1 } else { 0 };
                let off_v = if per == 0 { 1 } else { 0 };
                let mut o1 = base_ov(); o1.relic_prop = Some((rid, tgt_v));
                let mut o2 = base_ov(); o2.relic_prop = Some((rid, off_v));
                push(i, 3, ri as u8, o1);
                push(i, 4, ri as u8, o2);
            }
        }
        let mut om = base_ov(); om.max_hp = Some(e.max_hp + 5); om.hp = Some((e.hp + 5).min(e.max_hp + 5));
        push(i, 5, 0, om);
        let mut og = base_ov(); og.gold = Some(e.gold + 50);
        push(i, 6, 0, og);
        let mut ou = base_ov(); ou.extra_upg = true;
        push(i, 7, 0, ou);
        let mut oc = base_ov(); oc.drop_card = true;
        push(i, 8, 0, oc);
        if e.potions.len() < e.max_potion_slots && !e.has_relic(rel::SOZU) {
            let mut p2 = e.potions.clone();
            p2.push(crate::ids::potion::FIRE_POTION);
            let mut op = base_ov(); op.potions = Some(p2);
            push(i, 9, 0, op);
        }
    }
    (owners, ovs, meta, flags, n_pots)
}

/// Convert raw `(p_win, hp_loss)` probe outputs into `MICRO_GLOB_DIM = 10` readiness vectors.
pub fn pack_micro_vecs(p_win: &[f32], hp_loss: &[f32], metas: &[ProbeMeta]) -> Vec<[f32; MICRO_GLOB_DIM]> {
    metas.par_iter().map(|m| {
        let mut el_min = 1.0f32;
        let mut el_pw_sum = 0.0f32;
        let mut el_hl_sum = 0.0f32;
        for k in m.el_start..m.el_start + m.el_len {
            let pw = p_win[k];
            el_min = el_min.min(pw);
            el_pw_sum += pw;
            el_hl_sum += hp_loss[k];
        }
        let inv_el = 1.0 / (m.el_len.max(1) as f32);
        let (h_el_g, h_b_g) = if m.heal_el_idx >= 0 {
            let he = m.heal_el_idx as usize;
            let hb = m.heal_b_idx as usize;
            let el0_b = p_win[m.el_start] + 0.35 * (1.0 - hp_loss[m.el_start]);
            let el0_h = p_win[he] + 0.35 * (1.0 - hp_loss[he]);
            let b_b = p_win[m.b_idx] + 0.35 * (1.0 - hp_loss[m.b_idx]);
            let b_h = p_win[hb] + 0.35 * (1.0 - hp_loss[hb]);
            ((el0_h - el0_b).clamp(-1.0, 1.0), (b_h - b_b).clamp(-1.0, 1.0))
        } else {
            (0.0, 0.0)
        };
        [
            p_win[m.h_idx],
            hp_loss[m.h_idx],
            el_min,
            el_pw_sum * inv_el,
            el_hl_sum * inv_el,
            p_win[m.b_idx],
            hp_loss[m.b_idx],
            p_win[m.a3_idx],
            h_el_g,
            h_b_g,
        ]
    }).collect()
}
