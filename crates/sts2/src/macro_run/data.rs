use std::collections::HashMap;
use std::sync::OnceLock;

use serde_json::Value;

use crate::content;
use crate::ids;
use crate::types::{character, kw, tag, CardType};

pub const N_CHARS: usize = 6;
/// Macro character order (matches `MacroNet` & `PredLiteNet` embeddings).
pub const CHAR_NAMES: [&str; N_CHARS] = ["IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL"];
/// Mapping from macro character index -> `sts2::types::character` (`NECROBINDER=3, REGENT=4`).
pub const MACRO_TO_SIM_CHAR: [u8; N_CHARS] = [
    character::IRONCLAD,
    character::SILENT,
    character::DEFECT,
    character::REGENT,
    character::NECROBINDER,
    character::FOOL,
];

pub const N_ACTS: usize = 4;
pub const ACT_NAMES: [&str; N_ACTS] = ["Overgrowth", "Underdocks", "Hive", "Glory"];
pub const ACT_ROOMS: [usize; N_ACTS] = [15, 15, 14, 13];
pub const ACT_WEAK_FIGHTS: [u8; N_ACTS] = [3, 3, 2, 2];

pub const ROOM_M: u8 = 0;
pub const ROOM_E: u8 = 1;
pub const ROOM_R: u8 = 2;
pub const ROOM_S: u8 = 3;
pub const ROOM_T: u8 = 4;
pub const ROOM_Q: u8 = 5;
pub const ROOM_A: u8 = 6;
pub const ROOM_B: u8 = 7;

pub const SCR_MAP: u8 = 0;
pub const SCR_CARD_REWARD: u8 = 1;
pub const SCR_REST: u8 = 2;
pub const SCR_SHOP: u8 = 3;
pub const SCR_ANCIENT: u8 = 4;
pub const SCR_EVENT: u8 = 5;
pub const SCR_POTION_SWAP: u8 = 6;
pub const SCR_DECK_PICK: u8 = 7;
pub const N_SCREENS: usize = 8;

pub const OPT_SKIP: u8 = 0;
pub const OPT_MAP: u8 = 1;
pub const OPT_CARD: u8 = 2;
pub const OPT_RELIC: u8 = 3;
pub const OPT_POTION: u8 = 4;
pub const OPT_REMOVE: u8 = 5;
pub const OPT_UPGRADE: u8 = 6;
pub const OPT_HEAL: u8 = 7;
pub const OPT_EVENT: u8 = 8;
pub const OPT_REST_SPECIAL: u8 = 9;
pub const OPT_REROLL: u8 = 10;
pub const OPT_SACRIFICE: u8 = 11;

pub const RAR_COMMON: u8 = 0;
pub const RAR_UNCOMMON: u8 = 1;
pub const RAR_RARE: u8 = 2;
pub const RAR_SHOP: u8 = 3;
pub const RAR_ANCIENT: u8 = 4;
pub const RAR_EVENT: u8 = 5;
pub const RAR_STARTER: u8 = 6;

pub const CANON_HALLWAY: [u16; N_ACTS] = [
    ids::encounter::CUBEX_CONSTRUCT_NORMAL,
    ids::encounter::PUNCH_CONSTRUCT_NORMAL,
    ids::encounter::SPINY_TOAD_NORMAL,
    ids::encounter::THE_LOST_AND_FORGOTTEN_NORMAL,
];
pub const CANON_A3_BOSS: u16 = ids::encounter::TEST_SUBJECT_BOSS;

#[derive(Clone, Debug)]
pub struct StarterSpec {
    pub deck: Vec<u16>,
    pub relic: u16,
    pub max_hp: i32,
    pub max_energy: i32,
    pub orb_slots: u8,
    /// Starter card transformed by Archaic Tooth (`BASH->BREAK`, etc.)
    pub archaic_from: u16,
    pub archaic_to: u16,
}

#[derive(Clone, Debug, Default)]
pub struct EventCond {
    pub min_act: Option<u8>,
    pub max_act: Option<u8>,
    pub exact_act: Option<u8>,
    pub min_gold: Option<i32>,
    pub min_hp: Option<i32>,
    pub max_hp_frac: Option<f32>,
    pub min_floor: Option<i32>,
    pub min_potions: Option<usize>,
    pub min_tradable_relics: Option<usize>,
    pub min_removable: Option<usize>,
    pub min_transformable: Option<usize>,
    pub min_basic_strikes: Option<usize>,
    pub min_basic_defends: Option<usize>,
    pub has_basic: bool,
    pub no_event_pet: bool,
    pub deck_enchantable: Option<u8>,
    pub not_ancient: Option<String>,
}

