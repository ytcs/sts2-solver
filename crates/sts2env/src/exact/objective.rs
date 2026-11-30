use sts2sim::content::{gen_relics as g, relic_listener};
use sts2sim::ids::{card, encounter, power::SWIPE_POWER, relic};
use sts2sim::state::{Stage, MAX_DECK, MAX_POTIONS, PLAYER};
use sts2sim::types::Outcome as Res;
use sts2sim::{Action, Combat};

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

/// The run state the end vector is measured against: the fight's first state, after the combat-start hooks
/// (potions Petrified Toad / Delicate Frond procure are root potions).
#[derive(Clone, Copy, Debug)]
pub struct Root {
    pub pots: [u16; MAX_POTIONS],
    pub gold: i32,
    pub max_hp: i32,
    pub upgrades: i32,
    pub growth: i32,
    pub enchant_inc: i32,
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

/// Deck sums: `deck_upgrade`, permanent growth (`counter[0]` of Genetic Algorithm / The Scythe / Show Off), `deck_enchant_inc`.
/// Deck card `i` is `cx.cards[i]` (created first; a transform makes a new card and leaves the deck card in place).
fn deck_sums(cx: &Combat) -> (i32, i32, i32) {
    let n = (cx.deck_len as usize).min(MAX_DECK);
    let mut s = (0, 0, 0);
    for i in 0..n {
        s.0 += cx.deck_upgrade[i] as i32;
        if matches!(cx.cards[i].id, card::GENETIC_ALGORITHM | card::THE_SCYTHE | card::SHOW_OFF) {
            s.1 += cx.cards[i].counter[0] as i32;
        }
        s.2 += cx.deck_enchant_inc[i] as i32;
    }
    s
}

impl Root {
    pub fn of(cx: &Combat) -> Root {
        let (upgrades, growth, enchant_inc) = deck_sums(cx);
        Root { pots: pot_ids(cx), gold: cx.gold, max_hp: cx.cr(PLAYER).max_hp, upgrades, growth, enchant_inc }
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

/// A finished line's outcome vector (`plan.md` stage 1 step 6). Deltas are end minus `Root`, signed.
#[derive(Clone, Copy, PartialEq, Debug)]
pub struct Outcome {
    pub end: End,
    pub hp: i32,
    pub max_hp: i32,
    pub turns: i32,
    pub max_hp_delta: i32,
    /// Gold held (Thievery losses included; returned Heist gold is the `heist` reward).
    pub gold_delta: i32,
    /// Slot masks: root slots holding a potion, and those still holding it.
    pub pots_root: u16,
    pub pots_kept: u16,
    /// Potion id per slot at the end (`u16::MAX` = empty); a filled slot outside `pots_kept` is a potion gained.
    pub pots_end: [u16; MAX_POTIONS],
    /// Cards a living monster holds (Swipe) plus cards escaped with.
    pub cards_held: i32,
    /// Deck indices of those cards.
    pub lost: u128,
    pub upgrades: i32,
    pub growth: i32,
    pub enchant_inc: i32,
    /// Extra rewards, zero unless `Win` (death ends the run; the Dummy event drops them on a time-out): The Hunt card
    /// rewards, Forbidden Grimoire removals, Royalties gold, Heist returned gold.
    pub hunt: u8,
    pub grimoire: u8,
    pub royalties: i32,
    pub heist: i32,
    /// Lava Lamp upgrades this fight's card rewards (owned, no unblocked non-Unblockable damage taken; win only).
    pub lava_lamp: bool,
    /// Battleworn Dummy version killed (1-3; win only): V1 a potion, V2 two upgrades, V3 a relic.
    pub dummy: u8,
    /// Monster-room gold reward share (`CombatRoom.GoldProportion`; win only, else 0; the game reads it in monster rooms only).
    pub gold_share: f32,
    /// Hash of the relic state the next fight starts from: each relic's saved properties (`meta_props`, the game's
    /// `[SavedProperty]`; every other slot is combat-local), counters the game reads modulo N reduced. Lizard Tail, Wuppy
    /// and Lava Lamp (reset on room entry) are their own axes. No direction: equal or incomparable.
    pub relics: u64,
    pub lizard_used: bool,
    /// Wuppy's HP carried to the next fight (relic `CurrentHp`), 0 without.
    pub pet_hp: i32,
}

impl Default for Outcome {
    fn default() -> Outcome {
        Outcome {
            end: End::Loss,
            hp: 0,
            max_hp: 0,
            turns: 0,
            max_hp_delta: 0,
            gold_delta: 0,
            pots_root: 0,
            pots_kept: 0,
            pots_end: [u16::MAX; MAX_POTIONS],
            cards_held: 0,
            lost: 0,
            upgrades: 0,
            growth: 0,
            enchant_inc: 0,
            hunt: 0,
            grimoire: 0,
            royalties: 0,
            heist: 0,
            lava_lamp: false,
            dummy: 0,
            gold_share: 0.0,
            relics: 0,
            lizard_used: false,
            pet_hp: 0,
        }
    }
}

fn mix(h: u64, x: u64) -> u64 {
    (h ^ x).wrapping_mul(0x100000001b3).rotate_left(29)
}

impl Outcome {
    pub fn of(cx: &Combat, root: &Root, end: End) -> Outcome {
        let now = pot_ids(cx);
        let me = cx.cr(PLAYER);
        let (upgrades, growth, enchant_inc) = deck_sums(cx);
        let win = end == End::Win;
        let mut lost = cx.run.lost;
        let mut held = 0;
        for m in cx.creatures.iter().skip(1).filter(|m| !m.is_dead()) {
            held += m.power_amount(SWIPE_POWER);
            for p in m.powers.iter().filter(|p| p.id == SWIPE_POWER) {
                let d = cx.cards[p.aux as usize].deck_idx;
                if (d as usize) < MAX_DECK {
                    lost |= 1u128 << d;
                }
            }
        }
        let mut o = Outcome {
            end,
            hp: me.hp,
            max_hp: me.max_hp,
            turns: cx.player.turn_number,
            max_hp_delta: me.max_hp - root.max_hp,
            gold_delta: cx.gold - root.gold,
            pots_root: (0..MAX_POTIONS).filter(|&k| root.pots[k] != u16::MAX).fold(0, |m, k| m | 1 << k),
            pots_kept: (0..MAX_POTIONS).filter(|&k| root.pots[k] != u16::MAX && now[k] == root.pots[k]).fold(0, |m, k| m | 1 << k),
            pots_end: now,
            cards_held: held + cx.cards_escaped as i32,
            lost,
            upgrades: upgrades - root.upgrades,
            growth: growth - root.growth,
            enchant_inc: enchant_inc - root.enchant_inc,
            ..Outcome::default()
        };
        if win {
            let r = &cx.run;
            (o.hunt, o.grimoire, o.royalties, o.heist) = (r.hunt, r.grimoire, r.royalties, r.heist);
            o.gold_share = cx.gold_share();
            o.dummy = match r.encounter {
                encounter::BATTLEWORN_DUMMY_EVENT_V1_ENCOUNTER => 1,
                encounter::BATTLEWORN_DUMMY_EVENT_V2_ENCOUNTER => 2,
                encounter::BATTLEWORN_DUMMY_EVENT_V3_ENCOUNTER => 3,
                _ => 0,
            };
        }
        let mut h = 0xcbf29ce484222325u64;
        for r in cx.player.relics.iter() {
            match r.id {
                relic::LIZARD_TAIL => o.lizard_used |= r.flag(0),
                relic::WUPPY => o.pet_hp = r.counter,
                relic::LAVA_LAMP => o.lava_lamp = win && !r.flag(0),
                _ => {
                    // the game reads these saved counters only modulo N
                    let n = match r.id {
                        relic::NUNCHAKU => g::nunchaku::CARDS,
                        relic::IRON_CLUB => g::iron_club::CARDS,
                        relic::BOOK_OF_FIVE_RINGS => g::book_of_five_rings::CARDS,
                        _ => 0,
                    };
                    for d in relic_listener(r.id).meta_props().iter().filter(|d| d.lit.is_empty()) {
                        let v = r.get(d.slot);
                        h = mix(mix(h, r.id as u64), if n > 0 { v.rem_euclid(n) } else { v } as u32 as u64);
                    }
                }
            }
        }
        o.relics = h;
        o
    }

    /// Root potions no longer in their slot (used or discarded).
    pub fn pots_gone(&self) -> u32 {
        (self.pots_root & !self.pots_kept).count_ones()
    }

    /// Same f32 expression order as `search.rs` (`terminal` value, then `spent_cost` terms subtracted); costs clip gains to 0.
    pub fn price(&self, p: &Price) -> f32 {
        let base = match self.end {
            End::Win => p.win + p.hp_bonus * (self.hp as f32 / self.max_hp.max(1) as f32),
            End::Timeout => p.hp_bonus * (self.hp as f32 / self.max_hp.max(1) as f32),
            End::Loss | End::Abort => p.loss,
        };
        let mut c = 0.0;
        if p.pot_cost != 0.0 {
            c += p.pot_cost * self.pots_gone() as f32;
        }
        if p.stolen_cost != 0.0 {
            c += p.stolen_cost * self.cards_held as f32;
        }
        if p.gold_cost != 0.0 {
            c += p.gold_cost * (-self.gold_delta).max(0) as f32;
        }
        if p.maxhp_cost != 0.0 {
            c += p.maxhp_cost * (-self.max_hp_delta).max(0) as f32;
        }
        base - c
    }

    /// Weakly better on every axis (more HP, HP fraction (the default price reads it, so max over the set is its max), max HP, gold, root potions kept, potions gained as a multiset of ids,
    /// upgrades, growth, rewards, gold share, pet HP; a subset of cards lost; Lizard Tail unused), equal relic state,
    /// the same end. Death / defeat / abort is below every survived end and never above anything; Win and Timeout are incomparable.
    pub fn weakly_above(&self, o: &Outcome) -> bool {
        self.above(o, true)
    }

    /// `weakly_above` with the relic state ignored.
    pub fn weakly_above_no_relics(&self, o: &Outcome) -> bool {
        self.above(o, false)
    }

    fn above(&self, o: &Outcome, relics: bool) -> bool {
        if self.dead() {
            return false;
        }
        if o.dead() {
            return true;
        }
        self.end == o.end
            && (!relics || self.relics == o.relics)
            && self.hp >= o.hp
            && self.hp as i64 * o.max_hp as i64 >= o.hp as i64 * self.max_hp as i64
            && self.max_hp_delta >= o.max_hp_delta
            && self.gold_delta >= o.gold_delta
            && self.pots_kept & o.pots_kept == o.pots_kept
            && self.gained_covers(o)
            && self.lost & o.lost == self.lost
            && self.cards_held <= o.cards_held
            && self.upgrades >= o.upgrades
            && self.growth >= o.growth
            && self.enchant_inc >= o.enchant_inc
            && self.hunt >= o.hunt
            && self.grimoire >= o.grimoire
            && self.royalties >= o.royalties
            && self.heist >= o.heist
            && self.lava_lamp >= o.lava_lamp
            && self.dummy >= o.dummy
            && self.gold_share >= o.gold_share
            && (o.lizard_used || !self.lizard_used)
            && self.pet_hp >= o.pet_hp
    }

    fn gained(&self) -> [u16; MAX_POTIONS] {
        let mut g = [u16::MAX; MAX_POTIONS];
        for k in 0..MAX_POTIONS {
            if self.pots_kept & 1 << k == 0 {
                g[k] = self.pots_end[k];
            }
        }
        g.sort_unstable();
        g
    }

    /// Every potion `o` gained, `self` gained too (multiset of ids).
    fn gained_covers(&self, o: &Outcome) -> bool {
        let (a, b) = (self.gained(), o.gained());
        let (mut i, mut j) = (0, 0);
        while j < MAX_POTIONS && b[j] != u16::MAX {
            while i < MAX_POTIONS && a[i] < b[j] {
                i += 1;
            }
            if i == MAX_POTIONS || a[i] != b[j] {
                return false;
            }
            i += 1;
            j += 1;
        }
        true
    }

    /// Pareto dominance: weakly above on every axis and not the reverse. `turns` is not an axis.
    pub fn dominates(&self, o: &Outcome) -> bool {
        self.weakly_above(o) && !o.weakly_above(self)
    }

    /// Death / defeat / abort.
    pub fn dead(&self) -> bool {
        matches!(self.end, End::Loss | End::Abort)
    }
}

/// A terminal end vector with the line reaching it from the root and the finder steps spent when it was found.
#[derive(Clone, Debug)]
pub struct Point {
    pub out: Outcome,
    pub line: Vec<Action>,
    pub steps: u64,
}

// Past it, points off the relic-blind frontier (relic-state variants) are evicted, lowest price first.
const MAX_FRONT: usize = 2048;

/// Non-dominated end vectors (plan stage 1 step 6) under weak dominance: a point weakly below a member is not added (equal
/// vectors keep the first). Losses are mutually incomparable, so one dead point stands for them, only while nothing survived.
#[derive(Clone, Debug, Default)]
pub struct Front {
    pub pts: Vec<Point>,
    /// Relic-state variants dropped by the cap; the relic-blind frontier is never capped.
    pub evicted: u64,
    // Size that triggers the next compaction (0: `MAX_FRONT`); grows when the relic-blind frontier alone fills the cap.
    limit: usize,
}

impl Front {
    pub fn insert(&mut self, out: &Outcome, line: &[Action], steps: u64, p: &Price) -> bool {
        if out.dead() {
            if !self.pts.is_empty() {
                return false;
            }
        } else if self.pts.iter().any(|q| q.out.weakly_above(out)) {
            return false;
        }
        self.pts.retain(|q| !out.weakly_above(&q.out));
        self.pts.push(Point { out: *out, line: line.to_vec(), steps });
        if self.pts.len() > self.limit.max(MAX_FRONT) {
            self.compact(p);
        }
        true
    }

    pub fn merge(&mut self, o: &Front, p: &Price) {
        for q in &o.pts {
            self.insert(&q.out, &q.line, q.steps, p);
        }
        self.evicted += o.evicted;
    }

    /// Some member weakly above `o` (`relics` false: the relic state ignored).
    pub fn covers(&self, o: &Outcome, relics: bool) -> bool {
        self.pts.iter().any(|q| if relics { q.out.weakly_above(o) } else { q.out.weakly_above_no_relics(o) })
    }

    /// Indices of the relic-blind frontier (equal vectors once, the first).
    pub fn no_relic_front(&self) -> Vec<usize> {
        let v = &self.pts;
        (0..v.len())
            .filter(|&i| !(0..v.len()).any(|j| j != i && v[j].out.weakly_above_no_relics(&v[i].out) && (j < i || !v[i].out.weakly_above_no_relics(&v[j].out))))
            .collect()
    }

    fn compact(&mut self, p: &Price) {
        let keep = self.no_relic_front();
        let mut off: Vec<usize> = (0..self.pts.len()).filter(|i| keep.binary_search(i).is_err()).collect();
        off.sort_by(|&a, &b| self.pts[a].out.price(p).total_cmp(&self.pts[b].out.price(p)));
        let n = self.pts.len().saturating_sub(MAX_FRONT * 3 / 4).min(off.len());
        let mut drop = vec![false; self.pts.len()];
        off[..n].iter().for_each(|&i| drop[i] = true);
        let mut k = 0;
        self.pts.retain(|_| {
            k += 1;
            !drop[k - 1]
        });
        self.evicted += n as u64;
        self.limit = 2 * self.pts.len();
    }

    pub fn best(&self, p: &Price) -> Option<&Point> {
        self.pts.iter().max_by(|a, b| a.out.price(p).total_cmp(&b.out.price(p)))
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
