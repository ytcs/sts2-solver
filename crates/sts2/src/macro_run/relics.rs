use std::collections::HashSet;

use crate::ids::relic as r;

use super::data::{data, RAR_COMMON, RAR_RARE, RAR_SHOP, RAR_UNCOMMON};
use super::map::{next_f32, next_usize};

/// Relics with `IsAllowedInShops => false` in C# (`decomp/.../Relics/*.cs`).
pub const DISALLOWED_IN_SHOPS: [u16; 5] = [
    r::AMETHYST_AUBERGINE,
    r::BOWLER_HAT,
    r::LUCKY_FYSH,
    r::OLD_COIN,
    r::THE_COURIER,
];

/// 17 relics purged from grab bags at `TotalFloor >= 41` (`RelicLists.cs:66-85`).
pub const LATE_ACT3_PURGED_RELICS: [u16; 17] = [
    r::AMETHYST_AUBERGINE,
    r::BOOK_OF_FIVE_RINGS,
    r::BOWLER_HAT,
    r::DRAGON_FRUIT,
    r::FROZEN_EGG,
    r::GIRYA,
    r::JUZU_BRACELET,
    r::LASTING_CANDY,
    r::LUCKY_FYSH,
    r::MEAL_TICKET,
    r::MOLTEN_EGG,
    r::OLD_COIN,
    r::PLANISPHERE,
    r::SHOVEL,
    r::TOXIC_EGG,
    r::WHITE_BEAST_STATUE,
    r::WHITE_STAR,
];

/// Relics with `HasUponPickupEffect` or `SpawnsPets` (`RelicModel.IsTradable == false`).
pub fn is_tradable_relic(rid: u16, used_up: bool) -> bool {
    if used_up {
        return false;
    }
    let rar = data().relic_rarity[rid as usize];
    if rar > RAR_SHOP {
        return false;
    }
    !matches!(
        rid,
        r::POTION_BELT
            | r::CAULDRON
            | r::STRAWBERRY
            | r::PEAR
            | r::MANGO
            | r::LEES_WAFFLE
            | r::OLD_COIN
            | r::ORRERY
            | r::WAR_PAINT
            | r::WHETSTONE
            | r::DOLLYS_MIRROR
            | r::BYRDPIP
            | r::BYRDINE
            | r::PAELS_LEGION
            | r::WUPPY
    )
}

#[derive(Clone, Debug)]
pub struct RelicGrabBag {
    pub pools: [Vec<u16>; 4],        // Player + Shared combined (Common, Uncommon, Rare, Shop)
    pub shared_pools: [Vec<u16>; 3], // Shared-only (Common, Uncommon, Rare) for Treasure rooms!
    pub seen: HashSet<u16>,
    pub purged_late_a3: bool,
}

impl RelicGrabBag {
    pub fn new(char_idx: usize, starter_relic: u16, rng: &mut u64) -> RelicGrabBag {
        let d = data();
        let mut seen = HashSet::with_capacity(64);
        seen.insert(starter_relic);
        let mut pools: [Vec<u16>; 4] = Default::default();
        for rar in 0..4 {
            let mut v = Vec::with_capacity(d.shared_relics[rar].len() + d.char_relics[char_idx][rar].len());
            v.extend_from_slice(&d.shared_relics[rar]);
            v.extend_from_slice(&d.char_relics[char_idx][rar]);
            v.retain(|id| *id != starter_relic);
            for i in (1..v.len()).rev() {
                let j = next_usize(rng, i + 1);
                v.swap(i, j);
            }
            pools[rar] = v;
        }
        let mut shared_pools: [Vec<u16>; 3] = Default::default();
        for rar in 0..3 {
            let mut v = d.shared_relics[rar].clone();
            v.retain(|id| *id != starter_relic);
            for i in (1..v.len()).rev() {
                let j = next_usize(rng, i + 1);
                v.swap(i, j);
            }
            shared_pools[rar] = v;
        }
        RelicGrabBag { pools, shared_pools, seen, purged_late_a3: false }
    }