#[derive(Clone, Debug)]
pub struct EventDef {
    pub idx: u16,
    pub id: String,
    pub acts_mask: u8,
    pub allowed: bool,
    pub cond: EventCond,
    pub options: Vec<Value>,
}

pub struct MacroData {
    pub card_by_name: HashMap<&'static str, u16>,
    pub relic_by_name: HashMap<&'static str, u16>,
    pub potion_by_name: HashMap<&'static str, u16>,
    pub enc_by_name: HashMap<&'static str, u16>,
    pub ench_by_name: HashMap<&'static str, u8>,
    pub starters: [StarterSpec; N_CHARS],
    /// `[char_idx][rarity 0..3]` (Common/Uncommon/Rare)
    pub char_cards: [[Vec<u16>; 3]; N_CHARS],
    /// `[char_idx]` Ancient-rarity class cards
    pub ancient_cards: [Vec<u16>; N_CHARS],
    /// Colorless cards by rarity `0..3`
    pub colorless_cards: [Vec<u16>; 3],
    /// Curse cards (excluding Ascender's Bane)
    pub curse_cards: Vec<u16>,
    /// Shared + character relics by rarity `0..4` (`Common, Uncommon, Rare, Shop`)
    pub shared_relics: [Vec<u16>; 4],
    pub char_relics: [[Vec<u16>; 4]; N_CHARS],
    pub relic_rarity: Vec<u8>,
    /// Shared + character potions by rarity `0..3`
    pub shared_potions: [Vec<u16>; 3],
    pub char_potions: [[Vec<u16>; 3]; N_CHARS],
    pub potion_rarity: Vec<u8>,
    /// Encounter pools per act: `weak`, `regular`, `elite`, `boss`
    pub enc_weak: [Vec<u16>; N_ACTS],
    pub enc_regular: [Vec<u16>; N_ACTS],
    pub enc_elite: [Vec<u16>; N_ACTS],
    pub enc_boss: [Vec<u16>; N_ACTS],
    /// Encounter tag mask for no-adjacent-repeat rule
    pub enc_tags: Vec<u16>,
    /// Events (`62` events, matching `data/events.json` order)
    pub events: Vec<EventDef>,
    pub events_by_act: [Vec<u16>; N_ACTS],
    pub event_by_id: HashMap<String, u16>,
    /// Per-card static metadata `[is_basic_strike, is_basic_defend, is_curse, is_removable, is_upgradable]`
    pub card_cost: Vec<i8>,
    pub card_is_x: Vec<bool>,
    pub card_ctype: Vec<u8>,
    pub card_rarity_cat: Vec<u8>,
    /// Static card/relic feature lookup tables (exact match for `MacroNet` & `PredLiteNet`)
    pub card_is_basic: Vec<bool>,
    pub card_is_curse: Vec<bool>,
}

static DATA: OnceLock<MacroData> = OnceLock::new();

pub fn data() -> &'static MacroData {
    DATA.get_or_init(build_data)
}

fn parse_rarity(s: &str) -> u8 {
    match s {
        "Common" => RAR_COMMON,
        "Uncommon" => RAR_UNCOMMON,
        "Rare" => RAR_RARE,
        "Shop" => RAR_SHOP,
        "Ancient" => RAR_ANCIENT,
        "Event" => RAR_EVENT,
        "Starter" => RAR_STARTER,
        _ => RAR_COMMON,
    }
}

fn char_pool_idx(name: &str) -> Option<usize> {
    match name {
        "IRONCLAD" | "Ironclad" => Some(0),
        "SILENT" | "Silent" => Some(1),
        "DEFECT" | "Defect" => Some(2),
        "REGENT" | "Regent" => Some(3),
        "NECROBINDER" | "Necrobinder" => Some(4),
        "FOOL" | "Fool" => Some(5),
        _ => None,
    }
}

