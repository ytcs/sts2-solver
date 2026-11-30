use sts2sim::ids::power::SWIPE_POWER;
use sts2sim::state::{Stage, MAX_POTIONS, PLAYER};
use sts2sim::types::Outcome as Res;
use sts2sim::Combat;

/// Macro price vector. Equal to `search.rs` `terminal` + `spent_cost` for the same fields (time-out included); aborts are priced as losses here.
#[derive(Clone, Copy, Debug)]
pub struct Price {
    pub win: f32,
    pub loss: f32,
    pub hp_bonus: f32,
    pub pot_cost: f32,
    pub stolen_cost: f32,
    pub gold_cost: f32,
    pub maxhp_cost: f32,
    /// Player turns; past it the fight is a loss (stall). 0 = none.
    pub turn_cap: i32,
}

impl Price {
    /// win +1 + 0.5 x HP fraction left, loss/stall -1, no resource costs.
    pub fn linear() -> Price {
        Price { win: 1.0, loss: -1.0, hp_bonus: 0.5, pot_cost: 0.0, stolen_cost: 0.0, gold_cost: 0.0, maxhp_cost: 0.0, turn_cap: 99 }
    }
}

impl Default for Price {
    /// Linear plus the `rl/engine.py` costs (`POT_COST`, `STOLEN_COST`, `GOLD_COST`, `MAXHP_COST`) and `heads.TURN_CAP`.
    fn default() -> Price {
        Price { pot_cost: 0.06, stolen_cost: 0.1, gold_cost: 0.0005, maxhp_cost: 0.008, ..Price::linear() }
    }
}

/// The fight-start run state the end costs compare against.
#[derive(Clone, Copy, Debug)]
pub struct Root {
    pub pots: [u16; MAX_POTIONS],
    pub gold: i32,
    pub max_hp: i32,
}

fn pot_ids(cx: &Combat) -> [u16; MAX_POTIONS] {
    let mut o = [u16::MAX; MAX_POTIONS];
    for (k, p) in cx.player.potions.iter().enumerate() {
        if let Some(p) = p {
            o[k] = p.id;
        }
    }
    o
}

impl Root {
    pub fn of(cx: &Combat) -> Root {
        Root { pots: pot_ids(cx), gold: cx.gold, max_hp: cx.cr(PLAYER).max_hp }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum End {
    Win,
    /// Death, defeat, loop (`ov::LOOP`), turn cap, or a repeated state on the line (stall).
    Loss,
    /// The game's time-out (`ran_out_of_time`, Battleworn Dummy): survived, no reward; priced as a win without `win`.
    Timeout,
    /// Sim error (missing content, capacity overflow) or the solver's depth cap: priced as a loss so no line steers into it.
    Abort,
}

/// A finished line's outcome vector.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Outcome {
    pub end: End,
    pub hp: i32,
    pub max_hp: i32,
    pub turns: i32,
    /// Root potions no longer in their slot (used or discarded).
    pub pots_gone: u8,
    /// Cards a living monster holds (Swipe) plus cards escaped with.
    pub cards_held: i32,
    pub gold_lost: i32,
    pub max_hp_lost: i32,
}

impl Outcome {
    pub fn of(cx: &Combat, root: &Root, end: End) -> Outcome {
        let now = pot_ids(cx);
        let me = cx.cr(PLAYER);
        Outcome {
            end,
            hp: me.hp,
            max_hp: me.max_hp,
            turns: cx.player.turn_number,
            pots_gone: (0..MAX_POTIONS).filter(|&k| root.pots[k] != u16::MAX && now[k] != root.pots[k]).count() as u8,
            cards_held: cx.creatures.iter().skip(1).filter(|m| !m.is_dead()).map(|m| m.power_amount(SWIPE_POWER)).sum::<i32>() + cx.cards_escaped as i32,
            gold_lost: (root.gold - cx.gold).max(0),
            max_hp_lost: (root.max_hp - me.max_hp).max(0),
        }
    }

    /// Same f32 expression order as `search.rs` (`terminal` value, then `spent_cost` terms subtracted).
    pub fn price(&self, p: &Price) -> f32 {
        let base = match self.end {
            End::Win => p.win + p.hp_bonus * (self.hp as f32 / self.max_hp.max(1) as f32),
            End::Timeout => p.hp_bonus * (self.hp as f32 / self.max_hp.max(1) as f32),
            End::Loss | End::Abort => p.loss,
        };
        let mut c = 0.0;
        if p.pot_cost != 0.0 {
            c += p.pot_cost * self.pots_gone as f32;
        }
        if p.stolen_cost != 0.0 {
            c += p.stolen_cost * self.cards_held as f32;
        }
        if p.gold_cost != 0.0 {
            c += p.gold_cost * self.gold_lost as f32;
        }
        if p.maxhp_cost != 0.0 {
            c += p.maxhp_cost * self.max_hp_lost as f32;
        }
        base - c
    }
}

/// The fight's end, if `cx` is terminal under `p`.
pub fn end_of(cx: &Combat, p: &Price) -> Option<End> {
    if cx.missing.is_some() {
        Some(End::Abort)
    } else if crate::looped(cx) {
        Some(End::Loss)
    } else if cx.overflow != 0 {
        Some(End::Abort)
    } else if cx.stage == Stage::Over {
        Some(match (cx.outcome == Res::Victory, cx.ran_out_of_time) {
            (true, false) => End::Win,
            (true, true) => End::Timeout,
            _ => End::Loss,
        })
    } else if p.turn_cap > 0 && cx.player.turn_number > p.turn_cap {
        Some(End::Loss)
    } else {
        None
    }
}
