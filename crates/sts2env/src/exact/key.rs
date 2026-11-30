//! Strict 128-bit state key. Every struct is destructured without `..`: a new field fails to compile until it is hashed or
//! bound to `_`. Fields behind private members (`Rng`, `CostMod`, `ArrayVec`) go through their accessors.
use sts2sim::engine::{Action, DamageResult, HistEntry, HistLog};
use sts2sim::hooks::{CardPlay, Me};
use sts2sim::rng::Rng;
use sts2sim::state::*;
use sts2sim::types::CardLocation;

struct H(u64, u64);

impl H {
    #[inline(always)]
    fn u(&mut self, x: u64) {
        self.0 = (self.0 ^ x).wrapping_mul(0x9E37_79B9_7F4A_7C15);
        self.0 ^= self.0 >> 29;
        self.1 = (self.1 ^ x.rotate_left(32)).wrapping_mul(0xC2B2_AE3D_27D4_EB4F);
        self.1 ^= self.1 >> 31;
    }
    #[inline(always)]
    fn i(&mut self, x: i64) {
        self.u(x as u64)
    }
    fn opt<'a, T>(&mut self, o: &'a Option<T>) -> Option<&'a T> {
        self.u(o.is_some() as u64 | 0xA5A5_0000);
        o.as_ref()
    }
    fn bytes(&mut self, s: &[u8]) {
        self.u(s.len() as u64 | 0x5A5A_0000);
        for &x in s {
            self.u(x as u64);
        }
    }
}

fn fmix(mut z: u64) -> u64 {
    z = (z ^ (z >> 33)).wrapping_mul(0xFF51_AFD7_ED55_8CCD);
    z = (z ^ (z >> 33)).wrapping_mul(0xC4CE_B9FE_1A85_EC53);
    z ^ (z >> 33)
}

/// Equal keys = states equal in everything that can affect the rest of the fight (clairvoyant: RNG state included).
pub fn key(cx: &Combat) -> u128 {
    let mut h = H(0x243F_6A88_85A3_08D3, 0x1319_8A2E_0370_7344);
    combat(&mut h, cx);
    let (a, b) = (fmix(h.0 ^ h.1.rotate_left(17)), fmix(h.1 ^ 0x082E_FA98_EC4E_6C89));
    (a as u128) << 64 | b as u128
}

fn rng(h: &mut H, r: &Rng) {
    h.i(r.counter as i64);
    for x in r.state() {
        h.u(x);
    }
}

fn power(h: &mut H, p: &Power) {
    let Power { id, uid, amount, amount_on_turn_start, aux, applier, skip_next_tick } = *p;
    h.u(id as u64 | (uid as u64) << 16 | (applier as u64) << 32 | (skip_next_tick as u64) << 40);
    h.i(amount as i64);
    h.i(amount_on_turn_start as i64);
    h.i(aux as i64);
}

fn me(h: &mut H, m: &Me) {
    let Me { kind, owner, idx, id, amount } = *m;
    h.u(kind as u64 | (owner as u64) << 8 | (idx as u64) << 16 | (id as u64) << 32);
    h.i(amount as i64);
}

fn susp(h: &mut H, s: &SuspPass) {
    let SuspPass { bit, me: m, pos, full, rest } = s;
    h.u(*bit as u64 | (*pos as u64) << 32 | (*full as u64) << 40);
    me(h, m);
    h.u(rest.len() as u64);
    for r in rest.iter() {
        me(h, r);
    }
}

fn dmg(h: &mut H, d: &DamageResult) {
    let DamageResult { receiver, unblocked, overkill, killed, blocked, block_broken, fully_blocked, hit } = *d;
    h.u(receiver as u64 | (killed as u64) << 8 | (block_broken as u64) << 9 | (fully_blocked as u64) << 10 | (hit as u64) << 16);
    h.i(unblocked as i64);
    h.i(overkill as i64);
    h.i(blocked as i64);
}

