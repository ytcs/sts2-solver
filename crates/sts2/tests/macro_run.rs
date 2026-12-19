use sts2::content;
use sts2::env::{EpisodeDetails, OUTCOME_WIN};
use sts2::ids::{card as cid, enchantment as ench, relic as rel};
use sts2::macro_run::{
    self, build_shadow_specs, can_enchant_card, encode_batch_overrides,
    encode_oracle_probes, pack_micro_vecs, BatchMacroEnv, MacroCard, MacroRunEnv,
    GLOBAL_DIM, N_CHARS,
};
use sts2::types::{tag, CardType};
use sts2::Combat;

#[test]
fn all_six_chars_run_and_build_valid_combats_zero_json() {
    let mut batch = BatchMacroEnv::new(12, 12345, None, false);
    for ci in 0..N_CHARS {
        batch.reset_indices(&[ci, ci + 6], &[100 + ci as u64, 200 + ci as u64], &[ci as i32, ci as i32]);
    }
    let mut combats_built = 0usize;
    for _step in 0..120 {
        let (dec, comb, _done) = batch.stages();
        if !dec.is_empty() {
            let obs = batch.encode_indices(&dec);
            assert_eq!(obs.glob.len(), dec.len() * GLOBAL_DIM);
            assert!(obs.glob.iter().all(|v| v.is_finite()));
            let acts: Vec<i32> = dec.iter().map(|&i| (i % batch.envs[i].options.len().max(1)) as i32).collect();
            batch.step_indices(&dec, &acts);
        }
        if !comb.is_empty() {
            let built = batch.build_combats(&comb);
            assert_eq!(built.len(), comb.len());
            let mut ocs = Vec::with_capacity(built.len());
            let mut hps = Vec::with_capacity(built.len());
            let mut dets = Vec::with_capacity(built.len());
            for (ei, _k, _a, _bp, _sd, sc, ex) in built {
                sc.validate().expect("valid direct-Rust combat scenario");
                let cx = Combat::try_new_with(&sc, &ex).expect("direct Combat::try_new_with");
                assert!(cx.cr(0).hp > 0);
                combats_built += 1;
                ocs.push(OUTCOME_WIN);
                hps.push(batch.envs[ei].hp);
                dets.push(EpisodeDetails::default());
            }
            batch.apply_combat_results(&comb, &ocs, &hps, &dets);
        }
    }
    assert!(combats_built >= 12, "expected combats built across all 6 chars, got {combats_built}");
}