    pub fn mark_seen(&mut self, rid: u16) {
        self.seen.insert(rid);
    }

    /// Purge the 17 `notAllowedLateInAct3` relics once `floor >= 41` (`RelicLists.cs`).
    pub fn maybe_purge_late_act3(&mut self, floor: i32) {
        if floor >= 41 && !self.purged_late_a3 {
            self.purged_late_a3 = true;
            for &rid in &LATE_ACT3_PURGED_RELICS {
                self.seen.insert(rid);
            }
        }
    }

    pub fn draw(&mut self, rar: u8) -> u16 {
        let idx = (rar as usize).min(3);
        while let Some(rid) = self.pools[idx].pop() {
            if self.seen.insert(rid) {
                return rid;
            }
        }
        for k in [RAR_COMMON, RAR_UNCOMMON, RAR_RARE, RAR_SHOP] {
            while let Some(rid) = self.pools[k as usize].pop() {
                if self.seen.insert(rid) {
                    return rid;
                }
            }
        }
        r::CIRCLET
    }

    /// Draw for Shops (skips `DISALLOWED_IN_SHOPS` cleanly without burning them for combat/chests).
    pub fn draw_for_shop(&mut self, rar: u8) -> u16 {
        let try_pool = |pool: &mut Vec<u16>, seen: &mut HashSet<u16>| -> Option<u16> {
            for pos in (0..pool.len()).rev() {
                let rid = pool[pos];
                if seen.contains(&rid) {
                    pool.remove(pos);
                    continue;
                }
                if DISALLOWED_IN_SHOPS.contains(&rid) {
                    continue;
                }
                pool.remove(pos);
                seen.insert(rid);
                return Some(rid);
            }
            None
        };
        let idx = (rar as usize).min(3);
        if let Some(rid) = try_pool(&mut self.pools[idx], &mut self.seen) {
            return rid;
        }
        for k in [RAR_COMMON, RAR_UNCOMMON, RAR_RARE, RAR_SHOP] {
            if let Some(rid) = try_pool(&mut self.pools[k as usize], &mut self.seen) {
                return rid;
            }
        }
        r::CIRCLET
    }

    pub fn draw_weighted(&mut self, rng: &mut u64) -> u16 {
        let u = next_f32(rng);
        let rar = if u < 0.50 {
            RAR_COMMON
        } else if u < 0.83 {
            RAR_UNCOMMON
        } else {
            RAR_RARE
        };
        self.draw(rar)
    }

    pub fn draw_shop_weighted(&mut self, rng: &mut u64) -> u16 {
        let u = next_f32(rng);
        let rar = if u < 0.50 {
            RAR_COMMON
        } else if u < 0.83 {
            RAR_UNCOMMON
        } else {
            RAR_RARE
        };
        self.draw_for_shop(rar)
    }

    /// Draw exclusively from `SharedRelicGrabBag` for Treasure rooms (`TreasureRoomRelicSynchronizer.cs:132`).
    pub fn draw_shared_weighted(&mut self, rng: &mut u64) -> u16 {
        let u = next_f32(rng);
        let rar = if u < 0.50 {
            0usize
        } else if u < 0.83 {
            1
        } else {
            2
        };
        while let Some(rid) = self.shared_pools[rar].pop() {
            if self.seen.insert(rid) {
                return rid;
            }
        }
        for k in 0..3 {
            while let Some(rid) = self.shared_pools[k].pop() {
                if self.seen.insert(rid) {
                    return rid;
                }
            }
        }
        self.draw_weighted(rng)
    }
}

