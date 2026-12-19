use crate::dec::Dec;
use crate::engine::{Attack, RunResult};
use crate::hooks::*;
use crate::ids;
use crate::listener;
use crate::state::*;
use crate::types::*;

fn aux(cx: &Combat, me: &Me) -> i32 {
    cx.my_aux(me)
}
fn amount(cx: &Combat, me: &Me) -> i32 {
    cx.my_amount(me)
}

fn add_to_hand(cx: &mut Combat, id: u16, upgrade: u8) {
    if let Some(c) = cx.new_card(id, 0) {
        if upgrade != 0 {
            cx.upgrade_in_combat(c);
        }
        cx.add_generated_card_by(c, PileType::Hand, CardPilePosition::Bottom, true);
    }
}

listener!(AllIsWellPower {
    fn after_card_generated_for_combat(&self, cx: &mut Combat, me: Me, card: CardIdx, added_by_player: bool) {
        if !added_by_player || me.owner != PLAYER || cx.cards[card as usize].id != ids::card::SADNESS {
            return;
        }
        let a = amount(cx, &me);
        cx.gain_block(me.owner, Dec::int(a as i64), ValueProp::UNPOWERED, NO);
    }
});

listener!(CompostPower {
    fn after_death(&self, cx: &mut Combat, me: Me, creature: Cid, _was_removal_prevented: bool) {
        if cx.cr(creature).side == cx.cr(me.owner).side {
            return;
        }
        if !cx.cr(PLAYER).is_dead() {
            let a = amount(cx, &me);
            cx.gain_energy(a);
        }
    }
});

listener!(EcstasyPower {
    fn after_player_turn_start(&self, cx: &mut Combat, me: Me) {
        if me.owner != PLAYER {
            return;
        }
        let mut list: crate::util::ArrayVec<CardIdx, MAX_HAND> = crate::util::ArrayVec::new();
        for &c in cx.player.hand.iter() {
            if cx.cards[c as usize].id == ids::card::SADNESS {
                list.push(c);
            }
        }
        if list.is_empty() {
            return;
        }
        cx.stable_shuffle_selection(list.as_mut_slice());
        let n = (amount(cx, &me).max(0) as usize).min(list.len());
        let repl = [Some((ids::card::JOY, 0u8)); MAX_HAND];
        cx.transform_cards(&list.as_slice()[..n], &repl[..n]);
    }
});

// aux = `DynamicVars.Cards` (Sadness per hand draw: one per Ennui play).
listener!(EnnuiPower {
    fn before_hand_draw(&self, cx: &mut Combat, me: Me) {
        if me.owner != PLAYER {
            return;
        }
        for _ in 0..aux(cx, &me) {
            add_to_hand(cx, ids::card::SADNESS, 0);
        }
    }
    fn modify_hand_draw(&self, cx: &Combat, me: Me, count: Dec) -> Dec {
        if me.owner != PLAYER {
            return count;
        }
        count + Dec::int(amount(cx, &me) as i64)
    }
});

listener!(HiddenRootsPower {
    fn after_side_turn_start(&self, cx: &mut Combat, me: Me, side: Side) {
        if cx.cr(me.owner).side != side {
            return;
        }
        let a = amount(cx, &me);
        cx.apply_power(ids::power::STRETCH_POWER, me.owner, Dec::int(a as i64), me.owner, NO);
    }
});

listener!(MythicFormPower {
    fn before_hand_draw(&self, cx: &mut Combat, me: Me) {
        if me.owner != PLAYER {
            return;
        }
        let mut i = 0;
        while i < amount(cx, &me) {
            let id = cx.random_tarot();
            add_to_hand(cx, id, 0);
            i += 1;
        }
    }
});

const SHOW_OFF_CMD: i32 = 1 << 16;

