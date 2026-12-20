use std::collections::{HashMap, HashSet};

use serde_json::Value;

use crate::content;
use crate::env::{EpisodeDetails, OUTCOME_TIMEOUT, OUTCOME_WIN, SETUP_RELICS};
use crate::ids::{card as cid, enchantment as ench, potion as pot, relic as rel};
use crate::state::RngSet;
use crate::scenario::{DeckCard, DeckExtra, RelicInit, Scenario, ScenarioExtras};
use crate::state::{MAX_DECK, MAX_POTIONS, MAX_RELICS};
use crate::types::{kw, tag, CardType};

#[inline]
const fn e1(id: u16) -> u8 {
    (id + 1) as u8
}

use super::data::*;
use super::map::{next_f32, next_range_i32, next_usize, splitmix64, ActMap, MAP_COLS, MAX_MAP_ROWS};
use super::relics::{ancient_offers, choose_ancient, is_tradable_relic, AncientCtx, RelicGrabBag, NEOW_BONES_POOL};

pub const MAX_OPTIONS: usize = 32;
pub const MICRO_GLOB_DIM: usize = 10;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum CombatKind {
    Hallway = 0,
    Elite = 1,
    Boss = 2,
    Event = 3,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Stage {
    Decision,
    Combat,
    Done,
}

#[derive(Clone, Copy, Debug)]
pub struct MacroCard {
    pub cid: u16,
    pub upgrade: u8,
    pub enchant: u8,
    pub enchant_amt: i16,
    pub growth: i16,
    pub props: [i16; 2],
}

impl MacroCard {
    pub fn new(id: u16) -> MacroCard {
        MacroCard { cid: id, upgrade: 0, enchant: 0, enchant_amt: 0, growth: 0, props: [0, 0] }
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum RestTag {
    Lift,
    Dig,
    Kindle,
    Hatch,
    Evolve,
    Cook,
    Clone,
    Restore,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum DeckPickMode {
    Upgrade,
    Remove,
    RemoveBasic(Option<u16>),
    Transform,
    TransformUpgrade,
    TransformTo(u16, bool),
    Duplicate,
    Enchant(u8, i16, Option<CardType>),
    PaelsTooth,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ReturnTarget {
    Map,
    Rest,
    Shop,
    Queue,
}

#[derive(Clone, Copy, Debug)]
pub struct CardRewardSpec {
    pub source: u8,
    pub count: u8,
    pub forced_rarity: Option<u8>,
    pub foreign_char: Option<u8>,
    pub colorless: bool,
    pub upgrade: bool,
    pub cost0: bool,
    pub forced_ctype: Option<CardType>,
}

#[derive(Clone, Copy, Debug)]
pub enum OptPayload {
    Skip,
    Map { row: u8, col: u8, winged: bool },
    RewardCard { cid: u16, upgrade: u8, enchant: u8, enchant_amt: i16 },
    RewardReroll,
    RewardSacrifice,
    ShopCard { slot: u8, cid: u16, upgrade: u8, enchant: u8, enchant_amt: i16, price: i32 },
    ShopRelic { slot: u8, rid: u16, price: i32 },
    ShopPotion { slot: u8, pid: u16, price: i32 },
    ShopRemove { price: i32 },
    FakeShopRelic { slot: u8, rid: u16, price: i32 },
    FakeShopFight,
    AncientRelic { rid: u16 },
    RestHeal,
    RestSmith,
    RestSpecial(RestTag),
    DeckPick { deck_idx: u16 },
    PotionSwap { slot: u8, new_pid: u16 },
    EventOpt { opt_idx: u16 },
}

#[derive(Clone, Copy, Debug)]
pub struct MacroOption {
    pub kind: u8,
    /// 1-based IDs matching `MacroNet` (`0` = none)
    pub card_id: u16,
    pub upgrade: u8,
    pub enchant_id: u8,
    pub relic_id: u16,
    pub potion_id: u16,
    pub event_id: u16,
    pub price: i32,
    pub nums: [f32; 6],
    pub payload: OptPayload,
}

impl MacroOption {
    pub fn skip() -> MacroOption {
        MacroOption {
            kind: OPT_SKIP, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0,
            potion_id: 0, event_id: 0, price: 0, nums: [0.0; 6], payload: OptPayload::Skip,
        }
    }
}

#[derive(Clone, Debug)]
pub struct PendingCombat {
    pub kind: CombatKind,
    pub encounter: u16,
    pub seed: u64,
    pub hp_start: i32,
    pub fur_coat: bool,
    pub grant_rewards: bool,
}

#[derive(Clone, Debug)]
pub enum QueueItem {
    CardReward {
        source: u8,
        count: u8,
        forced_rarity: Option<u8>,
        foreign_char: Option<u8>,
        colorless: bool,
        upgrade: bool,
        cost0: bool,
        forced_ctype: Option<CardType>,
    },
    RelicReward { rid: Option<u16> },
    PotionReward { pid: Option<u16> },
    DeckPick { mode: DeckPickMode, count: u8, cost: i32, ret: ReturnTarget },
    ReturnToShop,
    AdvanceAct(u8),
}

#[derive(Clone, Debug)]
pub struct ShopItem {
    pub stocked: bool,
    pub id: u16,
    pub upgrade: u8,
    pub enchant: u8,
    pub enchant_amt: i16,
    /// Base price after jitter/sale/colorless factor, BEFORE `shop_mult()` so MembershipCard discounts remaining stock live.
    pub base_price: f32,
}

#[derive(Clone, Debug)]
pub struct ShopState {
    pub cards: Vec<ShopItem>,
    pub relics: Vec<ShopItem>,
    pub potions: Vec<ShopItem>,
    pub rem_stocked: bool,
    pub rem_base: i32,
}

#[derive(Clone, Debug)]
pub struct MacroRunEnv {
    pub rng: u64,
    pub char_idx: usize,
    pub single_boss: bool,
    pub act: u8,      // 0, 1, 2
    pub act_idx: u8,  // 0=Overgrowth, 1=Underdocks, 2=Hive, 3=Glory
    pub floor: i32,
    pub row: usize,
    pub col: usize,
    pub hp: i32,
    pub max_hp: i32,
    pub gold: i32,
    pub max_energy: i32,
    pub base_orb_slots: u8,
    pub max_potion_slots: usize,
    pub removals: i32,
    pub rarity_offset: f32,
    pub potion_chance: f32,
    pub weak_left: u8,
    pub unknown_odds: [f32; 3], // [M, S, T]
    pub last_room: u8,
    pub boss_phase: u8,
    pub darv_seen: bool,
    pub cur_ancient: &'static str,
    pub bosses: [u16; 2],
    pub n_bosses: usize,
    pub elites_fought_act: Vec<u16>,
    pub last_hallway: u16,
    pub deck: Vec<MacroCard>,
    pub relics: Vec<u16>,
    pub relic_props: HashMap<u16, i32>,
    pub potions: Vec<u16>,
    pub bag: RelicGrabBag,
    pub map: ActMap,
    pub visited_events: HashSet<u16>,
    pub stage: Stage,
    pub screen: u8,
    pub done: bool,
    pub won: bool,
    pub options: Vec<MacroOption>,
    pub pending_combat: Option<PendingCombat>,
    pub queue: Vec<QueueItem>,
    pub shop: Option<ShopState>,
    pub rest_taken: u16,
    pub active_deck_pick: Option<(DeckPickMode, u8, i32, ReturnTarget)>,
    pub active_card_reward: Option<CardRewardSpec>,
    pub card_reward_rerolled: bool,
    pub active_event_id: u16,
    pub active_event_opts: Vec<Value>,
    pub pending_event_extra: Option<Vec<Value>>,
    pub wuppy_hp: i32,
    pub wuppy_max_hp: i32,
    pub lava_lamp_clean: bool,
    pub fur_coat_act: i8,
    pub fur_coat_nodes: [[bool; MAP_COLS]; MAX_MAP_ROWS],
    pub golden_compass_act: i8,
    pub spoils_act: i8,
    pub dowsing_rooms: u8,
    pub silver_crucible_chests: u8,
    pub guilty_combats: u8,
    pub paels_tooth_cards: Vec<MacroCard>,
    pub wax_relics: Vec<u16>,
    pub conveyor_grabs: u8,
    pub abyssal_dmg: i32,
    pub slippery_dmg: i32,
    pub slippery_idx: Option<usize>,
    pub fake_shop_relics: Vec<(u16, bool)>,
    pub winged_charges: u8,
    pub combats_fought: u32,
    pub micro_glob: [f32; MICRO_GLOB_DIM],
}

impl MacroRunEnv {
    pub fn new(seed: u64, char_idx: Option<usize>, single_boss: bool) -> MacroRunEnv {
        let mut rng = seed ^ 0x9E37_79B9_7F4A_7C15;
        let ci = char_idx.unwrap_or_else(|| next_usize(&mut rng, N_CHARS)) % N_CHARS;
        let d = data();
        let st = &d.starters[ci];
        let bag = RelicGrabBag::new(ci, st.relic, &mut rng);
        let map = ActMap::generate(0, &mut rng);
        let mut env = MacroRunEnv {
            rng, char_idx: ci, single_boss, act: 0, act_idx: 0, floor: 0, row: 0, col: 3,
            hp: (st.max_hp as f32 * 0.80) as i32, max_hp: st.max_hp, gold: 99,
            max_energy: st.max_energy, base_orb_slots: st.orb_slots, max_potion_slots: 2,
            removals: 0, rarity_offset: -0.05, potion_chance: 0.40, weak_left: 3,
            unknown_odds: [0.10, 0.03, 0.02], last_room: ROOM_A, boss_phase: 0,
            darv_seen: false, cur_ancient: "NEOW", bosses: [0, 0], n_bosses: 1,
            elites_fought_act: Vec::with_capacity(4), last_hallway: u16::MAX,
            deck: Vec::with_capacity(32), relics: Vec::with_capacity(24),
            relic_props: HashMap::with_capacity(16), potions: Vec::with_capacity(4),
            bag, map, visited_events: HashSet::with_capacity(16),
            stage: Stage::Decision, screen: SCR_ANCIENT, done: false, won: false,
            options: Vec::with_capacity(MAX_OPTIONS), pending_combat: None,
            queue: Vec::with_capacity(8), shop: None, rest_taken: 0,
            active_deck_pick: None, active_card_reward: None, card_reward_rerolled: false,
            active_event_id: 0, active_event_opts: Vec::new(), pending_event_extra: None,
            wuppy_hp: 0, wuppy_max_hp: 0, lava_lamp_clean: false,
            fur_coat_act: -1, fur_coat_nodes: [[false; MAP_COLS]; MAX_MAP_ROWS],
            golden_compass_act: -1, spoils_act: -1, dowsing_rooms: 0,
            silver_crucible_chests: 0, guilty_combats: 0,
            paels_tooth_cards: Vec::new(), wax_relics: Vec::new(),
            conveyor_grabs: 0, abyssal_dmg: 0, slippery_dmg: 0, slippery_idx: None,
            fake_shop_relics: Vec::new(),
            winged_charges: 0, combats_fought: 0,
            micro_glob: [0.0; MICRO_GLOB_DIM],
        };
        env.reset(seed, char_idx);
        env
    }

    pub fn reset(&mut self, seed: u64, char_idx: Option<usize>) {
        self.rng = seed ^ 0x9E37_79B9_7F4A_7C15;
        let ci = char_idx.unwrap_or_else(|| next_usize(&mut self.rng, N_CHARS)) % N_CHARS;
        self.char_idx = ci;
        let d = data();
        let st = &d.starters[ci];
        self.act = 0;
        self.floor = 0;
        self.max_hp = st.max_hp;
        self.hp = (st.max_hp as f32 * 0.80) as i32; // A2 Weary Traveler: floor(0.8 * max_hp)
        self.gold = 99;
        self.max_energy = st.max_energy;
        self.base_orb_slots = st.orb_slots;
        self.max_potion_slots = 2;
        self.removals = 0;
        self.rarity_offset = -0.05;
        self.potion_chance = 0.40;
        self.unknown_odds = [0.10, 0.03, 0.02];
        self.last_room = ROOM_A;
        self.boss_phase = 0;
        self.darv_seen = false;
        self.deck = st.deck.iter().map(|&id| MacroCard::new(id)).collect();
        self.relics.clear();
        self.relics.push(st.relic);
        self.relic_props.clear();
        self.potions.clear();
        self.bag = RelicGrabBag::new(ci, st.relic, &mut self.rng);
        self.visited_events.clear();
        self.done = false;
        self.won = false;
        self.pending_combat = None;
        self.queue.clear();
        self.shop = None;
        self.active_deck_pick = None;
        self.active_card_reward = None;
        self.card_reward_rerolled = false;
        self.active_event_opts.clear();
        self.pending_event_extra = None;
        self.wuppy_hp = 0;
        self.wuppy_max_hp = 0;
        self.lava_lamp_clean = false;
        self.fur_coat_act = -1;
        self.fur_coat_nodes = [[false; MAP_COLS]; MAX_MAP_ROWS];
        self.golden_compass_act = -1;
        self.spoils_act = -1;
        self.dowsing_rooms = 0;
        self.silver_crucible_chests = 0;
        self.guilty_combats = 0;
        self.paels_tooth_cards.clear();
        self.wax_relics.clear();
        self.conveyor_grabs = 0;
        self.abyssal_dmg = 0;
        self.slippery_dmg = 0;
        self.slippery_idx = None;
        self.fake_shop_relics.clear();
        self.winged_charges = 0;
        self.combats_fought = 0;
        self.micro_glob = [0.0; MICRO_GLOB_DIM];
        self.enter_act(0, false);
    }

    pub fn reset_from_snapshot(&mut self, snap: &Value, seed: u64) {
        let d = data();
        let ch_s = snap["character"].as_str().unwrap_or("IRONCLAD");
        let ci = CHAR_NAMES.iter().position(|&x| x == ch_s).unwrap_or(0);
        self.reset(seed, Some(ci));
        self.act = snap["act"].as_u64().unwrap_or(2).min(2) as u8;
        let act_nm = snap["act_name"].as_str().unwrap_or(if self.act == 1 { "Hive" } else { "Glory" });
        self.act_idx = ACT_NAMES.iter().position(|&x| x == act_nm).unwrap_or(if self.act == 1 { 2 } else { 3 }) as u8;
        self.floor = snap["floor"].as_i64().unwrap_or(if self.act == 1 { 17 } else { 33 }) as i32;
        self.max_hp = snap["max_hp"].as_i64().unwrap_or(self.max_hp as i64).max(1) as i32;
        self.hp = snap["hp"].as_i64().unwrap_or(self.max_hp as i64).clamp(1, self.max_hp as i64) as i32;
        self.gold = snap["gold"].as_i64().unwrap_or(200).max(0) as i32;
        self.max_energy = snap["max_energy"].as_i64().unwrap_or(3) as i32;
        self.base_orb_slots = snap["base_orb_slots"].as_u64().unwrap_or(self.base_orb_slots as u64) as u8;
        self.max_potion_slots = snap["max_potion_slots"].as_u64().unwrap_or(2).clamp(1, MAX_POTIONS as u64) as usize;
        self.removals = snap["removals"].as_i64().unwrap_or(0) as i32;
        self.darv_seen = snap["darv_seen"].as_bool().unwrap_or(false);

        self.deck.clear();
        if let Some(arr) = snap["deck"].as_array() {
            for c in arr {
                if let Some(cs) = c["cid"].as_str() {
                    if let Some(&id) = d.card_by_name.get(cs) {
                        let en = c["enchant"].as_str().and_then(|s| d.ench_by_name.get(s).copied()).unwrap_or(0);
                        self.deck.push(MacroCard {
                            cid: id,
                            upgrade: c["upgrade"].as_u64().unwrap_or(0) as u8,
                            enchant: en,
                            enchant_amt: c["enchant_amt"].as_i64().unwrap_or(0) as i16,
                            growth: c["growth"].as_i64().unwrap_or(0) as i16,
                            props: [0, 0],
                        });
                    }
                }
            }
        }
        self.relics.clear();
        self.bag = RelicGrabBag::new(ci, d.starters[ci].relic, &mut self.rng);
        if let Some(arr) = snap["relics"].as_array() {
            for r in arr {
                if let Some(rs) = r.as_str() {
                    if let Some(&rid) = d.relic_by_name.get(rs) {
                        if !self.relics.contains(&rid) {
                            self.relics.push(rid);
                            self.bag.mark_seen(rid);
                        }
                    }
                }
            }
        }
        self.relic_props.clear();
        if let Some(obj) = snap["relic_props"].as_object() {
            for (k, v) in obj {
                if let (Some(&rid), Some(val)) = (d.relic_by_name.get(k.as_str()), v.as_i64()) {
                    self.relic_props.insert(rid, val as i32);
                }
            }
        }
        self.potions.clear();
        if let Some(arr) = snap["potions"].as_array() {
            for p in arr {
                if let Some(ps) = p.as_str() {
                    if let Some(&pid) = d.potion_by_name.get(ps) {
                        if self.potions.len() < self.max_potion_slots {
                            self.potions.push(pid);
                        }
                    }
                }
            }
        }
        self.visited_events.clear();
        if let Some(arr) = snap["visited_events"].as_array() {
            for e in arr {
                if let Some(es) = e.as_str() {
                    if let Some(&eid) = d.event_by_id.get(es) {
                        self.visited_events.insert(eid);
                    }
                }
            }
        }
        self.setup_act_map_and_ancient(self.act, true);
    }

    pub fn has_relic(&self, rid: u16) -> bool {
        self.relics.contains(&rid)
    }

    pub fn remaining_elites(&self) -> Vec<u16> {
        let pool = &data().enc_elite[self.act_idx as usize];
        let rem: Vec<u16> = pool.iter().copied().filter(|e| !self.elites_fought_act.contains(e)).collect();
        if rem.is_empty() { pool.clone() } else { rem }
    }

    pub fn current_boss(&self) -> u16 {
        let idx = (self.boss_phase as usize).min(self.n_bosses.saturating_sub(1));
        self.bosses[idx]
    }

    fn enter_act(&mut self, act: u8, do_heal: bool) {
        self.act = act;
        self.act_idx = match act {
            0 => next_usize(&mut self.rng, 2) as u8, // Overgrowth or Underdocks
            1 => 2,                                   // Hive
            _ => 3,                                   // Glory
        };
        if do_heal {
            let heal = ((self.max_hp - self.hp).max(0) as f32 * 0.80) as i32;
            self.hp = (self.hp + heal).min(self.max_hp).max(1);
        }
        self.setup_act_map_and_ancient(act, false);
    }

    fn setup_act_map_and_ancient(&mut self, act: u8, preserve_floor: bool) {
        let d = data();
        self.row = 0;
        self.col = 3;
        self.boss_phase = 0;
        self.elites_fought_act.clear();
        self.last_hallway = u16::MAX;
        self.weak_left = ACT_WEAK_FIGHTS[self.act_idx as usize];
        self.unknown_odds = [0.10, 0.03, 0.02]; // UnknownMapPointOdds.ResetToBase() on Act start
        self.fur_coat_nodes = [[false; MAP_COLS]; MAX_MAP_ROWS];
        self.last_room = ROOM_A;
        if !preserve_floor {
            self.floor += 1;
        }
        self.bag.maybe_purge_late_act3(self.floor);
        self.map = ActMap::generate(self.act_idx as usize, &mut self.rng);
        let bpool = &d.enc_boss[self.act_idx as usize];
        let b0 = bpool[next_usize(&mut self.rng, bpool.len())];
        self.bosses[0] = b0;
        if act == 2 && !self.single_boss && bpool.len() >= 2 {
            let rem: Vec<u16> = bpool.iter().copied().filter(|&b| b != b0).collect();
            self.bosses[1] = rem[next_usize(&mut self.rng, rem.len())];
            self.n_bosses = 2;
        } else {
            self.bosses[1] = 0;
            self.n_bosses = 1;
        }
        self.cur_ancient = choose_ancient(act, self.darv_seen, &mut self.rng);
        if self.cur_ancient == "DARV" {
            self.darv_seen = true;
        }
        self.open_ancient();
    }

    fn is_card_removable(c: &MacroCard) -> bool {
        let def = content::card_def(c.cid);
        def.keywords & kw::ETERNAL == 0
            && c.cid != cid::ASCENDERS_BANE
            && c.enchant != e1(ench::TEZCATARAS_EMBER)
    }

    fn removable_count(&self) -> usize {
        self.deck.iter().filter(|c| Self::is_card_removable(c)).count()
    }

    fn upgradable_count(&self) -> usize {
        self.deck.iter().filter(|c| {
            let def = content::card_def(c.cid);
            c.upgrade < def.max_upgrade && !matches!(def.ctype, CardType::Curse | CardType::Status)
        }).count()
    }

    fn basic_defend_count(&self) -> usize {
        let d = data();
        self.deck.iter().filter(|c| d.card_is_basic[c.cid as usize] && content::card_def(c.cid).tags & tag::DEFEND != 0).count()
    }

    fn basic_strike_count(&self) -> usize {
        let d = data();
        self.deck.iter().filter(|c| d.card_is_basic[c.cid as usize] && content::card_def(c.cid).tags & tag::STRIKE != 0).count()
    }

    fn is_relic_used_up(&self, rid: u16) -> bool {
        match rid {
            rel::LIZARD_TAIL | rel::BATH_ROBES | rel::MAW_BANK | rel::LAVA_ROCK => {
                *self.relic_props.get(&rid).unwrap_or(&0) != 0
            }
            rel::WINGED_BOOTS => self.winged_charges == 0,
            _ => false,
        }
    }

    fn tradable_relic_count(&self) -> usize {
        self.relics.iter().filter(|&&r| is_tradable_relic(r, self.is_relic_used_up(r))).count()
    }

    fn has_event_pet(&self) -> bool {
        self.has_relic(rel::BYRDPIP) || self.has_relic(rel::BYRDINE) || self.has_relic(rel::WUPPY) || self.has_relic(rel::PAELS_LEGION)
    }

    pub fn eligible_event_mask(&self) -> [f32; 64] {
        let d = data();
        let mut mask = [0.0f32; 64];
        let n_rem = self.removable_count();
        let n_str = self.basic_strike_count();
        let n_def = self.basic_defend_count();
        let hp_frac = self.hp as f32 / self.max_hp.max(1) as f32;
        let has_pet = self.has_event_pet();
        let n_trad = self.tradable_relic_count();
        let has_lantern_key = self.deck.iter().any(|c| c.cid == cid::LANTERN_KEY);
        for &eid in &d.events_by_act[self.act_idx as usize] {
            if self.visited_events.contains(&eid) || (eid as usize) >= 64 {
                continue;
            }
            let ev = &d.events[eid as usize];
            if ev.id == "WarHistorianRepy" && !has_lantern_key {
                continue;
            }
            let c = &ev.cond;
            if let Some(v) = c.min_act { if self.act < v { continue; } }
            if let Some(v) = c.max_act { if self.act > v { continue; } }
            if let Some(v) = c.exact_act { if self.act != v { continue; } }
            if let Some(v) = c.min_gold { if self.gold < v { continue; } }
            if let Some(v) = c.min_hp { if self.hp < v { continue; } }
            if let Some(v) = c.max_hp_frac { if hp_frac > v { continue; } }
            if let Some(v) = c.min_floor { if self.floor < v { continue; } }
            if let Some(v) = c.min_potions { if self.potions.len() < v { continue; } }
            if let Some(v) = c.min_tradable_relics { if n_trad < v { continue; } }
            if let Some(v) = c.min_removable { if n_rem < v { continue; } }
            if let Some(v) = c.min_transformable { if n_rem < v { continue; } }
            if let Some(v) = c.min_basic_strikes { if n_str < v { continue; } }
            if let Some(v) = c.min_basic_defends { if n_def < v { continue; } }
            if c.has_basic && (n_str + n_def == 0) { continue; }
            if c.no_event_pet && has_pet { continue; }
            if let Some(en) = c.deck_enchantable {
                if !self.deck.iter().any(|x| can_enchant_card(x.cid, x.enchant, en)) {
                    continue;
                }
            }
            if let Some(ref na) = c.not_ancient {
                if na.eq_ignore_ascii_case(self.cur_ancient) {
                    continue;
                }
            }
            mask[eid as usize] = 1.0;
        }
        mask
    }

    fn open_ancient(&mut self) {
        let st = &data().starters[self.char_idx];
        let ctx = AncientCtx {
            act: self.act,
            n_goopy_defends: self.deck.iter().filter(|c| can_enchant_card(c.cid, c.enchant, e1(ench::GOOPY))).count(),
            n_basic_strikes: self.basic_strike_count(),
            n_removable: self.removable_count(),
            n_instinct_ok: self.deck.iter().filter(|c| can_enchant_card(c.cid, c.enchant, e1(ench::INSTINCT))).count(),
            n_swift_ok: self.deck.iter().filter(|c| can_enchant_card(c.cid, c.enchant, e1(ench::SWIFT))).count(),
            has_event_pet: self.has_event_pet(),
            has_starter_relic: self.has_relic(st.relic),
            has_archaic_card: self.deck.iter().any(|c| c.cid == st.archaic_from),
        };
        let offers = ancient_offers(self.cur_ancient, ctx, &self.relics, &mut self.rng);
        self.screen = SCR_ANCIENT;
        self.stage = Stage::Decision;
        self.options.clear();
        for rid in offers {
            self.options.push(MacroOption {
                kind: OPT_RELIC, card_id: 0, upgrade: 0, enchant_id: 0,
                relic_id: rid + 1, potion_id: 0, event_id: 0, price: 0, nums: [0.0; 6],
                payload: OptPayload::AncientRelic { rid },
            });
        }
        if self.options.is_empty() {
            self.open_map();
        }
    }

    fn open_map(&mut self) {
        if self.done {
            return;
        }
        if self.row + 1 >= self.map.rows {
            // Mandatory Boss room after last row
            self.enter_boss();
            return;
        }
        self.screen = SCR_MAP;
        self.stage = Stage::Decision;
        self.options.clear();
        let nexts = self.map.next_options(self.row, self.col);
        for (nr, nc) in nexts {
            let rt = self.map.rtype[nr][nc];
            let sub = self.map.sub[nr][nc];
            self.options.push(MacroOption {
                kind: OPT_MAP, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: 0, event_id: 0, price: 0,
                nums: [rt as f32 / 7.0, sub[0] as f32 / 8.0, sub[1] as f32 / 6.0, sub[2] as f32 / 3.0, sub[3] as f32 / 10.0, sub[6] as f32 / 15.0],
                payload: OptPayload::Map { row: nr as u8, col: nc as u8, winged: false },
            });
        }
        // Winged Boots: allow flying to any node on next row
        if self.winged_charges > 0 && self.row > 0 && self.row + 1 < self.map.rows {
            let nr = self.row + 1;
            for nc in 0..super::map::MAP_COLS {
                let rt = self.map.rtype[nr][nc];
                if rt == 255 || self.options.len() >= MAX_OPTIONS {
                    continue;
                }
                if self.options.iter().any(|o| matches!(o.payload, OptPayload::Map { row, col, .. } if row as usize == nr && col as usize == nc)) {
                    continue;
                }
                let sub = self.map.sub[nr][nc];
                self.options.push(MacroOption {
                    kind: OPT_MAP, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: 0, event_id: 0, price: 0,
                    nums: [rt as f32 / 7.0, sub[0] as f32 / 8.0, sub[1] as f32 / 6.0, sub[2] as f32 / 3.0, sub[3] as f32 / 10.0, sub[6] as f32 / 15.0],
                    payload: OptPayload::Map { row: nr as u8, col: nc as u8, winged: true },
                });
            }
        }
        if self.options.is_empty() {
            self.enter_boss();
        }
    }

    fn drain_queue_or_map(&mut self) {
        if self.done {
            return;
        }
        if let Some(item) = self.queue.pop() {
            match item {
                QueueItem::CardReward { source, count, forced_rarity, foreign_char, colorless, upgrade, cost0, forced_ctype } => {
                    self.card_reward_rerolled = false;
                    let spec = CardRewardSpec { source, count, forced_rarity, foreign_char, colorless, upgrade, cost0, forced_ctype };
                    self.open_card_reward(spec);
                }
                QueueItem::RelicReward { rid } => {
                    let r = rid.unwrap_or_else(|| self.bag.draw_weighted(&mut self.rng));
                    self.grant_relic(r);
                    self.drain_queue_or_map();
                }
                QueueItem::PotionReward { pid } => {
                    let p = pid.unwrap_or_else(|| self.draw_potion());
                    self.add_potion_or_swap(p);
                }
                QueueItem::DeckPick { mode, count, cost, ret } => {
                    self.open_deck_pick(mode, count, cost, ret);
                }
                QueueItem::ReturnToShop => {
                    self.rebuild_shop_options();
                }
                QueueItem::AdvanceAct(next_act) => {
                    self.enter_act(next_act, true);
                }
            }
        } else {
            self.open_map();
        }
    }

    fn add_gold_macro(&mut self, amt: i32) {
        if amt <= 0 || self.has_relic(rel::ECTOPLASM) {
            return;
        }
        let mut g = amt;
        if self.has_relic(rel::BOWLER_HAT) {
            g = ((g as f32) * 1.25).round() as i32;
        }
        self.gold += g;
        if self.has_relic(rel::DRAGON_FRUIT) {
            self.gain_max_hp(1);
        }
    }

    fn gain_max_hp(&mut self, amt: i32) {
        if amt > 0 {
            self.max_hp += amt;
            self.hp = (self.hp + amt).min(self.max_hp);
        } else if amt < 0 {
            self.max_hp = (self.max_hp + amt).max(1);
            self.hp = self.hp.min(self.max_hp);
        }
    }

    fn heal(&mut self, amt: i32) {
        if amt <= 0 || self.done {
            return;
        }
        self.hp = (self.hp + amt).min(self.max_hp);
    }

    fn take_damage(&mut self, dmg: i32) {
        if dmg <= 0 || self.done {
            return;
        }
        self.hp -= dmg;
        if self.hp <= 0 {
            self.die();
        }
    }

    fn die(&mut self) {
        self.hp = 0;
        self.done = true;
        self.won = false;
        self.stage = Stage::Done;
        self.options.clear();
        self.pending_combat = None;
    }

    fn add_card_to_deck(&mut self, card: MacroCard) {
        self.add_card_inner(card, false);
    }

    fn add_card_inner(&mut self, mut card: MacroCard, cloned: bool) {
        let def = content::card_def(card.cid);
        // Egg relics auto-upgrade on pickup
        if card.upgrade < def.max_upgrade {
            let egg = match def.ctype {
                CardType::Attack => self.has_relic(rel::MOLTEN_EGG),
                CardType::Skill => self.has_relic(rel::TOXIC_EGG),
                CardType::Power => self.has_relic(rel::FROZEN_EGG),
                _ => false,
            };
            if egg {
                card.upgrade += 1;
            }
        }
        // FRESNEL_LENS: NIMBLE 2 ONLY on Block-gaining cards (fidelity fix!)
        if self.has_relic(rel::FRESNEL_LENS) && can_enchant_card(card.cid, card.enchant, e1(ench::NIMBLE)) {
            card.enchant = e1(ench::NIMBLE);
            card.enchant_amt = 2;
        }
        // MAD_SCIENCE (TinkerTime): valid non-zero prop so it isn't a no-op curse (fidelity fix!)
        if card.cid == cid::MAD_SCIENCE && card.props == [0, 0] {
            card.props = [1, 1];
        }
        let is_curse = data().card_is_curse[card.cid as usize];
        self.deck.push(card);
        if self.has_relic(rel::LUCKY_FYSH) {
            self.add_gold_macro(15);
        }
        if self.has_relic(rel::BOOK_OF_FIVE_RINGS) {
            let cnt = *self.relic_props.get(&rel::BOOK_OF_FIVE_RINGS).unwrap_or(&0) + 1;
            self.relic_props.insert(rel::BOOK_OF_FIVE_RINGS, cnt);
            if cnt % 5 == 0 {
                self.heal(20);
            }
        }
        if self.has_relic(rel::DARKSTONE_PERIAPT) && is_curse {
            self.gain_max_hp(6);
        }
        if self.has_relic(rel::BING_BONG) && !cloned {
            self.add_card_inner(card, true);
        }
    }

    fn preview_card_mods(&self, cid_i: u16, mut upg: u8, mut en: u8, mut en_amt: i16) -> (u8, u8, i16) {
        let def = content::card_def(cid_i);
        if upg < def.max_upgrade {
            let egg = match def.ctype {
                CardType::Attack => self.has_relic(rel::MOLTEN_EGG),
                CardType::Skill => self.has_relic(rel::TOXIC_EGG),
                CardType::Power => self.has_relic(rel::FROZEN_EGG),
                _ => false,
            };
            if egg {
                upg += 1;
            }
        }
        if en == 0 && self.has_relic(rel::FRESNEL_LENS) && can_enchant_card(cid_i, 0, e1(ench::NIMBLE)) {
            en = e1(ench::NIMBLE);
            en_amt = 2;
        }
        (upg, en, en_amt)
    }

    /// `source`: 0=hallway, 1=elite, 2=boss, 3=shop, 4=event/relic (no rarity_offset mutation).
    fn draw_card(&mut self, source: u8, forced_rarity: Option<u8>, foreign_char: Option<u8>, colorless: bool, cost0: bool, forced_ctype: Option<CardType>) -> (u16, u8) {
        let d = data();
        let mutates_offset = matches!(source, 0 | 1 | 2);
        let rar = if let Some(r) = forced_rarity {
            if source == 2 {
                self.rarity_offset = -0.05; // CardRarityOdds.cs:84-88 Boss resets offset
            }
            r.min(2)
        } else {
            let (base_r, base_u) = match source {
                1 => (0.05f32, 0.40f32),    // elite
                2 => (1.00f32, 0.00f32),    // boss
                3 => (0.045f32, 0.37f32),   // shop (no rarity_offset mutation)
                _ => (0.0149f32, 0.37f32),  // hallway / event / relic
            };
            let off = if mutates_offset { self.rarity_offset } else { 0.0 };
            let p_rare = (base_r + off).clamp(0.0, 1.0);
            let u = next_f32(&mut self.rng);
            if u < p_rare {
                if mutates_offset {
                    self.rarity_offset = -0.05;
                }
                2
            } else if u < p_rare + base_u {
                if mutates_offset {
                    self.rarity_offset = (self.rarity_offset + 0.005).min(0.40);
                }
                1
            } else {
                if mutates_offset {
                    self.rarity_offset = (self.rarity_offset + 0.005).min(0.40);
                }
                0
            }
        };
        // PRISMATIC_GEM (all 6 classes) & DINGY_RUG (include colorless cards) apply on player rewards
        let use_colorless = colorless
            || (matches!(source, 0 | 1 | 2) && foreign_char.is_none() && self.has_relic(rel::DINGY_RUG) && next_usize(&mut self.rng, 6) == 0);
        let pool_vec: Vec<u16>;
        let pool: &[u16] = if use_colorless {
            let p = &d.colorless_cards[rar as usize];
            if p.is_empty() { &d.colorless_cards[1] } else { p }
        } else if foreign_char.is_none() && self.has_relic(rel::PRISMATIC_GEM) && source != 3 {
            let ci = next_usize(&mut self.rng, N_CHARS);
            let p = &d.char_cards[ci][rar as usize];
            if p.is_empty() { &d.char_cards[ci][0] } else { p }
        } else {
            let ci = foreign_char.map(|x| x as usize % N_CHARS).unwrap_or(self.char_idx);
            let p = &d.char_cards[ci][rar as usize];
            if p.is_empty() { &d.char_cards[ci][0] } else { p }
        };
        let filtered: &[u16] = if cost0 || forced_ctype.is_some() {
            pool_vec = pool.iter().copied().filter(|&id| {
                let ok_c0 = !cost0 || (d.card_cost[id as usize] == 0 && !d.card_is_x[id as usize]);
                let ok_ty = forced_ctype.map_or(true, |ct| content::card_def(id).ctype == ct);
                ok_c0 && ok_ty
            }).collect();
            if pool_vec.is_empty() { pool } else { &pool_vec }
        } else {
            pool
        };
        let cid_out = filtered[next_usize(&mut self.rng, filtered.len())];
        // Natural Act upgrade roll: hallway/elite/event/relic rewards (NOT shop source==3, NOT rare)
        let mut upg = 0u8;
        if source != 3 && rar < 2 {
            let p_up = self.act as f32 * 0.125;
            if next_f32(&mut self.rng) < p_up {
                upg = 1;
            }
        }
        // LavaLamp applies ONLY to combat card rewards (source 0 | 1 | 2)
        if self.lava_lamp_clean && matches!(source, 0 | 1 | 2) {
            upg = 1;
        }
        (cid_out, upg)
    }

    /// Exact C# `CardFactory.CreateRandomCardForTransform`: uniform across Common/Uncommon/Rare,
    /// excludes original cid, colorless/curse/event -> Colorless, no rarity_offset mutation, no Act upgrade roll, runs pickup hooks.
    fn transform_card_at(&mut self, idx: usize, upgrade: bool) {
        if idx >= self.deck.len() {
            return;
        }
        let d = data();
        let old = self.deck.remove(idx);
        let old_rar = d.card_rarity_cat[old.cid as usize];
        let old_ctype = content::card_def(old.cid).ctype;
        let is_non_class = d.card_is_curse[old.cid as usize]
            || matches!(old_ctype, CardType::Curse | CardType::Status)
            || old_rar == 4 // colorless / event / special
            || (!d.char_cards[self.char_idx].iter().any(|p| p.contains(&old.cid)) && !d.card_is_basic[old.cid as usize]);
        let mut cands: Vec<u16> = Vec::with_capacity(64);
        if is_non_class {
            for rar in 0..3 {
                for &id in &d.colorless_cards[rar] {
                    if id != old.cid {
                        cands.push(id);
                    }
                }
            }
        } else {
            for rar in 0..3 {
                for &id in &d.char_cards[self.char_idx][rar] {
                    if id != old.cid {
                        cands.push(id);
                    }
                }
            }
        }
        let new_cid = if cands.is_empty() {
            self.draw_card(4, None, None, is_non_class, false, None).0
        } else {
            cands[next_usize(&mut self.rng, cands.len())]
        };
        let mut card = MacroCard::new(new_cid);
        if upgrade && content::card_def(new_cid).max_upgrade > 0 {
            card.upgrade = 1;
        }
        self.add_card_to_deck(card);
    }

    fn draw_potion(&mut self) -> u16 {
        self.draw_potion_with_rarity(None)
    }

    fn draw_potion_with_rarity(&mut self, forced_rarity: Option<u8>) -> u16 {
        let d = data();
        let rar = forced_rarity.map(|r| (r as usize).min(2)).unwrap_or_else(|| {
            let u = next_f32(&mut self.rng);
            if u < 0.10 { 2 } else if u < 0.35 { 1 } else { 0 }
        });
        let sh = &d.shared_potions[rar];
        let ch = &d.char_potions[self.char_idx][rar];
        let tot = sh.len() + ch.len();
        if tot == 0 {
            return pot::FIRE_POTION;
        }
        let k = next_usize(&mut self.rng, tot);
        if k < sh.len() { sh[k] } else { ch[k - sh.len()] }
    }

    fn add_potion_or_swap(&mut self, pid: u16) {
        if self.has_relic(rel::SOZU) {
            self.drain_queue_or_map();
            return;
        }
        if self.potions.len() < self.max_potion_slots {
            self.potions.push(pid);
            self.drain_queue_or_map();
            return;
        }
        // Offer POTION_SWAP
        self.screen = SCR_POTION_SWAP;
        self.stage = Stage::Decision;
        self.options.clear();
        self.options.push(MacroOption { potion_id: pid + 1, ..MacroOption::skip() });
        for (slot, &cur) in self.potions.iter().enumerate() {
            self.options.push(MacroOption {
                kind: OPT_POTION, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0,
                potion_id: cur + 1, event_id: 0, price: 0, nums: [slot as f32 / 4.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::PotionSwap { slot: slot as u8, new_pid: pid },
            });
        }
    }

    fn open_card_reward(&mut self, spec: CardRewardSpec) {
        let mut n_opts = (spec.count as usize).max(1);
        // LASTING_CANDY: every 2nd combat card reward adds +1 extra Power card option!
        let mut extra_power = false;
        if !self.card_reward_rerolled && matches!(spec.source, 0 | 1 | 2) && self.has_relic(rel::LASTING_CANDY) {
            let cnt = *self.relic_props.get(&rel::LASTING_CANDY).unwrap_or(&0) + 1;
            self.relic_props.insert(rel::LASTING_CANDY, cnt);
            if cnt % 2 == 0 {
                extra_power = true;
                n_opts += 1;
            }
        }
        self.active_card_reward = Some(spec);
        self.screen = SCR_CARD_REWARD;
        self.stage = Stage::Decision;
        self.options.clear();
        self.options.push(MacroOption::skip());
        let mut force_upg = spec.upgrade;
        if !self.card_reward_rerolled && self.has_relic(rel::SILVER_CRUCIBLE) {
            let used = *self.relic_props.get(&rel::SILVER_CRUCIBLE).unwrap_or(&0);
            if used < 3 {
                self.relic_props.insert(rel::SILVER_CRUCIBLE, used + 1);
                force_upg = true;
            }
        }
        let glam_all = self.has_relic(rel::GLITTER)
            || (!self.card_reward_rerolled && self.has_relic(rel::SILKEN_TRESS) && *self.relic_props.get(&rel::SILKEN_TRESS).unwrap_or(&1) == 0);
        if !self.card_reward_rerolled && self.has_relic(rel::SILKEN_TRESS) && *self.relic_props.get(&rel::SILKEN_TRESS).unwrap_or(&1) == 0 {
            self.relic_props.insert(rel::SILKEN_TRESS, 1);
        }
        let swift_idx = if self.has_relic(rel::WING_CHARM) { next_usize(&mut self.rng, n_opts) } else { usize::MAX };
        let mut seen = Vec::with_capacity(n_opts);
        for oi in 0..n_opts {
            let ct = if extra_power && oi + 1 == n_opts { Some(CardType::Power) } else { spec.forced_ctype };
            let mut pick = self.draw_card(spec.source, spec.forced_rarity, spec.foreign_char, spec.colorless, spec.cost0, ct);
            for _ in 0..8 {
                if !seen.contains(&pick.0) {
                    break;
                }
                pick = self.draw_card(spec.source, spec.forced_rarity, spec.foreign_char, spec.colorless, spec.cost0, ct);
            }
            seen.push(pick.0);
            let base_upg = if force_upg && content::card_def(pick.0).max_upgrade > 0 { 1 } else { pick.1 };
            let (base_en, base_en_amt) = if glam_all && can_enchant_card(pick.0, 0, e1(ench::GLAM)) {
                (e1(ench::GLAM), 1)
            } else if oi == swift_idx && can_enchant_card(pick.0, 0, e1(ench::SWIFT)) {
                (e1(ench::SWIFT), 1)
            } else {
                (0, 0)
            };
            let (upg, en, _en_amt) = self.preview_card_mods(pick.0, base_upg, base_en, base_en_amt);
            self.options.push(MacroOption {
                kind: OPT_CARD, card_id: pick.0 + 1, upgrade: upg, enchant_id: en,
                relic_id: 0, potion_id: 0, event_id: 0, price: 0, nums: [0.0; 6],
                payload: OptPayload::RewardCard { cid: pick.0, upgrade: base_upg, enchant: base_en, enchant_amt: base_en_amt },
            });
        }
        // DRIFTWOOD: once per card reward, reroll all options!
        if self.has_relic(rel::DRIFTWOOD) && !self.card_reward_rerolled && self.options.len() < MAX_OPTIONS {
            self.options.push(MacroOption {
                kind: OPT_REROLL, relic_id: rel::DRIFTWOOD + 1, nums: [1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RewardReroll, ..MacroOption::skip()
            });
        }
        // PAELS_WING: sacrifice card reward (every 2 sacrifices -> random relic!)
        if self.has_relic(rel::PAELS_WING) && self.options.len() < MAX_OPTIONS {
            let sc = *self.relic_props.get(&rel::PAELS_WING).unwrap_or(&0);
            self.options.push(MacroOption {
                kind: OPT_SACRIFICE, relic_id: rel::PAELS_WING + 1, nums: [(sc % 2) as f32, 1.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RewardSacrifice, ..MacroOption::skip()
            });
        }
    }

    fn open_deck_pick(&mut self, mode: DeckPickMode, count: u8, cost: i32, ret: ReturnTarget) {
        self.options.clear();
        let d = data();
        let (is_rem, is_upg, is_trn, is_dup, extra_f) = match mode {
            DeckPickMode::Remove | DeckPickMode::RemoveBasic(_) | DeckPickMode::PaelsTooth => (1.0f32, 0.0, 0.0, 0.0, 0.0),
            DeckPickMode::Upgrade => (0.0, 1.0, 0.0, 0.0, 0.0),
            DeckPickMode::Transform => (0.0, 0.0, 1.0, 0.0, 0.0),
            DeckPickMode::TransformUpgrade => (0.0, 0.5, 1.0, 0.0, 0.0),
            DeckPickMode::Duplicate => (0.0, 0.0, 0.0, 1.0, 0.0),
            DeckPickMode::TransformTo(_, _) => (0.0, 0.0, 0.0, 0.0, 1.0),
            DeckPickMode::Enchant(e_id, _, _) => (0.0, 0.5, 0.0, 0.0, e_id as f32 / 32.0),
        };
        let mode_nums = [cost as f32 / 300.0, is_rem, is_upg, is_trn, is_dup, extra_f];
        let en_opt = match mode { DeckPickMode::Enchant(e_id, _, _) => e_id, _ => 0 };
        for (i, c) in self.deck.iter().enumerate() {
            let def = content::card_def(c.cid);
            let ok = match mode {
                DeckPickMode::Upgrade => c.upgrade < def.max_upgrade && !matches!(def.ctype, CardType::Curse | CardType::Status),
                DeckPickMode::Remove | DeckPickMode::Transform | DeckPickMode::TransformUpgrade => Self::is_card_removable(c),
                DeckPickMode::RemoveBasic(req_tag) => {
                    Self::is_card_removable(c)
                        && d.card_is_basic[c.cid as usize]
                        && req_tag.map_or(true, |tg| def.tags & tg != 0)
                }
                DeckPickMode::TransformTo(_, basic_only) => {
                    Self::is_card_removable(c) && (!basic_only || d.card_is_basic[c.cid as usize])
                }
                DeckPickMode::Duplicate => !matches!(def.ctype, CardType::Curse | CardType::Status),
                DeckPickMode::Enchant(e_id, _, ctype_opt) => {
                    can_enchant_card(c.cid, c.enchant, e_id) && ctype_opt.map_or(true, |ct| def.ctype == ct)
                }
                DeckPickMode::PaelsTooth => {
                    Self::is_card_removable(c) && c.upgrade < def.max_upgrade && !matches!(def.ctype, CardType::Curse | CardType::Status)
                }
            };
            if ok && self.options.len() < MAX_OPTIONS {
                let kind = match mode {
                    DeckPickMode::Upgrade => OPT_UPGRADE,
                    DeckPickMode::Remove | DeckPickMode::RemoveBasic(_) | DeckPickMode::PaelsTooth => OPT_REMOVE,
                    _ => OPT_CARD,
                };
                self.options.push(MacroOption {
                    kind, card_id: c.cid + 1, upgrade: c.upgrade, enchant_id: if c.enchant != 0 { c.enchant } else { en_opt },
                    relic_id: 0, potion_id: 0, event_id: 0, price: cost, nums: mode_nums,
                    payload: OptPayload::DeckPick { deck_idx: i as u16 },
                });
            }
        }
        if self.options.is_empty() {
            self.finish_return(ret);
            return;
        }
        self.screen = SCR_DECK_PICK;
        self.stage = Stage::Decision;
        self.active_deck_pick = Some((mode, count, cost, ret));
    }

    fn finish_return(&mut self, ret: ReturnTarget) {
        self.active_deck_pick = None;
        match ret {
            ReturnTarget::Map => self.open_map(),
            ReturnTarget::Rest => self.open_rest(false),
            ReturnTarget::Shop => self.rebuild_shop_options(),
            ReturnTarget::Queue => self.drain_queue_or_map(),
        }
    }

    fn grant_relic(&mut self, rid: u16) {
        if self.relics.contains(&rid) && rid != rel::CIRCLET {
            return;
        }
        self.relics.push(rid);
        self.bag.mark_seen(rid);
        match rid {
            // ---- Potion slots & instant potions ----
            rel::POTION_BELT => self.max_potion_slots = (self.max_potion_slots + 2).min(MAX_POTIONS),
            rel::ALCHEMICAL_COFFER => {
                self.max_potion_slots = (self.max_potion_slots + 4).min(MAX_POTIONS);
                for _ in 0..4 {
                    let p = self.draw_potion();
                    self.queue.push(QueueItem::PotionReward { pid: Some(p) });
                }
            }
            rel::PHIAL_HOLSTER => {
                self.max_potion_slots = (self.max_potion_slots + 1).min(MAX_POTIONS);
                for _ in 0..2 {
                    let p = self.draw_potion();
                    self.queue.push(QueueItem::PotionReward { pid: Some(p) });
                }
            }
            rel::CAULDRON => {
                for _ in 0..5 {
                    let p = self.draw_potion();
                    self.queue.push(QueueItem::PotionReward { pid: Some(p) });
                }
            }
            // ---- Max HP / Heal ----
            rel::PEAR => self.gain_max_hp(10),
            rel::STRAWBERRY => self.gain_max_hp(7),
            rel::MANGO => self.gain_max_hp(14),
            rel::FAKE_MANGO => self.gain_max_hp(3),
            rel::BIG_MUSHROOM => self.gain_max_hp(20),
            rel::LOOMING_FRUIT => self.gain_max_hp(31),
            rel::NUTRITIOUS_OYSTER => self.gain_max_hp(11),
            rel::LEES_WAFFLE => { self.gain_max_hp(7); self.hp = self.max_hp; }
            rel::FAKE_LEES_WAFFLE => {
                let h = ((self.max_hp as f32) * 0.10).round() as i32;
                self.heal(h.max(1));
            }
            rel::FRAGRANT_MUSHROOM => {
                self.take_damage(15);
                if !self.done {
                    self.upgrade_random_cards(2);
                }
            }
            // ---- Gold ----
            rel::OLD_COIN => self.add_gold_macro(300),
            rel::GOLDEN_PEARL => self.add_gold_macro(150),
            rel::CURSED_PEARL => { self.add_gold_macro(333); self.add_card_to_deck(MacroCard::new(cid::GREED)); }
            rel::SIGNET_RING => self.add_gold_macro(888),
            rel::SILKEN_TRESS => { self.gold = 0; self.relic_props.insert(rel::SILKEN_TRESS, 0); }
            // ---- Cards / Curses / Rewards ----
            rel::BLOOD_SOAKED_ROSE => self.add_card_to_deck(MacroCard::new(cid::ENTHRALLED)),
            rel::PUMPKIN_CANDLE => {
                let cur = *self.relic_props.get(&rel::PUMPKIN_CANDLE).unwrap_or(&0);
                self.relic_props.insert(rel::PUMPKIN_CANDLE, cur + 5);
            }
            rel::JEWELRY_BOX => self.add_card_to_deck(MacroCard::new(cid::APOTHEOSIS)),
            rel::ARCANE_SCROLL => {
                let (c, _) = self.draw_card(4, Some(2), None, false, false, None);
                self.add_card_to_deck(MacroCard::new(c));
            }
            rel::HEFTY_TABLET => {
                self.add_card_to_deck(MacroCard::new(cid::INJURY));
                self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: Some(2), foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
            }
            rel::DUSTY_TOME => {
                let pool = &data().ancient_cards[self.char_idx];
                if !pool.is_empty() {
                    let c = pool[next_usize(&mut self.rng, pool.len())];
                    let up = (content::card_def(c).max_upgrade > 0) as u8;
                    self.add_card_to_deck(MacroCard { cid: c, upgrade: up, ..MacroCard::new(c) });
                }
            }
            rel::DISTINGUISHED_CAPE => {
                for _ in 0..2 { self.add_random_curse(); }
                for _ in 0..3 { self.add_card_to_deck(MacroCard::new(cid::APPARITION)); }
            }
            rel::SERE_TALON => {
                self.gain_max_hp(-9);
                for _ in 0..3 { self.add_card_to_deck(MacroCard::new(cid::WISH)); }
            }
            rel::STORYBOOK => self.add_card_to_deck(MacroCard::new(cid::BRIGHTEST_FLAME)),
            rel::TANXS_WHISTLE => self.add_card_to_deck(MacroCard::new(cid::WHISTLE)),
            rel::NEOWS_TORMENT => self.add_card_to_deck(MacroCard::new(cid::NEOWS_FURY)),
            rel::PAELS_HORN => {
                self.add_card_to_deck(MacroCard::new(cid::RELAX));
                self.add_card_to_deck(MacroCard::new(cid::RELAX));
            }
            rel::NEOWS_SACRIFICE => {
                self.queue.push(QueueItem::PotionReward { pid: Some(pot::AMBERGRIS) });
                self.add_card_to_deck(MacroCard::new(cid::GUILTY));
                self.guilty_combats = 0;
            }
            rel::DOWSING_ROD => {
                self.add_card_to_deck(MacroCard::new(cid::DOWSING));
                self.dowsing_rooms = 0;
            }
            rel::GOLDEN_COMPASS => {
                self.map = ActMap::generate_golden_path(self.act_idx as usize, &mut self.rng);
                self.golden_compass_act = self.act as i8;
            }
            rel::LEAD_PAPERWEIGHT => {
                self.queue.push(QueueItem::CardReward { source: 4, count: 2, forced_rarity: None, foreign_char: None, colorless: true, upgrade: false, cost0: false, forced_ctype: None });
            }
            rel::SCROLL_BOXES => {
                for rar in [0u8, 0, 1] {
                    let (c, u) = self.draw_card(4, Some(rar), None, false, false, None);
                    self.add_card_to_deck(MacroCard { cid: c, upgrade: u, ..MacroCard::new(c) });
                }
            }
            rel::ORRERY => {
                for _ in 0..5 {
                    self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            rel::GLASS_EYE => {
                for rar in [0u8, 0, 1, 1, 2] {
                    self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: Some(rar), foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            rel::LOST_COFFER => {
                self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                let p = self.draw_potion();
                self.queue.push(QueueItem::PotionReward { pid: Some(p) });
            }
            rel::KALEIDOSCOPE => {
                for _ in 0..2 {
                    let fc = ((self.char_idx + 1 + next_usize(&mut self.rng, N_CHARS - 1)) % N_CHARS) as u8;
                    self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: Some(fc), colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            rel::SEA_GLASS => {
                let fc = ((self.char_idx + 1 + next_usize(&mut self.rng, N_CHARS - 1)) % N_CHARS) as u8;
                // SeaGlass.cs: 3 separate rewards (Common, Uncommon, Rare) from 1 foreign class!
                for rar in [2u8, 1, 0] {
                    self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: Some(rar), foreign_char: Some(fc), colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            // ---- Relics granting Relics & Starter Upgrades ----
            rel::SMALL_CAPSULE | rel::LARGE_CAPSULE => {
                let n = if rid == rel::LARGE_CAPSULE { 2 } else { 1 };
                for _ in 0..n {
                    let r2 = self.bag.draw_weighted(&mut self.rng);
                    self.queue.push(QueueItem::RelicReward { rid: Some(r2) });
                }
                if rid == rel::LARGE_CAPSULE {
                    let st = &data().starters[self.char_idx];
                    if let Some(&s0) = st.deck.first() { self.add_card_to_deck(MacroCard::new(s0)); }
                    if let Some(&d0) = st.deck.iter().find(|&&id| content::card_def(id).tags & tag::DEFEND != 0) {
                        self.add_card_to_deck(MacroCard::new(d0));
                    }
                }
            }
            rel::CALLING_BELL => {
                self.add_card_to_deck(MacroCard::new(cid::CURSE_OF_THE_BELL));
                for rar in [RAR_COMMON, RAR_UNCOMMON, RAR_RARE] {
                    let r2 = self.bag.draw(rar);
                    self.queue.push(QueueItem::RelicReward { rid: Some(r2) });
                }
            }
            rel::NEOWS_BONES => {
                self.add_random_curse();
                // NeowsBones.cs:32-44: 2 DISTINCT solo Neow relics from NEOW_BONES_POOL!
                let mut pool: Vec<u16> = NEOW_BONES_POOL.iter().copied().filter(|id| !self.relics.contains(id)).collect();
                for _ in 0..2 {
                    if pool.is_empty() { break; }
                    let idx = next_usize(&mut self.rng, pool.len());
                    let r2 = pool.swap_remove(idx);
                    self.queue.push(QueueItem::RelicReward { rid: Some(r2) });
                }
            }
            rel::TOY_BOX => {
                // ToyBox.cs: grants 5 wax relics, melting 1 every 3 combats!
                self.relic_props.insert(rel::TOY_BOX, 0);
                for _ in 0..5 {
                    let r2 = self.bag.draw_weighted(&mut self.rng);
                    self.wax_relics.push(r2);
                    self.queue.push(QueueItem::RelicReward { rid: Some(r2) });
                }
            }
            rel::TOUCH_OF_OROBAS => {
                for r in &mut self.relics {
                    let up = match *r {
                        rel::BURNING_BLOOD => Some(rel::BLACK_BLOOD),
                        rel::RING_OF_THE_SNAKE => Some(rel::RING_OF_THE_DRAKE),
                        rel::CRACKED_CORE => Some(rel::INFUSED_CORE),
                        rel::DIVINE_RIGHT => Some(rel::DIVINE_DESTINY),
                        rel::BOUND_PHYLACTERY => Some(rel::PHYLACTERY_UNBOUND),
                        rel::SONG_BOW => Some(rel::STORYTELLER),
                        _ => None,
                    };
                    if let Some(nr) = up {
                        *r = nr;
                        break;
                    }
                }
            }
            rel::ARCHAIC_TOOTH => {
                let st = &data().starters[self.char_idx];
                if let Some(card) = self.deck.iter_mut().find(|c| c.cid == st.archaic_from) {
                    card.cid = st.archaic_to;
                }
            }
            // ---- Upgrades / Removals / Transforms / Duplicates ----
            rel::WAR_PAINT => self.upgrade_random_of_type(CardType::Skill, 2),
            rel::WHETSTONE => self.upgrade_random_of_type(CardType::Attack, 2),
            rel::SAND_CASTLE => self.upgrade_random_cards(6),
            rel::NEOWS_TALISMAN => {
                if let Some(c) = self.deck.iter_mut().find(|c| content::card_def(c.cid).tags & tag::STRIKE != 0 && c.upgrade < content::card_def(c.cid).max_upgrade) {
                    c.upgrade += 1;
                }
                if let Some(c) = self.deck.iter_mut().find(|c| content::card_def(c.cid).tags & tag::DEFEND != 0 && c.upgrade < content::card_def(c.cid).max_upgrade) {
                    c.upgrade += 1;
                }
            }
            rel::POMANDER => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Upgrade, count: 1, cost: 0, ret: ReturnTarget::Queue }),
            rel::YUMMY_COOKIE => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Upgrade, count: 4, cost: 0, ret: ReturnTarget::Queue }),
            rel::PRECISE_SCISSORS => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 1, cost: 0, ret: ReturnTarget::Queue }),
            rel::EMPTY_CAGE => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 2, cost: 0, ret: ReturnTarget::Queue }),
            rel::PRECARIOUS_SHEARS => {
                self.take_damage(16);
                if !self.done {
                    self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 2, cost: 0, ret: ReturnTarget::Queue });
                }
            }
            rel::BIIIG_HUG => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 4, cost: 0, ret: ReturnTarget::Queue }),
            rel::PRESERVED_FOG => {
                self.add_card_to_deck(MacroCard::new(cid::FOLLY));
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 3, cost: 0, ret: ReturnTarget::Queue });
            }
            rel::PAELS_TOOTH => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::PaelsTooth, count: 5, cost: 0, ret: ReturnTarget::Queue }),
            rel::NEW_LEAF => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Transform, count: 1, cost: 0, ret: ReturnTarget::Queue }),
            rel::LEAFY_POULTICE => {
                self.gain_max_hp(-12);
                for tg in [tag::STRIKE, tag::DEFEND] {
                    if let Some(pos) = self.deck.iter().position(|c| Self::is_card_removable(c) && content::card_def(c.cid).tags & tg != 0) {
                        self.transform_card_at(pos, false);
                    }
                }
            }
            rel::ASTROLABE => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::TransformUpgrade, count: 3, cost: 0, ret: ReturnTarget::Queue }),
            rel::DOLLYS_MIRROR => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Duplicate, count: 1, cost: 0, ret: ReturnTarget::Queue }),
            rel::CLAWS => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::TransformTo(cid::MAUL, false), count: 6, cost: 0, ret: ReturnTarget::Queue }),
            rel::PANDORAS_BOX => {
                // Transform all Basic Strikes & Defends (collect indices descending so removal stays valid)
                let d = data();
                let mut idxs: Vec<usize> = self.deck.iter().enumerate()
                    .filter(|(_, c)| d.card_is_basic[c.cid as usize] && (content::card_def(c.cid).tags & (tag::STRIKE | tag::DEFEND) != 0) && Self::is_card_removable(c))
                    .map(|(i, _)| i)
                    .collect();
                idxs.sort_unstable_by(|a, b| b.cmp(a));
                for i in idxs {
                    self.transform_card_at(i, false);
                }
            }
            // ---- Enchantment Relics ----
            rel::BEAUTIFUL_BRACELET => self.enchant_random_cards(4, e1(ench::SWIFT), 2),
            rel::NUTRITIOUS_SOUP => {
                let d = data();
                for c in &mut self.deck {
                    if d.card_is_basic[c.cid as usize] && content::card_def(c.cid).tags & tag::STRIKE != 0 && c.enchant == 0 {
                        c.enchant = e1(ench::TEZCATARAS_EMBER);
                        c.enchant_amt = 1;
                    }
                }
            }
            rel::PAELS_CLAW => {
                for c in &mut self.deck {
                    if can_enchant_card(c.cid, c.enchant, e1(ench::GOOPY)) {
                        c.enchant = e1(ench::GOOPY);
                        c.enchant_amt = 1;
                    }
                }
            }
            rel::ELECTRIC_SHRYMP => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Enchant(e1(ench::IMBUED), 1, None), count: 1, cost: 0, ret: ReturnTarget::Queue }),
            rel::TRI_BOOMERANG => self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Enchant(e1(ench::INSTINCT), 1, None), count: 3, cost: 0, ret: ReturnTarget::Queue }),
            rel::PAELS_GROWTH | rel::GNARLED_HAMMER | rel::KIFUDA | rel::PUNCH_DAGGER | rel::ROYAL_STAMP => {
                let (e_id, e_amt, n_cnt) = match rid {
                    rel::GNARLED_HAMMER => (e1(ench::SHARP), 3, 3u8),
                    rel::PUNCH_DAGGER => (e1(ench::MOMENTUM), 5, 1),
                    rel::KIFUDA => (e1(ench::ADROIT), 3, 3),
                    rel::ROYAL_STAMP => (e1(ench::ROYALLY_APPROVED), 1, 1),
                    _ => (e1(ench::CLONE), 4, 1), // PaelsGrowth.cs: Clone amount 4!
                };
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Enchant(e_id, e_amt, None), count: n_cnt, cost: 0, ret: ReturnTarget::Queue });
            }
            // ---- State / Counter / Pet Relics ----
            rel::WINGED_BOOTS => self.winged_charges = 3,
            rel::FUR_COAT => {
                // FurCoat.cs: mark 8 random Monster/Elite nodes on current Act map!
                self.fur_coat_act = self.act as i8;
                self.fur_coat_nodes = [[false; MAP_COLS]; MAX_MAP_ROWS];
                let mut cands: Vec<(usize, usize)> = Vec::with_capacity(32);
                for r in 1..self.map.rows {
                    for c in 0..MAP_COLS {
                        let rt = self.map.rtype[r][c];
                        if rt == ROOM_M || rt == ROOM_E {
                            cands.push((r, c));
                        }
                    }
                }
                for _ in 0..8 {
                    if cands.is_empty() { break; }
                    let idx = next_usize(&mut self.rng, cands.len());
                    let (mr, mc) = cands.swap_remove(idx);
                    self.fur_coat_nodes[mr][mc] = true;
                }
            }
            rel::WUPPY => { self.wuppy_hp = 60; self.wuppy_max_hp = 60; }
            rel::EMBER_TEA => { self.relic_props.insert(rel::EMBER_TEA, 5); }
            rel::BONE_TEA => { self.relic_props.insert(rel::BONE_TEA, 1); }
            rel::TEA_OF_DISCOURTESY => { self.relic_props.insert(rel::TEA_OF_DISCOURTESY, 1); }
            rel::SILVER_CRUCIBLE => {
                self.relic_props.insert(rel::SILVER_CRUCIBLE, 0);
                self.silver_crucible_chests = 0;
            }
            rel::LIZARD_TAIL | rel::GIRYA | rel::BYRDPIP | rel::LAVA_ROCK
            | rel::BOOK_OF_FIVE_RINGS | rel::FISHING_ROD | rel::WONGOS_MYSTERY_TICKET
            | rel::VENERABLE_TEA_SET | rel::FAKE_VENERABLE_TEA_SET | rel::MAW_BANK
            | rel::BATH_ROBES | rel::SWORD_OF_STONE | rel::LASTING_CANDY | rel::PAELS_WING => {
                self.relic_props.insert(rid, 0);
            }
            _ => {}
        }
    }

    fn add_random_curse(&mut self) {
        let pool = &data().curse_cards;
        if !pool.is_empty() {
            let c = pool[next_usize(&mut self.rng, pool.len())];
            self.add_card_to_deck(MacroCard::new(c));
        }
    }

    fn upgrade_random_cards(&mut self, count: usize) {
        for _ in 0..count {
            let cands: Vec<usize> = self.deck.iter().enumerate()
                .filter(|(_, c)| {
                    let def = content::card_def(c.cid);
                    c.upgrade < def.max_upgrade && !matches!(def.ctype, CardType::Curse | CardType::Status)
                })
                .map(|(i, _)| i)
                .collect();
            if cands.is_empty() { break; }
            let pick = cands[next_usize(&mut self.rng, cands.len())];
            self.deck[pick].upgrade += 1;
        }
    }

    fn enchant_random_cards(&mut self, count: usize, e_id: u8, e_amt: i16) {
        for _ in 0..count {
            let cands: Vec<usize> = self.deck.iter().enumerate()
                .filter(|(_, c)| can_enchant_card(c.cid, c.enchant, e_id))
                .map(|(i, _)| i)
                .collect();
            if cands.is_empty() { break; }
            let pick = cands[next_usize(&mut self.rng, cands.len())];
            self.deck[pick].enchant = e_id;
            self.deck[pick].enchant_amt = e_amt;
        }
    }

    fn upgrade_random_of_type(&mut self, ctype: CardType, count: usize) {
        for _ in 0..count {
            let cands: Vec<usize> = self.deck.iter().enumerate()
                .filter(|(_, c)| {
                    let def = content::card_def(c.cid);
                    def.ctype == ctype && c.upgrade < def.max_upgrade
                })
                .map(|(i, _)| i)
                .collect();
            if cands.is_empty() { break; }
            let pick = cands[next_usize(&mut self.rng, cands.len())];
            self.deck[pick].upgrade += 1;
        }
    }

    fn enter_room(&mut self, rt: u8) {
        self.floor += 1;
        self.bag.maybe_purge_late_act3(self.floor);
        let prev_room = self.last_room;
        self.last_room = rt;
        // LavaLamp only applies to the card reward of the combat that ended clean; clear on next room entry.
        self.lava_lamp_clean = false;
        // MAW_BANK: fires on non-combat, non-unknown rooms here; combat rooms fire inside sts2sim;
        // ROOM_Q fires inside enter_unknown ONLY when the ? resolves to a non-combat room!
        if self.has_relic(rel::MAW_BANK)
            && *self.relic_props.get(&rel::MAW_BANK).unwrap_or(&0) == 0
            && matches!(rt, ROOM_R | ROOM_S | ROOM_T)
        {
            self.add_gold_macro(12);
        }
        if self.has_relic(rel::ETERNAL_FEATHER) && rt == ROOM_R {
            self.heal((self.deck.len() as i32 / 5) * 3);
        }
        if self.has_relic(rel::PLANISPHERE) && rt == ROOM_Q {
            self.heal(5);
        }
        if rt == ROOM_R {
            if self.has_relic(rel::VENERABLE_TEA_SET) {
                self.relic_props.insert(rel::VENERABLE_TEA_SET, 1);
            }
            if self.has_relic(rel::FAKE_VENERABLE_TEA_SET) {
                self.relic_props.insert(rel::FAKE_VENERABLE_TEA_SET, 1);
            }
        }
        match rt {
            ROOM_M => self.enter_hallway(),
            ROOM_E => self.enter_elite(),
            ROOM_R => self.open_rest(true),
            ROOM_S => self.open_shop(),
            ROOM_T => self.enter_treasure(),
            ROOM_Q => self.enter_unknown(prev_room),
            _ => self.open_map(),
        }
    }

    fn enter_hallway(&mut self) {
        let d = data();
        let pool = if self.weak_left > 0 {
            self.weak_left -= 1;
            &d.enc_weak[self.act_idx as usize]
        } else {
            &d.enc_regular[self.act_idx as usize]
        };
        let last_tag = if (self.last_hallway as usize) < d.enc_tags.len() { d.enc_tags[self.last_hallway as usize] } else { 0 };
        let cands: Vec<u16> = pool.iter().copied()
            .filter(|&e| e != self.last_hallway && (last_tag == 0 || d.enc_tags[e as usize] & last_tag == 0))
            .collect();
        let e_id = if cands.is_empty() { pool[next_usize(&mut self.rng, pool.len())] } else { cands[next_usize(&mut self.rng, cands.len())] };
        self.last_hallway = e_id;
        self.start_combat(CombatKind::Hallway, e_id, true);
    }

    fn enter_elite(&mut self) {
        let rem = self.remaining_elites();
        let e_id = rem[next_usize(&mut self.rng, rem.len())];
        self.elites_fought_act.push(e_id);
        self.start_combat(CombatKind::Elite, e_id, true);
    }

    fn enter_boss(&mut self) {
        self.floor += 1;
        self.bag.maybe_purge_late_act3(self.floor);
        self.last_room = ROOM_B;
        self.lava_lamp_clean = false;
        let b = self.current_boss();
        self.start_combat(CombatKind::Boss, b, true);
    }

    fn start_combat(&mut self, kind: CombatKind, encounter: u16, grant_rewards: bool) {
        // NOTE: NO PANTOGRAPH pre-heal here — sts2sim fires Pantograph::before_combat_start once!
        let mut fur = false;
        if self.has_relic(rel::FUR_COAT)
            && self.fur_coat_act == self.act as i8
            && matches!(kind, CombatKind::Hallway | CombatKind::Elite)
            && self.row < MAX_MAP_ROWS
            && self.col < MAP_COLS
            && self.fur_coat_nodes[self.row][self.col]
        {
            fur = true;
            self.fur_coat_nodes[self.row][self.col] = false;
        }
        let cseed = splitmix64(&mut self.rng);
        self.pending_combat = Some(PendingCombat { kind, encounter, seed: cseed, hp_start: self.hp, fur_coat: fur, grant_rewards });
        self.stage = Stage::Combat;
        self.options.clear();
    }

    fn enter_treasure(&mut self) {
        // SpoilsMap quest card: +600 gold in Act 2+ Treasure room and removes itself from deck!
        if self.act >= 1 {
            if let Some(pos) = self.deck.iter().position(|c| c.cid == cid::SPOILS_MAP) {
                self.add_gold_macro(600);
                self.deck.remove(pos);
            }
        }
        // SilverCrucible: 1st Treasure chest is empty!
        if self.has_relic(rel::SILVER_CRUCIBLE) && self.silver_crucible_chests == 0 {
            self.silver_crucible_chests = 1;
            self.drain_queue_or_map();
            return;
        }
        let raw_g = next_range_i32(&mut self.rng, 42, 52);
        self.add_gold_macro(((raw_g as f32) * 0.75) as i32);
        let r_id = self.bag.draw_shared_weighted(&mut self.rng);
        self.grant_relic(r_id);
        self.drain_queue_or_map();
    }

    fn enter_unknown(&mut self, prev_room: u8) {
        let maw_active = self.has_relic(rel::MAW_BANK) && *self.relic_props.get(&rel::MAW_BANK).unwrap_or(&0) == 0;
        // DowsingRod quest: after 4 ? rooms transform DOWSING -> ABUNDANCE
        let has_dowsing = self.deck.iter().any(|c| c.cid == cid::DOWSING);
        if has_dowsing {
            self.dowsing_rooms = self.dowsing_rooms.saturating_add(1);
            if self.dowsing_rooms >= 4 {
                if let Some(c) = self.deck.iter_mut().find(|c| c.cid == cid::DOWSING) {
                    c.cid = cid::ABUNDANCE;
                }
            }
        }
        // LanternKey: in Act 3 (act == 2), every ? room is an Event and the next is WarHistorianRepy!
        let has_lantern = self.act == 2 && self.deck.iter().any(|c| c.cid == cid::LANTERN_KEY);
        if has_lantern {
            if maw_active {
                self.add_gold_macro(12);
            }
            if let Some(&eid) = data().event_by_id.get("WarHistorianRepy") {
                if !self.visited_events.contains(&eid) {
                    self.visited_events.insert(eid);
                    let opts = data().events[eid as usize].options.clone();
                    self.build_event_options(eid, opts);
                    return;
                }
            }
            self.open_random_event();
            return;
        }
        // GoldenCompass: all ? rooms in this Act are Events!
        if self.golden_compass_act == self.act as i8 {
            if maw_active {
                self.add_gold_macro(12);
            }
            self.open_random_event();
            return;
        }
        let block_monster = self.has_relic(rel::JUZU_BRACELET) || (has_dowsing && self.dowsing_rooms >= 3);
        let block_shop = prev_room == ROOM_S;
        let pm = if block_monster { 0.0 } else { self.unknown_odds[0] };
        let ps = if block_shop { 0.0 } else { self.unknown_odds[1] };
        let pt = self.unknown_odds[2];
        let u = next_f32(&mut self.rng);
        if u < pm {
            self.unknown_odds[0] = 0.10;
            if !block_shop { self.unknown_odds[1] += 0.03; }
            self.unknown_odds[2] += 0.02;
            self.enter_hallway();
        } else if u < pm + ps {
            if !block_monster { self.unknown_odds[0] += 0.10; }
            self.unknown_odds[1] = 0.03;
            self.unknown_odds[2] += 0.02;
            if maw_active { self.add_gold_macro(12); }
            self.open_shop();
        } else if u < pm + ps + pt {
            if !block_monster { self.unknown_odds[0] += 0.10; }
            if !block_shop { self.unknown_odds[1] += 0.03; }
            self.unknown_odds[2] = 0.02;
            if maw_active { self.add_gold_macro(12); }
            self.enter_treasure();
        } else {
            if !block_monster { self.unknown_odds[0] += 0.10; }
            if !block_shop { self.unknown_odds[1] += 0.03; }
            self.unknown_odds[2] += 0.02;
            if maw_active { self.add_gold_macro(12); }
            self.open_random_event();
        }
    }

    fn open_rest(&mut self, fresh_entry: bool) {
        if fresh_entry {
            self.rest_taken = 0;
        }
        self.screen = SCR_REST;
        self.stage = Stage::Decision;
        self.options.clear();
        let mhp_f = self.max_hp.max(1) as f32;
        let hp_frac = self.hp as f32 / mhp_f;
        let can_heal = self.rest_taken & 1 == 0;
        if can_heal {
            // Exact C# truncation: floor(max_hp * 0.30) + RegalPillow(15)
            let heal_amt = ((mhp_f * 0.30) as i32).max(1) + if self.has_relic(rel::REGAL_PILLOW) { 15 } else { 0 };
            self.options.push(MacroOption {
                kind: OPT_HEAL, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: 0, event_id: 0, price: 0,
                nums: [heal_amt as f32 / mhp_f, hp_frac, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RestHeal,
            });
        }
        let n_upg = self.upgradable_count();
        let can_smith = n_upg > 0 && (self.rest_taken & 2 == 0);
        if can_smith {
            self.options.push(MacroOption {
                kind: OPT_UPGRADE, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: 0, event_id: 0, price: 0,
                nums: [n_upg.min(20) as f32 / 20.0, hp_frac, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RestSmith,
            });
        }
        if self.has_relic(rel::GIRYA) && *self.relic_props.get(&rel::GIRYA).unwrap_or(&0) < 3 && (self.rest_taken & 4 == 0) {
            let gv = *self.relic_props.get(&rel::GIRYA).unwrap_or(&0) as f32 / 3.0;
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::GIRYA + 1, nums: [0.0, 1.0, gv, 0.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Lift), ..MacroOption::skip()
            });
        }
        if self.has_relic(rel::SHOVEL) && (self.rest_taken & 8 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::SHOVEL + 1, nums: [1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Dig), ..MacroOption::skip()
            });
        }
        if self.has_relic(rel::BYRDPIP) && *self.relic_props.get(&rel::BYRDPIP).unwrap_or(&0) >= 6 && (self.rest_taken & 16 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::BYRDPIP + 1, nums: [1.0, 1.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Evolve), ..MacroOption::skip()
            });
        }
        if self.has_relic(rel::MEAT_CLEAVER) && self.removable_count() >= 2 && (self.rest_taken & 32 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::MEAT_CLEAVER + 1, nums: [0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Cook), ..MacroOption::skip()
            });
        }
        if self.has_relic(rel::PUMPKIN_CANDLE) && (self.rest_taken & 64 == 0) {
            let pc = *self.relic_props.get(&rel::PUMPKIN_CANDLE).unwrap_or(&0) as f32 / 10.0;
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::PUMPKIN_CANDLE + 1, nums: [0.0, 0.5, pc, 1.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Kindle), ..MacroOption::skip()
            });
        }
        if self.deck.iter().any(|c| c.enchant == e1(ench::CLONE)) && (self.rest_taken & 128 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, enchant_id: e1(ench::CLONE), nums: [0.5, 0.0, 0.0, 1.0, 0.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Clone), ..MacroOption::skip()
            });
        }
        if self.deck.iter().any(|c| c.cid == cid::BYRDONIS_EGG) && !self.has_relic(rel::BYRDPIP) && (self.rest_taken & 256 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, card_id: cid::BYRDONIS_EGG + 1, nums: [0.5, 0.5, 0.0, 0.0, 1.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Hatch), ..MacroOption::skip()
            });
        }
        if self.has_relic(rel::WUPPY) && self.wuppy_hp < self.wuppy_max_hp && (self.rest_taken & 512 == 0) {
            self.options.push(MacroOption {
                kind: OPT_REST_SPECIAL, relic_id: rel::WUPPY + 1, nums: [self.wuppy_hp as f32 / self.wuppy_max_hp.max(1) as f32, 0.0, 0.0, 0.0, 1.0, 0.0],
                payload: OptPayload::RestSpecial(RestTag::Restore), ..MacroOption::skip()
            });
        }
        if self.options.is_empty() || !fresh_entry {
            self.options.push(MacroOption::skip());
        }
    }

    fn finish_rest_option(&mut self, bit: u16) {
        self.rest_taken |= bit;
        // MINIATURE_TENT: allows choosing ALL remaining distinct rest site options!
        if self.has_relic(rel::MINIATURE_TENT) {
            self.open_rest(false);
            if self.options.len() <= 1 {
                // Only Skip left — proceed directly to queued rewards / map
                self.drain_queue_or_map();
            }
        } else {
            self.drain_queue_or_map();
        }
    }

    fn shop_mult(&self) -> f32 {
        if self.has_relic(rel::LORDS_PARASOL) { return 0.0; }
        let mut m = 1.0f32;
        if self.has_relic(rel::MEMBERSHIP_CARD) { m *= 0.5; }
        if self.has_relic(rel::THE_COURIER) { m *= 0.8; }
        m
    }

    fn make_shop_card(&mut self, slot: usize, sale: bool) -> ShopItem {
        let d = data();
        let colorless = slot >= 5;
        let req_ct = match slot {
            0 | 1 => Some(CardType::Attack),
            2 | 3 => Some(CardType::Skill),
            4 => Some(CardType::Power),
            _ => None,
        };
        let forced_rar = if colorless { Some(if slot == 5 { 1 } else { 2 }) } else { None };
        let (cid_i, base_upg) = self.draw_card(3, forced_rar, None, colorless, false, req_ct);
        let (upg, en, en_amt) = self.preview_card_mods(cid_i, base_upg, 0, 0);
        let base = match d.card_rarity_cat[cid_i as usize] { 3 => 150.0, 2 => 75.0, _ => 50.0 };
        let jitter = 0.95 + 0.10 * next_f32(&mut self.rng);
        let mut pr = base * jitter * if colorless { 1.15 } else { 1.0 };
        if sale { pr *= 0.5; }
        ShopItem { stocked: true, id: cid_i, upgrade: upg, enchant: en, enchant_amt: en_amt, base_price: pr }
    }

    fn make_shop_relic(&mut self, shop_rarity_slot: bool) -> ShopItem {
        let d = data();
        let rid = if shop_rarity_slot { self.bag.draw_for_shop(RAR_SHOP) } else { self.bag.draw_shop_weighted(&mut self.rng) };
        let base = match d.relic_rarity[rid as usize] { RAR_RARE => 275.0, RAR_UNCOMMON => 225.0, RAR_SHOP => 200.0, _ => 175.0 };
        let pr = base * (0.85 + 0.30 * next_f32(&mut self.rng));
        ShopItem { stocked: true, id: rid, upgrade: 0, enchant: 0, enchant_amt: 0, base_price: pr }
    }

    fn make_shop_potion(&mut self, avoid: &[u16]) -> ShopItem {
        let d = data();
        let mut pid = self.draw_potion();
        for _ in 0..8 {
            if !avoid.contains(&pid) { break; }
            pid = self.draw_potion();
        }
        let base = match d.potion_rarity[pid as usize] { RAR_RARE => 100.0, RAR_UNCOMMON => 75.0, _ => 50.0 };
        let pr = base * (0.95 + 0.10 * next_f32(&mut self.rng));
        ShopItem { stocked: true, id: pid, upgrade: 0, enchant: 0, enchant_amt: 0, base_price: pr }
    }

    fn open_shop(&mut self) {
        // MealTicket heals +15 on ANY shop entry (including ? -> Shop)!
        if self.has_relic(rel::MEAL_TICKET) {
            self.heal(15);
        }
        let mut cards = Vec::with_capacity(7);
        let sale_slot = next_usize(&mut self.rng, 5);
        for slot in 0..7 {
            cards.push(self.make_shop_card(slot, slot == sale_slot));
        }
        let mut relics = Vec::with_capacity(3);
        for slot in 0..3 {
            relics.push(self.make_shop_relic(slot == 2));
        }
        let mut potions = Vec::with_capacity(3);
        let mut seen_p: Vec<u16> = Vec::with_capacity(3);
        for _ in 0..3 {
            let item = self.make_shop_potion(&seen_p);
            seen_p.push(item.id);
            potions.push(item);
        }
        let rem_base = 100 + 50 * self.removals;
        // LordsParasol: automatically takes all shop items for 0g + forces 1 removal (no infinite removals!)
        if self.has_relic(rel::LORDS_PARASOL) {
            for c in &cards {
                self.add_card_to_deck(MacroCard { cid: c.id, upgrade: 0, enchant: 0, enchant_amt: 0, growth: 0, props: [0, 0] });
            }
            for r in &relics {
                self.grant_relic(r.id);
            }
            if !self.has_relic(rel::SOZU) {
                for p in &potions {
                    if self.potions.len() < self.max_potion_slots {
                        self.potions.push(p.id);
                    }
                }
            }
            self.shop = None;
            if self.removable_count() > 0 {
                self.removals += 1;
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: 1, cost: 0, ret: ReturnTarget::Queue });
            }
            self.drain_queue_or_map();
            return;
        }
        self.shop = Some(ShopState { cards, relics, potions, rem_stocked: true, rem_base });
        self.rebuild_shop_options();
    }

    fn rebuild_shop_options(&mut self) {
        let Some(ref sh) = self.shop else { self.open_map(); return; };
        let mult = self.shop_mult();
        self.screen = SCR_SHOP;
        self.stage = Stage::Decision;
        self.options.clear();
        self.options.push(MacroOption::skip());
        for (i, c) in sh.cards.iter().enumerate() {
            let price = if mult == 0.0 { 0 } else { (c.base_price * mult).round().max(1.0) as i32 };
            if c.stocked && price <= self.gold && self.options.len() < MAX_OPTIONS - 1 {
                self.options.push(MacroOption {
                    kind: OPT_CARD, card_id: c.id + 1, upgrade: c.upgrade, enchant_id: c.enchant, relic_id: 0, potion_id: 0, event_id: 0,
                    price, nums: [price as f32 / 300.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    payload: OptPayload::ShopCard { slot: i as u8, cid: c.id, upgrade: c.upgrade, enchant: c.enchant, enchant_amt: c.enchant_amt, price },
                });
            }
        }
        for (i, r) in sh.relics.iter().enumerate() {
            let price = if mult == 0.0 { 0 } else { (r.base_price * mult).round().max(1.0) as i32 };
            if r.stocked && price <= self.gold && self.options.len() < MAX_OPTIONS - 1 {
                self.options.push(MacroOption {
                    kind: OPT_RELIC, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: r.id + 1, potion_id: 0, event_id: 0,
                    price, nums: [price as f32 / 300.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    payload: OptPayload::ShopRelic { slot: i as u8, rid: r.id, price },
                });
            }
        }
        if !self.has_relic(rel::SOZU) && self.potions.len() < self.max_potion_slots {
            for (i, p) in sh.potions.iter().enumerate() {
                let price = if mult == 0.0 { 0 } else { (p.base_price * mult).round().max(1.0) as i32 };
                if p.stocked && price <= self.gold && self.options.len() < MAX_OPTIONS - 1 {
                    self.options.push(MacroOption {
                        kind: OPT_POTION, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: p.id + 1, event_id: 0,
                        price, nums: [price as f32 / 300.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                        payload: OptPayload::ShopPotion { slot: i as u8, pid: p.id, price },
                    });
                }
            }
        }
        let rem_price = if mult == 0.0 { 0 } else { (sh.rem_base as f32 * mult).round().max(1.0) as i32 };
        if sh.rem_stocked && rem_price <= self.gold && self.removable_count() > 0 && self.options.len() < MAX_OPTIONS {
            self.options.push(MacroOption {
                kind: OPT_REMOVE, card_id: 0, upgrade: 0, enchant_id: 0, relic_id: 0, potion_id: 0, event_id: 0,
                price: rem_price, nums: [rem_price as f32 / 300.0, 1.0, 0.0, 0.0, 0.0, 0.0],
                payload: OptPayload::ShopRemove { price: rem_price },
            });
        }
    }

    fn open_random_event(&mut self) {
        let mask = self.eligible_event_mask();
        let elig: Vec<u16> = mask.iter().enumerate().filter(|(_, &v)| v > 0.5).map(|(i, _)| i as u16).collect();
        if elig.is_empty() {
            self.enter_hallway();
            return;
        }
        let eid = elig[next_usize(&mut self.rng, elig.len())];
        self.visited_events.insert(eid);
        self.open_event_by_id(eid);
    }

    fn open_event_by_id(&mut self, eid: u16) {
        let d = data();
        let ev_name = d.events.get(eid as usize).map(|e| e.id.as_str()).unwrap_or("");
        self.active_event_id = eid;
        match ev_name {
            "FakeMerchant" => {
                self.open_fake_merchant();
                return;
            }
            "EndlessConveyor" => {
                self.conveyor_grabs = 0;
                let opts = self.roll_conveyor_options(true);
                self.build_event_options(eid, opts);
                return;
            }
            "AbyssalBaths" => {
                self.abyssal_dmg = 3;
            }
            "SlipperyBridge" => {
                self.slippery_dmg = 3;
                self.slippery_idx = self.pick_random_non_basic_idx(None);
            }
            _ => {}
        }
        let opts = d.events[eid as usize].options.clone();
        self.build_event_options(eid, opts);
    }

    fn open_fake_merchant(&mut self) {
        let mut pool = vec![
            rel::FAKE_ANCHOR,
            rel::FAKE_BLOOD_VIAL,
            rel::FAKE_HAPPY_FLOWER,
            rel::FAKE_LEES_WAFFLE,
            rel::FAKE_MANGO,
            rel::FAKE_ORICHALCUM,
            rel::FAKE_SNECKO_EYE,
            rel::FAKE_STRIKE_DUMMY,
            rel::FAKE_VENERABLE_TEA_SET,
        ];
        pool.retain(|r| !self.relics.contains(r));
        for i in (1..pool.len()).rev() {
            let j = next_usize(&mut self.rng, i + 1);
            pool.swap(i, j);
        }
        self.fake_shop_relics = pool.into_iter().take(6).map(|r| (r, true)).collect();
        self.rebuild_fake_merchant_options();
    }

    fn rebuild_fake_merchant_options(&mut self) {
        self.screen = SCR_EVENT;
        self.stage = Stage::Decision;
        self.options.clear();
        self.options.push(MacroOption::skip());
        for (slot, &(rid, stocked)) in self.fake_shop_relics.iter().enumerate() {
            if stocked && self.gold >= 50 && self.options.len() < MAX_OPTIONS - 1 {
                self.options.push(MacroOption {
                    kind: OPT_RELIC, card_id: 0, upgrade: 0, enchant_id: 0,
                    relic_id: rid + 1, potion_id: 0, event_id: self.active_event_id + 1, price: 50,
                    nums: [-0.5, 0.0, 0.0, 1.0, 0.0, 0.08 * (slot + 1) as f32],
                    payload: OptPayload::FakeShopRelic { slot: slot as u8, rid, price: 50 },
                });
            }
        }
        // Throwing a Foul Potion starts FAKE_MERCHANT_EVENT_ENCOUNTER (300g + FakeMerchant's Rug + unsold relics)
        if self.potions.contains(&pot::FOUL_POTION) && self.options.len() < MAX_OPTIONS {
            self.options.push(MacroOption {
                kind: OPT_EVENT, card_id: 0, upgrade: 0, enchant_id: 0,
                relic_id: rel::FAKE_MERCHANTS_RUG + 1, potion_id: pot::FOUL_POTION + 1,
                event_id: self.active_event_id + 1, price: 0,
                nums: [3.0, 0.0, 0.0, 2.0, 0.0, 1.0],
                payload: OptPayload::FakeShopFight,
            });
        }
    }

    fn roll_conveyor_options(&mut self, initial: bool) -> Vec<Value> {
        let d = data();
        let all = &d.events[self.active_event_id as usize].options;
        let dishes: Vec<Value> = all.iter().filter(|o| {
            let k = o["key"].as_str().unwrap_or("");
            k != "LOCKED" && k != "OBSERVE_CHEF" && !o["locked"].as_bool().unwrap_or(false)
        }).cloned().collect();
        let mut out = Vec::new();
        if !dishes.is_empty() && self.gold >= 40 && self.conveyor_grabs < 5 {
            let dish = dishes[next_usize(&mut self.rng, dishes.len())].clone();
            out.push(dish);
        }
        if initial {
            if let Some(obs) = all.iter().find(|o| o["key"].as_str() == Some("OBSERVE_CHEF")) {
                out.push(obs.clone());
            }
        } else {
            out.push(serde_json::json!({"key": "LEAVE", "label": "Leave", "effects": [], "exit": true}));
        }
        out
    }

    fn pick_random_non_basic_idx(&mut self, exclude: Option<usize>) -> Option<usize> {
        let d = data();
        let cands: Vec<usize> = self.deck.iter().enumerate()
            .filter(|&(i, c)| Self::is_card_removable(c) && !d.card_is_basic[c.cid as usize] && Some(i) != exclude)
            .map(|(i, _)| i)
            .collect();
        if !cands.is_empty() {
            Some(cands[next_usize(&mut self.rng, cands.len())])
        } else {
            let fall: Vec<usize> = self.deck.iter().enumerate()
                .filter(|&(i, c)| Self::is_card_removable(c) && Some(i) != exclude)
                .map(|(i, _)| i)
                .collect();
            if fall.is_empty() { None } else { Some(fall[next_usize(&mut self.rng, fall.len())]) }
        }
    }

    fn parse_ctype_str(s: &str) -> Option<CardType> {
        match s {
            "Attack" => Some(CardType::Attack),
            "Skill" => Some(CardType::Skill),
            "Power" => Some(CardType::Power),
            _ => None,
        }
    }

    fn event_option_eligible(&self, opt: &Value) -> bool {
        if opt["locked"].as_bool().unwrap_or(false) {
            return false;
        }
        let d = data();
        if let Some(slot) = opt["slot"].as_u64() {
            if (slot as usize) >= self.potions.len() {
                return false;
            }
        }
        if let Some(effs) = opt["effects"].as_array() {
            let mut gold_need = 0i32;
            for ef in effs {
                if let Some(g) = ef["gold"].as_i64() {
                    if g < 0 {
                        gold_need += (-g) as i32;
                    }
                } else if let Some(arr) = ef["gold"].as_array() {
                    let lo = arr.first().and_then(|x| x.as_i64()).unwrap_or(0);
                    let hi = arr.last().and_then(|x| x.as_i64()).unwrap_or(lo);
                    // Negative range e.g. [-99, -51]: need at least min(|lo|, |hi|) gold
                    if lo < 0 && hi < 0 {
                        gold_need += (-hi).min(-lo) as i32;
                    }
                }
                if let Some(pslot) = ef["potion_remove"].as_u64() {
                    if (pslot as usize) >= self.potions.len() {
                        return false;
                    }
                } else if ef.get("potion_remove").is_some() && self.potions.is_empty() {
                    return false;
                }
                if ef.get("relic_remove").is_some() && self.tradable_relic_count() == 0 {
                    return false;
                }
                if let Some(obj) = ef["card_remove"].as_object() {
                    let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1) as usize;
                    let m = obj.get("match").and_then(|x| x.as_str()).unwrap_or("");
                    if m == "STRIKE_" && self.basic_strike_count() < n {
                        return false;
                    } else if m == "DEFEND_" && self.basic_defend_count() < n {
                        return false;
                    } else if m == "LANTERN_KEY" && !self.deck.iter().any(|c| c.cid == cid::LANTERN_KEY) {
                        return false;
                    } else if m.is_empty() && self.removable_count() == 0 {
                        return false;
                    }
                }
                if let Some(obj) = ef["card_transform"].as_object() {
                    if obj.get("basic").and_then(|x| x.as_bool()).unwrap_or(false)
                        && (self.basic_strike_count() + self.basic_defend_count() == 0)
                    {
                        return false;
                    }
                }
                if let Some(obj) = ef["card_enchant"].as_object() {
                    if let Some(en_s) = obj.get("id").or_else(|| obj.get("enchant")).and_then(|x| x.as_str()) {
                        if let Some(&e_id) = d.ench_by_name.get(en_s) {
                            let ct = obj.get("type").and_then(|x| x.as_str()).and_then(Self::parse_ctype_str);
                            let any_ok = self.deck.iter().any(|c| {
                                can_enchant_card(c.cid, c.enchant, e_id) && ct.map_or(true, |t| content::card_def(c.cid).ctype == t)
                            });
                            if !any_ok {
                                return false;
                            }
                        }
                    }
                }
            }
            if gold_need > 0 && self.gold < gold_need {
                return false;
            }
        }
        true
    }

    fn build_event_options(&mut self, eid: u16, opts: Vec<Value>) {
        let d = data();
        self.active_event_id = eid;
        self.active_event_opts = opts;
        self.screen = SCR_EVENT;
        self.stage = Stage::Decision;
        self.options.clear();
        let ev_name = d.events.get(eid as usize).map(|e| e.id.as_str()).unwrap_or("");
        for (idx, opt) in self.active_event_opts.iter().enumerate() {
            if self.options.len() >= MAX_OPTIONS {
                break;
            }
            if !self.event_option_eligible(opt) {
                continue;
            }
            let mut g_d = 0.0f32;
            let mut hp_d = 0.0f32;
            let mut mhp_d = 0.0f32;
            let mut rel_sig = 0.0f32;
            let mut card_sig = 0.0f32;
            let mut risk_sig = 0.0f32;
            let mut cid_tok = 0u16;
            let mut rid_tok = 0u16;
            let mut pid_tok = 0u16;
            let mut enc_tok = 0u8;
            if let Some(effs) = opt["effects"].as_array() {
                for ef in effs {
                    if let Some(g) = ef["gold"].as_f64() {
                        g_d += g as f32;
                    } else if let Some(arr) = ef["gold"].as_array() {
                        let lo = arr.first().and_then(|x| x.as_f64()).unwrap_or(0.0);
                        let hi = arr.last().and_then(|x| x.as_f64()).unwrap_or(lo);
                        g_d += ((lo + hi) * 0.5) as f32;
                    }
                    if let Some(gs) = ef["gold_set"].as_f64() {
                        g_d += gs as f32 - self.gold as f32;
                    }
                    if let Some(h) = ef["hp"].as_f64() {
                        hp_d += h as f32;
                    } else if let Some(arr) = ef["hp"].as_array() {
                        let lo = arr.first().and_then(|x| x.as_f64()).unwrap_or(0.0);
                        let hi = arr.last().and_then(|x| x.as_f64()).unwrap_or(lo);
                        hp_d += ((lo + hi) * 0.5) as f32;
                    }
                    if let Some(hf) = ef["hp_frac"].as_f64() {
                        hp_d += hf as f32 * self.max_hp as f32;
                    }
                    if let Some(mh) = ef["max_hp"].as_f64() {
                        mhp_d += mh as f32;
                    }
                    if let Some(mhs) = ef["max_hp_set"].as_f64() {
                        mhp_d += mhs as f32 - self.max_hp as f32;
                    }
                    if let Some(rs) = ef["relic"].as_str() {
                        rel_sig += 1.0;
                        if rid_tok == 0 {
                            if let Some(&r) = d.relic_by_name.get(rs) { rid_tok = r + 1; }
                        }
                    }
                    if ef.get("relic_random").is_some() || ef.get("relic_one_of").is_some() {
                        rel_sig += 1.0;
                    }
                    if ef.get("relic_remove").is_some() {
                        rel_sig -= 1.0;
                    }
                    if let Some(pv) = ef.get("potion") {
                        rel_sig += 0.5;
                        let pnm = pv.as_str().or_else(|| pv["id"].as_str());
                        if pid_tok == 0 {
                            if let Some(s) = pnm {
                                if let Some(&p) = d.potion_by_name.get(s) { pid_tok = p + 1; }
                            }
                        }
                    }
                    if ef.get("potion_random").is_some() { rel_sig += 0.5; }
                    if ef.get("potion_remove").is_some() { rel_sig -= 0.5; }
                    if let Some(cv) = ef.get("card_add") {
                        let cnm = cv.as_str().or_else(|| cv["id"].as_str()).unwrap_or("");
                        let is_c = d.card_by_name.get(cnm).is_some_and(|&ci| d.card_is_curse[ci as usize]);
                        card_sig += if is_c { -1.2 } else { 1.0 };
                        if cid_tok == 0 {
                            if let Some(&ci) = d.card_by_name.get(cnm) { cid_tok = ci + 1; }
                        }
                    }
                    if ef.get("card_add_random").is_some() || ef.get("card_add_one_of").is_some() { card_sig += 1.0; }
                    if ef.get("card_upgrade").is_some() || ef.get("card_upgrade_random").is_some() { card_sig += 0.6; }
                    if ef.get("card_downgrade_random").is_some() { card_sig -= 0.8; }
                    if ef.get("card_remove").is_some() { card_sig -= 0.6; }
                    if ef.get("card_transform").is_some() { card_sig -= 0.3; }
                    if ef.get("card_duplicate_all").is_some() { card_sig += 1.5; }
                    if let Some(ev) = ef.get("card_enchant") {
                        card_sig += 0.8;
                        if enc_tok == 0 {
                            if let Some(es) = ev["id"].as_str() {
                                if let Some(&e) = d.ench_by_name.get(es.to_uppercase().as_str()) { enc_tok = e; }
                            }
                        }
                    }
                    if ef.get("fight").is_some() { risk_sig += 1.0; }
                }
            }
            if hp_d < 0.0 && (-hp_d) >= self.hp as f32 {
                risk_sig = risk_sig.max(1.0);
            }
            if ev_name == "Trial" && opt["key"].as_str() == Some("DOUBLE_DOWN") {
                hp_d = -1000.0;
                risk_sig = 2.0;
            }
            let slot_sig = risk_sig + 0.08 * (idx + 1) as f32;
            self.options.push(MacroOption {
                kind: OPT_EVENT, card_id: cid_tok, upgrade: 0, enchant_id: enc_tok, relic_id: rid_tok, potion_id: pid_tok,
                event_id: eid + 1, price: 0,
                nums: [g_d / 100.0, hp_d / 40.0, mhp_d / 15.0, rel_sig, card_sig, slot_sig],
                payload: OptPayload::EventOpt { opt_idx: idx as u16 },
            });
        }
        if self.options.is_empty() {
            self.drain_queue_or_map();
        }
    }

    fn apply_event_option(&mut self, opt_idx: usize) -> bool {
        let Some(opt) = self.active_event_opts.get(opt_idx).cloned() else { return false; };
        let d = data();
        let ev_name = d.events.get(self.active_event_id as usize).map(|e| e.id.as_str()).unwrap_or("");
        let key = opt["key"].as_str().unwrap_or("");

        // Special event overrides matching exact C# behavior
        if ev_name == "Trial" && key == "DOUBLE_DOWN" {
            self.die();
            return true;
        }
        if ev_name == "WuppyInTrouble" && key == "BE_CAUTIOUS" {
            let dmg = ((self.hp as f32) * 0.05).round() as i32;
            self.take_damage(dmg.max(1));
            if !self.done {
                self.grant_relic(rel::WUPPY);
                self.wuppy_hp = 30;
                self.wuppy_max_hp = 60;
            }
            return self.done;
        }
        if ev_name == "DenseVegetation" && key == "REST" {
            let heal_amt = ((self.max_hp as f32) * 0.30) as i32 + if self.has_relic(rel::REGAL_PILLOW) { 15 } else { 0 };
            self.heal(heal_amt.max(1));
            if self.has_relic(rel::STONE_HUMIDIFIER) {
                self.gain_max_hp(5);
            }
            if self.has_relic(rel::DREAM_CATCHER) {
                self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
            }
            if self.has_relic(rel::TINY_MAILBOX) {
                for _ in 0..2 {
                    self.queue.push(QueueItem::PotionReward { pid: None });
                }
            }
            if let Some(&e_id) = d.enc_by_name.get("DENSE_VEGETATION_EVENT_ENCOUNTER") {
                self.start_combat(CombatKind::Event, e_id, true);
                return true;
            }
            return false;
        }
        if ev_name == "AbyssalBaths" && (key == "IMMERSE" || key == "LINGER") {
            self.gain_max_hp(2);
            self.take_damage(self.abyssal_dmg);
            if self.done {
                return true;
            }
            self.abyssal_dmg += 1;
            let next_dmg = self.abyssal_dmg;
            let opts = vec![
                serde_json::json!({"key": "LINGER", "label": "Linger", "effects": [{"max_hp": 2}, {"hp": -next_dmg}]}),
                serde_json::json!({"key": "EXIT_BATHS", "label": "Exit Baths", "effects": [], "exit": true}),
            ];
            self.build_event_options(self.active_event_id, opts);
            return true;
        }
        if ev_name == "SlipperyBridge" {
            if key == "OVERCOME" {
                if let Some(di) = self.slippery_idx.filter(|&i| i < self.deck.len()) {
                    self.deck.remove(di);
                } else if let Some(di) = self.pick_random_non_basic_idx(None) {
                    self.deck.remove(di);
                }
                return false;
            }
            if key.starts_with("HOLD_ON") {
                self.take_damage(self.slippery_dmg);
                if self.done {
                    return true;
                }
                self.slippery_dmg += 1;
                self.slippery_idx = self.pick_random_non_basic_idx(self.slippery_idx);
                let next_dmg = self.slippery_dmg;
                let opts = vec![
                    serde_json::json!({"key": "OVERCOME", "label": "Overcome", "effects": [{"card_remove": {"n": 1, "random": "other"}}]}),
                    serde_json::json!({"key": "HOLD_ON_LOOP", "label": "Hold On", "effects": [{"hp": -next_dmg}]}),
                ];
                self.build_event_options(self.active_event_id, opts);
                return true;
            }
        }
        if ev_name == "EndlessConveyor" {
            if key == "LEAVE" {
                return false;
            }
            if key != "OBSERVE_CHEF" {
                // Apply dish effects WITHOUT the static choice; then offer LEAVE or next rolled dish!
                let effs: Vec<Value> = opt["effects"].as_array().cloned().unwrap_or_default()
                    .into_iter().filter(|ef| ef.get("choice").is_none()).collect();
                self.conveyor_grabs = self.conveyor_grabs.saturating_add(1);
                let halted = self.apply_event_effects(&effs);
                if halted || self.done {
                    return true;
                }
                if self.gold >= 40 && self.conveyor_grabs < 5 {
                    let next_opts = self.roll_conveyor_options(false);
                    if !next_opts.is_empty() {
                        self.build_event_options(self.active_event_id, next_opts);
                        return true;
                    }
                }
                return false;
            }
        }
        if ev_name == "CrystalSphere" {
            let effs = opt["effects"].as_array().cloned().unwrap_or_default();
            let _ = self.apply_event_effects(&effs);
            if self.done {
                return true;
            }
            if key == "UNCOVER_FUTURE" {
                // 3-tool Crystal Sphere expected reward: 1 card choice + 1 potion or 50g
                self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                if next_usize(&mut self.rng, 2) == 0 {
                    self.queue.push(QueueItem::PotionReward { pid: None });
                } else {
                    self.add_gold_macro(50);
                }
            } else if key == "PAYMENT_PLAN" {
                // 6-tool Crystal Sphere expected reward: 1 relic + 1 card choice + 1 potion + 75g
                let rid = self.bag.draw_weighted(&mut self.rng);
                self.grant_relic(rid);
                self.add_gold_macro(75);
                self.queue.push(QueueItem::PotionReward { pid: None });
                self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
            }
            return false;
        }

        let effs = opt["effects"].as_array().cloned().unwrap_or_default();
        self.apply_event_effects(&effs)
    }

    fn apply_event_effects(&mut self, effs: &[Value]) -> bool {
        let d = data();
        let mut removed_pot_rar: Option<u8> = None;
        for ef in effs {
            if self.done { return true; }
            if let Some(h) = ef["hp"].as_i64() {
                if h >= 0 { self.heal(h as i32); } else { self.take_damage(-h as i32); }
            } else if let Some(arr) = ef["hp"].as_array() {
                let lo = arr.first().and_then(|x| x.as_i64()).unwrap_or(0) as i32;
                let hi = arr.last().and_then(|x| x.as_i64()).unwrap_or(lo as i64) as i32;
                let v = next_range_i32(&mut self.rng, lo.min(hi), lo.max(hi));
                if v >= 0 { self.heal(v); } else { self.take_damage(-v); }
            }
            if let Some(hf) = ef["hp_frac"].as_f64() {
                let amt = (self.max_hp as f32 * hf.abs() as f32).round() as i32;
                if hf >= 0.0 { self.heal(amt); } else { self.take_damage(amt); }
            }
            if let Some(mh) = ef["max_hp"].as_i64() {
                self.gain_max_hp(mh as i32);
            }
            if let Some(mhs) = ef["max_hp_set"].as_i64() {
                self.max_hp = (mhs as i32).max(1);
                self.hp = self.hp.min(self.max_hp);
            }
            if let Some(g) = ef["gold"].as_i64() {
                if g >= 0 { self.add_gold_macro(g as i32); } else { self.gold = (self.gold + g as i32).max(0); }
            } else if let Some(arr) = ef["gold"].as_array() {
                let lo = arr.first().and_then(|x| x.as_i64()).unwrap_or(0) as i32;
                let hi = arr.last().and_then(|x| x.as_i64()).unwrap_or(lo as i64) as i32;
                let v = next_range_i32(&mut self.rng, lo.min(hi), lo.max(hi));
                if v >= 0 { self.add_gold_macro(v); } else { self.gold = (self.gold + v).max(0); }
            }
            if let Some(gs) = ef["gold_set"].as_i64() {
                self.gold = gs.max(0) as i32;
            }
            if let Some(rs) = ef["relic"].as_str() {
                if let Some(&rid) = d.relic_by_name.get(rs) {
                    self.grant_relic(rid);
                }
            }
            if let Some(rr) = ef.get("relic_random") {
                let (n, forced_rar) = if let Some(obj) = rr.as_object() {
                    let cnt = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1);
                    let r_opt = obj.get("rarity").and_then(|x| x.as_str()).and_then(|s| match s {
                        "Common" => Some(RAR_COMMON),
                        "Uncommon" => Some(RAR_UNCOMMON),
                        "Rare" => Some(RAR_RARE),
                        "Shop" => Some(RAR_SHOP),
                        _ => None,
                    });
                    (cnt, r_opt)
                } else {
                    (rr.as_u64().unwrap_or(1), None)
                };
                for _ in 0..n {
                    let rid = match forced_rar {
                        Some(r) => self.bag.draw(r),
                        None => self.bag.draw_weighted(&mut self.rng),
                    };
                    self.grant_relic(rid);
                }
            }
            if let Some(arr) = ef["relic_one_of"].as_array() {
                let cands: Vec<u16> = arr.iter().filter_map(|x| x.as_str()).filter_map(|s| d.relic_by_name.get(s).copied()).collect();
                if !cands.is_empty() {
                    let rid = cands[next_usize(&mut self.rng, cands.len())];
                    self.grant_relic(rid);
                }
            }
            if ef.get("relic_remove").is_some() {
                let cands: Vec<usize> = self.relics.iter().enumerate()
                    .filter(|&(_, &r)| is_tradable_relic(r, self.is_relic_used_up(r)))
                    .map(|(i, _)| i)
                    .collect();
                if !cands.is_empty() {
                    let pos = cands[next_usize(&mut self.rng, cands.len())];
                    self.relics.remove(pos);
                }
            }
            if let Some(ps) = ef["potion"].as_str() {
                if let Some(&pid) = d.potion_by_name.get(ps) {
                    self.queue.push(QueueItem::PotionReward { pid: Some(pid) });
                }
            }
            if let Some(pr) = ef.get("potion_random") {
                if let Some(n) = pr.as_u64() {
                    for _ in 0..n {
                        self.queue.push(QueueItem::PotionReward { pid: None });
                    }
                } else if let Some(obj) = pr.as_object() {
                    let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1);
                    let rar_opt = obj.get("rarity").and_then(|x| x.as_str()).and_then(|s| match s {
                        "Common" => Some(0u8),
                        "Uncommon" => Some(1u8),
                        "Rare" => Some(2u8),
                        _ => None,
                    });
                    for _ in 0..n {
                        let p = self.draw_potion_with_rarity(rar_opt);
                        self.queue.push(QueueItem::PotionReward { pid: Some(p) });
                    }
                }
            }
            if let Some(pr) = ef.get("potion_remove") {
                if let Some(slot) = pr.as_u64() {
                    let si = slot as usize;
                    if si < self.potions.len() {
                        let pid = self.potions.remove(si);
                        removed_pot_rar = Some(d.potion_rarity[pid as usize].min(2));
                    }
                } else if let Some(pid) = self.potions.pop() {
                    removed_pot_rar = Some(d.potion_rarity[pid as usize].min(2));
                }
            }
            if let Some(cs) = ef["card_add"].as_str() {
                if let Some(&id) = d.card_by_name.get(cs) {
                    self.add_card_to_deck(MacroCard::new(id));
                }
            } else if let Some(obj) = ef["card_add"].as_object() {
                if let Some(cs) = obj.get("id").and_then(|x| x.as_str()) {
                    if let Some(&id) = d.card_by_name.get(cs) {
                        let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1);
                        let upg = obj.get("upgrade").or_else(|| obj.get("upgraded")).and_then(|x| x.as_bool()).unwrap_or(false) as u8;
                        for _ in 0..n {
                            self.add_card_to_deck(MacroCard { cid: id, upgrade: upg, ..MacroCard::new(id) });
                        }
                    }
                }
            }
            if let Some(arr) = ef["card_add_one_of"].as_array() {
                let cands: Vec<u16> = arr.iter().filter_map(|x| x.as_str()).filter_map(|s| d.card_by_name.get(s).copied()).collect();
                if !cands.is_empty() {
                    let cid_i = cands[next_usize(&mut self.rng, cands.len())];
                    self.add_card_to_deck(MacroCard::new(cid_i));
                }
            }
            if let Some(obj) = ef["card_add_random"].as_object() {
                let n = obj.get("pick").or_else(|| obj.get("n")).and_then(|x| x.as_u64()).unwrap_or(1) as u8;
                let of = obj.get("of").and_then(|x| x.as_u64()).unwrap_or(0) as u8;
                let pool_s = obj.get("pool").and_then(|x| x.as_str()).unwrap_or("character");
                let colorless = pool_s.eq_ignore_ascii_case("colorless");
                let foreign = CHAR_NAMES.iter().position(|&ch| ch.eq_ignore_ascii_case(pool_s)).map(|ci| ci as u8);
                let cost0 = obj.get("cost0").and_then(|x| x.as_bool()).unwrap_or(false);
                let upg = obj.get("upgraded").or_else(|| obj.get("upgrade")).and_then(|x| x.as_bool()).unwrap_or(false);
                let rar_opt = obj.get("rarity").and_then(|x| x.as_str()).and_then(|s| match s {
                    "Common" => Some(0),
                    "Uncommon" => Some(1),
                    "Rare" => Some(2),
                    "potion" => removed_pot_rar.or_else(|| self.potions.last().map(|&p| d.potion_rarity[p as usize].min(2))),
                    _ => None,
                });
                let ctype_opt = obj.get("type").and_then(|x| x.as_str()).and_then(|s| {
                    if s == "random" {
                        Some([CardType::Attack, CardType::Skill, CardType::Power][next_usize(&mut self.rng, 3)])
                    } else {
                        Self::parse_ctype_str(s)
                    }
                });
                if of >= 2 {
                    for _ in 0..n {
                        self.queue.push(QueueItem::CardReward {
                            source: 4, count: of, forced_rarity: rar_opt, foreign_char: foreign,
                            colorless, upgrade: upg, cost0, forced_ctype: ctype_opt,
                        });
                    }
                } else {
                    for _ in 0..n {
                        let (c, u) = self.draw_card(4, rar_opt, foreign, colorless, cost0, ctype_opt);
                        let final_u = if upg && content::card_def(c).max_upgrade > 0 { 1 } else { u };
                        self.add_card_to_deck(MacroCard { cid: c, upgrade: final_u, ..MacroCard::new(c) });
                    }
                }
            }
            if ef["card_duplicate_all"].as_bool().unwrap_or(false) {
                let snap = self.deck.clone();
                for c in snap {
                    if self.deck.len() >= MAX_DECK { break; }
                    self.add_card_inner(c, true);
                }
            }
            if let Some(n) = ef["card_downgrade_random"].as_u64() {
                for _ in 0..n {
                    let cands: Vec<usize> = self.deck.iter().enumerate()
                        .filter(|(_, c)| c.upgrade > 0)
                        .map(|(i, _)| i)
                        .collect();
                    if cands.is_empty() { break; }
                    let p = cands[next_usize(&mut self.rng, cands.len())];
                    self.deck[p].upgrade -= 1;
                }
            }
            if let Some(obj) = ef["card_remove"].as_object() {
                let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1) as u8;
                let m = obj.get("match").and_then(|x| x.as_str()).unwrap_or("");
                let rand_s = obj.get("random").and_then(|x| x.as_str());
                if m == "LANTERN_KEY" {
                    if let Some(pos) = self.deck.iter().position(|c| c.cid == cid::LANTERN_KEY) {
                        self.deck.remove(pos);
                    }
                } else if m == "STRIKE_" {
                    self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::RemoveBasic(Some(tag::STRIKE)), count: n, cost: 0, ret: ReturnTarget::Queue });
                } else if m == "DEFEND_" {
                    self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::RemoveBasic(Some(tag::DEFEND)), count: n, cost: 0, ret: ReturnTarget::Queue });
                } else if rand_s.is_some() {
                    for _ in 0..n {
                        if let Some(di) = self.pick_random_non_basic_idx(None) {
                            self.deck.remove(di);
                        }
                    }
                } else {
                    self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: n, cost: 0, ret: ReturnTarget::Queue });
                }
            } else if let Some(n) = ef["card_remove"].as_u64() {
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: n as u8, cost: 0, ret: ReturnTarget::Queue });
            }
            if let Some(n) = ef["card_upgrade"].as_u64() {
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Upgrade, count: n as u8, cost: 0, ret: ReturnTarget::Queue });
            } else if ef["card_upgrade"].is_object() {
                let n = ef["card_upgrade"]["n"].as_u64().unwrap_or(1) as u8;
                self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Upgrade, count: n, cost: 0, ret: ReturnTarget::Queue });
            }
            if let Some(v) = ef.get("card_upgrade_random") {
                if v.as_str() == Some("all") {
                    for c in &mut self.deck {
                        let def = content::card_def(c.cid);
                        if c.upgrade < def.max_upgrade && !matches!(def.ctype, CardType::Curse | CardType::Status) {
                            c.upgrade += 1;
                        }
                    }
                } else if let Some(n) = v.as_u64() {
                    self.upgrade_random_cards(n as usize);
                }
            }
            if let Some(ct) = ef.get("card_transform") {
                if let Some(obj) = ct.as_object() {
                    let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1) as u8;
                    let basic = obj.get("basic").and_then(|x| x.as_bool()).unwrap_or(false);
                    if let Some(to_s) = obj.get("to").and_then(|x| x.as_str()) {
                        if let Some(&to_cid) = d.card_by_name.get(to_s) {
                            self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::TransformTo(to_cid, basic), count: n, cost: 0, ret: ReturnTarget::Queue });
                        }
                    } else {
                        self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Transform, count: n, cost: 0, ret: ReturnTarget::Queue });
                    }
                } else {
                    let n = ct.as_u64().unwrap_or(1) as u8;
                    self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Transform, count: n, cost: 0, ret: ReturnTarget::Queue });
                }
            }
            if let Some(obj) = ef["card_enchant"].as_object() {
                if let Some(en_s) = obj.get("id").or_else(|| obj.get("enchant")).and_then(|x| x.as_str()) {
                    if let Some(&e_id) = d.ench_by_name.get(en_s) {
                        let amt = obj.get("amount").and_then(|x| x.as_i64()).unwrap_or(1) as i16;
                        let n = obj.get("n").and_then(|x| x.as_u64()).unwrap_or(1) as u8;
                        let ct = obj.get("type").and_then(|x| x.as_str()).and_then(Self::parse_ctype_str);
                        self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Enchant(e_id, amt, ct), count: n, cost: 0, ret: ReturnTarget::Queue });
                    }
                }
            }
            if let Some(fs) = ef["fight"].as_str() {
                if let Some(&e_id) = d.enc_by_name.get(fs) {
                    let rew = match ef["rewards"].as_str() {
                        Some("none") => false,
                        _ => ef["rewards"].as_bool().unwrap_or(true),
                    };
                    if let Some(ext) = ef["extra"].as_array() {
                        if !ext.is_empty() {
                            self.pending_event_extra = Some(ext.clone());
                        }
                    }
                    self.start_combat(CombatKind::Event, e_id, rew);
                    return true;
                }
            }
            if let Some(p) = ef["chance"].as_f64() {
                let branch = if (next_f32(&mut self.rng) as f64) < p {
                    ef["then"].as_array()
                } else {
                    ef["else"].as_array()
                };
                if let Some(sub) = branch {
                    if self.apply_event_effects(sub) {
                        return true;
                    }
                }
            }
            if let Some(ch) = ef["choice"].as_array() {
                let mut choices = ch.clone();
                // DollRoom::TAKE_SOME_TIME `offered: 2` randomly subsamples 2 of 3 choices!
                if let Some(k) = ef["offered"].as_u64() {
                    let ku = k as usize;
                    if ku > 0 && ku < choices.len() {
                        for i in (1..choices.len()).rev() {
                            let j = next_usize(&mut self.rng, i + 1);
                            choices.swap(i, j);
                        }
                        choices.truncate(ku);
                    }
                }
                self.build_event_options(self.active_event_id, choices);
                return true;
            }
        }
        false
    }

    pub fn step(&mut self, action_idx: usize) {
        if self.done || self.stage != Stage::Decision || self.options.is_empty() {
            return;
        }
        let ai = action_idx.min(self.options.len() - 1);
        let opt = self.options[ai];
        match opt.payload {
            OptPayload::Skip => match self.screen {
                SCR_SHOP => { self.shop = None; self.drain_queue_or_map(); }
                SCR_CARD_REWARD => { self.active_card_reward = None; self.drain_queue_or_map(); }
                SCR_REST => { self.drain_queue_or_map(); }
                _ => { self.drain_queue_or_map(); }
            },
            OptPayload::Map { row, col, winged } => {
                if winged && self.winged_charges > 0 {
                    self.winged_charges -= 1;
                }
                self.row = row as usize;
                self.col = col as usize;
                let rt = self.map.rtype[self.row][self.col];
                self.enter_room(rt);
            }
            OptPayload::RewardCard { cid: id, upgrade, enchant, enchant_amt } => {
                self.active_card_reward = None;
                self.add_card_to_deck(MacroCard { cid: id, upgrade, enchant, enchant_amt, growth: 0, props: [0, 0] });
                self.drain_queue_or_map();
            }
            OptPayload::RewardReroll => {
                if let Some(spec) = self.active_card_reward {
                    self.card_reward_rerolled = true;
                    self.open_card_reward(spec);
                } else {
                    self.drain_queue_or_map();
                }
            }
            OptPayload::RewardSacrifice => {
                self.active_card_reward = None;
                let sc = *self.relic_props.get(&rel::PAELS_WING).unwrap_or(&0) + 1;
                self.relic_props.insert(rel::PAELS_WING, sc);
                if sc % 2 == 0 {
                    let r_id = self.bag.draw_weighted(&mut self.rng);
                    self.grant_relic(r_id);
                }
                self.drain_queue_or_map();
            }
            OptPayload::ShopCard { slot, cid: id, price, .. } => {
                self.gold = (self.gold - price).max(0);
                if price > 0 && self.has_relic(rel::MAW_BANK) {
                    self.relic_props.insert(rel::MAW_BANK, 1);
                }
                let courier = self.has_relic(rel::THE_COURIER);
                if courier {
                    let repl = self.make_shop_card(slot as usize, false);
                    if let Some(ref mut sh) = self.shop {
                        if let Some(it) = sh.cards.get_mut(slot as usize) {
                            *it = repl;
                        }
                    }
                } else if let Some(ref mut sh) = self.shop {
                    if let Some(it) = sh.cards.get_mut(slot as usize) {
                        it.stocked = false;
                    }
                }
                // Pass base upgrade=0/enchant=0 so add_card_to_deck applies Egg & FresnelLens exactly once!
                self.add_card_to_deck(MacroCard::new(id));
                self.rebuild_shop_options();
            }
            OptPayload::ShopRelic { slot, rid, price } => {
                self.gold = (self.gold - price).max(0);
                if price > 0 && self.has_relic(rel::MAW_BANK) {
                    self.relic_props.insert(rel::MAW_BANK, 1);
                }
                let had_courier = self.has_relic(rel::THE_COURIER);
                if had_courier {
                    let repl = self.make_shop_relic(slot == 2);
                    if let Some(ref mut sh) = self.shop {
                        if let Some(it) = sh.relics.get_mut(slot as usize) {
                            *it = repl;
                        }
                    }
                } else if let Some(ref mut sh) = self.shop {
                    if let Some(it) = sh.relics.get_mut(slot as usize) {
                        it.stocked = false;
                    }
                }
                self.grant_relic(rid);
                // Drain ALL queued relic rewards (Orrery 5 cards, Cauldron 5 potions, EmptyCage 2 removals, etc.) and return to Shop!
                if !self.queue.is_empty() {
                    self.queue.insert(0, QueueItem::ReturnToShop);
                    self.drain_queue_or_map();
                    return;
                }
                self.rebuild_shop_options();
            }
            OptPayload::ShopPotion { slot, pid, price } => {
                self.gold = (self.gold - price).max(0);
                if price > 0 && self.has_relic(rel::MAW_BANK) {
                    self.relic_props.insert(rel::MAW_BANK, 1);
                }
                let courier = self.has_relic(rel::THE_COURIER);
                if courier {
                    let avoid: Vec<u16> = self.shop.as_ref().map(|s| s.potions.iter().map(|p| p.id).collect()).unwrap_or_default();
                    let repl = self.make_shop_potion(&avoid);
                    if let Some(ref mut sh) = self.shop {
                        if let Some(it) = sh.potions.get_mut(slot as usize) {
                            *it = repl;
                        }
                    }
                } else if let Some(ref mut sh) = self.shop {
                    if let Some(it) = sh.potions.get_mut(slot as usize) {
                        it.stocked = false;
                    }
                }
                if self.potions.len() < self.max_potion_slots && !self.has_relic(rel::SOZU) {
                    self.potions.push(pid);
                }
                self.rebuild_shop_options();
            }
            OptPayload::ShopRemove { price } => {
                self.open_deck_pick(DeckPickMode::Remove, 1, price, ReturnTarget::Shop);
            }
            OptPayload::FakeShopRelic { slot, rid, price } => {
                self.gold = (self.gold - price).max(0);
                if price > 0 && self.has_relic(rel::MAW_BANK) {
                    self.relic_props.insert(rel::MAW_BANK, 1);
                }
                if let Some(entry) = self.fake_shop_relics.get_mut(slot as usize) {
                    entry.1 = false;
                }
                self.grant_relic(rid);
                self.rebuild_fake_merchant_options();
            }
            OptPayload::FakeShopFight => {
                if let Some(pos) = self.potions.iter().position(|&p| p == pot::FOUL_POTION) {
                    self.potions.remove(pos);
                }
                let mut extra = vec![
                    serde_json::json!({"gold": 300}),
                    serde_json::json!({"relic": "FAKE_MERCHANTS_RUG"}),
                ];
                let d = data();
                for &(rid, stocked) in &self.fake_shop_relics {
                    if stocked {
                        if let Some((&name, _)) = d.relic_by_name.iter().find(|&(_, &id)| id == rid) {
                            extra.push(serde_json::json!({"relic": name}));
                        }
                    }
                }
                self.pending_event_extra = Some(extra);
                if let Some(&e_id) = d.enc_by_name.get("FAKE_MERCHANT_EVENT_ENCOUNTER") {
                    self.start_combat(CombatKind::Event, e_id, false);
                } else {
                    self.drain_queue_or_map();
                }
            }
            OptPayload::AncientRelic { rid } => {
                self.grant_relic(rid);
                self.drain_queue_or_map();
            }
            OptPayload::RestHeal => {
                let heal_amt = ((self.max_hp as f32) * 0.30) as i32 + if self.has_relic(rel::REGAL_PILLOW) { 15 } else { 0 };
                self.heal(heal_amt.max(1));
                if self.has_relic(rel::STONE_HUMIDIFIER) {
                    self.gain_max_hp(5);
                }
                if self.has_relic(rel::DREAM_CATCHER) {
                    self.queue.push(QueueItem::CardReward { source: 4, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
                if self.has_relic(rel::TINY_MAILBOX) {
                    for _ in 0..2 {
                        self.queue.push(QueueItem::PotionReward { pid: None });
                    }
                }
                self.finish_rest_option(1);
            }
            OptPayload::RestSmith => {
                self.rest_taken |= 2;
                let ret = if self.has_relic(rel::MINIATURE_TENT) { ReturnTarget::Rest } else { ReturnTarget::Queue };
                self.open_deck_pick(DeckPickMode::Upgrade, 1, 0, ret);
            }
            OptPayload::RestSpecial(rtag) => match rtag {
                RestTag::Lift => {
                    *self.relic_props.entry(rel::GIRYA).or_insert(0) += 1;
                    self.finish_rest_option(4);
                }
                RestTag::Dig => {
                    let r_id = self.bag.draw_weighted(&mut self.rng);
                    self.grant_relic(r_id);
                    self.finish_rest_option(8);
                }
                RestTag::Evolve => {
                    self.relics.retain(|&r| r != rel::BYRDPIP);
                    self.grant_relic(rel::BYRDINE);
                    for c in &mut self.deck {
                        if c.cid == cid::BYRD_SWOOP {
                            c.cid = cid::GOD_BYRD;
                        }
                    }
                    self.finish_rest_option(16);
                }
                RestTag::Cook => {
                    // CookRestSiteOption.cs: +5 Max HP + remove 2 cards!
                    self.gain_max_hp(5);
                    self.rest_taken |= 32;
                    let ret = if self.has_relic(rel::MINIATURE_TENT) { ReturnTarget::Rest } else { ReturnTarget::Queue };
                    self.open_deck_pick(DeckPickMode::Remove, 2, 0, ret);
                }
                RestTag::Kindle => {
                    *self.relic_props.entry(rel::PUMPKIN_CANDLE).or_insert(0) += 5;
                    self.finish_rest_option(64);
                }
                RestTag::Clone => {
                    let clones: Vec<MacroCard> = self.deck.iter().copied().filter(|c| c.enchant == e1(ench::CLONE)).collect();
                    for c in clones {
                        if self.deck.len() < MAX_DECK {
                            self.add_card_inner(c, false);
                        }
                    }
                    self.finish_rest_option(128);
                }
                RestTag::Hatch => {
                    if let Some(pos) = self.deck.iter().position(|c| c.cid == cid::BYRDONIS_EGG) {
                        self.deck.remove(pos);
                    }
                    self.add_card_to_deck(MacroCard::new(cid::BYRD_SWOOP));
                    self.grant_relic(rel::BYRDPIP);
                    self.finish_rest_option(256);
                }
                RestTag::Restore => {
                    self.wuppy_hp = self.wuppy_max_hp;
                    self.finish_rest_option(512);
                }
            },
            OptPayload::DeckPick { deck_idx } => {
                let Some((mode, rem_count, cost, ret)) = self.active_deck_pick else {
                    self.drain_queue_or_map();
                    return;
                };
                if ret == ReturnTarget::Shop {
                    // Unconditionally consume shop removal slot & increment removal count (even if cost==0)!
                    if let Some(ref mut sh) = self.shop {
                        if sh.rem_stocked {
                            sh.rem_stocked = false;
                            self.removals += 1;
                        }
                    }
                    if cost > 0 {
                        self.gold = (self.gold - cost).max(0);
                        if self.has_relic(rel::MAW_BANK) {
                            self.relic_props.insert(rel::MAW_BANK, 1);
                        }
                    }
                } else if cost > 0 {
                    self.gold = (self.gold - cost).max(0);
                }
                let di = deck_idx as usize;
                if di < self.deck.len() {
                    match mode {
                        DeckPickMode::Upgrade => {
                            self.deck[di].upgrade = self.deck[di].upgrade.saturating_add(1);
                        }
                        DeckPickMode::Remove | DeckPickMode::RemoveBasic(_) => {
                            self.deck.remove(di);
                        }
                        DeckPickMode::PaelsTooth => {
                            let c = self.deck.remove(di);
                            self.paels_tooth_cards.push(c);
                        }
                        DeckPickMode::Transform => {
                            self.transform_card_at(di, false);
                        }
                        DeckPickMode::TransformUpgrade => {
                            self.transform_card_at(di, true);
                        }
                        DeckPickMode::TransformTo(to_cid, _) => {
                            self.deck.remove(di);
                            self.add_card_to_deck(MacroCard::new(to_cid));
                        }
                        DeckPickMode::Duplicate => {
                            let copy = self.deck[di];
                            self.add_card_inner(copy, false);
                        }
                        DeckPickMode::Enchant(e_id, e_amt, _) => {
                            self.deck[di].enchant = e_id;
                            self.deck[di].enchant_amt = e_amt;
                        }
                    }
                }
                if rem_count > 1 {
                    self.open_deck_pick(mode, rem_count - 1, 0, ret);
                } else if ret == ReturnTarget::Rest {
                    self.active_deck_pick = None;
                    self.open_rest(false);
                    if self.options.len() <= 1 {
                        self.drain_queue_or_map();
                    }
                } else {
                    self.finish_return(ret);
                }
            }
            OptPayload::PotionSwap { slot, new_pid } => {
                if (slot as usize) < self.potions.len() {
                    self.potions[slot as usize] = new_pid;
                }
                self.drain_queue_or_map();
            }
            OptPayload::EventOpt { opt_idx } => {
                let halted = self.apply_event_option(opt_idx as usize);
                if !halted && !self.done {
                    self.drain_queue_or_map();
                }
            }
        }
    }

    /// Direct Rust struct combat scenario builder (ZERO JSON, ZERO string lookups).
    pub fn to_combat_scenario(&self, encounter_override: Option<u16>, act_override: Option<u8>, floor_override: Option<i32>, hp_override: Option<i32>, potions_override: Option<&[u16]>, seed: u64) -> (Scenario, ScenarioExtras) {
        let enc_id = encounter_override.unwrap_or_else(|| self.pending_combat.as_ref().map(|p| p.encounter).unwrap_or(CANON_HALLWAY[self.act_idx as usize]));
        let act_u = act_override.unwrap_or(self.act);
        let fl_i = floor_override.unwrap_or(self.floor);
        let hp_i = hp_override.unwrap_or(self.hp).clamp(1, self.max_hp.max(1));

        let n_dk = self.deck.len().min(MAX_DECK);
        let mut deck = Vec::with_capacity(n_dk);
        let mut deck_x = Vec::with_capacity(n_dk);
        for c in &self.deck[..n_dk] {
            deck.push(DeckCard { id: c.cid, upgrade: c.upgrade });
            let mut props = c.props;
            if c.growth > 0 && props[0] == 0 {
                props[0] = c.growth;
            }
            deck_x.push(DeckExtra { enchant: c.enchant, enchant_amount: c.enchant_amt, props });
        }

        let fur_active = self.pending_combat.as_ref().is_some_and(|pc| pc.fur_coat);
        let n_rel = self.relics.len().min(MAX_RELICS);
        let mut relics = Vec::with_capacity(n_rel);
        for &rid in &self.relics[..n_rel] {
            // Start from exact listener meta_initial() defaults so counter/flag/aux defaults match C#!
            let (counter, flags, aux) = content::relic_listener(rid).meta_initial();
            let mut ri = RelicInit { id: rid, counter, flags, aux };
            if rid == rel::WUPPY {
                ri.counter = self.wuppy_hp;
                ri.aux = self.wuppy_max_hp;
            } else if rid == rel::FUR_COAT {
                if fur_active {
                    ri.flags |= 1;
                }
            } else if let Some(&v) = self.relic_props.get(&rid) {
                match rid {
                    rel::LIZARD_TAIL
                    | rel::VENERABLE_TEA_SET
                    | rel::FAKE_VENERABLE_TEA_SET
                    | rel::BATH_ROBES
                    | rel::MAW_BANK => {
                        if v != 0 {
                            ri.flags |= 1;
                        } else {
                            ri.flags &= !1;
                        }
                    }
                    _ => {
                        ri.counter = v;
                    }
                }
            }
            relics.push(ri);
        }

        let pots_slice = potions_override.unwrap_or(&self.potions);
        let potions: Vec<(u8, u16)> = pots_slice.iter().take(self.max_potion_slots.min(MAX_POTIONS)).enumerate().map(|(i, &p)| (i as u8, p)).collect();

        let sc = Scenario {
            run_seed: seed,
            total_floor: fl_i,
            character: MACRO_TO_SIM_CHAR[self.char_idx],
            ascension: 10,
            encounter: enc_id,
            max_hp: self.max_hp.max(1),
            hp: hp_i,
            max_energy: self.max_energy,
            orb_slots: self.base_orb_slots,
            potion_slots: self.max_potion_slots.min(MAX_POTIONS) as u8,
            deck,
            relics,
            potions,
            rng: RngSet::from_run_seed_fast(seed),
        };
        let ex = ScenarioExtras { deck: deck_x, gold: self.gold, act: act_u };
        (sc, ex)
    }

    /// Apply lossless combat result directly from `sts2::env::EpisodeDetails` (ZERO double-triggers!).
    pub fn apply_combat_result(&mut self, outcome: i8, hp_end: i32, det: &EpisodeDetails) {
        let Some(pc) = self.pending_combat.take() else { return; };
        let event_extra = self.pending_event_extra.take();
        self.combats_fought += 1;

        // Always update potions first (even on death, for exact post-mortem traces!)
        self.potions.clear();
        for &pid in &det.pots_end {
            if pid >= 0 && self.potions.len() < self.max_potion_slots {
                self.potions.push(pid as u16);
            }
        }

        let won = outcome == OUTCOME_WIN;
        let timed_out = outcome == OUTCOME_TIMEOUT;
        if !won && !timed_out {
            self.die();
            return;
        }

        self.max_hp = (self.max_hp + det.max_hp_delta).max(1);
        self.hp = hp_end.clamp(1, self.max_hp);
        self.lava_lamp_clean = det.lava_lamp != 0;
        if self.has_relic(rel::WUPPY) && self.wuppy_max_hp > 0 {
            self.wuppy_hp = det.pet_hp.clamp(0, self.wuppy_max_hp);
        }
        if det.lizard_used != 0 && self.has_relic(rel::LIZARD_TAIL) {
            self.relic_props.insert(rel::LIZARD_TAIL, 1);
        }
        // Fidelity fix: add in-combat gold_delta directly WITHOUT re-firing BOWLER_HAT or DRAGON_FRUIT!
        self.gold = (self.gold + det.gold_delta).max(0);

        // Read back persistent setup-relic counters + BYRDPIP SwoopsPlayed
        for (k, &(rid, _)) in SETUP_RELICS.iter().enumerate() {
            if det.relic_val[k] >= 0 && self.has_relic(rid) {
                self.relic_props.insert(rid, det.relic_val[k]);
            }
        }
        if det.byrdpip_swoops >= 0 && self.has_relic(rel::BYRDPIP) {
            self.relic_props.insert(rel::BYRDPIP, det.byrdpip_swoops);
        }
        // Apply stolen/lost deck cards (from exact lost_chunks bitmask)
        if det.cards_lost > 0 {
            let mut lost_mask = (det.lost_chunks[0] as u128)
                | ((det.lost_chunks[1] as u128) << 20)
                | ((det.lost_chunks[2] as u128) << 40)
                | ((det.lost_chunks[3] as u128) << 60);
            if lost_mask != 0 {
                let mut i = self.deck.len();
                while i > 0 {
                    i -= 1;
                    if i < 128 && (lost_mask >> i) & 1 != 0 {
                        self.deck.remove(i);
                        lost_mask &= !(1u128 << i);
                    }
                }
            }
        }
        // Apply in-combat upgrades / growth / Goopy enchant increments / Grimoire removals
        if det.upgrades > 0 {
            for _ in 0..det.upgrades {
                if let Some(c) = self.deck.iter_mut().find(|c| c.upgrade < content::card_def(c.cid).max_upgrade) {
                    c.upgrade += 1;
                }
            }
        }
        if det.growth > 0 {
            if let Some(c) = self.deck.iter_mut().find(|c| matches!(c.cid, cid::GENETIC_ALGORITHM | cid::THE_SCYTHE | cid::SHOW_OFF)) {
                c.growth = c.growth.saturating_add(det.growth as i16);
            }
        }
        if det.enchant_inc > 0 {
            if let Some(c) = self.deck.iter_mut().find(|c| c.enchant == e1(ench::GOOPY)) {
                c.enchant_amt = c.enchant_amt.saturating_add(det.enchant_inc as i16);
            }
        }
        if det.grimoire > 0 {
            self.queue.push(QueueItem::DeckPick { mode: DeckPickMode::Remove, count: det.grimoire, cost: 0, ret: ReturnTarget::Queue });
        }

        // Post-combat ongoing relic & curse hooks (NOTE: ChosenCheese already fired inside sts2sim -> NO duplicate!)
        if self.has_relic(rel::VENERABLE_TEA_SET) {
            self.relic_props.insert(rel::VENERABLE_TEA_SET, 0);
        }
        if self.has_relic(rel::FAKE_VENERABLE_TEA_SET) {
            self.relic_props.insert(rel::FAKE_VENERABLE_TEA_SET, 0);
        }
        for dec_rid in [rel::PUMPKIN_CANDLE, rel::EMBER_TEA, rel::BONE_TEA, rel::TEA_OF_DISCOURTESY] {
            if self.has_relic(dec_rid) {
                let cur = *self.relic_props.get(&dec_rid).unwrap_or(&0);
                if cur > 0 {
                    self.relic_props.insert(dec_rid, cur - 1);
                }
            }
        }
        if pc.kind == CombatKind::Boss && self.has_relic(rel::BATH_ROBES) {
            self.relic_props.insert(rel::BATH_ROBES, 1);
        }
        // Guilty curse self-removes after 5 combats!
        if self.deck.iter().any(|c| c.cid == cid::GUILTY) {
            self.guilty_combats = self.guilty_combats.saturating_add(1);
            if self.guilty_combats >= 5 {
                if let Some(pos) = self.deck.iter().position(|c| c.cid == cid::GUILTY) {
                    self.deck.remove(pos);
                }
                self.guilty_combats = 0;
            }
        }
        // Pael's Tooth: returns 1 stored card upgraded after each combat!
        if !self.paels_tooth_cards.is_empty() {
            let mut c = self.paels_tooth_cards.remove(0);
            if c.upgrade < content::card_def(c.cid).max_upgrade {
                c.upgrade += 1;
            }
            self.add_card_to_deck(c);
        }
        // ToyBox: melts 1 wax relic every 3 combats!
        if self.has_relic(rel::TOY_BOX) && !self.wax_relics.is_empty() {
            let tb = *self.relic_props.get(&rel::TOY_BOX).unwrap_or(&0) + 1;
            self.relic_props.insert(rel::TOY_BOX, tb);
            if tb % 3 == 0 {
                let melt_rid = self.wax_relics.remove(0);
                self.relics.retain(|&r| r != melt_rid);
            }
        }
        if self.has_relic(rel::WONGOS_MYSTERY_TICKET) {
            let wt = *self.relic_props.get(&rel::WONGOS_MYSTERY_TICKET).unwrap_or(&0) + 1;
            self.relic_props.insert(rel::WONGOS_MYSTERY_TICKET, wt);
            if wt == 5 {
                for _ in 0..3 {
                    let r2 = self.bag.draw_weighted(&mut self.rng);
                    self.grant_relic(r2);
                }
            }
        }
        if pc.kind == CombatKind::Hallway && self.has_relic(rel::FISHING_ROD) {
            let fr = *self.relic_props.get(&rel::FISHING_ROD).unwrap_or(&0) + 1;
            self.relic_props.insert(rel::FISHING_ROD, fr);
            if fr % 3 == 0 {
                self.upgrade_random_cards(1);
            }
        }
        if pc.kind == CombatKind::Elite && won {
            if self.has_relic(rel::WAR_HAMMER) {
                self.upgrade_random_cards(4);
            }
            if self.has_relic(rel::SWORD_OF_STONE) {
                let sw = *self.relic_props.get(&rel::SWORD_OF_STONE).unwrap_or(&0) + 1;
                self.relic_props.insert(rel::SWORD_OF_STONE, sw);
                if sw >= 5 {
                    self.relics.retain(|&r| r != rel::SWORD_OF_STONE);
                    self.grant_relic(rel::SWORD_OF_JADE);
                }
            }
        }

        if pc.kind == CombatKind::Boss {
            if self.act == 2 {
                // Act 3 Double Boss: ZERO heal, ZERO rewards between Boss #1 and Boss #2 (verified 168/168 vanilla runs!)
                if (self.boss_phase as usize) + 1 < self.n_bosses {
                    self.boss_phase += 1;
                    self.enter_boss();
                    return;
                }
                self.done = true;
                self.won = true;
                self.stage = Stage::Done;
                self.options.clear();
                return;
            }
            // Act 1 / Act 2 Boss rewards -> pick Boss Rare Card Reward first, then advance Act!
            self.add_gold_macro(75);
            if self.has_relic(rel::AMETHYST_AUBERGINE) {
                self.add_gold_macro(15);
            }
            if self.act == 0 && self.has_relic(rel::LAVA_ROCK) && *self.relic_props.get(&rel::LAVA_ROCK).unwrap_or(&0) == 0 {
                self.relic_props.insert(rel::LAVA_ROCK, 1);
                for _ in 0..2 {
                    let r2 = self.bag.draw_weighted(&mut self.rng);
                    self.grant_relic(r2);
                }
            }
            let next_act = self.act + 1;
            self.queue.push(QueueItem::AdvanceAct(next_act));
            if self.has_relic(rel::WHITE_BEAST_STATUE) || next_f32(&mut self.rng) < self.potion_chance {
                if !self.has_relic(rel::WHITE_BEAST_STATUE) {
                    self.potion_chance -= 0.10;
                }
                let p = self.draw_potion();
                self.queue.push(QueueItem::PotionReward { pid: Some(p) });
            } else {
                self.potion_chance += 0.10;
            }
            self.queue.push(QueueItem::CardReward { source: 2, count: 3, forced_rarity: Some(2), foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
            self.drain_queue_or_map();
            return;
        }

        // Apply event combat extra rewards ONLY on real victory (BattlewornDummy timeout yields 0!)
        if won {
            if let Some(ext) = event_extra {
                let halted = self.apply_event_effects(&ext);
                if halted || self.done {
                    return;
                }
            }
        }

        if timed_out || !pc.grant_rewards {
            self.drain_queue_or_map();
            return;
        }

        // Combat rewards (exact A10 gold + potion drop + elite relic + card reward)
        if self.has_relic(rel::AMETHYST_AUBERGINE) {
            self.add_gold_macro(15);
        }
        match pc.kind {
            CombatKind::Hallway | CombatKind::Event => {
                let g = next_range_i32(&mut self.rng, 7, 15);
                self.add_gold_macro(g);
                if pc.kind == CombatKind::Hallway && self.has_relic(rel::PRAYER_WHEEL) {
                    self.queue.push(QueueItem::CardReward { source: 0, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            CombatKind::Elite => {
                let g = next_range_i32(&mut self.rng, 26, 33);
                self.add_gold_macro(g);
                let n_rel = if self.has_relic(rel::BLACK_STAR) { 2 } else { 1 };
                for _ in 0..n_rel {
                    let r_id = self.bag.draw_weighted(&mut self.rng);
                    self.grant_relic(r_id);
                }
                if self.has_relic(rel::WHITE_STAR) {
                    self.queue.push(QueueItem::CardReward { source: 2, count: 3, forced_rarity: Some(2), foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
                }
            }
            CombatKind::Boss => {}
        }
        // Potion drop roll (exact PotionRewardOdds.cs)
        let p_chance = self.potion_chance + if pc.kind == CombatKind::Elite { 0.125 } else { 0.0 };
        if self.has_relic(rel::WHITE_BEAST_STATUE) || next_f32(&mut self.rng) < p_chance {
            if !self.has_relic(rel::WHITE_BEAST_STATUE) {
                self.potion_chance -= 0.10;
            }
            let p = self.draw_potion();
            self.queue.push(QueueItem::PotionReward { pid: Some(p) });
        } else {
            self.potion_chance += 0.10;
        }
        let src = if pc.kind == CombatKind::Elite { 1 } else { 0 };
        self.queue.push(QueueItem::CardReward { source: src, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
        for _ in 0..det.hunt {
            self.queue.push(QueueItem::CardReward { source: src, count: 3, forced_rarity: None, foreign_char: None, colorless: false, upgrade: false, cost0: false, forced_ctype: None });
        }
        self.drain_queue_or_map();
    }
}