/// Choose which Ancient presides over an Act (exact `data/ancients.json` weights).
pub fn choose_ancient(act: u8, darv_seen: bool, rng: &mut u64) -> &'static str {
    match act {
        0 => "NEOW",
        1 => {
            let u = next_f32(rng);
            if u < 0.125 { "DARV" }
            else if u < 0.125 + 0.2917 { "OROBAS" }
            else if u < 0.125 + 0.5834 { "PAEL" }
            else { "TEZCATARA" }
        }
        _ => {
            if darv_seen {
                match next_usize(rng, 3) {
                    0 => "NONUPEIPE",
                    1 => "TANX",
                    _ => "VAKUU",
                }
            } else {
                let u = next_f32(rng);
                if u < 0.0714 { "DARV" }
                else if u < 0.0714 + 0.3095 { "NONUPEIPE" }
                else if u < 0.0714 + 0.6190 { "TANX" }
                else { "VAKUU" }
            }
        }
    }
}

/// Exact 13 solo positive Neow relics (`Neow.cs:143-170`).
pub const NEOW_POSITIVES: [u16; 13] = [
    r::ARCANE_SCROLL, r::BOOMING_CONCH, r::FISHING_ROD, r::GOLDEN_PEARL,
    r::KALEIDOSCOPE, r::LEAD_PAPERWEIGHT, r::LOST_COFFER, r::NEOWS_TORMENT,
    r::NEW_LEAF, r::PHIAL_HOLSTER, r::PRECISE_SCISSORS, r::SCROLL_BOXES,
    r::WINGED_BOOTS,
];

const NEOW_PAIRS: [(u16, u16); 3] = [
    (r::LAVA_ROCK, r::SMALL_CAPSULE),
    (r::NUTRITIOUS_OYSTER, r::STONE_HUMIDIFIER),
    (r::NEOWS_TALISMAN, r::POMANDER),
];

const NEOW_CURSED: [u16; 10] = [
    r::CURSED_PEARL, r::DOWSING_ROD, r::HEFTY_TABLET, r::LARGE_CAPSULE,
    r::LEAFY_POULTICE, r::NEOWS_BONES, r::NEOWS_SACRIFICE,
    r::PRECARIOUS_SHEARS, r::SILKEN_TRESS, r::SILVER_CRUCIBLE,
];

/// All solo Neow relics (excluding `NEOWS_BONES`) for `NeowsBones.cs:32-44`.
pub const NEOW_BONES_POOL: [u16; 28] = [
    r::ARCANE_SCROLL, r::BOOMING_CONCH, r::FISHING_ROD, r::GOLDEN_PEARL,
    r::KALEIDOSCOPE, r::LEAD_PAPERWEIGHT, r::LOST_COFFER, r::NEOWS_TORMENT,
    r::NEW_LEAF, r::PHIAL_HOLSTER, r::PRECISE_SCISSORS, r::SCROLL_BOXES,
    r::WINGED_BOOTS, r::LAVA_ROCK, r::SMALL_CAPSULE, r::NUTRITIOUS_OYSTER,
    r::STONE_HUMIDIFIER, r::NEOWS_TALISMAN, r::POMANDER, r::CURSED_PEARL,
    r::DOWSING_ROD, r::HEFTY_TABLET, r::LARGE_CAPSULE, r::LEAFY_POULTICE,
    r::NEOWS_SACRIFICE, r::PRECARIOUS_SHEARS, r::SILKEN_TRESS, r::SILVER_CRUCIBLE,
];

#[derive(Clone, Copy, Debug)]
pub struct AncientCtx {
    pub act: u8,
    pub n_goopy_defends: usize,
    pub n_basic_strikes: usize,
    pub n_removable: usize,
    pub n_instinct_ok: usize,
    pub n_swift_ok: usize,
    pub has_event_pet: bool,
    pub has_starter_relic: bool,
    pub has_archaic_card: bool,
}

