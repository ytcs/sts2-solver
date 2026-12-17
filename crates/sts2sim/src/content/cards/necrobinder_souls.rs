use crate::content::gen_cards::var_name;
use crate::dec::Dec;
use crate::defs::VarKind;
use crate::engine::{Ask, Attack, Targeting};
use crate::hooks::*;
use crate::ids;
use crate::listener;
use crate::state::*;
use crate::types::*;

fn apply_self(cx: &mut Combat, power: u16, amount: i32, p: &CardPlay) {
    cx.apply_power(power, PLAYER, Dec::int(amount as i64), PLAYER, p.card);
}

fn attack(cx: &mut Combat, p: &CardPlay, t: Targeting) -> crate::engine::Results {
    let d = cx.card_var(p.card, VarKind::Damage);
    cx.execute_attack(&Attack::from_card(PLAYER, p.card, d, t))
}

fn block(cx: &mut Combat, p: &CardPlay) {
    let b = cx.card_var(p.card, VarKind::Block);
    cx.gain_block(PLAYER, Dec::int(b as i64), ValueProp::MOVE, p.card);
}

listener!(CaptureSpirit {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let d = cx.card_var(p.card, VarKind::Damage);
        let props = ValueProp::UNBLOCKABLE.or(ValueProp::UNPOWERED).or(ValueProp::MOVE);
        cx.damage(&[p.target], Dec::int(d as i64), props, PLAYER, p.card);
        let n = cx.card_var(p.card, VarKind::Cards);
        cx.add_souls_to_draw_pile(n, false);
        Flow::Done
    }
});

listener!(Reave {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        attack(cx, p, Targeting::Single(p.target));
        let n = cx.card_var(p.card, VarKind::Cards);
        let up = cx.cards[p.card as usize].upgrade > 0;
        cx.add_souls_to_draw_pile(n, up);
        Flow::Done
    }
});

listener!(Severance {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        attack(cx, p, Targeting::Single(p.target));
        let a = cx.new_soul(false);
        let b = cx.new_soul(false);
        let c = cx.new_soul(false);
        if let Some(a) = a {
            cx.add_generated_card(a, PileType::Draw, CardPilePosition::Random);
        }
        if let Some(b) = b {
            cx.add_generated_card(b, PileType::Discard, CardPilePosition::Bottom);
        }
        if let Some(c) = c {
            cx.add_generated_card(c, PileType::Hand, CardPilePosition::Bottom);
        }
        Flow::Done
    }
});

listener!(GraveWarden {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        block(cx, p);
        let n = cx.card_var(p.card, VarKind::Cards);
        cx.add_souls_to_draw_pile(n, false);
        Flow::Done
    }
});

listener!(Seance {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, phase: u8) -> Flow {
        let n = cx.card_var(p.card, VarKind::Cards).max(0) as u8;
        match phase {
            0 => match cx.ask_pile(ids::card::SEANCE, PileType::Draw, n, n, |_, _| true) {
                Ask::Resolved(cards) => {
                    transform_to_souls(cx, cards.as_slice());
                    Flow::Done
                }
                Ask::Pending => Flow::Suspend(1),
            },
            _ => {
                let cards = cx.choice.cards;
                transform_to_souls(cx, cards.as_slice());
                Flow::Done
            }
        }
    }
});

fn transform_to_souls(cx: &mut Combat, cards: &[CardIdx]) {
    for &c in cards {
        cx.transform_cards(&[c], &[Some((ids::card::SOUL, 0))]);
    }
}

listener!(SoulStorm {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let souls = cx.player.exhaust.iter().filter(|&&c| cx.cards[c as usize].id == ids::card::SOUL).count() as i32;
        let d = cx.card_var(p.card, VarKind::CalcBase) + cx.card_var(p.card, VarKind::ExtraDamage) * souls;
        cx.execute_attack(&Attack::from_card(PLAYER, p.card, d, Targeting::Single(p.target)));
        Flow::Done
    }
    fn calculated_damage(&self, cx: &Combat, card: CardIdx, target: Cid) -> Option<crate::dec::Dec> {
        let _ = target;
        let souls = cx.player.exhaust.iter().filter(|&&c| cx.cards[c as usize].id == ids::card::SOUL).count() as i32;
        Some(crate::engine::calc_with(cx, card, souls))
    }
});

listener!(Defile {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        attack(cx, p, Targeting::Single(p.target));
        Flow::Done
    }
});