fn action(h: &mut H, a: &Action) {
    match *a {
        Action::PlayCard { hand_pos, target } => h.u(1 | (hand_pos as u64) << 8 | (target as u64) << 16),
        Action::UsePotion { slot, target } => h.u(2 | (slot as u64) << 8 | (target as u64) << 16),
        Action::DiscardPotion { slot } => h.u(3 | (slot as u64) << 8),
        Action::EndTurn => h.u(4),
        Action::Pick { idx } => h.u(5 | (idx as u64) << 8),
        Action::Confirm => h.u(6),
    }
}

fn creature(h: &mut H, c: &Creature) {
    // pristine: look-ahead cache dependency flags; secondary: derived from powers (`powers.rs`)
    let Creature { active, side, is_player, is_pet, in_combat, hp, max_hp, block, owner, slot, powers, secondary: _, is_attacking, monster, pristine: _ } = c;
    h.u(*active as u64 | (*side as u64) << 1 | (*is_player as u64) << 2 | (*is_pet as u64) << 3 | (*in_combat as u64) << 4 | (*is_attacking as u64) << 5 | (*owner as u64) << 8 | (*slot as u64) << 16);
    h.i(*hp as i64);
    h.i(*max_hp as i64);
    h.i(*block as i64);
    h.u(powers.len() as u64);
    for p in powers.iter() {
        power(h, p);
    }
    let MonsterState { id, cur_state, next_move, performed_first, spawned_this_turn, is_performing, log, log_len, ever_logged, performed_once, performed, stun_follow_up, stunned, stun_performed, stun_move, vars } = monster;
    h.u(*id as u64 | (*cur_state as u64) << 16 | (*next_move as u64) << 24 | (*stun_follow_up as u64) << 32 | (*log_len as u64) << 40);
    h.u(*performed_first as u64 | (*spawned_this_turn as u64) << 1 | (*is_performing as u64) << 2 | (*stunned as u64) << 3 | (*stun_performed as u64) << 4);
    h.u(u64::from_le_bytes(*log));
    h.u(*ever_logged);
    h.u(*performed_once);
    h.u(u32::from_le_bytes(*performed) as u64);
    // fn address: stable within one process only
    h.u(stun_move.map_or(0, |f| f as usize as u64));
    for v in vars {
        h.i(*v as i64);
    }
}

fn card(h: &mut H, c: &Card) {
    let Card {
        id,
        pile,
        upgrade,
        flags,
        kw_add,
        kw_remove,
        kw_out_add,
        kw_out_remove,
        enchant,
        enchant_amount,
        enchant_status,
        enchant_aux,
        affliction,
        affliction_amount,
        base_replay,
        cost_base,
        x_value,
        mods,
        star_mods,
        counter,
        dmg_bonus,
        deck_idx,
        dupe_of,
        dampen_saved,
    } = c;
    h.u(*id as u64 | (*pile as u64) << 16 | (*upgrade as u64) << 24 | (*flags as u64) << 32 | (*kw_add as u64) << 40 | (*kw_remove as u64) << 48 | (*kw_out_add as u64) << 56);
    h.u(*kw_out_remove as u64 | (*enchant as u64) << 8 | (*enchant_status as u64) << 16 | (*affliction as u64) << 24 | (*base_replay as u64) << 32 | (*cost_base as u8 as u64) << 40);
    h.u(*enchant_amount as u16 as u64 | (*enchant_aux as u16 as u64) << 16 | (*affliction_amount as u16 as u64) << 32 | (*x_value as u16 as u64) << 48);
    h.u(counter[0] as u16 as u64 | (counter[1] as u16 as u64) << 16 | (*deck_idx as u64) << 32 | (*dupe_of as u64) << 40 | (*dampen_saved as u64) << 48);
    h.i(*dmg_bonus as i64);
    for ms in [mods.as_slice(), star_mods.as_slice()] {
        h.u(ms.len() as u64);
        for m in ms {
            h.u(m.amount as u8 as u64 | (m.relative() as u64) << 8 | (m.reduce_only() as u64) << 9 | (m.expire() as u64) << 16);
        }
    }
}