/// Exact `CanEnchant` check matching decompiled `EnchantmentModel.CanEnchant(CardModel)` & subclasses.
/// `ench_id` is 1-based (`ids::enchantment::* as u8 + 1`, `0` = none).
pub fn can_enchant_card(cid: u16, cur_enchant: u8, ench_id: u8) -> bool {
    if cur_enchant != 0 || ench_id == 0 {
        return false;
    }
    let d = content::card_def(cid);
    if d.keywords & kw::UNPLAYABLE != 0 {
        return false;
    }
    if matches!(d.ctype, CardType::Curse | CardType::Status | CardType::Quest) {
        return false;
    }
    use ids::enchantment as en;
    match (ench_id - 1) as u16 {
        en::GOOPY => d.tags & tag::DEFEND != 0,
        en::NIMBLE => d.gains_block,
        en::SHARP | en::MOMENTUM | en::INSTINCT | en::VIGOROUS | en::CORRUPTED => d.ctype == CardType::Attack,
        en::IMBUED => d.ctype == CardType::Skill,
        en::ROYALLY_APPROVED => matches!(d.ctype, CardType::Attack | CardType::Skill),
        en::ADROIT => true,
        en::SLITHER => !d.x_cost,
        en::SOULS_POWER => d.keywords & kw::EXHAUST != 0,
        en::SPIRAL => {
            let nm = ids::card::NAMES.get(cid as usize).copied().unwrap_or("");
            nm.starts_with("STRIKE_") || nm.starts_with("DEFEND_")
        }
        en::SWIFT | en::SOWN | en::TEZCATARAS_EMBER | en::GLAM | en::CLONE => true,
        _ => true,
    }
}