#[test]
fn fidelity_fixes_verified() {
    // 1. PAELS_CLAW (GOOPY) only enchants Defend-tagged cards; FRESNEL_LENS (NIMBLE) only enchants Block-gaining cards
    let goopy = (ench::GOOPY + 1) as u8;
    let nimble = (ench::NIMBLE + 1) as u8;
    assert!(can_enchant_card(cid::DEFEND_IRONCLAD, 0, goopy));
    assert!(!can_enchant_card(cid::STRIKE_IRONCLAD, 0, goopy));
    assert!(!can_enchant_card(cid::BASH, 0, goopy));
    assert!(can_enchant_card(cid::DEFEND_IRONCLAD, 0, nimble));
    assert!(!can_enchant_card(cid::STRIKE_IRONCLAD, 0, nimble));

    // 2. Starting HP matches A2 Weary Traveler floor(0.80 * max_hp)
    for (ci, want_hp) in [(0, 64), (1, 56), (2, 60), (3, 60), (4, 52), (5, 61)] {
        let e = MacroRunEnv::new(42, Some(ci), false);
        assert_eq!(e.hp, want_hp, "char {ci} A2 starting HP mismatch");
    }

    // 3. No PANTOGRAPH double-heal and no BOWLER_HAT/DRAGON_FRUIT double-trigger on combat gold_delta
    let mut e = MacroRunEnv::new(7, Some(0), false);
    e.relics.push(rel::PANTOGRAPH);
    e.relics.push(rel::BOWLER_HAT);
    e.relics.push(rel::DRAGON_FRUIT);
    e.hp = 40;
    let mhp0 = e.max_hp;
    let gold0 = e.gold;
    // Step ancient then force combat result with gold_delta=20
    e.step(0);
    // Walk until pending combat or construct directly
    e.pending_combat = Some(macro_run::env::PendingCombat {
        kind: macro_run::CombatKind::Hallway,
        encounter: sts2::ids::encounter::SLIMES_WEAK,
        seed: 99,
        hp_start: e.hp,
        fur_coat: false,
        grant_rewards: false,
    });
    let det = EpisodeDetails { gold_delta: 20, ..Default::default() };
    e.apply_combat_result(OUTCOME_WIN, 38, &det);
    assert_eq!(e.gold, gold0 + 20, "combat gold_delta must NOT double-trigger BOWLER_HAT");
    assert_eq!(e.max_hp, mhp0, "combat gold_delta must NOT double-trigger DRAGON_FRUIT");

    // 4. Shadow encoding fixes: Act 3 Boss #1 sets boss_phase=1; extra_upg upgrades 1 copy only!
    let mut a3 = MacroRunEnv::new(9, Some(0), false);
    a3.act = 2;
    a3.act_idx = 3;
    a3.floor = 48;
    a3.boss_phase = 0;
    a3.n_bosses = 2;
    a3.bosses = [sts2::ids::encounter::QUEEN_BOSS, sts2::ids::encounter::TEST_SUBJECT_BOSS];
    a3.deck = vec![MacroCard::new(cid::ANGER), MacroCard::new(cid::ANGER), MacroCard::new(cid::STRIKE_IRONCLAD)];
    a3.pending_combat = Some(macro_run::env::PendingCombat {
        kind: macro_run::CombatKind::Boss,
        encounter: sts2::ids::encounter::QUEEN_BOSS,
        seed: 1,
        hp_start: a3.hp,
        fur_coat: false,
        grant_rewards: true,
    });
    let refs = [&a3];
    let (owners, ovs, meta, _flags, _np) = build_shadow_specs(&refs, false);
    let sh = encode_batch_overrides(&refs, &owners, &ovs);
    let base_q = meta.iter().position(|&(_, t, _)| t == 0).unwrap();
    assert_eq!(sh.glob[base_q * GLOBAL_DIM + 25], 1.0, "Act 3 Boss #1 shadow must evaluate at boss_phase=1");
    let upg_q = meta.iter().position(|&(_, t, _)| t == 7).unwrap();
    // 1 of 3 cards upgraded -> upg_frac = 1/3 (NOT 2/3 from multi-copy bug!)
    let upg_frac = sh.glob[upg_q * GLOBAL_DIM + 33];
    assert!((upg_frac - (1.0 / 3.0)).abs() < 1e-4, "extra_upg must upgrade exactly 1 copy, got {upg_frac}");

    // 5. Afterstate fork + oracle probes
    let batch = BatchMacroEnv::new(8, 77, None, false);
    let idxs: Vec<usize> = (0..8).collect();
    let (states, parents, opts) = batch.fork_afterstates(&idxs);
    assert!(states.len() >= 16 && states.len() == parents.len() && states.len() == opts.len());
    let srefs: Vec<&MacroRunEnv> = states.iter().collect();
    let (pl, metas) = encode_oracle_probes(&srefs);
    assert_eq!(metas.len(), states.len());
    let pw = vec![0.8f32; pl.n];
    let hl = vec![0.2f32; pl.n];
    let vecs = pack_micro_vecs(&pw, &hl, &metas);
    assert_eq!(vecs.len(), states.len());
    assert!(vecs[0].iter().all(|v| v.is_finite()));
    let _ = (content::card_def(cid::DEFEND_IRONCLAD).tags & tag::DEFEND, CardType::Attack);
}
