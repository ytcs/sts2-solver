use crate::dec::Dec;
use crate::hooks::*;
use crate::ids;
use crate::engine::{HKind, RunResult};
use crate::listener;
use crate::state::*;
use crate::types::*;

listener!(InfernoPower {
    fn after_player_turn_start(&self, cx: &mut Combat, me: Me) {
        let dmg = cx.my_aux(me);
        cx.damage(&[me.owner], Dec::int(dmg as i64), ValueProp::UNBLOCKABLE.or(ValueProp::UNPOWERED), me.owner, NO);
    }
    fn after_damage_received(&self, cx: &mut Combat, me: Me, target: Cid, unblocked: i32, _props: ValueProp, _dealer: Cid) {
        if target != me.owner || unblocked <= 0 || cx.side != cx.cr(me.owner).side {
            return;
        }
        let amount = cx.my_amount(me);
        let targets = cx.hittable_enemies();
        cx.damage(targets.as_slice(), Dec::int(amount as i64), ValueProp::UNPOWERED, me.owner, NO);
    }
});

listener!(JuggernautPower {
    fn after_block_gained(&self, cx: &mut Combat, me: Me, creature: Cid, amount: Dec) {
        if amount <= Dec::ZERO || creature != me.owner {
            return;
        }
        let hittable = cx.hittable_enemies();
        if hittable.is_empty() {
            return;
        }
        let i = cx.rng.combat_targets.next_int_range(0, hittable.len() as i32) as usize;
        let target = hittable[i];
        let n = cx.my_amount(me);
        cx.damage(&[target], Dec::int(n as i64), ValueProp::UNPOWERED, me.owner, NO);
    }
});

listener!(JugglingPower {
    fn after_applied(&self, cx: &mut Combat, me: Me) {
        let n = cx.hist.attacks_played_this_turn as i32;
        if cx.my_power(me).is_some() {
            if let Some(p) = cx.my_power_mut(me) { p.aux = n; }
        }
    }
    fn before_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if cx.card_def(play.card).ctype != CardType::Attack {
            return;
        }
        let Some(_) = cx.my_power(me) else { return };
        // aux: attacks played this turn (low 16 bits) | card to clone + 1 (high bits)
        let aux = cx.my_power(me).unwrap_or_default().aux;
        let n = (aux & 0xFFFF) + 1;
        let mut card = aux >> 16;
        if n == 3 {
            card = play.card as i32 + 1;
        }
        if let Some(p) = cx.my_power_mut(me) { p.aux = n | card << 16; }
    }
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        let Some(_) = cx.my_power(me) else { return };
        let aux = cx.my_power(me).unwrap_or_default().aux;
        if aux >> 16 != play.card as i32 + 1 {
            return;
        }
        if let Some(p) = cx.my_power_mut(me) { p.aux = aux & 0xFFFF; }
        let amount = cx.my_power(me).unwrap_or_default().amount;
        for _ in 0..amount {
            if let Some(c) = cx.clone_card(play.card) {
                cx.add_generated_card(c, PileType::Hand, CardPilePosition::Bottom);
            }
        }
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if side != cx.cr(me.owner).side {
            return;
        }
        if cx.my_power(me).is_some() {
            if let Some(p) = cx.my_power_mut(me) { p.aux &= !0xFFFF; }
        }
    }
});

fn temp_strength_before_applied(cx: &mut Combat, target: Cid, amount: Dec, applier: Cid, card: CardIdx, sign: i64) {
    cx.apply_power(ids::power::STRENGTH_POWER, target, Dec::int(sign) * amount, applier, card);
}

fn temp_strength_amount_changed(cx: &mut Combat, me: Me, ch: &PowerChange, sign: i64) {
    if ch.power_id != me.id || ch.target != me.owner || ch.amount == cx.my_amount(me) {
        return;
    }
    cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(sign * ch.amount as i64), ch.applier, ch.card);
}