fn build_data() -> MacroData {
    let mut card_by_name = HashMap::with_capacity(ids::card::NAMES.len());
    for (i, &n) in ids::card::NAMES.iter().enumerate() {
        card_by_name.insert(n, i as u16);
    }
    let mut relic_by_name = HashMap::with_capacity(ids::relic::NAMES.len());
    for (i, &n) in ids::relic::NAMES.iter().enumerate() {
        relic_by_name.insert(n, i as u16);
    }
    let mut potion_by_name = HashMap::with_capacity(ids::potion::NAMES.len());
    for (i, &n) in ids::potion::NAMES.iter().enumerate() {
        potion_by_name.insert(n, i as u16);
    }
    let mut enc_by_name = HashMap::with_capacity(ids::encounter::NAMES.len());
    for (i, &n) in ids::encounter::NAMES.iter().enumerate() {
        enc_by_name.insert(n, i as u16);
    }
    let mut ench_by_name = HashMap::with_capacity(ids::enchantment::NAMES.len());
    for (i, &n) in ids::enchantment::NAMES.iter().enumerate() {
        ench_by_name.insert(n, (i + 1) as u8);
    }

    let c_id = |s: &str| *card_by_name.get(s).unwrap_or(&0);
    let r_id = |s: &str| *relic_by_name.get(s).unwrap_or(&0);

    let mk_deck = |strike: &str, ns: usize, defend: &str, nd: usize, extras: &[&str]| {
        let mut v = Vec::with_capacity(ns + nd + extras.len() + 1);
        for _ in 0..ns { v.push(c_id(strike)); }
        for _ in 0..nd { v.push(c_id(defend)); }
        for &e in extras { v.push(c_id(e)); }
        v.push(ids::card::ASCENDERS_BANE);
        v
    };
    let starters = [
        StarterSpec {
            deck: mk_deck("STRIKE_IRONCLAD", 5, "DEFEND_IRONCLAD", 4, &["BASH"]),
            relic: r_id("BURNING_BLOOD"), max_hp: 80, max_energy: 3, orb_slots: 0,
            archaic_from: c_id("BASH"), archaic_to: c_id("BREAK"),
        },
        StarterSpec {
            deck: mk_deck("STRIKE_SILENT", 5, "DEFEND_SILENT", 5, &["NEUTRALIZE", "SURVIVOR"]),
            relic: r_id("RING_OF_THE_SNAKE"), max_hp: 70, max_energy: 3, orb_slots: 0,
            archaic_from: c_id("NEUTRALIZE"), archaic_to: c_id("SUPPRESS"),
        },
        StarterSpec {
            deck: mk_deck("STRIKE_DEFECT", 4, "DEFEND_DEFECT", 4, &["ZAP", "DUALCAST"]),
            relic: r_id("CRACKED_CORE"), max_hp: 75, max_energy: 3, orb_slots: 3,
            archaic_from: c_id("DUALCAST"), archaic_to: c_id("QUADCAST"),
        },
        StarterSpec {
            deck: mk_deck("STRIKE_REGENT", 4, "DEFEND_REGENT", 4, &["FALLING_STAR", "VENERATE"]),
            relic: r_id("DIVINE_RIGHT"), max_hp: 75, max_energy: 3, orb_slots: 0,
            archaic_from: c_id("FALLING_STAR"), archaic_to: c_id("METEOR_SHOWER"),
        },
        StarterSpec {
            deck: mk_deck("STRIKE_NECROBINDER", 4, "DEFEND_NECROBINDER", 4, &["BODYGUARD", "UNLEASH"]),
            relic: r_id("BOUND_PHYLACTERY"), max_hp: 66, max_energy: 3, orb_slots: 0,
            archaic_from: c_id("UNLEASH"), archaic_to: c_id("PROTECTOR"),
        },
        StarterSpec {
            deck: mk_deck("STRIKE_FOOL", 5, "DEFEND_FOOL", 4, &["FOOLISH_SHOT"]),
            relic: r_id("SONG_BOW"), max_hp: 77, max_energy: 3, orb_slots: 0,
            archaic_from: c_id("FOOLISH_SHOT"), archaic_to: c_id("DIVINE_SHOT"),
        },
    ];

    let cat_str = include_str!("../../../../data/catalog.json");
    let cat: Value = serde_json::from_str(cat_str).expect("parse data/catalog.json");

    let n_cards = ids::card::NAMES.len();
    let mut card_cost = vec![1i8; n_cards];
    let mut card_is_x = vec![false; n_cards];
    let mut card_ctype = vec![0u8; n_cards];
    let mut card_rarity_cat = vec![0u8; n_cards];
    let mut card_is_basic = vec![false; n_cards];
    let mut card_is_curse = vec![false; n_cards];

    for (i, &nm) in ids::card::NAMES.iter().enumerate() {
        let d = content::card_def(i as u16);
        card_cost[i] = d.cost;
        card_is_x[i] = d.x_cost;
        card_ctype[i] = match d.ctype {
            CardType::Attack => 0,
            CardType::Skill => 1,
            CardType::Power => 2,
            CardType::Status => 3,
            CardType::Curse => 4,
            CardType::Quest => 5,
            CardType::None => 1,
        };
        card_is_basic[i] = nm.starts_with("STRIKE_") || nm.starts_with("DEFEND_");
        card_is_curse[i] = d.ctype == CardType::Curse || i as u16 == ids::card::ASCENDERS_BANE;
    }

    let mut char_cards: [[Vec<u16>; 3]; N_CHARS] = Default::default();
    let mut ancient_cards: [Vec<u16>; N_CHARS] = Default::default();
    let mut colorless_cards: [Vec<u16>; 3] = Default::default();
    let mut curse_cards: Vec<u16> = Vec::new();

    let archaic_targets = [
        ids::card::BREAK, ids::card::SUPPRESS, ids::card::QUADCAST,
        ids::card::METEOR_SHOWER, ids::card::PROTECTOR, ids::card::DIVINE_SHOT,
    ];
    let generatable_curses = [
        ids::card::CLUMSY, ids::card::DECAY, ids::card::DOUBT, ids::card::INJURY,
        ids::card::NORMALITY, ids::card::POOR_SLEEP, ids::card::REGRET,
        ids::card::SHAME, ids::card::WRITHE,
    ];
    if let Some(cmap) = cat["cards"].as_object() {
        for (pool_name, arr) in cmap {
            let Some(rows) = arr.as_array() else { continue };
            for r in rows {
                let Some(id_s) = r["id"].as_str() else { continue };
                let Some(&cid) = card_by_name.get(id_s) else { continue };
                if r["multiplayer_only"].as_bool().unwrap_or(false) || !content::card_implemented(cid) {
                    continue;
                }
                let rar_s = r["rarity"].as_str().unwrap_or("Common");
                let rar_u = match rar_s {
                    "Basic" => 0,
                    "Common" => 1,
                    "Uncommon" => 2,
                    "Rare" => 3,
                    "Ancient" => 4,
                    _ => 5,
                };
                card_rarity_cat[cid as usize] = rar_u;
                if let Some(ci) = char_pool_idx(pool_name) {
                    match rar_s {
                        "Common" => char_cards[ci][0].push(cid),
                        "Uncommon" => char_cards[ci][1].push(cid),
                        "Rare" => char_cards[ci][2].push(cid),
                        "Ancient" if !archaic_targets.contains(&cid) => ancient_cards[ci].push(cid),
                        _ => {}
                    }
                } else if pool_name.eq_ignore_ascii_case("Colorless") {
                    match rar_s {
                        "Common" => colorless_cards[0].push(cid),
                        "Uncommon" => colorless_cards[1].push(cid),
                        "Rare" => colorless_cards[2].push(cid),
                        _ => {}
                    }
                } else if pool_name.eq_ignore_ascii_case("Curse") && generatable_curses.contains(&cid) {
                    curse_cards.push(cid);
                }
            }
        }
    }

    let mut shared_relics: [Vec<u16>; 4] = Default::default();
    let mut char_relics: [[Vec<u16>; 4]; N_CHARS] = Default::default();
    let mut relic_rarity = vec![RAR_COMMON; ids::relic::NAMES.len()];
    if let Some(rmap) = cat["relics"].as_object() {
        for (pool_name, arr) in rmap {
            let Some(rows) = arr.as_array() else { continue };
            for r in rows {
                let Some(id_s) = r["id"].as_str() else { continue };
                let Some(&rid) = relic_by_name.get(id_s) else { continue };
                if !content::relic_implemented(rid) {
                    continue;
                }
                let rar = parse_rarity(r["rarity"].as_str().unwrap_or("Common"));
                relic_rarity[rid as usize] = rar;
                if rar < 4 {
                    if let Some(ci) = char_pool_idx(pool_name) {
                        char_relics[ci][rar as usize].push(rid);
                    } else if pool_name.eq_ignore_ascii_case("Shared") {
                        shared_relics[rar as usize].push(rid);
                    }
                }
            }
        }
    }

    // SharedRelicPool.cs includes LASTING_CANDY (Uncommon), RAZOR_TOOTH (Rare), SPARKLING_ROUGE (Uncommon)
    for (rid, rar) in [
        (ids::relic::LASTING_CANDY, RAR_UNCOMMON),
        (ids::relic::RAZOR_TOOTH, RAR_RARE),
        (ids::relic::SPARKLING_ROUGE, RAR_UNCOMMON),
    ] {
        relic_rarity[rid as usize] = rar;
        if !shared_relics[rar as usize].contains(&rid) {
            shared_relics[rar as usize].push(rid);
        }
    }

    let mut shared_potions: [Vec<u16>; 3] = Default::default();
    let mut char_potions: [[Vec<u16>; 3]; N_CHARS] = Default::default();
    let mut potion_rarity = vec![RAR_COMMON; ids::potion::NAMES.len()];
    if let Some(pmap) = cat["potions"].as_object() {
        for (pool_name, arr) in pmap {
            let Some(rows) = arr.as_array() else { continue };
            for r in rows {
                let Some(id_s) = r["id"].as_str() else { continue };
                let Some(&pid) = potion_by_name.get(id_s) else { continue };
                let usage = r["usage"].as_str().unwrap_or("");
                if !matches!(usage, "CombatOnly" | "AnyTime" | "Automatic") || !content::potion_implemented(pid) {
                    continue;
                }
                let rar = parse_rarity(r["rarity"].as_str().unwrap_or("Common"));
                potion_rarity[pid as usize] = rar;
                if rar < 3 {
                    if let Some(ci) = char_pool_idx(pool_name) {
                        char_potions[ci][rar as usize].push(pid);
                    } else if pool_name.eq_ignore_ascii_case("Shared") {
                        shared_potions[rar as usize].push(pid);
                    }
                }
            }
        }
    }

    use ids::encounter as e;
    let enc_weak = [
        vec![e::FUZZY_WURM_CRAWLER_WEAK, e::NIBBITS_WEAK, e::SHRINKER_BEETLE_WEAK, e::SLIMES_WEAK],
        vec![e::CORPSE_SLUGS_WEAK, e::SEAPUNK_WEAK, e::SLUDGE_SPINNER_WEAK, e::TOADPOLES_WEAK],
        vec![e::BOWLBUGS_WEAK, e::EXOSKELETONS_WEAK, e::THIEVING_HOPPER_WEAK, e::TUNNELER_WEAK],
        vec![e::DEVOTED_SCULPTOR_WEAK, e::SCROLLS_OF_BITING_WEAK, e::TURRET_OPERATOR_WEAK],
    ];
    let enc_regular = [
        vec![
            e::CUBEX_CONSTRUCT_NORMAL, e::FLYCONID_NORMAL, e::FOGMOG_NORMAL, e::INKLETS_NORMAL,
            e::MAWLER_NORMAL, e::NIBBITS_NORMAL, e::OVERGROWTH_CRAWLERS, e::RUBY_RAIDERS_NORMAL,
            e::SLIMES_NORMAL, e::SLITHERING_STRANGLER_NORMAL, e::SNAPPING_JAXFRUIT_NORMAL, e::VINE_SHAMBLER_NORMAL,
        ],
        vec![
            e::CORPSE_SLUGS_NORMAL, e::CULTISTS_NORMAL, e::FOSSIL_STALKER_NORMAL, e::GREMLIN_MERC_NORMAL,
            e::HAUNTED_SHIP_NORMAL, e::LIVING_FOG_NORMAL, e::PUNCH_CONSTRUCT_NORMAL, e::SEAPUNK_NORMAL,
            e::SEWER_CLAM_NORMAL, e::TWO_TAILED_RATS_NORMAL,
        ],
        vec![
            e::BOWLBUGS_NORMAL, e::CHOMPERS_NORMAL, e::EXOSKELETONS_NORMAL, e::HUNTER_KILLER_NORMAL,
            e::LOUSE_PROGENITOR_NORMAL, e::MYTES_NORMAL, e::OVICOPTER_NORMAL, e::SLUMBERING_BEETLE_NORMAL,
            e::SPINY_TOAD_NORMAL, e::THE_OBSCURA_NORMAL,
        ],
        vec![
            e::AXEBOTS_NORMAL, e::CONSTRUCT_MENAGERIE_NORMAL, e::FABRICATOR_NORMAL, e::FROG_KNIGHT_NORMAL,
            e::GLOBE_HEAD_NORMAL, e::OWL_MAGISTRATE_NORMAL, e::SCROLLS_OF_BITING_NORMAL, e::SLIMED_BERSERKER_NORMAL,
            e::THE_LOST_AND_FORGOTTEN_NORMAL,
        ],
    ];
    let enc_elite = [
        vec![e::BYGONE_EFFIGY_ELITE, e::BYRDONIS_ELITE, e::PHROG_PARASITE_ELITE],
        vec![e::PHANTASMAL_GARDENERS_ELITE, e::SKULKING_COLONY_ELITE, e::TERROR_EEL_ELITE],
        vec![e::DECIMILLIPEDE_ELITE, e::ENTOMANCER_ELITE, e::INFESTED_PRISMS_ELITE],
        vec![e::KNIGHTS_ELITE, e::MECHA_KNIGHT_ELITE, e::SOUL_NEXUS_ELITE],
    ];
    let enc_boss = [
        vec![e::VANTOM_BOSS, e::CEREMONIAL_BEAST_BOSS, e::THE_KIN_BOSS],
        vec![e::WATERFALL_GIANT_BOSS, e::SOUL_FYSH_BOSS, e::LAGAVULIN_MATRIARCH_BOSS],
        vec![e::THE_INSATIABLE_BOSS, e::KNOWLEDGE_DEMON_BOSS, e::KAISER_CRAB_BOSS],
        vec![e::QUEEN_BOSS, e::TEST_SUBJECT_BOSS, e::AEONGLASS_BOSS],
    ];

    let mut enc_tags = vec![0u16; ids::encounter::NAMES.len()];
    let tag_groups: &[&[u16]] = &[
        &[e::NIBBITS_WEAK, e::NIBBITS_NORMAL],
        &[e::SLIMES_WEAK, e::SLIMES_NORMAL, e::FLYCONID_NORMAL, e::SLITHERING_STRANGLER_NORMAL],
        &[e::FLYCONID_NORMAL, e::SNAPPING_JAXFRUIT_NORMAL],
        &[e::SLITHERING_STRANGLER_NORMAL, e::SNAPPING_JAXFRUIT_NORMAL],
        &[e::SHRINKER_BEETLE_WEAK, e::OVERGROWTH_CRAWLERS],
        &[e::FUZZY_WURM_CRAWLER_WEAK, e::OVERGROWTH_CRAWLERS],
        &[e::CORPSE_SLUGS_WEAK, e::CORPSE_SLUGS_NORMAL],
        &[e::SEAPUNK_WEAK, e::SEAPUNK_NORMAL],
        &[e::BOWLBUGS_WEAK, e::BOWLBUGS_NORMAL, e::SLUMBERING_BEETLE_NORMAL],
        &[e::EXOSKELETONS_WEAK, e::EXOSKELETONS_NORMAL],
        &[e::SCROLLS_OF_BITING_WEAK, e::SCROLLS_OF_BITING_NORMAL],
    ];
    for (bit, grp) in tag_groups.iter().enumerate() {
        for &eid in *grp {
            enc_tags[eid as usize] |= 1 << bit;
        }
    }

    let ev_str = include_str!("../../../../data/events.json");
    let ev_json: Value = serde_json::from_str(ev_str).expect("parse data/events.json");
    let mut events = Vec::new();
    let mut events_by_act: [Vec<u16>; N_ACTS] = Default::default();
    let mut event_by_id = HashMap::new();
    if let Some(arr) = ev_json["events"].as_array() {
        for (idx, ev) in arr.iter().enumerate() {
            let id = ev["id"].as_str().unwrap_or("").to_string();
            let allowed = ev["allowed"].as_bool().unwrap_or(true);
            let options = ev["options"].as_array().cloned().unwrap_or_default();
            let mut acts_mask = 0u8;
            if let Some(acts) = ev["acts"].as_array() {
                for a in acts {
                    match a.as_str().unwrap_or("") {
                        "shared" => acts_mask = 0x0F,
                        "Overgrowth" => acts_mask |= 1 << 0,
                        "Underdocks" => acts_mask |= 1 << 1,
                        "Hive" => acts_mask |= 1 << 2,
                        "Glory" => acts_mask |= 1 << 3,
                        _ => {}
                    }
                }
            }
            let c = &ev["condition"];
            let cond = EventCond {
                min_act: c["min_act"].as_u64().map(|x| x as u8),
                max_act: c["max_act"].as_u64().map(|x| x as u8),
                exact_act: c["act"].as_u64().map(|x| x as u8),
                min_gold: c["min_gold"].as_i64().map(|x| x as i32),
                min_hp: c["min_hp"].as_i64().map(|x| x as i32),
                max_hp_frac: c["max_hp_frac"].as_f64().map(|x| x as f32),
                min_floor: c["min_floor"].as_i64().map(|x| x as i32),
                min_potions: c["min_potions"].as_u64().map(|x| x as usize),
                min_tradable_relics: c["min_tradable_relics"].as_u64().map(|x| x as usize),
                min_removable: c["min_removable"].as_u64().map(|x| x as usize),
                min_transformable: c["min_transformable"].as_u64().map(|x| x as usize),
                min_basic_strikes: c["min_basic_strikes"].as_u64().map(|x| x as usize),
                min_basic_defends: c["min_basic_defends"].as_u64().map(|x| x as usize),
                has_basic: c["has_basic"].as_bool().unwrap_or(false),
                no_event_pet: c["no_event_pet"].as_bool().unwrap_or(false),
                deck_enchantable: c["deck_enchantable"].as_str().and_then(|s| ench_by_name.get(s).copied()),
                not_ancient: c["not_ancient"].as_str().map(|s| s.to_string()),
            };
            let uid = idx as u16;
            event_by_id.insert(id.clone(), uid);
            if allowed && !options.is_empty() {
                for a in 0..N_ACTS {
                    if acts_mask & (1 << a) != 0 {
                        events_by_act[a].push(uid);
                    }
                }
            }
            events.push(EventDef { idx: uid, id, acts_mask, allowed, cond, options });
        }
    }

    MacroData {
        card_by_name, relic_by_name, potion_by_name, enc_by_name, ench_by_name,
        starters, char_cards, ancient_cards, colorless_cards, curse_cards,
        shared_relics, char_relics, relic_rarity,
        shared_potions, char_potions, potion_rarity,
        enc_weak, enc_regular, enc_elite, enc_boss, enc_tags,
        events, events_by_act, event_by_id,
        card_cost, card_is_x, card_ctype, card_rarity_cat, card_is_basic, card_is_curse,
    }
}
