"""Exact STS2 v0.115.0 non-combat relic, Ancient, quest, and persistent-state rules for `MacroRunEnv`.

Derived directly from `decomp/MegaCrit/Sts2/Core/Models/{Relics,Events,Cards,Encounters}/` (zero runtime decomp dependency).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sim import MacroRunEnv

# Exact EncounterTag table (25 tagged encounters in v0.115.0) for ActModel.AddWithoutRepeatingTags
ENCOUNTER_TAGS: dict[str, tuple[str, ...]] = {
    "BOWLBUGS_NORMAL": ("Workers",),
    "BOWLBUGS_WEAK": ("Workers",),
    "CHOMPERS_NORMAL": ("Chomper",),
    "CORPSE_SLUGS_NORMAL": ("Slugs",),
    "CORPSE_SLUGS_WEAK": ("Slugs",),
    "EXOSKELETONS_NORMAL": ("Exoskeletons",),
    "EXOSKELETONS_WEAK": ("Exoskeletons",),
    "FLYCONID_NORMAL": ("Mushroom", "Slimes"),
    "FUZZY_WURM_CRAWLER_WEAK": ("Crawler",),
    "KNIGHTS_ELITE": ("Knights",),
    "NIBBITS_WEAK": ("Nibbit",),
    "OVERGROWTH_CRAWLERS": ("Crawler", "Shrinker"),
    "SCROLLS_OF_BITING_NORMAL": ("Scrolls",),
    "SCROLLS_OF_BITING_WEAK": ("Scrolls",),
    "SEAPUNK_NORMAL": ("Seapunk",),
    "SEAPUNK_WEAK": ("Seapunk",),
    "SHRINKER_BEETLE_WEAK": ("Shrinker",),
    "SLIMES_NORMAL": ("Slimes",),
    "SLIMES_WEAK": ("Slimes",),
    "SLITHERING_STRANGLER_NORMAL": ("Jaxfruit", "Slimes"),
    "SLUMBERING_BEETLE_NORMAL": ("Workers",),
    "SNAPPING_JAXFRUIT_NORMAL": ("Jaxfruit", "Mushroom"),
    "THIEVING_HOPPER_WEAK": ("Thieves",),
    "TUNNELER_NORMAL": ("Burrower", "Chomper"),
    "TUNNELER_WEAK": ("Burrower",),
}

# Eternal cards: IsRemovable == false, IsTransformable == false (CardModel.cs:843)
ETERNAL_CARDS = frozenset({
    "ASCENDERS_BANE", "BAD_LUCK", "CURSE_OF_THE_BELL", "ENTHRALLED", "FOLLY", "GREED",
})

# Non-Eternal removable curses (prioritized when forced/auto-removing, selectable at shops/events)
REMOVABLE_CURSES = frozenset({
    "CLUMSY", "DEBT", "DECAY", "DOUBT", "GUILTY", "INJURY", "NORMALITY", "POOR_SLEEP",
    "REGRET", "SHAME", "SPORE_MIND", "WRITHE",
})

# Relics with IsAllowedInShops => false
DISALLOWED_IN_SHOPS = frozenset({
    "BOWLER_HAT", "OLD_COIN", "LUCKY_FYSH", "THE_COURIER", "AMETHYST_AUBERGINE",
})

# 17 relics purged from grab bags at TotalFloor >= 41 (RelicLists.cs:66-85)
LATE_ACT3_PURGED_RELICS = frozenset({
    "AMETHYST_AUBERGINE", "BOOK_OF_FIVE_RINGS", "BOWLER_HAT", "DRAGON_FRUIT",
    "FROZEN_EGG", "GIRYA", "JUZU_BRACELET", "LASTING_CANDY", "LUCKY_FYSH",
    "MEAL_TICKET", "MOLTEN_EGG", "OLD_COIN", "PLANISPHERE", "SHOVEL",
    "TOXIC_EGG", "WHITE_BEAST_STATUE", "WHITE_STAR",
})

# Event pet relics (Player.HasEventPet)
EVENT_PET_RELICS = frozenset({"BYRDPIP", "BYRDINE", "PAELS_LEGION", "WUPPY"})

# Touch of Orobas starter relic upgrades (all 6 characters incl. Fool)
STARTER_UPGRADES: dict[str, str] = {
    "BURNING_BLOOD": "BLACK_BLOOD",
    "RING_OF_THE_SNAKE": "RING_OF_THE_DRAKE",
    "CRACKED_CORE": "INFUSED_CORE",
    "DIVINE_RIGHT": "DIVINE_DESTINY",
    "BOUND_PHYLACTERY": "PHYLACTERY_UNBOUND",
    "SONG_BOW": "STORYTELLER",
}

# Archaic Tooth starter card transcendences (all 6 characters incl. Fool)
ARCHAIC_TRANSFORMS: dict[str, str] = {
    "BASH": "BREAK",
    "NEUTRALIZE": "SUPPRESS",
    "DUALCAST": "QUADCAST",
    "FALLING_STAR": "METEOR_SHOWER",
    "UNLEASH": "PROTECTOR",
    "FOOLISH_SHOT": "DIVINE_SHOT",
}

# Fake Merchant event shop relics (6 of 9 shown at 50g each)
FAKE_SHOP_RELICS: tuple[str, ...] = (
    "FAKE_ANCHOR", "FAKE_BLOOD_VIAL", "FAKE_HAPPY_FLOWER", "FAKE_LEES_WAFFLE",
    "FAKE_MANGO", "FAKE_ORICHALCUM", "FAKE_SNECKO_EYE", "FAKE_STRIKE_DUMMY",
    "FAKE_VENERABLE_TEA_SET",
)

# Permanent card growth counters serialized in scenario `deck[i].props`
PERSISTENT_CARD_GROWTH: dict[str, str] = {
    "GENETIC_ALGORITHM": "IncreasedBlock",
    "THE_SCYTHE": "IncreasedDamage",
    "SHOW_OFF": "IncreasedAim",
}

# Relics with persistent `[SavedProperty]` serialized into combat scenario `relics[i].props`
# Value is (prop_name, is_bool)
COMBAT_RELIC_PROPS: dict[str, tuple[str, bool]] = {
    # 11 SETUP_RELICS
    "PEN_NIB": ("AttacksPlayed", False),
    "NUNCHAKU": ("AttacksPlayed", False),
    "TUNING_FORK": ("SkillsPlayed", False),
    "IRON_CLUB": ("CardsPlayed", False),
    "JOSS_PAPER": ("CardsExhausted", False),
    "GALACTIC_DUST": ("StarsSpent", False),
    "HAPPY_FLOWER": ("TurnsSeen", False),
    "FAKE_HAPPY_FLOWER": ("TurnsSeen", False),
    "PENDULUM": ("TurnsSeen", False),
    "POLLINOUS_CORE": ("TurnsSeen", False),
    "LIZARD_TAIL": ("WasUsed", True),
    # Non-SETUP_RELICS persistent combat state
    "GIRYA": ("TimesLifted", False),
    "VENERABLE_TEA_SET": ("GainEnergyInNextCombat", True),
    "FAKE_VENERABLE_TEA_SET": ("GainEnergyInNextCombat", True),
    "PUMPKIN_CANDLE": ("KindleCount", False),
    "EMBER_TEA": ("CombatsLeft", False),
    "BONE_TEA": ("CombatsLeft", False),
    "TEA_OF_DISCOURTESY": ("CombatsLeft", False),
    "BATH_ROBES": ("WasUsed", True),
    "MAW_BANK": ("HasItemBeenBought", True),
    "BYRDPIP": ("SwoopsPlayed", False),
    "SWORD_OF_STONE": ("ElitesDefeated", False),
}

# Neow exact pools & exclusion rules (Neow.cs:68-110, 229-294)
NEOW_CURSES: tuple[str, ...] = (
    "CURSED_PEARL", "DOWSING_ROD", "HEFTY_TABLET", "LARGE_CAPSULE", "LEAFY_POULTICE",
    "NEOWS_BONES", "NEOWS_SACRIFICE", "PRECARIOUS_SHEARS", "SILKEN_TRESS", "SILVER_CRUCIBLE",
)
NEOW_POSITIVES_BASE: tuple[str, ...] = (
    "ARCANE_SCROLL", "GOLDEN_PEARL", "KALEIDOSCOPE", "LEAD_PAPERWEIGHT", "LOST_COFFER",
    "NEW_LEAF", "NEOWS_TORMENT", "PHIAL_HOLSTER", "PRECISE_SCISSORS", "SCROLL_BOXES",
)
NEOW_COINFLIP_PAIRS: tuple[tuple[str, str], ...] = (
    ("LAVA_ROCK", "SMALL_CAPSULE"),
    ("NUTRITIOUS_OYSTER", "STONE_HUMIDIFIER"),
    ("NEOWS_TALISMAN", "POMANDER"),
)
NEOW_EXCLUSIONS: dict[str, tuple[str, ...]] = {
    "CURSED_PEARL": ("GOLDEN_PEARL",),
    "HEFTY_TABLET": ("ARCANE_SCROLL",),
    "LEAFY_POULTICE": ("NEW_LEAF",),
    "PRECARIOUS_SHEARS": ("PRECISE_SCISSORS",),
    "NEOWS_SACRIFICE": ("PHIAL_HOLSTER", "LOST_COFFER"),
    "LARGE_CAPSULE": ("LAVA_ROCK", "SMALL_CAPSULE"),
}


def generate_ancient_options(env: MacroRunEnv, relic_ids: dict[str, int], ancients_data: dict) -> list[str]:
    """Generate exact v0.115.0 3-option relic offers for all 8 Ancients (Neow, Darv, Orobas, Pael, Tezcatara, Vakuu, Nonupeipe, Tanx)."""
    rng = env.rng
    anc = env.ancient
    owned = set(env.relics)

    def avail(seq) -> list[str]:
        return [r for r in seq if r in relic_ids and r not in owned]

    if anc == "NEOW":
        curses = avail(NEOW_CURSES)
        curse = rng.choice(curses) if curses else None
        excl = set(NEOW_EXCLUSIONS.get(curse, ())) if curse else set()
        pos_pool = [r for r in avail(NEOW_POSITIVES_BASE) if r not in excl]
        for a, b in NEOW_COINFLIP_PAIRS:
            if a in excl or b in excl:
                continue
            pick = rng.choice([a, b])
            if pick in relic_ids and pick not in owned:
                pos_pool.append(pick)
        pos = rng.sample(pos_pool, min(2, len(pos_pool)))
        out = pos + ([curse] if curse else [])
        return out

    if anc == "DARV":
        # Darv.cs:157-197: Ectoplasm & Sozu only allowed in Act 2 (act == 1); DustyTome 50% forced 3rd slot
        pool = avail(ancients_data["ancients"]["DARV"]["relics"])
        if env.act >= 2:
            pool = [r for r in pool if r not in ("ECTOPLASM", "SOZU")]
        if "DUSTY_TOME" in pool and rng.random() < 0.5:
            others = [r for r in pool if r != "DUSTY_TOME"]
            return rng.sample(others, min(2, len(others))) + ["DUSTY_TOME"]
        return rng.sample(pool, min(3, len(pool)))

    if anc == "OROBAS":
        # Orobas.cs:86-121, 224-235: slot 1 = PrismaticGem (1/3) vs SeaGlass (2/3); slot 2 = pool; slot 3 = TouchOfOrobas / ArchaicTooth
        opts = []
        s1 = "PRISMATIC_GEM" if rng.random() < (1.0 / 3.0) else "SEA_GLASS"
        if s1 in relic_ids and s1 not in owned:
            opts.append(s1)
        s3_cands = []
        if any(r in STARTER_UPGRADES for r in env.relics) and "TOUCH_OF_OROBAS" not in owned:
            s3_cands.append("TOUCH_OF_OROBAS")
        if any(c.cid in ARCHAIC_TRANSFORMS for c in env.deck) and "ARCHAIC_TOOTH" not in owned:
            s3_cands.append("ARCHAIC_TOOTH")
        if s3_cands:
            opts.append(rng.choice(s3_cands))
        rest = [r for r in avail(ancients_data["ancients"]["OROBAS"]["relics"]) if r not in opts and r not in ("PRISMATIC_GEM", "SEA_GLASS", "TOUCH_OF_OROBAS", "ARCHAIC_TOOTH")]
        need = 3 - len(opts)
        if need > 0 and rest:
            opts.extend(rng.sample(rest, min(need, len(rest))))
        return opts[:3]

    if anc == "PAEL":
        # Pael.cs:172-192: conditions for Claw (enchantable>=3), Tooth (removable>=5), Legion (!HasEventPet)
        pool = avail(ancients_data["ancients"]["PAEL"]["relics"])
        if sum(1 for c in env.deck if c.enchant is None) < 3:
            pool = [r for r in pool if r != "PAELS_CLAW"]
        if env._removable_count() < 5:
            pool = [r for r in pool if r != "PAELS_TOOTH"]
        if env._has_event_pet():
            pool = [r for r in pool if r != "PAELS_LEGION"]
        return rng.sample(pool, min(3, len(pool)))

    if anc == "TEZCATARA":
        pool = avail(ancients_data["ancients"]["TEZCATARA"]["relics"])
        if not any(c.cid.startswith("STRIKE_") for c in env.deck):
            pool = [r for r in pool if r != "NUTRITIOUS_SOUP"]
        return rng.sample(pool, min(3, len(pool)))

    if anc == "NONUPEIPE":
        pool = avail(ancients_data["ancients"]["NONUPEIPE"]["relics"])
        if sum(1 for c in env.deck if c.enchant is None) < 4:
            pool = [r for r in pool if r != "BEAUTIFUL_BRACELET"]
        return rng.sample(pool, min(3, len(pool)))

    if anc == "TANX":
        pool = avail(ancients_data["ancients"]["TANX"]["relics"])
        if sum(1 for c in env.deck if c.enchant is None) < 3:
            pool = [r for r in pool if r != "TRI_BOOMERANG"]
        return rng.sample(pool, min(3, len(pool)))

    # VAKUU and any fallback
    pool = avail(ancients_data["ancients"].get(anc, {}).get("relics", []))
    return rng.sample(pool, min(3, len(pool)))


def on_obtain_relic(env: MacroRunEnv, rid: str):
    """Execute exact v0.115.0 `AfterObtained` effect for any Ancient, Shop, Event, or Reward relic."""
    rng = env.rng

    # ---- Potion slots & instant potions ----
    if rid == "POTION_BELT":
        env.max_potion_slots = min(9, env.max_potion_slots + 2)
    elif rid == "ALCHEMICAL_COFFER":
        env.max_potion_slots = min(9, env.max_potion_slots + 4)
        for _ in range(4):
            env._add_potion_or_queue(env._draw_potion())
    elif rid == "PHIAL_HOLSTER":
        env.max_potion_slots = min(9, env.max_potion_slots + 1)
        for _ in range(2):
            env._add_potion_or_queue(env._draw_potion())
    elif rid == "CAULDRON":
        for _ in range(5):
            env._add_potion_or_queue(env._draw_potion())

    # ---- Max HP / Heal ----
    elif rid == "STRAWBERRY":
        env._gain_max_hp(7)
    elif rid == "PEAR":
        env._gain_max_hp(10)
    elif rid == "MANGO":
        env._gain_max_hp(14)
    elif rid == "BIG_MUSHROOM":
        env._gain_max_hp(20)
    elif rid == "LOOMING_FRUIT":
        env._gain_max_hp(31)
    elif rid == "NUTRITIOUS_OYSTER":
        env._gain_max_hp(11)
    elif rid == "LEES_WAFFLE":
        env._gain_max_hp(7)
        env.hp = env.max_hp
    elif rid == "FAKE_MANGO":
        env._gain_max_hp(3)
    elif rid == "FAKE_LEES_WAFFLE":
        env.hp = min(env.max_hp, env.hp + int(env.max_hp * 0.10))
    elif rid == "FRAGRANT_MUSHROOM":
        env.hp = max(0, env.hp - 15)
        env._upgrade_random_cards(2)
        if env.hp <= 0:
            env._die()

    # ---- Gold ----
    elif rid == "OLD_COIN":
        env._gain_gold(300)
    elif rid == "GOLDEN_PEARL":
        env._gain_gold(150)
    elif rid == "CURSED_PEARL":
        env._add_card("GREED")
        env._gain_gold(333)
    elif rid == "SIGNET_RING":
        env._gain_gold(888)
    elif rid == "SILKEN_TRESS":
        env.gold = 0
        env.relic_props["SILKEN_TRESS"] = 0  # 0 = unused (Glam next card reward)

    # ---- Energy / Curse / Card Additions ----
    elif rid == "BLOOD_SOAKED_ROSE":
        env._add_card("ENTHRALLED")
    elif rid == "PUMPKIN_CANDLE":
        env.relic_props["PUMPKIN_CANDLE"] = env.relic_props.get("PUMPKIN_CANDLE", 0) + 5
    elif rid == "JEWELRY_BOX":
        env._add_card("APOTHEOSIS")
    elif rid == "ARCANE_SCROLL":
        cards = env._draw_cards("event", 1, fixed_rarity="Rare", no_upgrade=True)
        if cards:
            env._add_card(cards[0][0], 0)
    elif rid == "HEFTY_TABLET":
        env._add_card("INJURY")
        env.post_combat_queue.append(("CARD_REWARD", "Rare"))
    elif rid == "DUSTY_TOME":
        env._add_ancient_class_card(upgraded=True)
    elif rid == "DISTINGUISHED_CAPE":
        for _ in range(2):
            env._add_random_curse()
        for _ in range(3):
            env._add_card("APPARITION")
    elif rid == "SERE_TALON":
        env._gain_max_hp(-9)
        for _ in range(3):
            env._add_card("WISH")
    elif rid == "STORYBOOK":
        env._add_card("BRIGHTEST_FLAME")
    elif rid == "TANXS_WHISTLE":
        env._add_card("WHISTLE")
    elif rid == "DOWSING_ROD":
        env._add_card("DOWSING")
        env.dowsing_rooms = 0
    elif rid == "NEOWS_TORMENT":
        env._add_card("NEOWS_FURY")
    elif rid == "PAELS_HORN":
        env._add_card("RELAX")
        env._add_card("RELAX")
    elif rid == "NEOWS_SACRIFICE":
        env._add_potion_or_queue("AMBERGRIS")
        env._add_card("GUILTY")
    elif rid == "LEAD_PAPERWEIGHT":
        env.post_combat_queue.append(("CARD_REWARD", "Colorless2"))
    elif rid == "SCROLL_BOXES":
        # Add 2 Common + 1 Uncommon (Defect 1% chance 3x CLAW)
        if env.character == "DEFECT" and rng.random() < 0.01:
            for _ in range(3):
                env._add_card("CLAW")
        else:
            for rar in ("Common", "Common", "Uncommon"):
                cs = env._draw_cards("event", 1, fixed_rarity=rar)
                if cs:
                    env._add_card(*cs[0])
    elif rid == "ORRERY":
        for _ in range(5):
            env.post_combat_queue.append(("CARD_REWARD", "hallway"))
    elif rid == "GLASS_EYE":
        for rar in ("Common", "Common", "Uncommon", "Uncommon", "Rare"):
            env.post_combat_queue.append(("CARD_REWARD", rar))
    elif rid == "LOST_COFFER":
        env.post_combat_queue.append(("CARD_REWARD", "hallway"))
        env._add_potion_or_queue(env._draw_potion())
    elif rid == "KALEIDOSCOPE":
        for _ in range(2):
            env.post_combat_queue.append(("CARD_REWARD", "Foreign"))
    elif rid == "SEA_GLASS":
        # Pick 1 other character, offer 3 card rewards from that character (compact approximation of 15-card draft)
        for rar in ("Common", "Uncommon", "Rare"):
            env.post_combat_queue.append(("CARD_REWARD", f"Foreign:{rar}"))

    # ---- Relics granting Relics / Upgrades / Starter Transformations ----
    elif rid == "CALLING_BELL":
        env._add_card("CURSE_OF_THE_BELL")
        for rar in ("Common", "Uncommon", "Rare"):
            env._add_relic(env._draw_relic(rar))
    elif rid == "SMALL_CAPSULE":
        env._add_relic(env._draw_relic())
    elif rid == "LARGE_CAPSULE":
        for _ in range(2):
            env._add_relic(env._draw_relic())
        env._add_card(f"STRIKE_{env.character}")
        env._add_card(f"DEFEND_{env.character}")
    elif rid == "NEOWS_BONES":
        env._add_random_curse()
        # 2 random Neow positives
        cands = [r for r in NEOW_POSITIVES_BASE if r not in env.relics]
        for r in rng.sample(cands, min(2, len(cands))):
            env._add_relic(r)
    elif rid == "TOY_BOX":
        env.relic_props["TOY_BOX"] = 0
        for _ in range(5):
            r = env._draw_relic()
            if r:
                env.wax_relics.append(r)
                env._add_relic(r)
    elif rid == "TOUCH_OF_OROBAS":
        for i, r in enumerate(list(env.relics)):
            if r in STARTER_UPGRADES:
                env.relics[i] = STARTER_UPGRADES[r]
                break
    elif rid == "ARCHAIC_TOOTH":
        for c in env.deck:
            if c.cid in ARCHAIC_TRANSFORMS:
                c.cid = ARCHAIC_TRANSFORMS[c.cid]
                break

    # ---- Deck Upgrades, Removals, Transforms, Clones, Enchants ----
    elif rid == "WAR_PAINT":
        env._upgrade_random_cards(2, card_type="Skill")
    elif rid == "WHETSTONE":
        env._upgrade_random_cards(2, card_type="Attack")
    elif rid == "SAND_CASTLE":
        env._upgrade_random_cards(6)
    elif rid == "NEOWS_TALISMAN":
        env._upgrade_first_matching(lambda c: c.cid.startswith("STRIKE_"))
        env._upgrade_first_matching(lambda c: c.cid.startswith("DEFEND_"))
    elif rid == "POMANDER":
        env.post_combat_queue.append(("DECK_PICK", ("upgrade", 0)))
    elif rid == "YUMMY_COOKIE":
        for _ in range(4):
            env.post_combat_queue.append(("DECK_PICK", ("upgrade", 0)))
    elif rid == "PRECISE_SCISSORS":
        env.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
    elif rid == "EMPTY_CAGE":
        for _ in range(2):
            env.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
    elif rid == "PRECARIOUS_SHEARS":
        env.hp = max(0, env.hp - 16)
        if env.hp <= 0:
            env._die()
        else:
            for _ in range(2):
                env.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
    elif rid == "BIIIG_HUG":
        for _ in range(4):
            env.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
    elif rid == "PRESERVED_FOG":
        env._add_card("FOLLY")
        for _ in range(3):
            env.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
    elif rid == "NEW_LEAF":
        env.post_combat_queue.append(("DECK_PICK", ("transform", 0)))
    elif rid == "LEAFY_POULTICE":
        env._gain_max_hp(-12)
        env._transform_first_matching(lambda c: c.cid.startswith("STRIKE_"))
        env._transform_first_matching(lambda c: c.cid.startswith("DEFEND_"))
    elif rid == "PANDORAS_BOX":
        for idx, c in enumerate(list(env.deck)):
            if c.cid.startswith(("STRIKE_", "DEFEND_")) and c.cid not in ETERNAL_CARDS:
                env._transform_card_at(idx)
    elif rid == "ASTROLABE":
        for _ in range(3):
            env.post_combat_queue.append(("DECK_PICK", ("transform_upgrade", 0)))
    elif rid == "DOLLYS_MIRROR":
        env.post_combat_queue.append(("DECK_PICK", ("duplicate", 0)))
    elif rid == "CLAWS":
        for _ in range(3):
            env.post_combat_queue.append(("DECK_PICK", ("to_maul", 0)))
    elif rid == "PAELS_TOOTH":
        # Remove up to 5 upgradable cards and store them; return 1 upgraded per combat
        rem_idxs = [i for i, c in enumerate(env.deck) if env._is_removable(c) and env._is_upgradable(c)]
        rng.shuffle(rem_idxs)
        pick = sorted(rem_idxs[:5], reverse=True)
        for i in pick:
            env.paels_tooth_cards.append(env.deck.pop(i))

    # ---- Enchantment Relics ----
    elif rid == "BEAUTIFUL_BRACELET":
        env._enchant_random_cards(4, "SWIFT", 2)
    elif rid == "ELECTRIC_SHRYMP":
        env._enchant_random_cards(1, "IMBUED", 1)
    elif rid == "TRI_BOOMERANG":
        env._enchant_random_cards(3, "INSTINCT", 1)
    elif rid == "NUTRITIOUS_SOUP":
        for c in env.deck:
            if c.cid.startswith("STRIKE_") and c.enchant is None:
                c.enchant, c.enchant_amt = "TEZCATARAS_EMBER", 1
    elif rid == "PAELS_CLAW":
        for c in env.deck:
            if c.enchant is None and c.cid not in ETERNAL_CARDS:
                c.enchant, c.enchant_amt = "GOOPY", 1
    elif rid == "PAELS_GROWTH":
        env._enchant_random_cards(1, "CLONE", 1)
    elif rid == "GNARLED_HAMMER":
        env._enchant_random_cards(3, "SHARP", 3)
    elif rid == "KIFUDA":
        env._enchant_random_cards(3, "ADROIT", 3)
    elif rid == "PUNCH_DAGGER":
        env._enchant_random_cards(1, "MOMENTUM", 5)
    elif rid == "ROYAL_STAMP":
        env._enchant_random_cards(1, "ROYALLY_APPROVED", 1)

    # ---- Map-altering & Countdown Relics ----
    elif rid == "GOLDEN_COMPASS":
        env._apply_golden_compass()
    elif rid == "FUR_COAT":
        env._apply_fur_coat()
    elif rid == "WINGED_BOOTS":
        env.relic_props["WINGED_BOOTS"] = 0  # TimesUsed < 3
    elif rid == "SILVER_CRUCIBLE":
        env.relic_props["SILVER_CRUCIBLE"] = 0  # TimesUsed < 3
        env.silver_crucible_chests = 0
    elif rid == "PAELS_WING":
        env.relic_props["PAELS_WING"] = 0
    elif rid == "LAVA_ROCK":
        env.relic_props["LAVA_ROCK"] = 0
    elif rid == "BOOK_OF_FIVE_RINGS":
        env.relic_props["BOOK_OF_FIVE_RINGS"] = 0
    elif rid == "LASTING_CANDY":
        env.relic_props["LASTING_CANDY"] = 0
    elif rid == "FISHING_ROD":
        env.relic_props["FISHING_ROD"] = 0
    elif rid == "SWORD_OF_STONE":
        env.relic_props["SWORD_OF_STONE"] = 0
    elif rid == "WONGOS_MYSTERY_TICKET":
        env.relic_props["WONGOS_MYSTERY_TICKET"] = 0
    elif rid == "GIRYA":
        env.relic_props["GIRYA"] = 0
    elif rid == "EMBER_TEA":
        env.relic_props["EMBER_TEA"] = 5
    elif rid == "BONE_TEA":
        env.relic_props["BONE_TEA"] = 1
    elif rid == "TEA_OF_DISCOURTESY":
        env.relic_props["TEA_OF_DISCOURTESY"] = 1
    elif rid == "BATH_ROBES":
        env.relic_props["BATH_ROBES"] = 0  # WasUsed=False
    elif rid == "MAW_BANK":
        env.relic_props["MAW_BANK"] = 0  # HasItemBeenBought=False
    elif rid == "VENERABLE_TEA_SET":
        env.relic_props["VENERABLE_TEA_SET"] = 0
    elif rid == "FAKE_VENERABLE_TEA_SET":
        env.relic_props["FAKE_VENERABLE_TEA_SET"] = 0
    elif rid == "BYRDPIP":
        env.relic_props["BYRDPIP"] = 0
        # Transform all ByrdonisEgg into ByrdSwoop
        for c in env.deck:
            if c.cid == "BYRDONIS_EGG":
                c.cid = "BYRD_SWOOP"
    elif rid == "WUPPY":
        # Default 60 HP unless event explicitly set 30 HP
        if env.wuppy_max_hp <= 0:
            env.wuppy_max_hp = 60
            env.wuppy_hp = 60