fn temp_strength_turn_end(cx: &mut Combat, me: Me, side: Side, sign: i64) {
    if side != cx.cr(me.owner).side {
        return;
    }
    let amount = cx.my_amount(me);
    cx.remove_power(me.owner, me.idx);
    cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(-sign * amount as i64), me.owner, NO);
}

listener!(ManglePower {
    fn before_applied(&self, cx: &mut Combat, _me: Me, target: Cid, amount: Dec, applier: Cid, card: CardIdx) {
        temp_strength_before_applied(cx, target, amount, applier, card, -1);
    }
    fn after_power_amount_changed(&self, cx: &mut Combat, me: Me, ch: &PowerChange) {
        temp_strength_amount_changed(cx, me, ch, -1);
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        temp_strength_turn_end(cx, me, side, -1);
    }
});

listener!(SetupStrikePower {
    fn before_applied(&self, cx: &mut Combat, _me: Me, target: Cid, amount: Dec, applier: Cid, card: CardIdx) {
        temp_strength_before_applied(cx, target, amount, applier, card, 1);
    }
    fn after_power_amount_changed(&self, cx: &mut Combat, me: Me, ch: &PowerChange) {
        temp_strength_amount_changed(cx, me, ch, 1);
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        temp_strength_turn_end(cx, me, side, 1);
    }
});

listener!(OneTwoPunchPower {
    fn modify_card_play_count(&self, cx: &Combat, me: Me, card: CardIdx, _target: Cid, count: i32) -> i32 {
        if me.owner != PLAYER || cx.card_def(card).ctype != CardType::Attack {
            return count;
        }
        count + 1
    }
    fn after_modifying_card_play_count(&self, cx: &mut Combat, me: Me, _card: CardIdx) {
        cx.decrement_power(me.owner, me.idx);
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if side == cx.cr(me.owner).side {
            cx.remove_power(me.owner, me.idx);
        }
    }
});

listener!(PyrePower {
    fn modify_max_energy(&self, cx: &Combat, me: Me, amount: Dec) -> Dec {
        if me.owner != PLAYER {
            return amount;
        }
        amount + Dec::int(cx.my_amount(me) as i64)
    }
});

listener!(RagePower {
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if me.owner == PLAYER && cx.card_def(play.card).ctype == CardType::Attack {
            let n = cx.my_amount(me);
            cx.gain_block(me.owner, Dec::int(n as i64), ValueProp::UNPOWERED, NO);
        }
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if side == cx.cr(me.owner).side {
            cx.remove_power(me.owner, me.idx);
        }
    }
});

listener!(RupturePower {
    fn before_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if cx.side != cx.cr(me.owner).side {
            return;
        }
        cx.hist.remember_play(me.idx, play.card, 0);
    }
    fn after_damage_received(&self, cx: &mut Combat, me: Me, target: Cid, unblocked: i32, _props: ValueProp, _dealer: Cid) {
        let card = cx.dmg_card;
        if target != me.owner || unblocked <= 0 || cx.side != cx.cr(me.owner).side {
            return;
        }
        let amount = cx.my_amount(me);
        if card != NO {
            if let Some(acc) = cx.hist.play_entry(me.idx, card) {
                *acc += amount;
                return;
            }
        }
        cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(amount as i64), me.owner, NO);
    }
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if let Some(acc) = cx.hist.take_play(me.idx, play.card) {
            cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(acc as i64), me.owner, NO);
        }
    }
});

listener!(StampedePower {
    fn after_auto_post_play_phase_entered(&self, cx: &mut Combat, me: Me) {
        loop {
            let Some(_) = cx.my_power(me) else { return };
            let done = cx.my_power(me).unwrap_or_default().aux;
            if done >= cx.my_power(me).unwrap_or_default().amount {
                if let Some(p) = cx.my_power_mut(me) { p.aux = 0; }
                return;
            }
            if let Some(p) = cx.my_power_mut(me) { p.aux = done + 1; }
            let mut items: crate::util::ArrayVec<CardIdx, 16> = crate::util::ArrayVec::new();
            for &c in cx.player.hand.iter() {
                if cx.card_def(c).ctype == CardType::Attack && cx.card_keywords(c) & kw::UNPLAYABLE == 0 {
                    items.push(c);
                }
            }
            if !items.is_empty() {
                let k = cx.rng.combat_card_selection.next_int_range(0, items.len() as i32) as usize;
                if cx.auto_play(items[k], NO, AutoPlayType::Default, false) == RunResult::Suspended || cx.stage == Stage::AwaitChoice {
                    return;
                }
            }
        }
    }
});