fn player(h: &mut H, p: &PlayerState) {
    let PlayerState { energy, max_energy, stars, turn_number, phase, hand, draw, discard, exhaust, play, relics, potions, potion_slots, orbs, orb_slots, next_orb_uid, effect_depth, arrows, arrow_seq, known_top } = p;
    for x in [*energy, *max_energy, *stars, *turn_number] {
        h.i(x as i64);
    }
    h.u(*phase as u64 | (*potion_slots as u64) << 8 | (*orb_slots as u64) << 16 | (*next_orb_uid as u64) << 24 | (*effect_depth as u64) << 40 | (*arrow_seq as u64) << 48);
    h.u(*known_top as u64);
    for pile in [hand, draw, discard, exhaust, play] {
        h.bytes(pile.as_slice());
    }
    h.u(relics.len() as u64);
    for r in relics.iter() {
        let Relic { id, counter, flags, aux } = *r;
        h.u(id as u64 | (flags as u64) << 16);
        h.i(counter as i64);
        h.i(aux as i64);
    }
    for po in potions {
        h.u(po.map_or(u64::MAX, |Potion { id }| id as u64));
    }
    h.u(orbs.len() as u64);
    for o in orbs.iter() {
        let Orb { kind, uid, val } = *o;
        h.u(kind as u64 | (uid as u64) << 16);
        h.i(val as i64);
    }
    h.u(arrows.len() as u64);
    for a in arrows.iter() {
        let ArrowSlot { status, impaled, detached, seq } = *a;
        h.u(status as u64 | (impaled as u64) << 8 | (detached as u64) << 16 | (seq as u64) << 32);
    }
}

fn card_play(h: &mut H, p: &CardPlay) {
    let CardPlay { serial, card, target, is_auto, play_index, play_count, result_pile, energy_spent, stars_spent, energy_value } = *p;
    h.u(serial as u64 | (card as u64) << 16 | (target as u64) << 24 | (is_auto as u64) << 32 | (play_index as u64) << 40 | (play_count as u64) << 48 | (result_pile as u64) << 56);
    h.i(energy_spent as i64);
    h.i(stars_spent as i64);
    h.i(energy_value as i64);
}

fn decision(h: &mut H, d: &Decision) {
    let Decision { source, min, max, cands, selected, confirm_required, can_skip, purpose } = d;
    let src = match source {
        DecisionSource::Hand => 1,
        DecisionSource::Pile(p) => 2 | (*p as u64) << 8,
        DecisionSource::Options => 3,
    };
    h.u(src | (*min as u64) << 16 | (*max as u64) << 24 | (*confirm_required as u64) << 32 | (*can_skip as u64) << 33 | (*purpose as u64) << 40);
    h.bytes(cands.as_slice());
    h.bytes(selected.as_slice());
}

fn hist_log(h: &mut H, l: &HistLog, turn_number: i32) {
    let HistLog { entries: _, n: _, total, ethereal_finished, player_hits_taken, generated_by_player, lightning_channeled, sadness_generated_by_player } = l;
    for t in total {
        h.u(*t as u64);
    }
    h.u(*ethereal_finished as u64 | (*player_hits_taken as u64) << 16 | (*generated_by_player as u64) << 32 | (*lightning_channeled as u64) << 48);
    h.u(*sadness_generated_by_player as u64);
    // Only entries from the last player turn on are read (`hist_this_turn`, `hist_any_last_player_turn`): a suffix of the log.
    let mut n = 0u64;
    for e in l.iter_rev().take_while(|e| e.turn as i32 >= turn_number - 1) {
        let HistEntry { kind, side, flags, props, round, turn, actor, other, card, aux, id, val } = *e;
        h.u(kind as u64 | (side as u64) << 8 | (flags as u64) << 16 | (props as u64) << 24 | (round as u64) << 32 | (turn as u64) << 48);
        h.u(actor as u64 | (other as u64) << 8 | (card as u64) << 16 | (aux as u64) << 24 | (id as u64) << 32 | (val as u16 as u64) << 48);
        n += 1;
    }
    h.u(n);
}