listener!(Defy {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        block(cx, p);
        let w = cx.card_power_var(p.card, ids::power::WEAK_POWER);
        cx.apply_power(ids::power::WEAK_POWER, p.target, Dec::int(w as i64), PLAYER, p.card);
        Flow::Done
    }
});

listener!(Fear {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let v = cx.card_power_var(p.card, ids::power::VULNERABLE_POWER);
        cx.apply_power(ids::power::VULNERABLE_POWER, p.target, Dec::int(v as i64), PLAYER, p.card);
        Flow::Done
    }
});

listener!(Parse {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let n = cx.card_var(p.card, VarKind::Cards);
        cx.draw_cards(n, false);
        Flow::Done
    }
});

listener!(Veilpiercer {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        attack(cx, p, Targeting::Single(p.target));
        apply_self(cx, ids::power::VEILPIERCER_POWER, 1, p);
        Flow::Done
    }
});

listener!(PullFromBelow {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let hits = cx.card_var(p.card, VarKind::CalcBase) + cx.card_var(p.card, VarKind::CalcExtra) * cx.hist_log.ethereal_finished as i32;
        let d = cx.card_var(p.card, VarKind::Damage);
        cx.execute_attack(&Attack::from_card(PLAYER, p.card, d, Targeting::Single(p.target)).hits(hits));
        Flow::Done
    }
    fn calculated_value(&self, cx: &Combat, card: CardIdx, target: Cid) -> Option<crate::dec::Dec> {
        let _ = target;
        Some(crate::engine::calc_extra_with(cx, card, cx.hist_log.ethereal_finished as i32))
    }
});

listener!(BansheesCry {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        attack(cx, p, Targeting::AllOpponents);
        Flow::Done
    }
    fn after_card_entered_combat(&self, cx: &mut Combat, me: Me, card: CardIdx) {
        if card as u16 != me.idx || cx.cards[card as usize].flags & cflag::IS_CLONE != 0 {
            return;
        }
        let n = cx.hist_log.ethereal_finished as i32;
        let e = cx.card_var(card, VarKind::Energy);
        cx.add_cost_this_combat(card, -n * e, false);
    }
    fn after_card_played(&self, cx: &mut Combat, me: Me, play: &CardPlay) {
        if cx.card_keywords(play.card) & kw::ETHEREAL == 0 {
            return;
        }
        let c = me.idx as CardIdx;
        let e = cx.card_var(c, VarKind::Energy);
        cx.add_cost_this_combat(c, -e, false);
    }
});

listener!(Eidolon {
    fn on_play(&self, cx: &mut Combat, _p: &CardPlay, phase: u8) -> Flow {
        if phase != 0 {
            return Flow::Done;
        }
        let list = cx.player.exhaust;
        let mut todo: crate::util::ArrayVec<CardIdx, MAX_CARDS> = crate::util::ArrayVec::new();
        for &c in list.iter() {
            let k = cx.card_keywords(c);
            if k & kw::ETHEREAL != 0 && k & kw::UNPLAYABLE == 0 {
                todo.push(c);
            }
        }
        if cx.auto_play_list(todo.as_slice()) == crate::engine::RunResult::Suspended {
            return Flow::Suspend(1);
        }
        Flow::Done
    }
});

listener!(EnfeeblingTouch {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, _phase: u8) -> Flow {
        let n = cx.card_named_var(p.card, var_name::STRENGTH_LOSS);
        cx.apply_power(ids::power::ENFEEBLING_TOUCH_POWER, p.target, Dec::int(n as i64), PLAYER, p.card);
        Flow::Done
    }
});

listener!(SculptingStrike {
    fn on_play(&self, cx: &mut Combat, p: &CardPlay, phase: u8) -> Flow {
        match phase {
            0 => {
                attack(cx, p, Targeting::Single(p.target));
                let n = cx.card_var(p.card, VarKind::Cards).max(0) as u8;
                match cx.ask_hand(ids::card::SCULPTING_STRIKE, n, n, |cx, c| cx.card_keywords_local(c) & kw::ETHEREAL == 0) {
                    Ask::Resolved(cards) => {
                        for &c in cards.iter() {
                            cx.apply_keyword(c, kw::ETHEREAL);
                        }
                        Flow::Done
                    }
                    Ask::Pending => Flow::Suspend(1),
                }
            }
            _ => {
                let chosen = cx.choice.cards;
                for &c in chosen.iter() {
                    cx.apply_keyword(c, kw::ETHEREAL);
                }
                Flow::Done
            }
        }
    }
});
