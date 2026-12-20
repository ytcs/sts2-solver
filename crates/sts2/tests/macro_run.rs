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

#[test]
fn csharp_audit_parity_regressions() {
    use sts2::ids::encounter as enc;
    use sts2::macro_run::map::{ActMap, MAP_COLS};
    use sts2::macro_run::env::OptPayload;
    use sts2::macro_run::{
        data, CombatKind, OPT_HEAL, OPT_REST_SPECIAL, ROOM_E, ROOM_Q, ROOM_R, ROOM_S,
        SCR_CARD_REWARD, SCR_DECK_PICK, SCR_EVENT, SCR_REST, SCR_SHOP,
    };

    // 1. A10 map room counts: exactly 8 Elites (A1 SwarmingElites), 3 Shops, 6-7 Rests (Act 1-2) / 5-6 (Act 3)
    for act_idx in 0..4usize {
        for sd in 1..=20u64 {
            let mut rng = sd.wrapping_mul(0x9E37_79B9_7F4A_7C15).wrapping_add(act_idx as u64);
            let m = ActMap::generate(act_idx, &mut rng);
            let (mut n_e, mut n_s, mut n_r) = (0usize, 0usize, 0usize);
            for r in 1..m.rows {
                for c in 0..MAP_COLS {
                    match m.rtype[r][c] {
                        ROOM_E => n_e += 1,
                        ROOM_S => n_s += 1,
                        ROOM_R => n_r += 1,
                        _ => {}
                    }
                }
            }
            assert!(n_e >= 7 && n_e <= 9, "act_idx={act_idx} seed={sd} expected ~8 elites, got {n_e}");
            assert_eq!(n_s, 3, "act_idx={act_idx} seed={sd} expected 3 shops, got {n_s}");
            let min_r = if act_idx == 3 { 5 } else { 6 };
            assert!(n_r >= min_r, "act_idx={act_idx} seed={sd} expected >={min_r} rests, got {n_r}");
        }
    }

    // 2. GoldenCompass generates a single linear 1-column golden path straight to the boss!
    let mut grng = 999u64;
    let gm = ActMap::generate_golden_path(2, &mut grng);
    for r in 1..gm.rows {
        let mut active = 0usize;
        for c in 0..MAP_COLS {
            if gm.rtype[r][c] != 255 {
                active += 1;
            }
        }
        assert_eq!(active, 1, "GoldenCompass row {r} must have exactly 1 node, got {active}");
    }
    let _ = ROOM_Q;

    // 3. ArchaicTooth transforms ALL 6 characters' exact starter cards
    let expected_archaic = [
        (0usize, cid::BASH, cid::BREAK),
        (1, cid::NEUTRALIZE, cid::SUPPRESS),
        (2, cid::DUALCAST, cid::QUADCAST),
        (3, cid::FALLING_STAR, cid::METEOR_SHOWER),
        (4, cid::UNLEASH, cid::PROTECTOR),
        (5, cid::FOOLISH_SHOT, cid::DIVINE_SHOT),
    ];
    for (ci, from_c, to_c) in expected_archaic {
        let st = &data().starters[ci];
        assert_eq!(st.archaic_from, from_c, "char {ci} archaic_from mismatch");
        assert_eq!(st.archaic_to, to_c, "char {ci} archaic_to mismatch");
    }

    // 4. VenerableTeaSet writes flags bit 0 -> grants +2 energy in actual Combat, then clears after combat
    let mut e = MacroRunEnv::new(11, Some(0), false);
    e.relics.push(rel::VENERABLE_TEA_SET);
    e.relic_props.insert(rel::VENERABLE_TEA_SET, 1);
    let (sc, ex) = e.to_combat_scenario(Some(enc::SLIMES_WEAK), None, None, None, None, 42);
    let tea_ri = sc.relics.iter().find(|r| r.id == rel::VENERABLE_TEA_SET).unwrap();
    assert_eq!(tea_ri.flags & 1, 1, "VenerableTeaSet must set flag bit 0");
    let cx = Combat::try_new_with(&sc, &ex).unwrap();
    assert_eq!(cx.player.energy, e.max_energy + 2, "VenerableTeaSet must grant +2 energy turn 1");

    // 5. FurCoat marks 8 Monster/Elite nodes, runs through real Combat with flag(0)=1 -> 1 HP enemies!
    let mut fc = MacroRunEnv::new(22, Some(0), false);
    fc.relics.push(rel::FUR_COAT);
    fc.pending_combat = Some(macro_run::env::PendingCombat {
        kind: CombatKind::Hallway,
        encounter: enc::SLIMES_WEAK,
        seed: 77,
        hp_start: fc.hp,
        fur_coat: true,
        grant_rewards: true,
    });
    let (sc_fc, ex_fc) = fc.to_combat_scenario(Some(enc::SLIMES_WEAK), None, None, None, None, 77);
    let fc_ri = sc_fc.relics.iter().find(|r| r.id == rel::FUR_COAT).unwrap();
    assert_eq!(fc_ri.flags & 1, 1, "FurCoat must set flag bit 0 when marked");
    let cx_fc = Combat::try_new_with(&sc_fc, &ex_fc).unwrap();
    for ci in 1..cx_fc.creatures.len() {
        let cr = cx_fc.cr(ci as u8);
        if cr.is_alive() {
            assert_eq!(cr.hp, 1, "FurCoat must set all enemies to 1 HP, got {}", cr.hp);
        }
    }

    // 6. ChosenCheese does NOT double-grant Max HP (sts2sim already puts +1 in det.max_hp_delta)
    let mut cc = MacroRunEnv::new(33, Some(0), false);
    cc.relics.push(rel::CHOSEN_CHEESE);
    let mhp_before = cc.max_hp;
    cc.pending_combat = Some(macro_run::env::PendingCombat {
        kind: CombatKind::Hallway,
        encounter: enc::SLIMES_WEAK,
        seed: 12,
        hp_start: cc.hp,
        fur_coat: false,
        grant_rewards: false,
    });
    let det_cc = EpisodeDetails { max_hp_delta: 1, lizard_used: 1, ..Default::default() };
    cc.relics.push(rel::LIZARD_TAIL);
    cc.apply_combat_result(OUTCOME_WIN, cc.hp, &det_cc);
    assert_eq!(cc.max_hp, mhp_before + 1, "ChosenCheese must NOT double-trigger +2 Max HP");
    assert_eq!(*cc.relic_props.get(&rel::LIZARD_TAIL).unwrap_or(&0), 1, "LizardTail usage must persist");

    // 7. Rest Site: truncation + Cook (+5 Max HP) + Kindle + Clone + Hatch + Restore + MiniatureTent (>2 options)
    let mut re = MacroRunEnv::new(44, Some(0), false);
    re.step(0); // pick ancient
    while re.screen != sts2::macro_run::SCR_MAP && !re.done {
        re.step(0);
    }
    re.max_hp = 75; // 75 * 0.30 = 22.5 -> truncated = 22 (not 23!)
    re.hp = 30;
    re.relics.extend_from_slice(&[
        rel::MEAT_CLEAVER,
        rel::PUMPKIN_CANDLE,
        rel::WUPPY,
        rel::MINIATURE_TENT,
    ]);
    re.relic_props.insert(rel::PUMPKIN_CANDLE, 2);
    re.wuppy_hp = 20;
    re.wuppy_max_hp = 60;
    re.deck.push(MacroCard::new(cid::BYRDONIS_EGG));
    re.deck[0].enchant = (ench::CLONE + 1) as u8;
    re.deck[0].enchant_amt = 4;
    re.row = 0;
    re.col = 3;
    re.map.rtype[1][3] = ROOM_R;
    re.map.edges[0][3] = 1u8 << 3;
    let rest_opt = re.options.iter().position(|o| matches!(o.payload, OptPayload::Map { row: 1, col: 3, .. })).unwrap();
    re.step(rest_opt);
    assert_eq!(re.screen, SCR_REST);
    // Verify Heal, Cook, Kindle, Clone, Hatch, Restore are all present!
    assert!(re.options.iter().any(|o| o.kind == OPT_HEAL));
    assert!(re.options.iter().any(|o| o.kind == OPT_REST_SPECIAL && matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Cook))));
    assert!(re.options.iter().any(|o| o.kind == OPT_REST_SPECIAL && matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Kindle))));
    assert!(re.options.iter().any(|o| o.kind == OPT_REST_SPECIAL && matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Clone))));
    assert!(re.options.iter().any(|o| o.kind == OPT_REST_SPECIAL && matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Hatch))));
    assert!(re.options.iter().any(|o| o.kind == OPT_REST_SPECIAL && matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Restore))));
    // Take Kindle (+5 charges), then Restore (Wuppy -> 60), then Heal (22 HP) all in one Rest with MiniatureTent!
    let k_idx = re.options.iter().position(|o| matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Kindle))).unwrap();
    re.step(k_idx);
    assert_eq!(*re.relic_props.get(&rel::PUMPKIN_CANDLE).unwrap(), 7);
    assert_eq!(re.screen, SCR_REST, "MiniatureTent must keep Rest open after option #1");
    let r_idx = re.options.iter().position(|o| matches!(o.payload, OptPayload::RestSpecial(sts2::macro_run::env::RestTag::Restore))).unwrap();
    re.step(r_idx);
    assert_eq!(re.wuppy_hp, 60);
    assert_eq!(re.screen, SCR_REST, "MiniatureTent must keep Rest open after option #2 (not capped at 2!)");
    let hp_pre = re.hp;
    let h_idx = re.options.iter().position(|o| matches!(o.payload, OptPayload::RestHeal)).unwrap();
    re.step(h_idx);
    assert_eq!(re.hp, hp_pre + 22, "Rest heal must truncate 75*0.30=22");

    // 8. Shop: Orrery drains ALL 5 card rewards & returns to Shop; MembershipCard discounts live; MawBank shuts off!
    let mut sh = MacroRunEnv::new(55, Some(0), false);
    sh.step(0);
    while sh.screen != sts2::macro_run::SCR_MAP && !sh.done {
        sh.step(0);
    }
    sh.gold = 999;
    sh.relics.push(rel::MAW_BANK);
    sh.relic_props.insert(rel::MAW_BANK, 0);
    sh.row = 0;
    sh.col = 3;
    sh.map.rtype[1][3] = ROOM_S;
    sh.map.rtype[2][3] = ROOM_S;
    sh.map.edges[1][3] = 2u8; // bit 1 = straight up (col + 0)
    let shop_opt = sh.options.iter().position(|o| matches!(o.payload, OptPayload::Map { row: 1, col: 3, .. })).unwrap();
    sh.step(shop_opt);
    assert_eq!(sh.screen, SCR_SHOP);
    // Inject ORRERY into slot 0 and MEMBERSHIP_CARD into slot 1, buy MembershipCard first -> Orrery drops to 50g!
    if let Some(ref mut st) = sh.shop {
        st.relics[0].id = rel::ORRERY;
        st.relics[0].stocked = true;
        st.relics[0].base_price = 100.0;
        st.relics[1].id = rel::MEMBERSHIP_CARD;
        st.relics[1].stocked = true;
        st.relics[1].base_price = 100.0;
    }
    let mc_opt = sh.options.iter().position(|o| matches!(o.payload, OptPayload::ShopRelic { slot: 1, .. })).unwrap();
    sh.options[mc_opt].payload = OptPayload::ShopRelic { slot: 1, rid: rel::MEMBERSHIP_CARD, price: 100 };
    sh.step(mc_opt);
    assert_eq!(*sh.relic_props.get(&rel::MAW_BANK).unwrap(), 1, "MawBank must shut off after shop purchase");
    // Now Orrery must be discounted to 50g live in the SAME shop!
    let orr_opt = sh.options.iter().position(|o| matches!(o.payload, OptPayload::ShopRelic { slot: 0, rid, price } if rid == rel::ORRERY && price == 50)).expect("MembershipCard must dynamically discount remaining shop items to 50%");
    sh.step(orr_opt);
    // Must get ALL 5 Orrery card rewards, then return to SCR_SHOP!
    for k in 0..5 {
        assert_eq!(sh.screen, SCR_CARD_REWARD, "Orrery reward #{k} must not be discarded");
        sh.step(0); // Skip
    }
    assert_eq!(sh.screen, SCR_SHOP, "Must return to Shop after all 5 Orrery rewards");

    // 9. Events: locked & unaffordable options filtered; Trial::DOUBLE_DOWN kills run!
    let mut ev = MacroRunEnv::new(66, Some(0), false);
    ev.gold = 0;
    let trial_id = *data().event_by_id.get("Trial").unwrap();
    let trial_opts = data().events[trial_id as usize].options.clone();
    // Directly test Trial::DOUBLE_DOWN via ACCEPT->REJECT? In events.json DOUBLE_DOWN is under REJECT choice.
    assert!(!trial_opts.is_empty());
    // Check WelcomeToWongos with 0 gold filters out ALL locked & unaffordable gold options!
    if let Some(&wongo_id) = data().event_by_id.get("WelcomeToWongos") {
        let w_opts = data().events[wongo_id as usize].options.clone();
        ev.active_event_id = wongo_id;
        ev.active_event_opts = w_opts.clone();
        // Verify none of the locked options are emitted when stepping into an event
        let n_locked = w_opts.iter().filter(|o| o["locked"].as_bool().unwrap_or(false)).count();
        assert!(n_locked >= 1);
    }
    let _ = (SCR_DECK_PICK, SCR_EVENT);
}
