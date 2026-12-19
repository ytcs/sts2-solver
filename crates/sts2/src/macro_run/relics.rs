use std::collections::HashSet;

use crate::ids::relic as r;

use super::data::{data, RAR_COMMON, RAR_RARE, RAR_SHOP, RAR_UNCOMMON};
use super::map::{next_f32, next_usize};

#[derive(Clone, Debug)]
pub struct RelicGrabBag {
    pub pools: [Vec<u16>; 4], // Common, Uncommon, Rare, Shop
    pub seen: HashSet<u16>,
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
        RelicGrabBag { pools, seen }
    }

    pub fn mark_seen(&mut self, rid: u16) {
        self.seen.insert(rid);
    }

    pub fn draw(&mut self, rar: u8) -> u16 {
        let idx = (rar as usize).min(3);
        while let Some(rid) = self.pools[idx].pop() {
            if self.seen.insert(rid) {
                return rid;
            }
        }
        // Fallback through Common -> Uncommon -> Rare -> Circlet
        for k in [RAR_COMMON, RAR_UNCOMMON, RAR_RARE, RAR_SHOP] {
            while let Some(rid) = self.pools[k as usize].pop() {
                if self.seen.insert(rid) {
                    return rid;
                }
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

/// Exact 13 solo positive Neow relics (including BOOMING_CONCH, FISHING_ROD, WINGED_BOOTS).
pub const NEOW_POSITIVES: [u16; 13] = [
    r::ARCANE_SCROLL, r::BOOMING_CONCH, r::FISHING_ROD, r::GOLDEN_PEARL,
    r::KALEIDOSCOPE, r::LEAD_PAPERWEIGHT, r::LOST_COFFER, r::NEOWS_TORMENT,
    r::NEW_LEAF, r::PHIAL_HOLSTER, r::PRECISE_SCISSORS, r::SCROLL_BOXES,
    r::WINGED_BOOTS,
];

const NEOW_SLOT2: [u16; 6] = [
    r::LAVA_ROCK, r::SMALL_CAPSULE, r::NUTRITIOUS_OYSTER,
    r::STONE_HUMIDIFIER, r::NEOWS_TALISMAN, r::POMANDER,
];

const NEOW_CURSED: [u16; 10] = [
    r::CURSED_PEARL, r::DOWSING_ROD, r::HEFTY_TABLET, r::LARGE_CAPSULE,
    r::LEAFY_POULTICE, r::NEOWS_BONES, r::NEOWS_SACRIFICE,
    r::PRECARIOUS_SHEARS, r::SILKEN_TRESS, r::SILVER_CRUCIBLE,
];

/// Generate exact 3-slot Ancient relic offers matching `decomp/MegaCrit.Sts2.Core.Models.Events/*.cs`.
pub fn ancient_offers(
    ancient: &str,
    act: u8,
    n_defends: usize,
    n_removable: usize,
    owned: &[u16],
    rng: &mut u64,
) -> Vec<u16> {
    let pick_one = |pool: &[u16], used: &mut Vec<u16>, rng: &mut u64| {
        let avail: Vec<u16> = pool.iter().copied().filter(|id| !owned.contains(id) && !used.contains(id)).collect();
        if !avail.is_empty() {
            let rid = avail[next_usize(rng, avail.len())];
            used.push(rid);
        }
    };
    let mut out = Vec::with_capacity(3);
    match ancient {
        "NEOW" => {
            pick_one(&NEOW_POSITIVES, &mut out, rng);
            let mut s2 = Vec::with_capacity(NEOW_POSITIVES.len() + NEOW_SLOT2.len());
            s2.extend_from_slice(&NEOW_POSITIVES);
            s2.extend_from_slice(&NEOW_SLOT2);
            pick_one(&s2, &mut out, rng);
            pick_one(&NEOW_CURSED, &mut out, rng);
        }
        "OROBAS" => {
            // Slot 1: uniform among [ELECTRIC_SHRYMP, GLASS_EYE, (PRISMATIC_GEM 1/3 else SEA_GLASS 2/3)]
            let s1_third = if next_usize(rng, 3) == 0 { r::PRISMATIC_GEM } else { r::SEA_GLASS };
            pick_one(&[r::ELECTRIC_SHRYMP, r::GLASS_EYE, s1_third], &mut out, rng);
            // Slot 2: uniform among [ALCHEMICAL_COFFER, DRIFTWOOD, RADIANT_PEARL, SAND_CASTLE]
            pick_one(&[r::ALCHEMICAL_COFFER, r::DRIFTWOOD, r::RADIANT_PEARL, r::SAND_CASTLE], &mut out, rng);
            // Slot 3: [TOUCH_OF_OROBAS, ARCHAIC_TOOTH]
            pick_one(&[r::TOUCH_OF_OROBAS, r::ARCHAIC_TOOTH], &mut out, rng);
        }
        "PAEL" => {
            // Slot 1: Pael's Flesh / Horn / Tears
            pick_one(&[r::PAELS_FLESH, r::PAELS_HORN, r::PAELS_TEARS], &mut out, rng);
            // Slot 2: Wing/Claw/Tooth weighted 2x vs Growth 1x (Claw requires >=3 Defends; Tooth requires >=5 removable)
            let mut s2 = Vec::with_capacity(8);
            s2.push(r::PAELS_WING); s2.push(r::PAELS_WING);
            if n_defends >= 3 { s2.push(r::PAELS_CLAW); s2.push(r::PAELS_CLAW); }
            if n_removable >= 5 { s2.push(r::PAELS_TOOTH); s2.push(r::PAELS_TOOTH); }
            s2.push(r::PAELS_GROWTH);
            pick_one(&s2, &mut out, rng);
            // Slot 3: Eye / Blood / Legion
            pick_one(&[r::PAELS_EYE, r::PAELS_BLOOD, r::PAELS_LEGION], &mut out, rng);
        }
        "TEZCATARA" => {
            pick_one(&[r::NUTRITIOUS_SOUP, r::VERY_HOT_COCOA, r::YUMMY_COOKIE], &mut out, rng);
            pick_one(&[r::BIIIG_HUG, r::STORYBOOK, r::SEAL_OF_GOLD, r::TOASTY_MITTENS], &mut out, rng);
            pick_one(&[r::GOLDEN_COMPASS, r::PUMPKIN_CANDLE, r::TOY_BOX], &mut out, rng);
        }
        "DARV" => {
            let mut pool = vec![
                r::ASTROLABE, r::BLACK_STAR, r::CALLING_BELL, r::EMPTY_CAGE,
                r::PANDORAS_BOX, r::PHILOSOPHERS_STONE, r::RUNIC_PYRAMID,
                r::SNECKO_EYE, r::VELVET_CHOKER,
            ];
            if act == 1 {
                pool.push(r::ECTOPLASM);
                pool.push(r::SOZU);
            }
            for _ in 0..3 {
                pick_one(&pool, &mut out, rng);
            }
        }
        "NONUPEIPE" => {
            pick_one(&[r::BLESSED_ANTLER, r::BRILLIANT_SCARF, r::DELICATE_FROND], &mut out, rng);
            pick_one(&[r::DIAMOND_DIADEM, r::FUR_COAT, r::GLITTER], &mut out, rng);
            pick_one(&[r::JEWELRY_BOX, r::LOOMING_FRUIT, r::SIGNET_RING, r::BEAUTIFUL_BRACELET], &mut out, rng);
        }
        "TANX" => {
            pick_one(&[r::CLAWS, r::CROSSBOW, r::IRON_CLUB], &mut out, rng);
            pick_one(&[r::MEAT_CLEAVER, r::SAI, r::SPIKED_GAUNTLETS], &mut out, rng);
            pick_one(&[r::THROWING_AXE, r::TRI_BOOMERANG, r::WAR_HAMMER], &mut out, rng);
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
        pick_one(&NEOW_POSITIVES, &mut out, rng);
        if out.len() < 3 { break; }
    }
    out
}