listener!(PlatingPower {
    fn before_side_turn_start(&self, cx: &mut Combat, me: Me, side: Side) {
        if side != Side::Player || me.owner == PLAYER || cx.round > 1 {
            return;
        }
        let n = cx.my_amount(me);
        cx.gain_block(me.owner, Dec::int(n as i64), ValueProp::UNPOWERED, NO);
    }
    fn before_side_turn_end_early(&self, cx: &mut Combat, me: Me, side: Side) {
        if side == cx.cr(me.owner).side {
            let n = cx.my_amount(me);
            cx.gain_block(me.owner, Dec::int(n as i64), ValueProp::UNPOWERED, NO);
        }
    }
    fn after_side_turn_start(&self, cx: &mut Combat, me: Me, side: Side) {
        if side != cx.cr(me.owner).side {
            return;
        }
        let owner_is_player = me.owner == PLAYER;
        if (owner_is_player && cx.player.turn_number == 1) || (!owner_is_player && cx.round == 1) {
            return;
        }
        cx.decrement_power(me.owner, me.idx);
    }
});

listener!(TankPower {
    fn modify_damage_multiplicative(&self, _cx: &Combat, me: Me, q: &DmgQ) -> Dec {
        if q.target != me.owner || !q.props.is_powered() {
            return Dec::ONE;
        }
        Dec::frac(15, 1)
    }
});

listener!(UnmovablePower {
    fn modify_block_multiplicative(&self, cx: &Combat, me: Me, q: &BlockQ) -> Dec {
        if !cx.cr(q.target).is_player || !q.props.has(ValueProp::MOVE) {
            return Dec::ONE;
        }
        if q.card != NO && me.owner != PLAYER {
            return Dec::ONE;
        }
        let serial = cx.play_serial;
        let in_play = q.card != NO;
        let mut seen: crate::util::ArrayVec<u16, 64> = crate::util::ArrayVec::new();
        for e in cx.hist_this_turn_iter() {
            if e.kind == HKind::BlockGained && e.flags & 1 != 0 && ValueProp(e.props).has(ValueProp::MOVE) && !(in_play && e.id == serial) && !seen.contains(e.id) {
                seen.push(e.id);
            }
        }
        if seen.len() as i32 >= cx.my_amount(me) { Dec::ONE } else { Dec::int(2) }
    }
});

fn free_attack_applies(cx: &Combat, me: Me, card: CardIdx) -> bool {
    me.owner == PLAYER && cx.card_def(card).ctype == CardType::Attack && matches!(cx.card_pile_type(card), PileType::Hand | PileType::Play)
}
listener!(FreeAttackPower {
    fn try_modify_energy_cost_in_combat_late(&self, cx: &Combat, me: Me, card: CardIdx, _cost: Dec) -> Option<Dec> {
        if free_attack_applies(cx, me, card) { Some(Dec::ZERO) } else { None }
    }
    fn before_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if free_attack_applies(cx, me, play.card) {
            cx.decrement_power(me.owner, me.idx);
        }
    }
});

listener!(ViciousPower {
    fn after_power_amount_changed(&self, cx: &mut Combat, me: Me, ch: &PowerChange) {
        if ch.amount <= 0 || ch.applier != me.owner || ch.power_id != ids::power::VULNERABLE_POWER {
            return;
        }
        let n = cx.my_amount(me);
        cx.draw_cards(n, false);
    }
});