// aux = (show_off_card + 1) | ((shot_source + 1) << 8) | SHOW_OFF_CMD.
listener!(ShowOffPower {
    fn after_arrow_shot(&self, cx: &mut Combat, me: Me, arrow: u8, source: CardIdx) {
        if me.owner != PLAYER || arrow == NO || source == NO {
            return;
        }
        let x = aux(cx, &me);
        if (x >> 8) & 0xFF != 0 {
            return;
        }
        cx.set_power_aux(me.owner, me.idx, x | (((source as i32) + 1) << 8));
    }
    fn before_attack(&self, cx: &mut Combat, me: Me, attack: &Attack) {
        if attack.dealer != me.owner {
            return;
        }
        let x = aux(cx, &me);
        let shot_src = (x >> 8) & 0xFF;
        if shot_src == 0 || x & SHOW_OFF_CMD != 0 {
            return;
        }
        if attack.card == NO || attack.card as i32 + 1 != shot_src {
            return;
        }
        cx.set_power_aux(me.owner, me.idx, x | SHOW_OFF_CMD);
    }
    fn after_death(&self, cx: &mut Combat, me: Me, creature: Cid, was_removal_prevented: bool) {
        let x = aux(cx, &me);
        let shot_src = (x >> 8) & 0xFF;
        if x & SHOW_OFF_CMD == 0 || shot_src == 0 || cx.dmg_card == NO || cx.dmg_card as i32 + 1 != shot_src {
            return;
        }
        if cx.cr(creature).side == cx.cr(me.owner).side || was_removal_prevented {
            return;
        }
        if cx.has_power(creature, ids::power::ILLUSION_POWER) {
            return;
        }
        let counts = cx.cr(creature).powers.iter().all(|p| {
            p.id == ids::power::MINION_POWER || {
                let pme = Me { kind: Kind::Power, owner: creature, idx: p.uid, id: p.id, amount: p.amount };
                crate::content::listener(&pme).should_owner_death_trigger_fatal(cx, pme)
            }
        });
        if !counts {
            return;
        }
        let card = x & 0xFF;
        cx.set_power_aux(me.owner, me.idx, card);
        if card > 0 {
            let a = amount(cx, &me);
            let k = &mut cx.cards[(card - 1) as usize];
            k.counter[0] = k.counter[0].saturating_add(a.clamp(i16::MIN as i32, i16::MAX as i32) as i16);
        }
        cx.remove_power(me.owner, me.idx);
    }
    fn after_attack(&self, cx: &mut Combat, me: Me, attack: &Attack) {
        let x = aux(cx, &me);
        let shot_src = (x >> 8) & 0xFF;
        if x & SHOW_OFF_CMD != 0 && attack.dealer == me.owner && attack.card != NO && attack.card as i32 + 1 == shot_src {
            cx.remove_power(me.owner, me.idx);
        }
    }
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        let x = aux(cx, &me);
        let shot_src = (x >> 8) & 0xFF;
        if shot_src != 0 && play.card as i32 + 1 == shot_src {
            cx.remove_power(me.owner, me.idx);
        }
    }
});

// aux = autoplays already done in this post-play phase: an autoplay that stops for a choice re-enters the hook
// (`run_post_play_hooks` resumes at this listener) once the play finished.
listener!(SimpletonPower {
    fn after_auto_post_play_phase_entered(&self, cx: &mut Combat, me: Me) {
        if me.owner != PLAYER {
            return;
        }
        let mut i = aux(cx, &me);
        while i < amount(cx, &me) {
            i += 1;
            let mut best = i32::MAX;
            for &c in cx.player.hand.iter() {
                if cx.card_keywords(c) & kw::UNPLAYABLE != 0 {
                    continue;
                }
                let k = if cx.card_def(c).x_cost { 999_999_999 } else { cx.card_cost_resolved(c) };
                best = best.min(k);
            }
            if best == i32::MAX {
                continue;
            }
            let mut group: crate::util::ArrayVec<CardIdx, MAX_HAND> = crate::util::ArrayVec::new();
            for &c in cx.player.hand.iter() {
                if cx.card_keywords(c) & kw::UNPLAYABLE != 0 {
                    continue;
                }
                let k = if cx.card_def(c).x_cost { 999_999_999 } else { cx.card_cost_resolved(c) };
                if k == best {
                    group.push(c);
                }
            }
            let Some(c) = cx.select_item(group.as_slice()) else { continue };
            if cx.auto_play(c, NO, AutoPlayType::Default, false) == RunResult::Suspended {
                cx.set_power_aux(me.owner, me.idx, i);
                return;
            }
        }
        cx.set_power_aux(me.owner, me.idx, 0);
    }
});
