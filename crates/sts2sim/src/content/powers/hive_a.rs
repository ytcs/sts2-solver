use crate::dec::Dec;
use crate::hooks::*;
use crate::ids;
use crate::listener;
use crate::state::*;
use crate::types::*;

#[inline]
fn owner_side(cx: &Combat, me: Me, side: Side) -> bool {
    cx.cr(me.owner).side == side
}

listener!(ImbalancedPower {
    fn after_damage_given(&self, cx: &mut Combat, me: Me, dealer: Cid, _target: Cid, _unblocked: i32, _props: ValueProp) {
        if dealer != me.owner || !cx.dmg_result.fully_blocked {
            return;
        }
        if cx.cr(me.owner).monster.id == ids::monster::BOWLBUG_ROCK {
            cx.creatures[me.owner as usize].monster.vars[0] = 1;
        } else {
            cx.stun(me.owner, None, None);
        }
    }
});

listener!(BurrowedPower {
    fn should_clear_block(&self, _cx: &Combat, me: Me, creature: Cid) -> bool {
        creature != me.owner
    }
    fn after_block_broken(&self, cx: &mut Combat, me: Me, target: Cid, _breaker: Cid) {
        if target != me.owner || cx.cr(target).monster.id != ids::monster::TUNNELER {
            return;
        }
        crate::content::monsters::hive_a::tunneler_get_stunned(cx, target);
        cx.remove_power(me.owner, me.idx);
    }
    fn after_removed(&self, cx: &mut Combat, _me: Me, old_owner: Cid) {
        cx.lose_block(old_owner, Dec::int(999_999_999), NO);
    }
});

listener!(HardToKillPower {
    fn modify_hp_lost_before_osty_late(&self, cx: &Combat, me: Me, target: Cid, amount: Dec, _props: ValueProp, _dealer: Cid, _card: CardIdx) -> Dec {
        if target != me.owner || amount.is_zero() {
            return amount;
        }
        amount.min(Dec::int(cx.my_amount(me) as i64))
    }
});

listener!(TenderPower {
    fn after_card_played(&self, cx: &mut Combat, me: Me, _play: &CardPlay) {
        let Some(_) = cx.my_power(me) else { return };
        if let Some(p) = cx.my_power_mut(me) { p.aux += 1; }
        let applier = cx.my_power(me).unwrap_or_default().applier;
        cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(-1), applier, NO);
        cx.apply_power(ids::power::DEXTERITY_POWER, me.owner, Dec::int(-1), applier, NO);
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if !owner_side(cx, me, side) {
            return;
        }
        let Some(_) = cx.my_power(me) else { return };
        let n = cx.my_power(me).unwrap_or_default().aux;
        let applier = cx.my_power(me).unwrap_or_default().applier;
        cx.apply_power(ids::power::STRENGTH_POWER, me.owner, Dec::int(n as i64), applier, NO);
        cx.apply_power(ids::power::DEXTERITY_POWER, me.owner, Dec::int(n as i64), applier, NO);
        cx.set_power_aux(me.owner, me.idx, 0);
    }
});

listener!(CurlUpPower {
    fn after_damage_received(&self, cx: &mut Combat, me: Me, target: Cid, _unblocked: i32, props: ValueProp, _dealer: Cid) {
        if target != me.owner || !props.is_powered() {
            return;
        }
        let card = cx.dmg_card;
        if card == NO {
            return;
        }
        let cur = cx.my_aux(me);
        if cur != 0 && card as i32 != cur - 1 {
            return;
        }
        cx.set_power_aux(me.owner, me.idx, card as i32 + 1);
    }
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        let cur = cx.my_aux(me);
        if cur == 0 || play.card as i32 != cur - 1 {
            return;
        }
        cx.set_power_aux(me.owner, me.idx, 0);
        let amount = cx.my_amount(me);
        cx.gain_block(me.owner, Dec::int(amount as i64), ValueProp::UNPOWERED, NO);
        if cx.cr(me.owner).monster.id == ids::monster::LOUSE_PROGENITOR {
            cx.creatures[me.owner as usize].monster.vars[0] = 1;
        }
        cx.remove_power(me.owner, me.idx);
    }
});

listener!(HatchPower {
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if owner_side(cx, me, side) {
            cx.decrement_power(me.owner, me.idx);
        }
    }
});

listener!(SlumberPower {
    fn after_damage_received(&self, cx: &mut Combat, me: Me, target: Cid, unblocked: i32, _props: ValueProp, _dealer: Cid) {
        if target != me.owner || unblocked == 0 {
            return;
        }
        cx.decrement_power(me.owner, me.idx);
        if cx.my_amount(me) <= 0 {
            crate::content::monsters::hive_a::beetle_wake_up_stun(cx, me.owner);
        }
    }
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if !owner_side(cx, me, side) {
            return;
        }
        cx.decrement_power(me.owner, me.idx);
        if cx.my_amount(me) <= 0 {
            crate::content::monsters::hive_a::beetle_wake_up(cx, me.owner);
        }
    }
});

listener!(FlutterPower {
    fn modify_damage_multiplicative(&self, _cx: &Combat, me: Me, q: &DmgQ) -> Dec {
        if q.target != me.owner || !q.props.is_powered() {
            return Dec::ONE;
        }
        Dec::frac(5, 1)
    }
    fn after_damage_received(&self, cx: &mut Combat, me: Me, target: Cid, unblocked: i32, props: ValueProp, _dealer: Cid) {
        if target != me.owner || unblocked == 0 || !props.is_powered() {
            return;
        }
        cx.decrement_power(me.owner, me.idx);
        if cx.my_amount(me) <= 0 {
            let last = cx.last_logged_move(me.owner);
            let def = crate::content::monster_def(cx.cr(me.owner).monster.id);
            let next = match &def.nodes[last as usize] {
                crate::defs::MonsterNode::Move { follow_up, .. } => *follow_up,
                _ => panic!("StateLog.Last() is a move"),
            };
            cx.stun(me.owner, None, Some(next));
        }
    }
});

listener!(SwipePower {
    // the thief dies: the stolen deck card comes back as a SpecialCardReward (not into the deck)
    fn before_death(&self, cx: &mut Combat, me: Me, creature: Cid) {
        if creature != me.owner {
            return;
        }
        let Some(p) = cx.my_power(me) else { return };
        let d = cx.cards[p.aux as usize].deck_idx;
        if (d as usize) < MAX_DECK {
            cx.run.returned |= 1u128 << d;
        }
    }
});

listener!(EscapeArtistPower {
    fn after_side_turn_end(&self, cx: &mut Combat, me: Me, side: Side) {
        if owner_side(cx, me, side) && cx.my_amount(me) > 1 {
            cx.decrement_power(me.owner, me.idx);
        }
    }
});