/// Generate exact 3-slot Ancient relic offers matching `decomp/MegaCrit/Sts2/Core/Models/Events/*.cs`.
pub fn ancient_offers(ancient: &str, ctx: AncientCtx, owned: &[u16], rng: &mut u64) -> Vec<u16> {
    let pick_one = |pool: &[u16], used: &mut Vec<u16>, rng: &mut u64| {
        let avail: Vec<u16> = pool.iter().copied().filter(|id| !owned.contains(id) && !used.contains(id)).collect();
        if !avail.is_empty() {
            let rid = avail[next_usize(rng, avail.len())];
            used.push(rid);
        }
    };
    let shuffle_take = |mut pool: Vec<u16>, k: usize, used: &mut Vec<u16>, rng: &mut u64| {
        pool.retain(|id| !owned.contains(id) && !used.contains(id));
        for i in (1..pool.len()).rev() {
            let j = next_usize(rng, i + 1);
            pool.swap(i, j);
        }
        for rid in pool.into_iter().take(k) {
            used.push(rid);
        }
    };

    let mut out = Vec::with_capacity(3);
    match ancient {
        "NEOW" => {
            // Exact Neow.cs:143-207: roll curse first, exclude conflicting positives, add 1 from each pair, take 2 positives + curse
            let avail_c: Vec<u16> = NEOW_CURSED.iter().copied().filter(|id| !owned.contains(id)).collect();
            let curse = if !avail_c.is_empty() { Some(avail_c[next_usize(rng, avail_c.len())]) } else { None };
            let mut pos: Vec<u16> = NEOW_POSITIVES.to_vec();
            for &(a, b) in &NEOW_PAIRS {
                pos.push(if next_usize(rng, 2) == 0 { a } else { b });
            }
            if let Some(c) = curse {
                pos.retain(|&p| !matches!(
                    (c, p),
                    (r::CURSED_PEARL, r::GOLDEN_PEARL)
                        | (r::HEFTY_TABLET, r::ARCANE_SCROLL)
                        | (r::LEAFY_POULTICE, r::NEW_LEAF)
                        | (r::PRECARIOUS_SHEARS, r::PRECISE_SCISSORS)
                        | (r::NEOWS_SACRIFICE, r::PHIAL_HOLSTER | r::LOST_COFFER)
                        | (r::LARGE_CAPSULE, r::LAVA_ROCK | r::SMALL_CAPSULE)
                ));
            }
            shuffle_take(pos, 2, &mut out, rng);
            if let Some(c) = curse {
                out.push(c);
            }
        }
        "OROBAS" => {
            let s1_third = if next_usize(rng, 3) == 0 { r::PRISMATIC_GEM } else { r::SEA_GLASS };
            pick_one(&[r::ELECTRIC_SHRYMP, r::GLASS_EYE, s1_third], &mut out, rng);
            pick_one(&[r::ALCHEMICAL_COFFER, r::DRIFTWOOD, r::RADIANT_PEARL, r::SAND_CASTLE], &mut out, rng);
            let mut s3 = Vec::with_capacity(2);
            if ctx.has_starter_relic { s3.push(r::TOUCH_OF_OROBAS); }
            if ctx.has_archaic_card { s3.push(r::ARCHAIC_TOOTH); }
            if !s3.is_empty() {
                pick_one(&s3, &mut out, rng);
            } else {
                pick_one(&[r::ELECTRIC_SHRYMP, r::GLASS_EYE, r::ALCHEMICAL_COFFER, r::DRIFTWOOD, r::RADIANT_PEARL, r::SAND_CASTLE], &mut out, rng);
            }
        }
        "PAEL" => {
            pick_one(&[r::PAELS_FLESH, r::PAELS_HORN, r::PAELS_TEARS], &mut out, rng);
            let mut s2 = Vec::with_capacity(8);
            s2.push(r::PAELS_WING); s2.push(r::PAELS_WING);
            if ctx.n_goopy_defends >= 3 { s2.push(r::PAELS_CLAW); s2.push(r::PAELS_CLAW); }
            if ctx.n_removable >= 5 { s2.push(r::PAELS_TOOTH); s2.push(r::PAELS_TOOTH); }
            s2.push(r::PAELS_GROWTH);
            pick_one(&s2, &mut out, rng);
            let mut s3 = vec![r::PAELS_EYE, r::PAELS_BLOOD];
            if !ctx.has_event_pet {
                s3.push(r::PAELS_LEGION);
            }
            pick_one(&s3, &mut out, rng);
        }
        "TEZCATARA" => {
            // Tezcatara.cs:597-645: Pool 1 (NutritiousSoup requires basic Strike), Pool 2 (BiiigHug/Storybook/ToastyMittens), Pool 3 (GoldenCompass/PumpkinCandle/SealOfGold/ToyBox)
            let mut p1 = vec![r::VERY_HOT_COCOA, r::YUMMY_COOKIE];
            if ctx.n_basic_strikes > 0 { p1.push(r::NUTRITIOUS_SOUP); }
            pick_one(&p1, &mut out, rng);
            pick_one(&[r::BIIIG_HUG, r::STORYBOOK, r::TOASTY_MITTENS], &mut out, rng);
            pick_one(&[r::GOLDEN_COMPASS, r::PUMPKIN_CANDLE, r::SEAL_OF_GOLD, r::TOY_BOX], &mut out, rng);
        }
        "DARV" => {
            // Darv.cs:718-732: 50% chance Slot 3 is DUSTY_TOME!
            let mut pool = vec![
                r::ASTROLABE, r::BLACK_STAR, r::CALLING_BELL, r::EMPTY_CAGE,
                r::PANDORAS_BOX, r::PHILOSOPHERS_STONE, r::RUNIC_PYRAMID,
                r::SNECKO_EYE, r::VELVET_CHOKER,
            ];
            if ctx.act == 1 {
                pool.push(r::ECTOPLASM);
                pool.push(r::SOZU);
            }
            let offer_tome = next_usize(rng, 2) == 0 && !owned.contains(&r::DUSTY_TOME);
            shuffle_take(pool, if offer_tome { 2 } else { 3 }, &mut out, rng);
            if offer_tome {
                out.push(r::DUSTY_TOME);
            }
        }
        "NONUPEIPE" => {
            // Nonupeipe.cs:805-834: single unified pool of 9 + BeautifulBracelet (if >=4 Swift-enchantable)
            let mut pool = vec![
                r::BLESSED_ANTLER, r::BRILLIANT_SCARF, r::DELICATE_FROND,
                r::DIAMOND_DIADEM, r::FUR_COAT, r::GLITTER,
                r::JEWELRY_BOX, r::LOOMING_FRUIT, r::SIGNET_RING,
            ];
            if ctx.n_swift_ok >= 4 {
                pool.push(r::BEAUTIFUL_BRACELET);
            }
            shuffle_take(pool, 3, &mut out, rng);
        }
        "TANX" => {
            // Tanx.cs:871-897: single unified pool of 9 (incl. TANXS_WHISTLE!) + TriBoomerang (if >=3 Instinct-enchantable)
            let mut pool = vec![
                r::CLAWS, r::CROSSBOW, r::IRON_CLUB, r::MEAT_CLEAVER, r::SAI,
                r::SPIKED_GAUNTLETS, r::TANXS_WHISTLE, r::THROWING_AXE, r::WAR_HAMMER,
            ];
            if ctx.n_instinct_ok >= 3 {
                pool.push(r::TRI_BOOMERANG);
            }
            shuffle_take(pool, 3, &mut out, rng);
        }
        "VAKUU" => {
            pick_one(&[r::BLOOD_SOAKED_ROSE, r::WHISPERING_EARRING, r::FIDDLE], &mut out, rng);
            pick_one(&[r::PRESERVED_FOG, r::SERE_TALON, r::DISTINGUISHED_CAPE], &mut out, rng);
            pick_one(&[r::CHOICES_PARADOX, r::MUSIC_BOX, r::LORDS_PARASOL, r::JEWELED_MASK], &mut out, rng);
        }
        _ => {
            pick_one(&NEOW_POSITIVES, &mut out, rng);
        }
    }
    while out.len() < 3 {
        let before = out.len();
        pick_one(&NEOW_POSITIVES, &mut out, rng);
        if out.len() == before { break; }
    }
    out
}