fn combat(h: &mut H, cx: &Combat) {
    let Combat {
        character: _,
        ascension: _,
        rng: rs,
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
        listen: _,
        listen_cards: _,
        player: pl,
        cards,
        n_cards,
        hist,
        play_stack,
        potion_ctx,
        decision: dec,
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
        susp: sp,
        draw_pass,
        enemy_cont,
        end_turn_resume,
        missing,
        overflow,
        work: _,
        work_limit: _,
        hook_depth,
        step_turns: _,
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
        hist_log: hl,
        decision_seq: _,
        deck_enchant_inc,
        deck_upgrade,
        deck_len,
        play_serial,
        gold,
        act: _,
        end_turn_requested,
        room_type: _,
        deck_upgradable,
        cur_power_card,
        auto_select,
        held_deaths,
        total_floor: _,
        run,
    } = cx;
    let RngSet { shuffle, combat_card_generation, combat_potion_generation, combat_card_selection, combat_energy_costs, combat_targets, monster_ai, niche, combat_orbs, non_combat_generation } = rs;
    for r in [shuffle, combat_card_generation, combat_potion_generation, combat_card_selection, combat_energy_costs, combat_targets, monster_ai, niche, combat_orbs, non_combat_generation] {
        rng(h, r);
    }
    h.i(*round as i64);
    h.u(*side as u64 | (*in_progress as u64) << 8 | (*is_starting as u64) << 9 | (*pending_loss as u64) << 10 | (*stage as u64) << 16 | (*outcome as u64) << 24);
    for c in creatures {
        creature(h, c);
    }
    h.bytes(allies.as_slice());
    h.bytes(enemies.as_slice());
    h.u(*next_power_uid as u64);
    h.u(removed_powers.len() as u64);
    for r in removed_powers.iter() {
        let RemovedPower { owner, p } = r;
        h.u(*owner as u64);
        power(h, p);
    }
    player(h, pl);
    h.u(*n_cards as u64);
    for c in &cards[..*n_cards as usize] {
        card(h, c);
    }
    let History {
        cards_played_this_turn,
        attacks_played_this_turn,
        skills_played_this_turn,
        cards_exhausted_this_turn,
        cards_finished_this_turn,
        attacks_finished_this_turn,
        skills_finished_this_turn,
        shivs_finished_this_turn,
        melody_started_this_turn,
        finished_cards,
        play_amounts,
    } = hist;
    for x in [cards_played_this_turn, attacks_played_this_turn, skills_played_this_turn, cards_exhausted_this_turn, cards_finished_this_turn, attacks_finished_this_turn, skills_finished_this_turn, shivs_finished_this_turn] {
        h.u(*x as u16 as u64);
    }
    h.u(*melody_started_this_turn as u64);
    for w in finished_cards {
        h.u(*w);
    }
    h.u(play_amounts.len() as u64);
    for e in play_amounts.iter() {
        let PlayAmount { uid, card, amount } = *e;
        h.u(uid as u64 | (card as u64) << 16);
        h.i(amount as i64);
    }
    h.u(play_stack.len() as u64);
    for p in play_stack.iter() {
        let PlayCtx { play, step, count, result, hook_resume } = p;
        card_play(h, play);
        let st = match step {
            PlayStep::Before => 1,
            PlayStep::OnPlay(k) => 2 | (*k as u64) << 8,
            PlayStep::After => 3,
            PlayStep::AfterHooks => 4,
        };
        let CardLocation { pile, pos } = *result;
        h.u(st | (*count as u64) << 16 | (pile as u64) << 24 | (pos as u64) << 32);
        if let Some(s) = h.opt(hook_resume) {
            susp(h, s);
        }
    }
    if let Some(PotionCtx { potion, target, phase }) = h.opt(potion_ctx).copied() {
        h.u(potion as u64 | (target as u64) << 16 | (phase as u64) << 24);
    }
    if let Some(d) = h.opt(dec) {
        decision(h, d);
    }
    let Choice { cards: ch } = choice;
    h.bytes(ch.as_slice());
    for hc in [hook_ctx, hook_after] {
        if let Some((m, k)) = h.opt(hc).copied() {
            me(h, &m);
            h.u(k as u64);
        }
    }
    if let Some((n, b)) = h.opt(draw_resume).copied() {
        h.i(n as i64);
        h.u(b as u64);
    }
    h.u(*drawing_hand as u64 | (*draw_depth as u64) << 8 | (*draw_nosuspend as u64) << 16 | (*hook_shuffle as u64) << 24 | (*strat_possible as u64) << 25 | (*turn_cont as u64) << 32 | (*hook_depth as u64) << 40);
    if let Some(rp) = h.opt(replay) {
        let Replay { s0, action: a, answers, pos, at_prompt, done, capture } = &**rp;
        combat(h, s0);
        action(h, a);
        h.u(answers.len() as u64);
        for ans in answers.iter() {
            h.bytes(ans.as_slice());
        }
        h.u(*pos as u64 | (*at_prompt as u64) << 8 | (*done as u64) << 9);
        if let Some(c) = h.opt(capture) {
            combat(h, c);
        }
    }
    h.u(sp.len() as u64);
    for s in sp.iter() {
        susp(h, s);
    }
    if let Some((c, k)) = h.opt(draw_pass).copied() {
        h.u(c as u64 | (k as u64) << 8);
    }
    if let Some((l, a, b)) = h.opt(enemy_cont) {
        h.bytes(l.as_slice());
        h.u(*a as u64 | (*b as u64) << 8);
    }
    if let Some(m) = h.opt(end_turn_resume).copied() {
        me(h, &m);
    }
    if let Some((k, id)) = h.opt(missing).copied() {
        h.u(k as u64 | (id as u64) << 8);
    }
    h.u(*overflow as u64 | (*player_hooks_active as u64) << 16 | (*escaped as u64) << 24 | (*ran_out_of_time as u64) << 32 | (*cards_escaped as u64) << 40 | (*extra_turn as u64) << 48);
    h.u(*dmg_card as u64 | (*attack_unblocked_hits as u64) << 8 | (*attack_player_hits as u64) << 16 | (*deck_len as u64) << 24 | (*play_serial as u64) << 32 | (*cur_power_card as u64) << 48);
    dmg(h, dmg_result);
    h.u(attack_results.len() as u64);
    for d in attack_results.iter() {
        dmg(h, d);
    }
    h.bytes(attack_hit_sizes.as_slice());
    h.u(autoplay_stack.len() as u64);
    for q in autoplay_stack.iter() {
        let AutoQueue { cards: qc, force_exhaust, sly, plain, owner } = q;
        h.bytes(qc.as_slice());
        h.u(*force_exhaust as u64 | (*sly as u64) << 1 | (*plain as u64) << 2 | (*owner as u8 as u64) << 8);
    }
    hist_log(h, hl, pl.turn_number);
    h.bytes(deck_enchant_inc);
    h.bytes(deck_upgrade);
    h.i(*gold as i64);
    h.u(*end_turn_requested as u64 | (*auto_select as u64) << 1 | (*held_deaths as u64) << 16);
    h.u(*deck_upgradable as u64);
    h.u((*deck_upgradable >> 64) as u64);
    let RunGains { encounter: _, hunt, grimoire, royalties, heist, merc_stole, fat_escaped, spawned, lost, returned } = run;
    h.u(*hunt as u64 | (*grimoire as u64) << 8 | (*merc_stole as u64) << 16 | (*fat_escaped as u64) << 17 | (*royalties as u32 as u64) << 32);
    h.i(*heist as i64);
    for x in [*spawned, *lost, *returned] {
        h.u(x as u64);
        h.u((x >> 64) as u64);
    }
}
