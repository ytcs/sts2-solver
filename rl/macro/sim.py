"""Exact A10 Slay the Spire 2 (v0.115.0) surrogate run simulator for Stage 6 Macro RL / Dyna loop.

Implements faithful STS2 non-combat rules (decomp v0.115.0, docs/research/game_code.md C1-C10) across all 6 characters:
  - StandardActMap (15/14/13 rooms + Ancient + Boss, 7 paths, sibling uniqueness), SpoilsActMap, GoldenPathActMap
  - RelicGrabBag (front/back pulls, shop exclusion, shared treasure pool, floor>=41 purge, Circlet fallback)
  - Full A10 Double Boss rewards (Boss #1 gold + potion + 3-Rare card reward -> Boss #2), Fairy in a Bottle, exact shop pricing
  - All 8 Ancients (exact slot/exclusion rules) + ~65 AfterObtained & ~45 ongoing macro relics (rl/macro/relics.py)
  - All 8 singleplayer Rest Site options (Dig/Lift/Cook/Kindle/Clone/Hatch/Evolve/Restore) + Miniature Tent
  - Full 17-condition multi-step Event engine + exact CrystalSphere solver (rl/macro/minigame.py) + 4 Quest cards + Guilty
  - Pluggable CombatBackend: PredictorBackend (1 GPU pass/fight), RealCombatBackend (sts2sim / FastSearch), HeuristicBackend.
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
from dataclasses import dataclass, field
from typing import Any

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "rl"))
import sts2  # noqa: E402
import heads as H  # noqa: E402
import pools as P  # noqa: E402
from .relics import (  # noqa: E402
    ARCHAIC_TRANSFORMS,
    COMBAT_RELIC_PROPS,
    DISALLOWED_IN_SHOPS,
    ENCOUNTER_TAGS,
    ETERNAL_CARDS,
    EVENT_PET_RELICS,
    FAKE_SHOP_RELICS,
    LATE_ACT3_PURGED_RELICS,
    PERSISTENT_CARD_GROWTH,
    REMOVABLE_CURSES,
    STARTER_UPGRADES,
    generate_ancient_options,
    on_obtain_relic,
)

CAT = json.load(open(os.path.join(ROOT, "data", "catalog.json")))
ANCIENTS = json.load(open(os.path.join(ROOT, "data", "ancients.json")))
EVENTS_RAW = json.load(open(os.path.join(ROOT, "data", "events.json")))["events"]
EVENT_IDS = [e["id"] for e in EVENTS_RAW]
EVENT_ID = {eid: i for i, eid in enumerate(EVENT_IDS)}
EVENT_BY_ID = {e["id"]: e for e in EVENTS_RAW}
N_EVENTS = len(EVENT_IDS)
ACT_NAMES = ("Overgrowth", "Underdocks", "Hive", "Glory")
ACT_IDX = {a: i for i, a in enumerate(ACT_NAMES)}

NAMES = sts2.names()
CARD_ID = {n: i for i, n in enumerate(NAMES["card"])}
RELIC_ID = {n: i for i, n in enumerate(NAMES["relic"])}
POTION_ID = {n: i for i, n in enumerate(NAMES["potion"])}
ENCH_ID = {n: i for i, n in enumerate(NAMES["enchantment"])}
ENC_ID = {n: i for i, n in enumerate(NAMES["encounter"])}
SETUP_RELICS = list(sts2.SETUP_RELICS)
SETUP_RELIC_NAME = [NAMES["relic"][rid] for rid, _ in SETUP_RELICS]
SETUP_RELIC_PERIOD = {NAMES["relic"][rid]: per for rid, per in SETUP_RELICS}

# Character starting state (A10: Ascender's Bane added, start at int(0.8 * max_hp) per A2 WearyTraveler)
STARTERS = {
    "IRONCLAD": (["STRIKE_IRONCLAD"] * 5 + ["DEFEND_IRONCLAD"] * 4 + ["BASH", "ASCENDERS_BANE"], "BURNING_BLOOD", 80, 3, 0),
    "SILENT": (["STRIKE_SILENT"] * 5 + ["DEFEND_SILENT"] * 5 + ["NEUTRALIZE", "SURVIVOR", "ASCENDERS_BANE"], "RING_OF_THE_SNAKE", 70, 3, 0),
    "DEFECT": (["STRIKE_DEFECT"] * 4 + ["DEFEND_DEFECT"] * 4 + ["ZAP", "DUALCAST", "ASCENDERS_BANE"], "CRACKED_CORE", 75, 3, 3),
    "REGENT": (["STRIKE_REGENT"] * 4 + ["DEFEND_REGENT"] * 4 + ["FALLING_STAR", "VENERATE", "ASCENDERS_BANE"], "DIVINE_RIGHT", 75, 3, 0),
    "NECROBINDER": (["STRIKE_NECROBINDER"] * 4 + ["DEFEND_NECROBINDER"] * 4 + ["BODYGUARD", "UNLEASH", "ASCENDERS_BANE"], "BOUND_PHYLACTERY", 66, 3, 0),
    "FOOL": (["STRIKE_FOOL"] * 5 + ["DEFEND_FOOL"] * 4 + ["FOOLISH_SHOT", "ASCENDERS_BANE"], "SONG_BOW", 77, 3, 0),
}
CHARACTERS = list(STARTERS.keys())

# Exact A10 game constants (C1-C10)
RARITIES = ("Common", "Uncommon", "Rare")
CARD_ODDS = {"hallway": (0.0149, 0.37), "elite": (0.05, 0.40), "shop": (0.045, 0.37), "boss": (1.0, 0.0), "event": (0.0149, 0.37)}
OFFSET_START, OFFSET_STEP, OFFSET_CAP = -0.05, 0.005, 0.40
UPGRADE_PER_ACT = 0.125
GOLD_RANGE_A10 = {"hallway": (7, 15), "elite": (26, 33), "boss": (75, 75), "treasure_raw": (42, 52)}
POVERTY = 0.75
RELIC_ODDS = (0.50, 0.33, 0.17)
CARD_PRICE = {"Common": 50, "Uncommon": 75, "Rare": 150}
RELIC_PRICE = {"Common": 175, "Uncommon": 225, "Rare": 275, "Shop": 200}
POTION_PRICE = {"Common": 50, "Uncommon": 75, "Rare": 100}
POTION_RARITY = ((0.10, "Rare"), (0.35, "Uncommon"), (1.0, "Common"))
POTION_BASE, POTION_STEP, POTION_ELITE = 0.40, 0.10, 0.125
HEAL_REST, HEAL_ANCIENT = 0.30, 0.80
ROOM_TYPES = ("M", "E", "R", "S", "T", "?", "A", "B")
ROOM_IDX = {k: i for i, k in enumerate(ROOM_TYPES)}

# Screen & Option vocab
SCREENS = ("MAP", "CARD_REWARD", "REST", "SHOP", "ANCIENT", "EVENT", "POTION_SWAP", "DECK_PICK")
SCREEN_IDX = {k: i for i, k in enumerate(SCREENS)}
OPT_KINDS = ("SKIP", "MAP", "CARD", "RELIC", "POTION", "REMOVE", "UPGRADE", "HEAL", "EVENT", "REST_SPECIAL", "REROLL", "SACRIFICE")
OPT_IDX = {k: i for i, k in enumerate(OPT_KINDS)}
MAX_OPTIONS = 32
MAX_POTIONS = 9
MAX_MAP_ROWS = 17  # rows 0..15 (Act 1 has 15 rooms + row 0 Ancient = 16 rows)
MAP_COLS = 7
MAX_MAP_TOK = 64

# Build validated content pools (only simulator-known, non-multiplayer cards/relics/potions)
CARD_META: dict[str, dict] = {}
CARD_POOLS: dict[tuple[str, str, str | None], list[str]] = {}
ANCIENT_CLASS_CARDS: dict[str, list[str]] = {}
for pool_name, rows in CAT["cards"].items():
    for r in rows:
        cid = r["id"]
        if cid not in CARD_ID or r.get("multiplayer_only"):
            continue
        CARD_META[cid] = r
        rar = r.get("rarity", "Common")
        if rar == "Ancient":
            ANCIENT_CLASS_CARDS.setdefault(pool_name, []).append(cid)
        CARD_POOLS.setdefault((pool_name, rar, None), []).append(cid)
        CARD_POOLS.setdefault((pool_name, rar, r.get("type")), []).append(cid)

RELIC_POOLS: dict[tuple[str, str], list[str]] = {}
RELIC_RARITY_OF: dict[str, str] = {}
for pool_name, rows in CAT["relics"].items():
    for r in rows:
        rid = r["id"]
        if rid not in RELIC_ID:
            continue
        rar = r.get("rarity", "Common")
        RELIC_RARITY_OF[rid] = rar
        RELIC_POOLS.setdefault((pool_name, rar), []).append(rid)

# Include Automatic potions (FAIRY_IN_A_BOTTLE!) alongside CombatOnly & AnyTime
POTION_POOLS: dict[tuple[str, str], list[str]] = {}
POTION_RARITY_OF: dict[str, str] = {}
for pool_name, rows in CAT["potions"].items():
    for r in rows:
        pid = r["id"]
        if pid not in POTION_ID or r.get("usage") not in ("CombatOnly", "AnyTime", "Automatic"):
            continue
        rar = r.get("rarity", "Common")
        POTION_RARITY_OF[pid] = rar
        POTION_POOLS.setdefault((pool_name, rar), []).append(pid)

# Filter events to allowed=True with >=1 valid option (WarHistorianRepy has allowed=False -> LanternKey only!)
EVENTS_BY_ACT: dict[str, list[dict]] = {a: [] for a in ACT_NAMES}
for ev in EVENTS_RAW:
    if not ev.get("options") or not ev.get("allowed", True):
        continue
    acts = ev.get("acts") or []
    targets = list(EVENTS_BY_ACT.keys()) if "shared" in acts else [a for a in acts if a in EVENTS_BY_ACT]
    for a in targets:
        EVENTS_BY_ACT[a].append(ev)


def _finalize_map(rows: int, edges: list[dict[int, set[int]]], active: list[set[int]], rtype: dict[tuple[int, int], str]):
    """Compute subtree lookahead stats + fixed-grid lossless Act DAG tensors for MacroNet."""
    sub: dict[tuple[int, int], tuple[float, ...]] = {}
    for r in range(rows - 1, -1, -1):
        for c in active[r]:
            t = rtype[(r, c)]
            add = (int(t == "E"), int(t == "R"), int(t == "S"), int(t == "?"), int(t == "M"))
            kids = sorted(edges[r][c])
            if not kids:
                sub[(r, c)] = (*add, add[0], float(rows - r))
            else:
                ks = [sub[(r + 1, nc)] for nc in kids]
                mx = [add[i] + max(x[i] for x in ks) for i in range(5)]
                mn_e = add[0] + min(x[5] for x in ks)
                sub[(r, c)] = (*mx, mn_e, float(rows - r))

    grid_room = np.zeros((MAX_MAP_ROWS, MAP_COLS), np.int64)
    grid_edges = np.zeros((MAX_MAP_ROWS, MAP_COLS, 3), np.bool_)
    for (r, c), rt in rtype.items():
        if r < MAX_MAP_ROWS and c < MAP_COLS:
            grid_room[r, c] = ROOM_IDX[rt] + 1
    for r in range(1, rows - 1):
        for c in active[r]:
            for nc in edges[r][c]:
                d_col = nc - c + 1
                if 0 <= d_col < 3:
                    grid_edges[r, c, d_col] = True
    # Lazy on-demand reachability cache (computed only for visited (row, col) nodes -> ~2.1x faster map gen!)
    return dict(
        rows=rows, edges=edges, active=active, rtype=rtype, sub=sub,
        grid_room=grid_room, grid_edges=grid_edges, reach={}, reach_rc={}, _reach_enc={},
    )


def get_map_reach_enc(m: dict, row: int, col: int):
    """Lazily compute and cache `(room_masked, edges_masked, fut_rc)` for visited `(row, col)` (bit-identical)."""
    key = (row, col)
    enc = m["_reach_enc"].get(key)
    if enc is not None:
        return enc
    if row < 0 or row >= m["rows"] or col not in m["active"][row]:
        return None
    edges = m["edges"]
    rs: set[tuple[int, int]] = {key}
    stack = [key]
    while stack:
        rr, cc = stack.pop()
        for nc in edges[rr][cc]:
            nxt = (rr + 1, nc)
            if nxt not in rs:
                rs.add(nxt)
                stack.append(nxt)
    rm = np.zeros((MAX_MAP_ROWS, MAP_COLS), np.bool_)
    pts = sorted(rs)
    for rr, cc in pts:
        if rr < MAX_MAP_ROWS and cc < MAP_COLS:
            rm[rr, cc] = True
    rc_all = np.asarray(pts, dtype=np.int64)
    fut = rc_all[rc_all[:, 0] > row]
    m["reach"][key] = rm
    m["reach_rc"][key] = rc_all
    enc = (m["grid_room"] * rm, m["grid_edges"] & rm[:, :, None], fut)
    m["_reach_enc"][key] = enc
    return enc


def gen_act_map(rng: random.Random, act_name: str, spoils: bool = False):
    """Generate a 7-column STS2 Act DAG matching StandardActMap.cs (rooms+1 rows, 7 paths, sibling uniqueness)."""
    info = P.ACTS[act_name]
    rows = info["rooms"] + 1  # Row 0 = Ancient, Rows 1..rooms = 15/14/13 rooms (Boss enters after row rooms)
    cols = MAP_COLS
    edges: list[dict[int, set[int]]] = [{c: set() for c in range(cols)} for _ in range(rows)]
    active: list[set[int]] = [set() for _ in range(rows)]
    t_row = rows - 7  # StandardActMap.cs: _mapLength - 7 = row 9 / 8 / 7

    # 7 paths (StandardActMap.cs:17,213-225), path 2 differs from path 1
    s0 = rng.randrange(cols)
    s1 = rng.choice([c for c in range(cols) if c != s0])
    starts = [s0, s1] + [rng.randrange(cols) for _ in range(5)]
    for s in starts:
        c = s
        active[1].add(c)
        for r in range(1, rows - 1):
            if spoils and r + 1 == t_row:
                # SpoilsActMap: hourglass converging on center Treasure (3, t_row)
                nc = 3 if abs(3 - c) <= 1 else (c + 1 if c < 3 else c - 1)
                c_next = nc
            else:
                step = rng.choice((-1, 0, 1))
                c_next = max(0, min(cols - 1, c + step))
                # Avoid crossing edges
                if c_next == c - 1 and c in edges[r].get(c - 1, ()):
                    c_next = c
                elif c_next == c + 1 and c in edges[r].get(c + 1, ()):
                    c_next = c
            edges[r][c].add(c_next)
            active[r + 1].add(c_next)
            c = c_next

    if spoils:
        # Enforce single center Treasure node at (t_row, 3)
        active[t_row] = {3}
        edges[t_row][3] = set()
        for c in active[t_row - 1]:
            edges[t_row - 1][c] = {3}
        for c in active[t_row + 1]:
            if abs(c - 3) <= 1:
                edges[t_row][3].add(c)
        if not edges[t_row][3]:
            active[t_row + 1].add(3)
            edges[t_row][3].add(3)
            edges[t_row + 1][3].add(next(iter(active[t_row + 2]), 3))

    active[0].add(3)
    edges[0][3] = set(active[1])

    rtype: dict[tuple[int, int], str] = {(0, 3): "A"}
    for c in active[1]:
        rtype[(1, c)] = "M"
    for c in active[t_row]:
        rtype[(t_row, c)] = "T"
    for c in active[rows - 1]:
        rtype[(rows - 1, c)] = "R"

    parents: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for r in range(rows - 1):
        for c in active[r]:
            for nc in edges[r][c]:
                parents.setdefault((r + 1, nc), []).append((r, c))

    interior = [(r, c) for r in range(2, rows - 1) if r != t_row for c in sorted(active[r])]
    rng.shuffle(interior)
    # Exact Rest & Unknown distributions (Overgrowth/Underdocks/Hive/Glory)
    if act_name in ("Overgrowth", "Underdocks"):
        n_rest = max(6, min(7, int(round(rng.gauss(7.0, 1.0)))))
        n_unk = max(10, min(14, int(round(rng.gauss(12.0, 1.0)))))
    elif act_name == "Hive":
        n_rest = max(6, min(7, int(round(rng.gauss(6.0, 1.0)))))
        n_unk = max(9, min(13, int(round(rng.gauss(11.0, 1.0)))))
    else:
        n_rest = rng.randint(5, 6)
        n_unk = max(9, min(13, int(round(rng.gauss(11.0, 1.0)))))
    n_shop = 3
    n_elite = 8  # A1 SwarmingElites
    queue = ["R"] * n_rest + ["S"] * n_shop + ["E"] * n_elite + ["?"] * n_unk

    def valid_type(r: int, c: int, t: str, check_siblings: bool = True) -> bool:
        if t == "R" and (r < 5 or r >= rows - 3):
            return False
        if t == "E" and r < 6:
            return False
        if t in ("E", "R", "S", "T"):
            for pr, pc in parents.get((r, c), ()):
                if rtype.get((pr, pc)) == t:
                    return False
            for nc in edges[r][c]:
                if rtype.get((r + 1, nc)) == t:
                    return False
        # Sibling room-type uniqueness (StandardActMap.cs:486-500)
        if check_siblings and t in ("R", "M", "?", "E", "S"):
            for pr, pc in parents.get((r, c), ()):
                for sib_c in edges[pr][pc]:
                    if sib_c != c and rtype.get((r, sib_c)) == t:
                        return False
        return True

    # Multi-pass priority assignment (StandardActMap.cs:370-389)
    unassigned = list(interior)
    for pass_i in range(3):
        still = []
        for r, c in unassigned:
            assigned = None
            for qi, t in enumerate(queue):
                if valid_type(r, c, t, check_siblings=(pass_i < 2)):
                    assigned = queue.pop(qi)
                    break
            if assigned is not None:
                rtype[(r, c)] = assigned
            else:
                still.append((r, c))
        unassigned = still
        if not queue or not unassigned:
            break
    for r, c in unassigned:
        rtype[(r, c)] = "M"

    return _finalize_map(rows, edges, active, rtype)


def gen_golden_path_map():
    """Exact 16-floor linear GoldenPathActMap for Golden Compass relic."""
    seq = ("A", "M", "?", "M", "R", "M", "R", "?", "T", "?", "T", "?", "S", "E", "R", "E", "R")
    rows = min(len(seq), MAX_MAP_ROWS)
    edges = [{c: set() for c in range(MAP_COLS)} for _ in range(rows)]
    active = [{3} for _ in range(rows)]
    rtype = {}
    for r in range(rows):
        rtype[(r, 3)] = seq[r]
        if r < rows - 1:
            edges[r][3].add(3)
    return _finalize_map(rows, edges, active, rtype)


@dataclass
class DeckCard:
    cid: str
    upgrade: int = 0
    enchant: str | None = None
    enchant_amt: int = 0
    growth: int = 0  # Persistent counter for Genetic Algorithm / The Scythe / Show Off
    guilty_combats: int = 0  # Guilty curse counter (auto-removes after 5 combats)

    def to_scenario(self):
        props: dict[str, Any] = {}
        if self.growth > 0 and self.cid in PERSISTENT_CARD_GROWTH:
            props[PERSISTENT_CARD_GROWTH[self.cid]] = int(self.growth)
        if not self.upgrade and not self.enchant and not props:
            return self.cid
        d: dict[str, Any] = {"id": self.cid}
        if self.upgrade:
            d["upgrade"] = self.upgrade
        if self.enchant:
            d["enchantment"] = {"id": self.enchant, "amount": max(1, self.enchant_amt)}
        if props:
            d["props"] = props
        return d


@dataclass
class RunOption:
    kind: str  # in OPT_KINDS
    payload: Any = None
    card_id: int = 0
    upgrade: int = 0
    enchant_id: int = 0
    relic_id: int = 0
    potion_id: int = 0
    event_id: int = 0
    price: int = 0
    nums: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


class RelicGrabBag:
    """Exact STS2 per-rarity shuffled deque grab bags (Player + Shared) with front/back pulls & floor>=41 purge."""

    def __init__(self, rng: random.Random, character: str):
        self.rng = rng
        self.player_bags: dict[str, list[str]] = {}
        self.shared_bags: dict[str, list[str]] = {}
        for rar in ("Common", "Uncommon", "Rare", "Shop"):
            sh = list(RELIC_POOLS.get(("SHARED", rar), []))
            ch = list(RELIC_POOLS.get((character, rar), []))
            pl = list(dict.fromkeys(sh + ch))
            rng.shuffle(sh)
            rng.shuffle(pl)
            self.shared_bags[rar] = sh
            self.player_bags[rar] = pl
        self.purged_late = False

    def purge_late_act3(self):
        if self.purged_late:
            return
        self.purged_late = True
        for bags in (self.player_bags, self.shared_bags):
            for rar in bags:
                bags[rar] = [r for r in bags[rar] if r not in LATE_ACT3_PURGED_RELICS]

    def remove(self, rid: str):
        for bags in (self.player_bags, self.shared_bags):
            for rar in bags:
                if rid in bags[rar]:
                    bags[rar].remove(rid)

    def pull(self, rarity: str | None = None, from_back: bool = False, shared_only: bool = False,
             shop_filter: bool = False, owned: set[str] | None = None) -> str:
        owned = owned or set()
        if rarity is None:
            u = self.rng.random()
            rarity = "Common" if u < RELIC_ODDS[0] else ("Uncommon" if u < RELIC_ODDS[0] + RELIC_ODDS[1] else "Rare")
        cascade = {
            "Shop": ("Shop", "Common", "Uncommon", "Rare"),
            "Common": ("Common", "Uncommon", "Rare"),
            "Uncommon": ("Uncommon", "Rare", "Common"),
            "Rare": ("Rare", "Uncommon", "Common"),
        }.get(rarity, ("Common", "Uncommon", "Rare"))
        bags = self.shared_bags if shared_only else self.player_bags
        for rar in cascade:
            b = bags[rar]
            idxs = range(len(b) - 1, -1, -1) if from_back else range(len(b))
            for i in idxs:
                r = b[i]
                if r in owned:
                    continue
                if shop_filter and r in DISALLOWED_IN_SHOPS:
                    continue
                self.remove(r)
                return r
        return "CIRCLET" if "CIRCLET" in RELIC_ID else ""


class MacroRunEnv:
    """Single full-run A10 macro environment (Act 0 -> Act 1 -> Act 2 double boss)."""

    def __init__(self, seed: int = 0, character: str | None = None, single_boss: bool = False):
        self.rng = random.Random(seed)
        self.fixed_char = character
        self.single_boss = bool(single_boss)
        self.reset(seed)

    def reset(self, seed: int | None = None, character: str | None = None):
        if seed is not None:
            self.rng = random.Random(seed)
        self.character = character or self.fixed_char or self.rng.choice(CHARACTERS)
        deck_ids, starter_relic, max_hp, energy, orbs = STARTERS[self.character]
        self.deck: list[DeckCard] = [DeckCard(c) for c in deck_ids]
        self.relics: list[str] = [starter_relic]
        self.relic_props: dict[str, int] = {}
        self.potions: list[str] = []
        self.max_hp = max_hp
        self.hp = max(1, int(max_hp * HEAL_ANCIENT))  # A2 WearyTraveler truncates toward 0
        self.gold = 99
        self.max_energy = energy
        self.base_orb_slots = orbs
        self.max_potion_slots = 2  # A4 TightBelt
        self.rarity_offset = OFFSET_START
        self.potion_chance = POTION_BASE
        self.removals = 0
        self.act = 0
        self.floor = 0
        self.darv_seen = False
        self.visited_events: set[str] = set()
        self.boss_phase = 0
        self.done = False
        self.won = False
        self.stage = "decision"  # "decision" | "combat" | "done"
        self.screen = "ANCIENT"
        self.options: list[RunOption] = []
        self.pending_combat: dict[str, Any] | None = None
        self.post_combat_queue: list[tuple[str, Any]] = []
        self.combat_seed_ctr = 0
        self.combats_fought = 0
        self.grab_bag = RelicGrabBag(self.rng, self.character)
        self.grab_bag.remove(starter_relic)
        # Special cross-combat / quest / relic state
        self.wuppy_hp = 0
        self.wuppy_max_hp = 0
        self.dowsing_rooms = 0
        self.spoils_act = -1
        self.golden_compass_act = -1
        self.fur_coat_nodes: set[tuple[int, int]] = set()
        self.wax_relics: list[str] = []
        self.paels_tooth_cards: list[DeckCard] = []
        self.silver_crucible_chests = 0
        self.lava_lamp_clean = False
        self._rest_taken: set[str] = set()
        self._card_reward_rerolled = False
        self._card_reward_src = "hallway"
        self._after_boss_advance = False
        self._last_hallway: str | None = None
        self._last_elite: str | None = None
        self._conveyor_grabs = 0
        self._conveyor_last: str | None = None
        self._abyssal_dmg = 3
        self._slippery_dmg = 3
        self._slippery_card_idx = -1
        self._fake_shop_items: list[str] = []
        self._micro_glob = np.zeros(10, dtype=np.float32)
        self.act_order = [self.rng.choice(["Overgrowth", "Underdocks"]), "Hive", "Glory"]
        self._start_act(0)
        return self

    def reset_from_snapshot(self, snap: dict, seed: int | None = None) -> MacroRunEnv:
        """Reset env to a saved Act-start snapshot (Reverse-Act Backplay), then roll a fresh Act map/encounters/bosses."""
        ch = snap["character"]
        self.reset(character=ch, seed=seed)
        self.max_hp = max(1, int(snap["max_hp"]))
        self.hp = max(1, min(self.max_hp, int(snap["hp"])))
        act = int(snap["act"])
        if act in (1, 2) and snap.get("pre_act_heal", True):
            # Exact A2 WearyTraveler act-transition heal (matches sim.py _drain_queue_or_map & raw replays)
            self.hp = min(self.max_hp, self.hp + int((self.max_hp - self.hp) * HEAL_ANCIENT))
        self.gold = max(0, int(snap.get("gold", 0)))
        self.max_energy = max(1, int(snap.get("max_energy", 3)))
        self.base_orb_slots = max(0, int(snap.get("base_orb_slots", 0)))
        self.max_potion_slots = max(1, int(snap.get("max_potion_slots", 2)))
        self.removals = max(0, int(snap.get("removals", 0)))
        self.darv_seen = bool(snap.get("darv_seen", False))
        self.deck = [
            DeckCard(
                c["cid"],
                int(c.get("upgrade", 0)),
                c.get("enchant"),
                int(c.get("enchant_amt", 0)),
                int(c.get("growth", 0)),
            )
            for c in snap.get("deck", [])
            if c.get("cid") in CARD_ID
        ]
        self.relics = [r for r in snap.get("relics", []) if r in RELIC_ID]
        for r in self.relics:
            self.grab_bag.remove(r)
        self.relic_props = {k: int(v) for k, v in snap.get("relic_props", {}).items()}
        self.potions = [p for p in snap.get("potions", []) if p in POTION_ID][:self.max_potion_slots]
        self.visited_events = set(snap.get("visited_events", []))
        self.floor = max(0, int(snap.get("floor", 17 if act == 1 else 33)))
        self._start_act(act)
        return self

    def clone_light(self, rng_seed: int) -> MacroRunEnv:
        """Fast (~20x vs deepcopy) zero-leak shallow clone for deterministic lookahead.

        Shares immutable `self.map` by reference (never mutated in place; GoldenCompass replaces `self.map`)
        and assigns a fresh independent `random.Random(rng_seed)` so real RNG state is never peeked.
        """
        c = MacroRunEnv.__new__(MacroRunEnv)
        c.__dict__.update(self.__dict__)
        c.rng = random.Random(rng_seed)
        c.deck = [DeckCard(x.cid, x.upgrade, x.enchant, x.enchant_amt, x.growth, x.guilty_combats) for x in self.deck]
        c.relics = list(self.relics)
        c.relic_props = dict(self.relic_props)
        c.potions = list(self.potions)
        c.visited_events = set(self.visited_events)
        c.options = list(self.options)
        c.pending_combat = dict(self.pending_combat) if self.pending_combat is not None else None
        c.post_combat_queue = list(self.post_combat_queue)
        gb = RelicGrabBag.__new__(RelicGrabBag)
        gb.rng = c.rng
        gb.player_bags = {k: list(v) for k, v in self.grab_bag.player_bags.items()}
        gb.shared_bags = {k: list(v) for k, v in self.grab_bag.shared_bags.items()}
        gb.purged_late = self.grab_bag.purged_late
        c.grab_bag = gb
        c.fur_coat_nodes = set(self.fur_coat_nodes)
        c.wax_relics = list(self.wax_relics)
        c.paels_tooth_cards = [DeckCard(x.cid, x.upgrade, x.enchant, x.enchant_amt, x.growth, x.guilty_combats) for x in self.paels_tooth_cards]
        c._rest_taken = set(self._rest_taken)
        c._fake_shop_items = list(self._fake_shop_items)
        if hasattr(self, "_shop_items"):
            c._shop_items = list(self._shop_items)
        if hasattr(self, "_shop_seen_cards"):
            c._shop_seen_cards = set(self._shop_seen_cards)
        c.act_order = list(self.act_order)
        c.unknown_odds = dict(self.unknown_odds)
        c.used_encounters = set(self.used_encounters)
        c.bosses = list(self.bosses)
        c._micro_glob = self._micro_glob.copy()
        return c

    def _start_act(self, act: int):
        self.act = act
        self.floor += 1  # Ancient room floor (1 / 18 / 34, matching real STS2 total_floor!)
        self.act_name = self.act_order[act]
        use_spoils = (self.spoils_act == act and any(c.cid == "SPOILS_MAP" for c in self.deck))
        self.map = gen_act_map(self.rng, self.act_name, spoils=use_spoils)
        self.fur_coat_nodes.clear()
        self.row, self.col = 0, 3
        self.unknown_odds = {"M": 0.10, "T": 0.02, "S": 0.03}
        self.last_room = "A"
        self.weak_left = P.ACTS[self.act_name]["weak_fights"]
        self.used_encounters: set[str] = set()
        self._last_hallway = None
        self._last_elite = None
        bpool = list(P.pool(self.act_name, "boss"))
        self.rng.shuffle(bpool)
        self.bosses = bpool[:2] if act == 2 else bpool[:1]
        self.boss_phase = 0
        if act == 0:
            self.ancient = "NEOW"
        elif act == 1:
            names, w = zip(*ANCIENTS["ancient_weights"]["2"].items())
            self.ancient = self.rng.choices(names, w)[0]
            if self.ancient == "DARV":
                self.darv_seen = True
        else:
            key = "3_given_act2_darv" if self.darv_seen else "3_given_act2_not_darv"
            names, w = zip(*ANCIENTS["ancient_weights"][key].items())
            self.ancient = self.rng.choices(names, w)[0]
        self._open_ancient()

    # ---- Basic state helpers ----
    def _die(self):
        self.hp = 0
        self.done = True
        self.won = False
        self.stage = "done"

    def _is_removable(self, c: DeckCard) -> bool:
        return c.cid not in ETERNAL_CARDS

    def _removable_count(self) -> int:
        return sum(1 for c in self.deck if self._is_removable(c))

    def _is_upgradable(self, c: DeckCard) -> bool:
        return c.upgrade < CARD_META.get(c.cid, {}).get("max_upgrade", 0)

    def _has_event_pet(self) -> bool:
        return any(r in EVENT_PET_RELICS for r in self.relics) or any(c.cid == "BYRDONIS_EGG" for c in self.deck)

    def _is_tradable_relic(self, r: str) -> bool:
        if r in EVENT_PET_RELICS:
            return False
        rar = RELIC_RARITY_OF.get(r, "")
        return rar in ("Common", "Uncommon", "Rare", "Shop")

    def _gain_gold(self, amount: int):
        if amount <= 0:
            return
        if "ECTOPLASM" in self.relics:
            return
        if "BOWLER_HAT" in self.relics:
            amount = int(round(amount * 1.25))
        self.gold += amount
        if "DRAGON_FRUIT" in self.relics:
            self._gain_max_hp(1)

    def _gain_max_hp(self, delta: int):
        if delta > 0:
            self.max_hp += delta
            self.hp = min(self.max_hp, self.hp + delta)
        elif delta < 0:
            self.max_hp = max(1, self.max_hp + delta)
            self.hp = min(self.hp, self.max_hp)

    def _egg_upgrade(self, cid: str) -> bool:
        ty = CARD_META.get(cid, {}).get("type")
        return (
            (ty == "Attack" and "MOLTEN_EGG" in self.relics)
            or (ty == "Skill" and "TOXIC_EGG" in self.relics)
            or (ty == "Power" and "FROZEN_EGG" in self.relics)
        )

    def _add_card(self, cid: str, upgrade: int = 0, enchant: str | None = None, enchant_amt: int = 0, cloned: bool = False):
        if cid not in CARD_ID:
            return
        up = max(upgrade, 1 if (CARD_META.get(cid, {}).get("max_upgrade", 0) > 0 and self._egg_upgrade(cid)) else 0)
        en, ea = enchant, enchant_amt
        if en is None and "FRESNEL_LENS" in self.relics and cid not in ETERNAL_CARDS:
            en, ea = "NIMBLE", 2
        self.deck.append(DeckCard(cid, up, en, ea))
        if cid == "SPOILS_MAP" and self.act == 0:
            self.spoils_act = 1
        # Reactive deck-add relic triggers
        if "LUCKY_FYSH" in self.relics:
            self._gain_gold(15)
        if "BOOK_OF_FIVE_RINGS" in self.relics:
            cnt = self.relic_props.get("BOOK_OF_FIVE_RINGS", 0) + 1
            self.relic_props["BOOK_OF_FIVE_RINGS"] = cnt
            if cnt % 5 == 0:
                self.hp = min(self.max_hp, self.hp + 20)
        if "DARKSTONE_PERIAPT" in self.relics and CARD_META.get(cid, {}).get("rarity") == "Curse":
            self._gain_max_hp(6)
        if "BING_BONG" in self.relics and not cloned:
            self._add_card(cid, up, en, ea, cloned=True)

    def _add_random_curse(self):
        cands = [c for c in REMOVABLE_CURSES if c in CARD_ID and c != "GUILTY"]
        if cands:
            self._add_card(self.rng.choice(cands))

    def _add_ancient_class_card(self, upgraded: bool = True):
        cands = ANCIENT_CLASS_CARDS.get(self.character, [])
        if cands:
            cid = self.rng.choice(cands)
            up = 1 if (upgraded and CARD_META.get(cid, {}).get("max_upgrade", 0) > 0) else 0
            self._add_card(cid, up)

    def _upgrade_random_cards(self, n: int, card_type: str | None = None):
        for _ in range(n):
            ups = [c for c in self.deck if self._is_upgradable(c) and (card_type is None or CARD_META.get(c.cid, {}).get("type") == card_type)]
            if not ups:
                break
            self.rng.choice(ups).upgrade += 1

    def _upgrade_first_matching(self, pred):
        for c in self.deck:
            if pred(c) and self._is_upgradable(c):
                c.upgrade += 1
                return

    def _transform_card_at(self, idx: int, upgrade: bool = False, fixed_cid: str | None = None):
        if idx < 0 or idx >= len(self.deck):
            return
        old = self.deck[idx]
        if not self._is_removable(old):
            return
        if fixed_cid and fixed_cid in CARD_ID:
            up = max(old.upgrade, 1 if upgrade else 0)
            self.deck[idx] = DeckCard(fixed_cid, min(up, CARD_META.get(fixed_cid, {}).get("max_upgrade", 0)), old.enchant, old.enchant_amt)
            return
        # CardFactory.cs:171-213: uniform across Common/Uncommon/Rare excluding original card (no rarity_offset mutation!)
        pool = [c for rar in RARITIES for c in CARD_POOLS.get((self.character, rar, None), ()) if c != old.cid]
        if pool:
            cid = self.rng.choice(pool)
            up = 1 if ((upgrade or self._egg_upgrade(cid)) and CARD_META.get(cid, {}).get("max_upgrade", 0) > 0) else 0
            self.deck[idx] = DeckCard(cid, up)

    def _transform_first_matching(self, pred, upgrade: bool = False):
        for i, c in enumerate(self.deck):
            if pred(c) and self._is_removable(c):
                self._transform_card_at(i, upgrade=upgrade)
                return

    def _enchant_random_cards(self, n: int, ench: str, amt: int = 1, card_type: str | None = None):
        if ench not in ENCH_ID:
            return
        cands = [c for c in self.deck if c.enchant is None and self._is_removable(c) and (card_type is None or CARD_META.get(c.cid, {}).get("type") == card_type)]
        self.rng.shuffle(cands)
        for c in cands[:n]:
            c.enchant, c.enchant_amt = ench, amt

    def _apply_golden_compass(self):
        self.golden_compass_act = self.act
        self.map = gen_golden_path_map()
        self.row, self.col = 0, 3

    def _apply_fur_coat(self):
        # Mark up to 8 Monster/Elite nodes in current Act as 1-HP fights
        nodes = [(r, c) for (r, c), rt in self.map["rtype"].items() if r > self.row and rt in ("M", "E")]
        self.rng.shuffle(nodes)
        self.fur_coat_nodes = set(nodes[:8])

    # ---- Card / Relic / Potion Draws ----
    def _roll_card_rarity(self, source: str) -> str:
        rare, unc = CARD_ODDS.get(source, CARD_ODDS["event"])
        u = self.rng.random()
        use_off = source in ("hallway", "elite", "shop")
        eff_rare = rare + (self.rarity_offset if use_off else 0.0)
        r = "Rare" if u < eff_rare else ("Uncommon" if u < eff_rare + unc else "Common")
        if source in ("hallway", "elite", "boss"):
            self.rarity_offset = OFFSET_START if r == "Rare" else min(OFFSET_CAP, self.rarity_offset + OFFSET_STEP)
        return r

    def _draw_cards(self, source: str, n: int = 3, pool_name: str | None = None, fixed_rarity: str | None = None,
                    card_type: str | None = None, no_upgrade: bool = False, force_upgrade: bool = False,
                    is_card_reward: bool = False) -> list[tuple[str, int]]:
        # Resolve lowercase event pool names & Prismatic Gem / Dingy Rug unions
        if pool_name in (None, "character"):
            pnames = list(CHARACTERS) if (is_card_reward and "PRISMATIC_GEM" in self.relics) else [self.character]
            if is_card_reward and "DINGY_RUG" in self.relics:
                pnames.append("COLORLESS")
        elif pool_name == "colorless":
            pnames = ["COLORLESS"]
        elif pool_name == "Foreign":
            pnames = [c for c in CHARACTERS if c != self.character]
        else:
            pnames = [pool_name.upper()]

        out, seen = [], set()
        for _ in range(n):
            r = fixed_rarity if fixed_rarity in RARITIES else self._roll_card_rarity(source)
            for rr in RARITIES[RARITIES.index(r):] + RARITIES[:RARITIES.index(r)]:
                cands = [c for pn in pnames for c in CARD_POOLS.get((pn, rr, card_type), ()) if c not in seen]
                if not cands and card_type is not None:
                    cands = [c for pn in pnames for c in CARD_POOLS.get((pn, rr, None), ()) if c not in seen]
                if cands:
                    cid = self.rng.choice(cands)
                    seen.add(cid)
                    max_up = CARD_META.get(cid, {}).get("max_upgrade", 0)
                    up = 0
                    if max_up > 0 and not no_upgrade:
                        if force_upgrade or self._egg_upgrade(cid) or (
                            rr != "Rare" and source not in ("shop", "event") and self.rng.random() < self.act * UPGRADE_PER_ACT
                        ):
                            up = 1
                    out.append((cid, up))
                    break
        return out

    def _draw_relic(self, rarity: str | None = None, from_back: bool = False, shared_only: bool = False, shop_filter: bool = False) -> str | None:
        if self.floor >= 41:
            self.grab_bag.purge_late_act3()
        r = self.grab_bag.pull(rarity=rarity, from_back=from_back, shared_only=shared_only, shop_filter=shop_filter, owned=set(self.relics))
        return r or None

    def _draw_potion(self, rarity: str | None = None, exclude: set[str] | None = None) -> str | None:
        if rarity is None:
            u = self.rng.random()
            rar = next(r for cut, r in POTION_RARITY if u <= cut)
        else:
            rar = rarity
        excl = exclude or set()
        cands = [p for p in POTION_POOLS.get((self.character, rar), []) + POTION_POOLS.get(("SHARED", rar), []) if p not in excl]
        if not cands:
            cands = POTION_POOLS.get((self.character, rar), []) + POTION_POOLS.get(("SHARED", rar), [])
        return self.rng.choice(cands) if cands else None

    def _add_relic(self, rid: str | None):
        if not rid or rid not in RELIC_ID:
            return
        if rid != "CIRCLET" and rid in self.relics:
            return
        self.relics.append(rid)
        self.grab_bag.remove(rid)
        on_obtain_relic(self, rid)

    def _add_potion_or_queue(self, pid: str | None):
        if not pid or pid not in POTION_ID or "SOZU" in self.relics:
            return
        if len(self.potions) < self.max_potion_slots:
            self.potions.append(pid)
        else:
            self.post_combat_queue.append(("POTION_SWAP", pid))

    def remaining_elites(self) -> list[str]:
        """Exact list of Act elites still eligible before bag reset (no repeat until all 3 seen, no back-to-back)."""
        pool = list(P.pool(self.act_name, "elite"))
        fresh = [e for e in pool if e not in self.used_encounters]
        if fresh:
            return fresh
        return [e for e in pool if e != self._last_elite] or pool

    def _event_deck_stats(self) -> tuple[int, int, bool, int, int, bool, bool]:
        """Precompute deck/relic summary counts once per `eligible_event_mask` call (~8x faster than rescanning per event)."""
        strikes = 0
        defends = 0
        removable = 0
        enchantable = False
        for c in self.deck:
            cid = c.cid
            if cid.startswith("STRIKE_"):
                strikes += 1
            elif cid.startswith("DEFEND_"):
                defends += 1
            if self._is_removable(c):
                removable += 1
                if c.enchant is None:
                    enchantable = True
        tradable = sum(1 for r in self.relics if self._is_tradable_relic(r))
        return strikes, defends, (strikes > 0 or defends > 0), removable, tradable, enchantable, self._has_event_pet()

    def eligible_event_mask(self, deck_stats: tuple[int, int, bool, int, int, bool, bool] | None = None) -> np.ndarray:
        """Binary mask `(N_EVENTS,)` of currently eligible unvisited events in this Act given current run state."""
        m = np.zeros(N_EVENTS, dtype=np.float32)
        if self.act == 2 and any(c.cid == "LANTERN_KEY" for c in self.deck) and "WarHistorianRepy" not in self.visited_events:
            m[EVENT_ID["WarHistorianRepy"]] = 1.0
            return m
        ds = deck_stats if deck_stats is not None else self._event_deck_stats()
        for ev in EVENTS_BY_ACT[self.act_name]:
            if self._event_allowed(ev, deck_stats=ds):
                m[EVENT_ID[ev["id"]]] = 1.0
        return m

    # ---- Screen builders ----
    def _open_ancient(self):
        picks = generate_ancient_options(self, RELIC_ID, ANCIENTS)
        if not picks:
            self._open_map()
            return
        self.screen = "ANCIENT"
        self.stage = "decision"
        self.options = [RunOption("RELIC", payload=r, relic_id=RELIC_ID[r] + 1) for r in picks]

    def _open_map(self):
        if self.done:
            return
        if self.row == self.map["rows"] - 1:
            self.floor += 1  # Boss room floor (17 / 33 / 48 / 49, matching real STS2 total_floor!)
            self._enter_combat("boss", self.bosses[self.boss_phase])
            return
        nr = self.row + 1
        kids = sorted(self.map["edges"][self.row][self.col])
        # Winged Boots: allow jumping to ANY active node on next row while TimesUsed < 3
        winged = ("WINGED_BOOTS" in self.relics and self.relic_props.get("WINGED_BOOTS", 0) < 3)
        all_next = sorted(self.map["active"][nr]) if winged else kids
        kid_set = set(kids)
        self.screen = "MAP"
        self.stage = "decision"
        self.options = []
        for nc in all_next[:MAX_OPTIONS]:
            rt = self.map["rtype"][(nr, nc)]
            sub = self.map["sub"][(nr, nc)]
            is_jump = 1.0 if (nc not in kid_set) else 0.0
            self.options.append(RunOption(
                "MAP", payload=(nr, nc, bool(is_jump)),
                nums=(ROOM_IDX[rt] / 7.0, sub[0] / 8.0, sub[1] / 6.0, sub[2] / 3.0, sub[3] / 10.0, sub[6] / 15.0),
            ))

    def _open_card_reward(self, source: str, is_reroll: bool = False):
        self._card_reward_src = source
        if not is_reroll:
            self._card_reward_rerolled = False
        force_up = False
        if not is_reroll:
            if "SILVER_CRUCIBLE" in self.relics and self.relic_props.get("SILVER_CRUCIBLE", 0) < 3:
                self.relic_props["SILVER_CRUCIBLE"] = self.relic_props.get("SILVER_CRUCIBLE", 0) + 1
                force_up = True
            if self.lava_lamp_clean and source in ("hallway", "elite", "boss"):
                force_up = True

        # Parse special reward sources
        if source == "Colorless2":
            cards = self._draw_cards("event", 2, pool_name="colorless", is_card_reward=True, force_upgrade=force_up)
        elif source == "Foreign":
            cards = self._draw_cards("event", 3, pool_name="Foreign", is_card_reward=True, force_upgrade=force_up)
        elif source.startswith("Foreign:"):
            cards = self._draw_cards("event", 3, pool_name="Foreign", fixed_rarity=source.split(":")[1], is_card_reward=True, force_upgrade=force_up)
        elif source in RARITIES:
            cards = self._draw_cards("event", 3, fixed_rarity=source, is_card_reward=True, force_upgrade=force_up)
        else:
            cards = self._draw_cards(source, 3, is_card_reward=True, force_upgrade=force_up)
            # Lasting Candy: every 2nd combat reward adds a 4th Power card!
            if not is_reroll and source in ("hallway", "elite", "boss") and "LASTING_CANDY" in self.relics:
                lc = self.relic_props.get("LASTING_CANDY", 0) + 1
                self.relic_props["LASTING_CANDY"] = lc
                if lc % 2 == 1:
                    extra_p = self._draw_cards(source, 1, card_type="Power", is_card_reward=True, force_upgrade=force_up)
                    cards.extend(extra_p)

        # Enchantment modifiers on card rewards (Glitter, Silken Tress, Wing Charm, Fresnel Lens)
        glam_all = ("GLITTER" in self.relics)
        if not is_reroll and "SILKEN_TRESS" in self.relics and self.relic_props.get("SILKEN_TRESS", 1) == 0:
            self.relic_props["SILKEN_TRESS"] = 1
            glam_all = True
        swift_idx = self.rng.randrange(len(cards)) if (cards and "WING_CHARM" in self.relics) else -1

        self.screen = "CARD_REWARD"
        self.stage = "decision"
        opts = [RunOption("SKIP")]
        for ci, (cid, up) in enumerate(cards):
            en, ea = None, 0
            if glam_all:
                en, ea = "GLAM", 1
            elif ci == swift_idx:
                en, ea = "SWIFT", 1
            elif "FRESNEL_LENS" in self.relics:
                en, ea = "NIMBLE", 2
            opts.append(RunOption(
                "CARD", payload=(cid, up, en, ea), card_id=CARD_ID[cid] + 1, upgrade=up,
                enchant_id=(ENCH_ID[en] + 1 if en in ENCH_ID else 0),
            ))
        if "DRIFTWOOD" in self.relics and not self._card_reward_rerolled:
            opts.append(RunOption("REROLL", payload=source))
        if "PAELS_WING" in self.relics:
            opts.append(RunOption("SACRIFICE", payload=source))
        self.options = opts[:MAX_OPTIONS]

    def _open_deck_pick(self, mode: str, cost: int = 0, return_screen: str = "queue", enchant_spec: tuple[str, int, str | None] | None = None):
        """Selectable card-choice screen over deck (remove / upgrade / transform / transform_upgrade / duplicate / to_maul / enchant)."""
        cands: list[tuple[int, DeckCard]] = []
        seen_key: set[tuple] = set()
        en_id = (ENCH_ID[enchant_spec[0]] + 1 if (enchant_spec and enchant_spec[0] in ENCH_ID) else 0)
        en_ct = enchant_spec[2] if enchant_spec else None
        for idx, c in enumerate(self.deck):
            if mode in ("remove", "transform", "transform_upgrade", "to_maul") and not self._is_removable(c):
                continue
            if mode == "upgrade" and not self._is_upgradable(c):
                continue
            if mode == "enchant":
                if c.enchant is not None or c.cid in REMOVABLE_CURSES or c.cid in ETERNAL_CARDS:
                    continue
                if en_ct and CARD_META.get(c.cid, {}).get("type") != en_ct:
                    continue
            key = (c.cid, c.upgrade, c.enchant, c.growth)
            if key in seen_key:
                continue
            seen_key.add(key)
            cands.append((idx, c))
        if not cands:
            if return_screen == "shop":
                self._refresh_shop_options()
            elif return_screen == "rest":
                self._finish_rest_option("COOK")
            elif return_screen == "rest_smith":
                self._finish_rest_option("SMITH")
            else:
                self._drain_queue_or_map()
            return
        self.screen = "DECK_PICK"
        self.stage = "decision"
        # Prioritize non-basic cards for upgrade/enchant, and removable curses/basics for remove/transform
        if mode in ("upgrade", "enchant", "duplicate"):
            cands.sort(key=lambda ic: (1 if ic[1].cid.startswith(("STRIKE_", "DEFEND_")) else 0))
        else:
            cands.sort(key=lambda ic: (0 if ic[1].cid in REMOVABLE_CURSES else (1 if ic[1].cid.startswith(("STRIKE_", "DEFEND_")) else 2)))
        opt_kind = "REMOVE" if mode == "remove" else ("UPGRADE" if mode == "upgrade" else "CARD")
        opts = []
        mode_nums = (
            cost / 300.0,
            1.0 if mode == "remove" else 0.0,
            1.0 if mode == "upgrade" else (0.5 if mode == "enchant" else 0.0),
            1.0 if mode in ("transform", "transform_upgrade") else 0.0,
            1.0 if mode == "duplicate" else 0.0,
            1.0 if mode == "to_maul" else (float(en_id) / 32.0 if mode == "enchant" else 0.0),
        )
        for idx, c in cands[:MAX_OPTIONS - len(opts)]:
            c_en = ENCH_ID[c.enchant] + 1 if (c.enchant and c.enchant in ENCH_ID) else en_id
            opts.append(RunOption(
                opt_kind, payload=(mode, idx, cost, return_screen, enchant_spec),
                card_id=CARD_ID[c.cid] + 1, upgrade=c.upgrade, enchant_id=c_en, price=cost,
                nums=mode_nums,
            ))
        self.options = opts

    def _open_rest(self, fresh_entry: bool = True):
        if fresh_entry:
            self._rest_taken = set()
            if "ETERNAL_FEATHER" in self.relics:
                self.hp = min(self.max_hp, self.hp + 3 * (len(self.deck) // 5))
            if "VENERABLE_TEA_SET" in self.relics:
                self.relic_props["VENERABLE_TEA_SET"] = 1
            if "FAKE_VENERABLE_TEA_SET" in self.relics:
                self.relic_props["FAKE_VENERABLE_TEA_SET"] = 1
        self.screen = "REST"
        self.stage = "decision"
        opts: list[RunOption] = []
        if "MINIATURE_TENT" in self.relics and self._rest_taken:
            opts.append(RunOption("SKIP", payload="LEAVE_REST"))
        if "HEAL" not in self._rest_taken:
            heal_amt = max(1, int(self.max_hp * HEAL_REST)) + (15 if "REGAL_PILLOW" in self.relics else 0)
            opts.append(RunOption("HEAL", payload=heal_amt, nums=(heal_amt / max(1, self.max_hp), self.hp / max(1, self.max_hp), 0, 0, 0, 0)))
        # All 8 singleplayer special Rest Site options!
        if "SHOVEL" in self.relics and "DIG" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="DIG", relic_id=RELIC_ID["SHOVEL"] + 1, nums=(1, 0, 0, 0, 0, 0)))
        if "GIRYA" in self.relics and self.relic_props.get("GIRYA", 0) < 3 and "LIFT" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="LIFT", relic_id=RELIC_ID["GIRYA"] + 1, nums=(0, 1, self.relic_props.get("GIRYA", 0) / 3.0, 0, 0, 0)))
        if "MEAT_CLEAVER" in self.relics and self._removable_count() >= 2 and "COOK" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="COOK", relic_id=RELIC_ID["MEAT_CLEAVER"] + 1, nums=(0, 0, 1, 0, 0, 0)))
        if "PUMPKIN_CANDLE" in self.relics and "KINDLE" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="KINDLE", relic_id=RELIC_ID["PUMPKIN_CANDLE"] + 1, nums=(0, 0, 0, 1, 0, 0)))
        if any(c.enchant == "CLONE" for c in self.deck) and "CLONE" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="CLONE", nums=(0, 0, 0, 0, 1, 0)))
        if any(c.cid == "BYRDONIS_EGG" for c in self.deck) and "HATCH" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="HATCH", card_id=CARD_ID["BYRDONIS_EGG"] + 1, nums=(0, 0, 0, 0, 0, 1)))
        if "BYRDPIP" in self.relics and self.relic_props.get("BYRDPIP", 0) >= 6 and "EVOLVE" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="EVOLVE", relic_id=RELIC_ID["BYRDPIP"] + 1, nums=(1, 1, 0, 0, 0, 0)))
        if "WUPPY" in self.relics and self.wuppy_hp < self.wuppy_max_hp and "RESTORE" not in self._rest_taken:
            opts.append(RunOption("REST_SPECIAL", payload="RESTORE", relic_id=RELIC_ID["WUPPY"] + 1, nums=(0, 1, 1, 0, 0, 0)))

        # SMITH: single option beside HEAL (matches live STS2 UI -> opens DECK_PICK("upgrade") sub-screen; avoids SMITH probability mass dilution!)
        if "SMITH" not in self._rest_taken:
            n_upg = sum(1 for c in self.deck if self._is_upgradable(c))
            if n_upg > 0:
                opts.append(RunOption("UPGRADE", payload="SMITH", nums=(min(n_upg, 20) / 20.0, self.hp / max(1, self.max_hp), 0, 0, 0, 0)))
        if not opts:
            self._drain_queue_or_map()
            return
        self.options = opts

    def _finish_rest_option(self, tag: str):
        self._rest_taken.add(tag)
        if "MINIATURE_TENT" in self.relics and not self.post_combat_queue:
            self._open_rest(fresh_entry=False)
        else:
            self._drain_queue_or_map()

    def _shop_mult(self) -> float:
        m = 1.0
        if "MEMBERSHIP_CARD" in self.relics:
            m *= 0.50
        if "THE_COURIER" in self.relics:
            m *= 0.80
        return m

    def _make_shop_card(self, ctype: str | None, colorless: bool, seen: set[str], sale: bool = False) -> tuple[str, str, int] | None:
        if colorless:
            rr = ctype or "Uncommon"
            cands = [c for c in CARD_POOLS.get(("COLORLESS", rr, None), ()) if c not in seen]
            if not cands:
                return None
            cid = self.rng.choice(cands)
            seen.add(cid)
            base = int(round(CARD_PRICE[rr] * 1.15 * self.rng.uniform(0.95, 1.05)))
        else:
            rr = self._roll_card_rarity("shop")
            cands = [c for c in CARD_POOLS.get((self.character, rr, ctype), ()) if c not in seen]
            if not cands:
                cands = [c for c in CARD_POOLS.get((self.character, rr, None), ()) if c not in seen]
            if not cands:
                return None
            cid = self.rng.choice(cands)
            seen.add(cid)
            base = int(round(CARD_PRICE[rr] * self.rng.uniform(0.95, 1.05)))
            if sale:
                base //= 2
        return ("CARD", cid, base)

    def _open_shop(self):
        if "MEAL_TICKET" in self.relics:
            self.hp = min(self.max_hp, self.hp + 15)
        items: list[tuple[str, str, int, Any]] = []
        seen_c: set[str] = set()
        sale_slot = self.rng.randrange(5)
        for slot_i, ct in enumerate(("Attack", "Attack", "Skill", "Skill", "Power")):
            it = self._make_shop_card(ct, False, seen_c, sale=(slot_i == sale_slot))
            if it:
                items.append((it[0], it[1], it[2], ("char", ct)))
        for rr in ("Uncommon", "Rare"):
            it = self._make_shop_card(rr, True, seen_c)
            if it:
                items.append((it[0], it[1], it[2], ("colorless", rr)))
        # 3 distinct relics from back of grab bag, exact rarity pricing!
        for i in range(3):
            rr_req = "Shop" if i == 2 else None
            rid = self._draw_relic(rr_req, from_back=True, shop_filter=True)
            if rid:
                rar = RELIC_RARITY_OF.get(rid, "Common")
                pr = int(round(RELIC_PRICE.get(rar, 200) * self.rng.uniform(0.85, 1.15)))
                items.append(("RELIC", rid, pr, rr_req))
        # 3 distinct potions, exact rarity pricing!
        seen_p: set[str] = set()
        for _ in range(3):
            pid = self._draw_potion(exclude=seen_p)
            if pid:
                seen_p.add(pid)
                rar = POTION_RARITY_OF.get(pid, "Common")
                pr = int(round(POTION_PRICE.get(rar, 75) * self.rng.uniform(0.95, 1.05)))
                items.append(("POTION", pid, pr, None))

        # Lord's Parasol: auto-buys EVERYTHING for 0 gold (does not disable Maw Bank!)
        if "LORDS_PARASOL" in self.relics:
            for kind, eid, _pr, _meta in items:
                if kind == "CARD":
                    self._add_card(eid, 0)
                elif kind == "RELIC":
                    self._add_relic(eid)
                elif kind == "POTION":
                    self._add_potion_or_queue(eid)
            self.removals += 1
            if self._removable_count() > 0:
                self._open_deck_pick("remove", cost=0, return_screen="queue")
            else:
                self._drain_queue_or_map()
            return

        self._shop_items = items
        self._shop_seen_cards = seen_c
        self._shop_removed = False
        self._refresh_shop_options()

    def _refresh_shop_options(self):
        self.screen = "SHOP"
        self.stage = "decision"
        mult = self._shop_mult()
        opts = [RunOption("SKIP")]
        for idx, (kind, eid, base_pr, _meta) in enumerate(self._shop_items):
            pr = max(1, int(round(base_pr * mult)))
            if pr > self.gold:
                continue
            if kind == "POTION" and "SOZU" in self.relics:
                continue
            if kind == "CARD":
                up = 1 if (CARD_META.get(eid, {}).get("max_upgrade", 0) > 0 and self._egg_upgrade(eid)) else 0
                opts.append(RunOption("CARD", payload=("shop", idx, eid, pr), card_id=CARD_ID[eid] + 1, upgrade=up, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            elif kind == "RELIC":
                opts.append(RunOption("RELIC", payload=("shop", idx, eid, pr), relic_id=RELIC_ID[eid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            elif kind == "POTION":
                opts.append(RunOption("POTION", payload=("shop", idx, eid, pr), potion_id=POTION_ID[eid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            if len(opts) >= MAX_OPTIONS - 1:
                break
        rem_cost = max(1, int(round((100 + 50 * self.removals) * mult)))
        if not self._shop_removed and self.gold >= rem_cost and self._removable_count() > 0:
            opts.append(RunOption("REMOVE", payload=("shop_rem", rem_cost), price=rem_cost, nums=(rem_cost / 300.0, 1.0, 0, 0, 0, 0)))
        self.options = opts[:MAX_OPTIONS]

    # ---- Events ----
    def _event_allowed(self, ev: dict, deck_stats: tuple[int, int, bool, int, int, bool, bool] | None = None) -> bool:
        if ev["id"] in self.visited_events:
            return False
        # FakeMerchant special condition: Act >= 1 and (Gold >= 100 or has FOUL_POTION)
        if ev["id"] == "FakeMerchant":
            return self.act >= 1 and (self.gold >= 100 or "FOUL_POTION" in self.potions)
        cond = ev.get("condition") or {}
        if not cond:
            return True
        if "min_act" in cond and self.act < cond["min_act"]:
            return False
        if "max_act" in cond and self.act > cond["max_act"]:
            return False
        if "act" in cond and self.act != cond["act"]:
            return False
        if "min_gold" in cond and self.gold < cond["min_gold"]:
            return False
        if "min_hp" in cond and self.hp < cond["min_hp"]:
            return False
        if "max_hp_frac" in cond and (self.hp / max(1, self.max_hp)) > cond["max_hp_frac"]:
            return False
        if "min_floor" in cond and self.floor < cond["min_floor"]:
            return False
        if "min_potions" in cond and len(self.potions) < cond["min_potions"]:
            return False
        if deck_stats is not None:
            strikes, defends, has_basic, removable, tradable, enchantable, has_pet = deck_stats
            if "min_basic_strikes" in cond and strikes < cond["min_basic_strikes"]:
                return False
            if "min_basic_defends" in cond and defends < cond["min_basic_defends"]:
                return False
            if cond.get("has_basic") and not has_basic:
                return False
            if "min_removable" in cond and removable < cond["min_removable"]:
                return False
            if "min_transformable" in cond and removable < cond["min_transformable"]:
                return False
            if "min_tradable_relics" in cond and tradable < cond["min_tradable_relics"]:
                return False
            if cond.get("deck_enchantable") and not enchantable:
                return False
            if cond.get("no_event_pet") and has_pet:
                return False
        else:
            if "min_basic_strikes" in cond:
                if sum(1 for c in self.deck if c.cid.startswith("STRIKE_")) < cond["min_basic_strikes"]:
                    return False
            if "min_basic_defends" in cond:
                if sum(1 for c in self.deck if c.cid.startswith("DEFEND_")) < cond["min_basic_defends"]:
                    return False
            if cond.get("has_basic"):
                if not any(c.cid.startswith(("STRIKE_", "DEFEND_")) for c in self.deck):
                    return False
            if "min_removable" in cond and self._removable_count() < cond["min_removable"]:
                return False
            if "min_transformable" in cond and self._removable_count() < cond["min_transformable"]:
                return False
            if "min_tradable_relics" in cond:
                if sum(1 for r in self.relics if self._is_tradable_relic(r)) < cond["min_tradable_relics"]:
                    return False
            if cond.get("deck_enchantable"):
                if not any(c.enchant is None and self._is_removable(c) for c in self.deck):
                    return False
            if cond.get("no_event_pet") and self._has_event_pet():
                return False
        if "not_ancient" in cond and self.ancient == str(cond["not_ancient"]).upper():
            return False
        return True

    def _event_option_affordable(self, o: dict) -> bool:
        if o.get("locked"):
            return False
        for ef in (o.get("effects") or []):
            if "gold" in ef:
                v = ef["gold"]
                cost = -(v[0] if isinstance(v, list) else int(v))
                if cost > 0 and self.gold < cost:
                    return False
            if "potion_remove" in ef and len(self.potions) < (ef["potion_remove"] if isinstance(ef["potion_remove"], int) else 1):
                return False
            if "relic_remove" in ef and not any(self._is_tradable_relic(r) for r in self.relics):
                return False
        return True

    def _build_event_options(self, ev_id: str, raw_opts: list[dict]):
        eid = EVENT_ID.get(ev_id, 0) + 1
        self.screen = "EVENT"
        self.stage = "decision"
        self.options = []
        valid_raw = [o for o in raw_opts if self._event_option_affordable(o)]
        if not valid_raw:
            valid_raw = [o for o in raw_opts if not o.get("locked")]
        if not valid_raw:
            self._drain_queue_or_map()
            return
        for oi, o in enumerate(valid_raw[:MAX_OPTIONS]):
            efs = o.get("effects") or []
            opt_key = o.get("key", "")
            g_d, hp_d, mhp_d, rel_sig, card_sig, risk_sig = 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
            cid_tok, rid_tok, pid_tok, enc_tok = 0, 0, 0, 0

            def _walk(eff_list, w: float = 1.0):
                nonlocal g_d, hp_d, mhp_d, rel_sig, card_sig, risk_sig, cid_tok, rid_tok, pid_tok, enc_tok
                for ef in (eff_list or []):
                    if not isinstance(ef, dict):
                        continue
                    if "gold" in ef:
                        v = ef["gold"]
                        g_d += w * ((v[0] + v[1]) * 0.5 if isinstance(v, list) else float(v))
                    if "gold_set" in ef:
                        g_d += w * (float(ef["gold_set"]) - float(self.gold))
                    if "hp" in ef:
                        v = ef["hp"]
                        hp_d += w * ((v[0] + v[1]) * 0.5 if isinstance(v, list) else float(v))
                    if "hp_frac" in ef:
                        hp_d += w * float(ef["hp_frac"]) * self.max_hp
                    if "max_hp" in ef:
                        mhp_d += w * float(ef["max_hp"])
                    if "max_hp_set" in ef:
                        mhp_d += w * (float(ef["max_hp_set"]) - float(self.max_hp))
                    if "relic" in ef:
                        rel_sig += w * 1.0
                        if isinstance(ef["relic"], str) and ef["relic"] in RELIC_ID and not rid_tok:
                            rid_tok = RELIC_ID[ef["relic"]] + 1
                    if "relic_random" in ef or "relic_one_of" in ef:
                        rel_sig += w * 1.0
                    if "relic_remove" in ef:
                        rel_sig -= w * 1.0
                    if "potion" in ef:
                        rel_sig += w * 0.5
                        sp = ef["potion"]
                        p_nm = sp if isinstance(sp, str) else (sp.get("id") if isinstance(sp, dict) else None)
                        if isinstance(p_nm, str) and p_nm in POTION_ID and not pid_tok:
                            pid_tok = POTION_ID[p_nm] + 1
                    if "potion_random" in ef:
                        rel_sig += w * 0.5
                    if "potion_remove" in ef:
                        rel_sig -= w * 0.5
                    if "card_add" in ef:
                        sp = ef["card_add"]
                        c_nm = sp if isinstance(sp, str) else (sp.get("id", "") if isinstance(sp, dict) else "")
                        is_curse = c_nm in REMOVABLE_CURSES or CARD_META.get(c_nm, {}).get("type") == "Curse"
                        card_sig += w * (-1.2 if is_curse else 1.0)
                        if c_nm in CARD_ID and not cid_tok:
                            cid_tok = CARD_ID[c_nm] + 1
                    if "card_add_random" in ef or "card_add_one_of" in ef:
                        card_sig += w * 1.0
                    if "card_upgrade" in ef or "card_upgrade_random" in ef:
                        card_sig += w * 0.6
                    if "card_downgrade_random" in ef:
                        card_sig -= w * 0.8
                    if "card_remove" in ef:
                        card_sig -= w * 0.6
                    if "card_transform" in ef:
                        card_sig -= w * 0.3
                    if "card_duplicate_all" in ef:
                        card_sig += w * 1.5
                    if "card_enchant" in ef:
                        card_sig += w * 0.8
                        sp = ef["card_enchant"]
                        if isinstance(sp, dict):
                            en_nm = str(sp.get("id", "")).upper()
                            if en_nm in ENCH_ID and not enc_tok:
                                enc_tok = ENCH_ID[en_nm] + 1
                    if "fight" in ef:
                        risk_sig += w * 1.0
                    if "chance" in ef:
                        p = float(ef["chance"])
                        _walk(ef.get("then"), w * p)
                        _walk(ef.get("else"), w * (1.0 - p))
                    if "choice" in ef and isinstance(ef["choice"], list):
                        n_c = max(1, len(ef["choice"]))
                        for sub_e in ef["choice"]:
                            _walk(sub_e if isinstance(sub_e, list) else [sub_e], w / n_c)

            _walk(efs, 1.0)
            if hp_d < 0.0 and (-hp_d) >= self.hp:
                risk_sig = max(risk_sig, 1.0)
            if ev_id == "Trial" and opt_key == "DOUBLE_DOWN":
                hp_d = -1000.0
                risk_sig = 2.0
            # Include normalized option index in nums[5] to guarantee zero bit-identical option collisions!
            slot_sig = risk_sig + 0.08 * float(oi + 1)
            self.options.append(RunOption(
                "EVENT", payload=(ev_id, opt_key, efs),
                card_id=cid_tok, relic_id=rid_tok, potion_id=pid_tok, enchant_id=enc_tok, event_id=eid,
                nums=(g_d / 100.0, hp_d / 40.0, mhp_d / 15.0, rel_sig, card_sig, slot_sig),
            ))

    def _open_event(self):
        # LanternKey forces WarHistorianRepy in Act 3!
        if self.act == 2 and any(c.cid == "LANTERN_KEY" for c in self.deck) and "WarHistorianRepy" not in self.visited_events:
            ev = EVENT_BY_ID["WarHistorianRepy"]
        else:
            cands = [e for e in EVENTS_BY_ACT[self.act_name] if self._event_allowed(e)]
            if not cands:
                self._open_map()
                return
            ev = self.rng.choice(cands)
        self.visited_events.add(ev["id"])
        ev_id = ev["id"]
        eid = EVENT_ID[ev_id] + 1

        # ---- Special Events with Custom Rules / Minigames / Loops ----
        if ev_id == "CrystalSphere":
            cost = 50 + self.rng.randint(1, 49)
            debt_cid = CARD_ID.get("DEBT", 0) + 1
            self.screen = "EVENT"
            self.stage = "decision"
            opts = []
            if self.gold >= cost:
                opts.append(RunOption("EVENT", payload=("CrystalSphere", "UF_GREEDY", [{"crystal_sphere": ("gold", cost, 3, False)}]), event_id=eid, price=cost, nums=(-cost / 100.0, 0, 0, 0, 1.0, 0)))
                opts.append(RunOption("EVENT", payload=("CrystalSphere", "UF_SAFE", [{"crystal_sphere": ("gold", cost, 3, True)}]), event_id=eid, price=cost, nums=(-cost / 100.0, 0, 0, 0, 0.5, 0)))
            opts.append(RunOption("EVENT", payload=("CrystalSphere", "PP_GREEDY", [{"crystal_sphere": ("debt", 0, 6, False)}]), card_id=debt_cid, event_id=eid, nums=(0, 0, 0, 1.0, 1.0, 0)))
            opts.append(RunOption("EVENT", payload=("CrystalSphere", "PP_SAFE", [{"crystal_sphere": ("debt", 0, 6, True)}]), card_id=debt_cid, event_id=eid, nums=(0, 0, 0, 0.9, 0.5, 0)))
            self.options = opts
            return

        if ev_id == "EndlessConveyor":
            self._conveyor_grabs = 0
            self._conveyor_last = None
            self._open_conveyor_step()
            return

        if ev_id == "FakeMerchant":
            pool = [r for r in FAKE_SHOP_RELICS if r not in self.relics and r in RELIC_ID]
            self._fake_shop_items = self.rng.sample(pool, min(6, len(pool)))
            self._open_fake_merchant()
            return

        if ev_id == "AbyssalBaths":
            self._abyssal_dmg = 3
            self._open_abyssal_step()
            return

        if ev_id == "SlipperyBridge":
            self._slippery_dmg = 3
            self._open_slippery_step()
            return

        if ev_id == "ColorfulPhilosophers":
            others = [c for c in CHARACTERS if c != self.character]
            picks = self.rng.sample(others, min(3, len(others)))
            self.screen = "EVENT"
            self.stage = "decision"
            self.options = [
                RunOption("EVENT", payload=("ColorfulPhilosophers", ch, [{"colorful_pool": ch}]), event_id=eid,
                          nums=(0, 0, 0, 0, 1.0, (CHARACTERS.index(ch) + 1) * 0.15))
                for ch in picks
            ]
            return

        if ev_id == "WuppyInTrouble":
            dmg = max(1, int(self.hp * 0.05))
            self.screen = "EVENT"
            self.stage = "decision"
            self.options = [
                RunOption("EVENT", payload=("WuppyInTrouble", "HELP", [{"card_add": "INJURY"}, {"wuppy_gain": 60}]), card_id=CARD_ID["INJURY"] + 1, relic_id=RELIC_ID["WUPPY"] + 1, event_id=eid, nums=(0, 0, 0, 1.0, -1.2, 0.08)),
                RunOption("EVENT", payload=("WuppyInTrouble", "CAUTIOUS", [{"hp": -dmg}, {"wuppy_gain": 30}]), relic_id=RELIC_ID["WUPPY"] + 1, event_id=eid, nums=(0, -dmg / 40.0, 0, 1.0, 0, 0.16)),
                RunOption("EVENT", payload=("WuppyInTrouble", "IGNORE", [{"potion_random": 1}]), event_id=eid, nums=(0, 0, 0, 0.5, 0, 0.24)),
            ]
            return

        if ev_id == "WarHistorianRepy":
            keys = sum(1 for c in self.deck if c.cid == "LANTERN_KEY")
            opts = [
                RunOption("EVENT", payload=("WarHistorianRepy", "UNLOCK_CAGE", [{"remove_cid": "LANTERN_KEY"}, {"relic": "HISTORY_COURSE"}]), relic_id=RELIC_ID.get("HISTORY_COURSE", 0) + 1, event_id=eid, nums=(0, 0, 0, 1.0, -0.6, 0.08)),
                RunOption("EVENT", payload=("WarHistorianRepy", "UNLOCK_CHEST", [{"remove_cid": "LANTERN_KEY"}, {"relic_random": 2}, {"potion_random": 2}]), event_id=eid, nums=(0, 0, 0, 2.5, -0.6, 0.16)),
            ]
            if keys >= 2:
                opts.append(RunOption("EVENT", payload=("WarHistorianRepy", "BOTH", [{"remove_cid": "LANTERN_KEY"}, {"remove_cid": "LANTERN_KEY"}, {"relic": "HISTORY_COURSE"}, {"relic_random": 2}, {"potion_random": 2}]), event_id=eid, nums=(0, 0, 0, 3.5, -1.2, 0.24)))
            self.screen = "EVENT"
            self.stage = "decision"
            self.options = opts
            return

        self._build_event_options(ev_id, ev["options"])

    def _open_conveyor_step(self):
        eid = EVENT_ID["EndlessConveyor"] + 1
        self.screen = "EVENT"
        self.stage = "decision"
        opts = [RunOption("EVENT", payload=("EndlessConveyor", "LEAVE", []), event_id=eid)]
        if self._conveyor_grabs == 0:
            opts.append(RunOption("EVENT", payload=("EndlessConveyor", "OBSERVE", [{"card_upgrade_random": 1}]), event_id=eid, nums=(0, 0, 0, 0, 1.0, 0)))
        if self.gold >= 40:
            if (self._conveyor_grabs + 1) % 5 == 0:
                dish = "SEAPUNK_SALAD"
            else:
                pool = [("CAVIAR", 6), ("SPICY_SNAPPY", 3), ("JELLY_LIVER", 3), ("FRIED_EEL", 3)]
                if self.hp < self.max_hp:
                    pool.append(("CLAM_ROLL", 6))
                if len(self.potions) < self.max_potion_slots:
                    pool.append(("SUSPICIOUS_CONDIMENT", 3))
                if self._conveyor_grabs > 0:
                    pool.append(("GOLDEN_FYSH", 1))
                pool = [(d, w) for d, w in pool if d != self._conveyor_last] or pool
                names, weights = zip(*pool)
                dish = self.rng.choices(names, weights)[0]
            dish_nums = {
                "CAVIAR": (-0.4, 0.0, 4.0 / 15.0, 0.0, 0.0, 0.16),
                "CLAM_ROLL": (-0.4, 10.0 / 40.0, 0.0, 0.0, 0.0, 0.24),
                "SPICY_SNAPPY": (-0.4, 0.0, 0.0, 0.0, 0.6, 0.32),
                "JELLY_LIVER": (-0.4, 0.0, 0.0, 0.0, -0.3, 0.40),
                "FRIED_EEL": (-0.4, 0.0, 0.0, 0.0, 1.0, 0.48),
                "SUSPICIOUS_CONDIMENT": (-0.4, 0.0, 0.0, 0.5, 0.0, 0.56),
                "GOLDEN_FYSH": (-0.4, 0.0, 0.0, 1.0, 0.0, 0.64),
                "SEAPUNK_SALAD": (-0.4, 0.0, 0.0, 0.0, -1.2, 0.72),
            }.get(dish, (-0.4, 0.0, 0.0, 0.0, 0.0, 0.80))
            opts.append(RunOption("EVENT", payload=("EndlessConveyor", "GRAB", [{"conveyor_dish": dish}]), event_id=eid, price=40, nums=dish_nums))
        self.options = opts

    def _open_fake_merchant(self):
        eid = EVENT_ID["FakeMerchant"] + 1
        self.screen = "EVENT"
        self.stage = "decision"
        opts = [RunOption("EVENT", payload=("FakeMerchant", "LEAVE", []), event_id=eid)]
        for r in self._fake_shop_items:
            if self.gold >= 50:
                opts.append(RunOption("EVENT", payload=("FakeMerchant", "BUY", [{"fake_buy": r}]), relic_id=RELIC_ID[r] + 1, event_id=eid, price=50, nums=(-0.5, 0, 0, 1.0, 0, 0)))
        if "FOUL_POTION" in self.potions:
            opts.append(RunOption("EVENT", payload=("FakeMerchant", "THROW_FOUL", [{"fake_fight": True}]), potion_id=POTION_ID["FOUL_POTION"] + 1, event_id=eid, nums=(3.0, 0, 0, 1.0, 0, 1.0)))
        self.options = opts

    def _open_abyssal_step(self):
        eid = EVENT_ID["AbyssalBaths"] + 1
        self.screen = "EVENT"
        self.stage = "decision"
        dmg = self._abyssal_dmg
        lethal = 1.0 if (dmg - 2) >= self.hp else 0.0
        self.options = [
            RunOption("EVENT", payload=("AbyssalBaths", "LEAVE", []), event_id=eid),
            RunOption("EVENT", payload=("AbyssalBaths", "LINGER", [{"abyssal_linger": dmg}]), event_id=eid, nums=(0, -dmg / 40.0, 2.0 / 15.0, 0, 0, lethal)),
        ]

    def _open_slippery_step(self):
        eid = EVENT_ID["SlipperyBridge"] + 1
        non_basic = [i for i, c in enumerate(self.deck) if self._is_removable(c) and not c.cid.startswith(("STRIKE_", "DEFEND_"))]
        if not non_basic:
            non_basic = [i for i, c in enumerate(self.deck) if self._is_removable(c)]
        if not non_basic:
            self._drain_queue_or_map()
            return
        idx = self.rng.choice(non_basic)
        self._slippery_card_idx = idx
        c = self.deck[idx]
        dmg = self._slippery_dmg
        lethal = 1.0 if dmg >= self.hp else 0.0
        self.screen = "EVENT"
        self.stage = "decision"
        self.options = [
            RunOption("EVENT", payload=("SlipperyBridge", "OVERCOME", [{"remove_idx": idx}]), card_id=CARD_ID[c.cid] + 1, event_id=eid, nums=(0, 0, 0, 0, -1.0, 0)),
            RunOption("EVENT", payload=("SlipperyBridge", "HOLD_ON", [{"slippery_hold": dmg}]), event_id=eid, nums=(0, -dmg / 40.0, 0, 0, 0, lethal)),
        ]

    def _run_crystal_sphere(self, mode: str, cost: int, clicks: int, avoid_curse_strict: bool):
        from .minigame import CrystalSphereGame, solve_crystal_sphere
        if mode == "gold":
            self.gold = max(0, self.gold - cost)
        else:
            self._add_card("DEBT")
        game = CrystalSphereGame(self.rng, clicks)
        revealed = solve_crystal_sphere(game, avoid_curse_strict=avoid_curse_strict)
        for it in revealed:
            if it.kind == "RELIC":
                self._add_relic(self._draw_relic())
            elif it.kind == "POTION_COMMON":
                self._add_potion_or_queue(self._draw_potion("Common"))
            elif it.kind == "POTION_RARE":
                self._add_potion_or_queue(self._draw_potion("Rare"))
            elif it.kind == "CARD_COMMON":
                self.post_combat_queue.append(("CARD_REWARD", "Common"))
            elif it.kind == "CARD_UNCOMMON":
                self.post_combat_queue.append(("CARD_REWARD", "Uncommon"))
            elif it.kind == "CARD_RARE":
                self.post_combat_queue.append(("CARD_REWARD", "Rare"))
            elif it.kind == "GOLD_10":
                self._gain_gold(10)
            elif it.kind == "GOLD_30":
                self._gain_gold(30)
            elif it.kind == "CURSE_DOUBT":
                self._add_card("DOUBT")

    def _apply_event_effects(self, payload) -> bool:
        """Apply event effects; returns True if a follow-up sub-screen was opened."""
        ev_id, opt_key, effects = payload
        # Trial: REJECT -> DOUBLE_DOWN abandons the run (instant loss!)
        if ev_id == "Trial" and opt_key == "DOUBLE_DOWN":
            self._die()
            return False

        for ef in effects:
            if "crystal_sphere" in ef:
                self._run_crystal_sphere(*ef["crystal_sphere"])
                continue
            if "conveyor_dish" in ef:
                self.gold = max(0, self.gold - 40)
                dish = ef["conveyor_dish"]
                self._conveyor_grabs += 1
                self._conveyor_last = dish
                if dish == "CAVIAR":
                    self._gain_max_hp(4)
                elif dish == "CLAM_ROLL":
                    self.hp = min(self.max_hp, self.hp + 10)
                elif dish == "SPICY_SNAPPY":
                    self._upgrade_random_cards(1)
                elif dish == "JELLY_LIVER":
                    self._transform_first_matching(lambda c: self._is_removable(c))
                elif dish == "FRIED_EEL":
                    cs = self._draw_cards("event", 1, pool_name="colorless")
                    if cs:
                        self._add_card(*cs[0])
                elif dish == "SUSPICIOUS_CONDIMENT":
                    self._add_potion_or_queue(self._draw_potion())
                elif dish == "GOLDEN_FYSH":
                    self._gain_gold(75)
                elif dish == "SEAPUNK_SALAD":
                    self._add_card("FEEDING_FRENZY" if "FEEDING_FRENZY" in CARD_ID else "INJURY")
                self._open_conveyor_step()
                return True
            if "fake_buy" in ef:
                self.gold = max(0, self.gold - 50)
                r = ef["fake_buy"]
                if r in self._fake_shop_items:
                    self._fake_shop_items.remove(r)
                self._add_relic(r)
                self._open_fake_merchant()
                return True
            if "fake_fight" in ef:
                if "FOUL_POTION" in self.potions:
                    self.potions.remove("FOUL_POTION")
                extra = [{"gold": 300}, {"relic": "FAKE_MERCHANTS_RUG"}] + [{"relic": r} for r in list(self._fake_shop_items)]
                self._enter_combat("event", "FAKE_MERCHANT_EVENT_ENCOUNTER", event_rewards="none", event_extra=extra)
                return False
            if "abyssal_linger" in ef:
                self._gain_max_hp(2)
                self.hp -= int(ef["abyssal_linger"])
                if self.hp <= 0:
                    self._die()
                    return False
                self._abyssal_dmg += 1
                self._open_abyssal_step()
                return True
            if "slippery_hold" in ef:
                self.hp -= int(ef["slippery_hold"])
                if self.hp <= 0:
                    self._die()
                    return False
                self._slippery_dmg += 1
                self._open_slippery_step()
                return True
            if "remove_idx" in ef:
                idx = int(ef["remove_idx"])
                if 0 <= idx < len(self.deck):
                    self.deck.pop(idx)
                continue
            if "remove_cid" in ef:
                cid = ef["remove_cid"]
                for i, c in enumerate(self.deck):
                    if c.cid == cid:
                        self.deck.pop(i)
                        break
                continue
            if "colorful_pool" in ef:
                ch = ef["colorful_pool"]
                for rar in RARITIES:
                    self.post_combat_queue.append(("CARD_REWARD", f"{ch}:{rar}" if False else rar))
                continue
            if "wuppy_gain" in ef:
                mhp = int(ef["wuppy_gain"])
                self.wuppy_max_hp = mhp
                self.wuppy_hp = mhp
                self._add_relic("WUPPY")
                continue
            if "chance" in ef:
                branch = ef.get("then") or [] if self.rng.random() < float(ef["chance"]) else (ef.get("else") or [])
                if branch and self._apply_event_effects((ev_id, opt_key, branch)):
                    return True
                if self.stage != "decision":
                    return False
                continue
            if "choice" in ef and ef["choice"]:
                sub_opts = list(ef["choice"])
                if "offered" in ef and int(ef["offered"]) < len(sub_opts):
                    sub_opts = self.rng.sample(sub_opts, int(ef["offered"]))
                self._build_event_options(ev_id, sub_opts)
                return True
            if "gold" in ef:
                v = ef["gold"]
                d = self.rng.randint(v[0], v[1]) if isinstance(v, list) else int(v)
                if d >= 0:
                    self._gain_gold(d)
                else:
                    self.gold = max(0, self.gold + d)
            if "gold_set" in ef:
                self.gold = max(0, int(ef["gold_set"]))
            if "max_hp" in ef:
                d = int(ef["max_hp"])
                if d < 0 and self.max_hp + d <= 0:
                    self._die()
                    return False
                self._gain_max_hp(d)
            if "max_hp_set" in ef:
                self.max_hp = max(1, int(ef["max_hp_set"]))
                self.hp = min(self.hp, self.max_hp)
            if "hp" in ef:
                v = ef["hp"]
                d = self.rng.randint(v[0], v[1]) if isinstance(v, list) else int(v)
                self.hp = min(self.max_hp, self.hp + d)
            if "hp_frac" in ef:
                self.hp = min(self.max_hp, self.hp + int(float(ef["hp_frac"]) * self.max_hp))
            if "relic" in ef:
                self._add_relic(ef["relic"])
            if "relic_one_of" in ef and ef["relic_one_of"]:
                cands = [r for r in ef["relic_one_of"] if r in RELIC_ID and r not in self.relics]
                if cands:
                    self._add_relic(self.rng.choice(cands))
            if "relic_random" in ef:
                spec = ef["relic_random"]
                n_r = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                rar = spec.get("rarity") if isinstance(spec, dict) else None
                for _ in range(n_r):
                    self._add_relic(self._draw_relic(rar))
            if "relic_remove" in ef:
                trad = [i for i, r in enumerate(self.relics) if self._is_tradable_relic(r)]
                if trad:
                    self.relics.pop(self.rng.choice(trad))
            if "potion" in ef:
                spec = ef["potion"]
                if isinstance(spec, str):
                    self._add_potion_or_queue(spec)
                elif isinstance(spec, dict):
                    for _ in range(int(spec.get("n", 1))):
                        self._add_potion_or_queue(spec.get("id"))
            if "potion_random" in ef:
                spec = ef["potion_random"]
                n_p = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                rar = spec.get("rarity") if isinstance(spec, dict) else None
                for _ in range(n_p):
                    self._add_potion_or_queue(self._draw_potion(rar))
            if "potion_remove" in ef and self.potions:
                n_pr = int(ef["potion_remove"]) if isinstance(ef["potion_remove"], int) else 1
                for _ in range(min(n_pr, len(self.potions))):
                    self.potions.pop(self.rng.randrange(len(self.potions)))
            if "card_add" in ef:
                c = ef["card_add"]
                if isinstance(c, str):
                    self._add_card(c)
                elif isinstance(c, dict):
                    for _ in range(int(c.get("n", 1))):
                        self._add_card(c.get("id", ""), int(c.get("upgrade", 0)))
            if "card_add_one_of" in ef and ef["card_add_one_of"]:
                cands = [c for c in ef["card_add_one_of"] if c in CARD_ID]
                if cands:
                    self._add_card(self.rng.choice(cands))
            if "card_add_random" in ef:
                spec = ef["card_add_random"]
                if isinstance(spec, dict):
                    pool_n = spec.get("pool")
                    rar = spec.get("rarity") if spec.get("rarity") in RARITIES else None
                    ctype = spec.get("type")
                    pick = int(spec.get("pick", spec.get("n", 1)))
                    fup = bool(spec.get("upgraded", False))
                    cards = self._draw_cards("event", pick, pool_name=pool_n, fixed_rarity=rar, card_type=ctype, force_upgrade=fup)
                else:
                    n_c = int(spec) if isinstance(spec, int) else 1
                    cards = self._draw_cards("event", n_c)
                for cid, up in cards:
                    self._add_card(cid, up)
            if "card_remove" in ef:
                spec = ef["card_remove"]
                n_rm = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                match = spec.get("match") if isinstance(spec, dict) else None
                if match is None:
                    for _ in range(n_rm):
                        self.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
                else:
                    for _ in range(n_rm):
                        if match == "STRIKE":
                            idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith("STRIKE_")), -1)
                        elif match == "DEFEND":
                            idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith("DEFEND_")), -1)
                        else:
                            idx = next((i for i, c in enumerate(self.deck) if c.cid == match), -1)
                        if idx >= 0:
                            self.deck.pop(idx)
            if "card_upgrade_random" in ef:
                spec = ef["card_upgrade_random"]
                if spec == "all" or (isinstance(spec, dict) and spec.get("all")):
                    for c in self.deck:
                        if self._is_upgradable(c):
                            c.upgrade += 1
                else:
                    n_u = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                    self._upgrade_random_cards(n_u)
            if "card_upgrade" in ef:
                spec = ef["card_upgrade"]
                if spec == "all" or (isinstance(spec, dict) and spec.get("all")):
                    for c in self.deck:
                        if self._is_upgradable(c):
                            c.upgrade += 1
                else:
                    n_u = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                    for _ in range(n_u):
                        self.post_combat_queue.append(("DECK_PICK", ("upgrade", 0)))
            if "card_downgrade_random" in ef:
                spec = ef["card_downgrade_random"]
                n_d = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                for _ in range(n_d):
                    dns = [c for c in self.deck if c.upgrade > 0]
                    if dns:
                        self.rng.choice(dns).upgrade -= 1
            if "card_transform" in ef and self.deck:
                spec = ef["card_transform"]
                n_t = int(spec) if isinstance(spec, int) else int(spec.get("n", 1)) if isinstance(spec, dict) else 1
                to_cid = spec.get("to") if isinstance(spec, dict) else None
                if to_cid is None:
                    for _ in range(n_t):
                        self.post_combat_queue.append(("DECK_PICK", ("transform", 0)))
                else:
                    for _ in range(n_t):
                        idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith(("STRIKE_", "DEFEND_")) and self._is_removable(c)), -1)
                        if idx < 0:
                            idx = next((i for i, c in enumerate(self.deck) if self._is_removable(c)), -1)
                        if idx >= 0:
                            self._transform_card_at(idx, fixed_cid=to_cid)
            if "card_enchant" in ef:
                spec = ef["card_enchant"]
                if isinstance(spec, dict):
                    en = str(spec.get("id", "")).upper()
                    amt = int(spec.get("amount", 1))
                    n_e = int(spec.get("n", 1))
                    ct = spec.get("type")
                    for _ in range(n_e):
                        self.post_combat_queue.append(("DECK_PICK", ("enchant", 0, (en, amt, ct))))
            if "card_duplicate_all" in ef:
                for c in list(self.deck):
                    self.deck.append(DeckCard(c.cid, c.upgrade, c.enchant, c.enchant_amt, c.growth))
            if "fight" in ef:
                enc = ef["fight"]
                if isinstance(enc, str) and enc in ENC_ID:
                    self._enter_combat("event", enc, event_rewards=ef.get("rewards", "hallway"), event_extra=ef.get("extra"))
                    return False
        if self.hp <= 0:
            self._die()
        return False

    def _open_potion_swap(self, pid: str, return_screen: str = "queue"):
        self.screen = "POTION_SWAP"
        self.stage = "decision"
        self.options = [RunOption("SKIP", payload=(pid, return_screen), potion_id=POTION_ID[pid] + 1)] + [
            RunOption("POTION", payload=(k, pid, return_screen), potion_id=POTION_ID[cur] + 1, nums=(k / 4.0, 0, 0, 0, 0, 0))
            for k, cur in enumerate(self.potions)
        ]

    def _drain_queue_or_map(self):
        if self.done:
            return
        if self.post_combat_queue:
            kind, arg = self.post_combat_queue.pop(0)
            if kind == "CARD_REWARD":
                self._open_card_reward(arg)
                return
            if kind == "POTION_SWAP":
                self._open_potion_swap(arg)
                return
            if kind == "DECK_PICK":
                if len(arg) >= 3:
                    mode, cost, en_spec = arg[0], arg[1], arg[2]
                else:
                    mode, cost, en_spec = arg[0], arg[1], None
                self._open_deck_pick(mode, cost=cost, return_screen="queue", enchant_spec=en_spec)
                return
        if self._after_boss_advance:
            self._after_boss_advance = False
            # Act transition heal: trunc(0.8 * missing HP) per A2 WearyTraveler
            self.hp = min(self.max_hp, self.hp + int((self.max_hp - self.hp) * HEAL_ANCIENT))
            self._start_act(self.act + 1)
            return
        self._open_map()

    def _shares_tags(self, enc_a: str | None, enc_b: str) -> bool:
        if not enc_a:
            return False
        if enc_a == enc_b:
            return True
        ta = ENCOUNTER_TAGS.get(enc_a)
        tb = ENCOUNTER_TAGS.get(enc_b)
        return bool(ta and tb and set(ta).intersection(tb))

    def _pick_encounter(self, kind: str) -> str:
        if kind == "hallway":
            if self.weak_left > 0:
                self.weak_left -= 1
                p = P.pool(self.act_name, "weak")
            else:
                p = P.pool(self.act_name, "regular")
            prev = self._last_hallway
        else:
            p = P.pool(self.act_name, kind)
            prev = self._last_elite if kind == "elite" else None

        fresh = [e for e in p if e not in self.used_encounters and not self._shares_tags(prev, e)]
        if not fresh:
            fresh = [e for e in p if e not in self.used_encounters]
        if not fresh:
            self.used_encounters -= set(p)
            fresh = [e for e in p if not self._shares_tags(prev, e)] or list(p)
        enc = self.rng.choice(fresh)
        self.used_encounters.add(enc)
        if kind == "hallway":
            self._last_hallway = enc
        elif kind == "elite":
            self._last_elite = enc
        return enc

    def make_probe_scenario(self, encounter: str, act: int = 2, floor: int = 42, hp_frac: float = 0.85, seed_tag: int = 0) -> dict:
        """Build a real sts2sim Boss-probe scenario from this run's exact deck, relics, potions, energy, and orbs."""
        rels = []
        for r in self.relics:
            if r == "WUPPY" and self.wuppy_max_hp > 0:
                rels.append({"id": "WUPPY", "props": {"CurrentHp": max(0, int(self.wuppy_hp)), "MaxHp": int(self.wuppy_max_hp)}})
            elif r in COMBAT_RELIC_PROPS and r in self.relic_props:
                pname, is_b = COMBAT_RELIC_PROPS[r]
                val = bool(self.relic_props[r]) if is_b else int(self.relic_props[r])
                rels.append({"id": r, "props": {pname: val}})
            else:
                rels.append(r)
        return {
            "name": f"probe_a{act}_f{floor}_{seed_tag}",
            "ascension": 10,
            "encounter": encounter,
            "character": self.character,
            "hp": max(1, int(round(hp_frac * self.max_hp))),
            "max_hp": int(self.max_hp),
            "max_energy": int(self.max_energy),
            "base_orb_slots": int(self.base_orb_slots),
            "max_potion_slots": int(self.max_potion_slots),
            "gold": int(self.gold),
            "seed": f"prb-{act}-{seed_tag}",
            "total_floor": int(floor),
            "act": int(act),
            "deck": [c.to_scenario() for c in self.deck[:80]],
            "relics": rels[:40],
            "potions": [{"id": p, "slot": i} for i, p in enumerate(self.potions)],
        }

    def _enter_combat(self, kind: str, encounter: str, event_rewards: str = "hallway", event_extra: list[dict] | None = None):
        self.combat_seed_ctr += 1
        # Boss pre-combat healing (Pantograph + Bath Robes; Pantograph fires on BOTH Act 3 bosses!)
        if kind == "boss":
            if "PANTOGRAPH" in self.relics:
                self.hp = min(self.max_hp, self.hp + 25)
            if "BATH_ROBES" in self.relics and self.relic_props.get("BATH_ROBES", 0) == 0:
                self.hp = self.max_hp
                self.relic_props["BATH_ROBES"] = 1

        rels = []
        for r in self.relics:
            if r == "WUPPY" and self.wuppy_max_hp > 0:
                rels.append({"id": "WUPPY", "props": {"CurrentHp": max(0, int(self.wuppy_hp)), "MaxHp": int(self.wuppy_max_hp)}})
            elif r in COMBAT_RELIC_PROPS and r in self.relic_props:
                pname, is_b = COMBAT_RELIC_PROPS[r]
                val = bool(self.relic_props[r]) if is_b else int(self.relic_props[r])
                rels.append({"id": r, "props": {pname: val}})
            else:
                rels.append(r)

        sc = {
            "name": f"mac_a{self.act}_f{self.floor}_{self.combat_seed_ctr}",
            "ascension": 10,
            "encounter": encounter,
            "character": self.character,
            "hp": max(1, int(self.hp)),
            "max_hp": int(self.max_hp),
            "max_energy": int(self.max_energy),
            "base_orb_slots": int(self.base_orb_slots),
            "max_potion_slots": int(self.max_potion_slots),
            "gold": int(self.gold),
            "seed": f"mac-{self.combat_seed_ctr}-{self.rng.randrange(1 << 30)}",
            "total_floor": int(self.floor),
            "act": int(self.act),
            "deck": [c.to_scenario() for c in self.deck[:80]],
            "relics": rels[:40],
            "potions": [{"id": p, "slot": i} for i, p in enumerate(self.potions)],
        }
        fur_coat_hit = (self.row, self.col) in self.fur_coat_nodes
        self.pending_combat = dict(
            kind=kind, encounter=encounter, scenario=sc, seed=self.rng.randrange(1 << 31),
            event_rewards=event_rewards, event_extra=event_extra, hp_start=self.hp, fur_coat=fur_coat_hit,
        )
        self.stage = "combat"

    def _roll_potion_reward(self, room_kind: str):
        if "SOZU" in self.relics:
            return
        if "WHITE_BEAST_STATUE" in self.relics:
            self._add_potion_or_queue(self._draw_potion())
            return
        p_chance = self.potion_chance + (POTION_ELITE if room_kind == "elite" else 0.0)
        if self.rng.random() < p_chance:
            self.potion_chance -= POTION_STEP
            self._add_potion_or_queue(self._draw_potion())
        else:
            self.potion_chance += POTION_STEP

    def apply_combat_result(self, won: bool, hp_end: int, pots_kept_mask: int, max_hp_delta: int = 0,
                            gold_delta: int = 0, pots_gained: int = 0, deck_gain: int = 0,
                            extra_rewards: int = 0, relic_end_vals: np.ndarray | None = None,
                            timed_out: bool = False, cards_lost: int = 0,
                            upgrades: int | None = None, growth: int | None = None, enchant_inc: int | None = None,
                            hunt: int | None = None, grimoire: int | None = None, dummy: int | None = None,
                            lava_lamp_clean: bool | None = None, pet_hp: int | None = None,
                            pots_end_ids: np.ndarray | None = None, lost_chunks: np.ndarray | None = None):
        """Apply realized or sampled combat outcome and advance to post-combat rewards / next act."""
        assert self.pending_combat is not None
        pc = self.pending_combat
        kind = pc["kind"]
        hp_start = pc["hp_start"]
        self.pending_combat = None
        self.combats_fought += 1

        if not won and not timed_out:
            self._die()
            return

        self.max_hp = max(1, self.max_hp + int(max_hp_delta))
        self.hp = max(1, min(self.max_hp, int(hp_end)))
        if lava_lamp_clean is not None:
            self.lava_lamp_clean = bool(lava_lamp_clean)
        else:
            self.lava_lamp_clean = ("LAVA_LAMP" in self.relics and self.hp >= hp_start)
        if pet_hp is not None and "WUPPY" in self.relics and self.wuppy_max_hp > 0:
            self.wuppy_hp = max(0, min(self.wuppy_max_hp, int(pet_hp)))
        if gold_delta >= 0:
            self._gain_gold(int(gold_delta))
        else:
            self.gold = max(0, self.gold + int(gold_delta))

        # Update potions: prefer exact combat-end potion IDs (lossless for Alchemize/Entropic Brew/Delicate Frond/Petrified Toad)
        if pots_end_ids is not None:
            pnames = NAMES["potion"]
            exact_pots = []
            for v in pots_end_ids:
                pid = int(round(float(v)))
                if 0 <= pid < len(pnames):
                    exact_pots.append(pnames[pid])
            self.potions = exact_pots[:self.max_potion_slots]
        else:
            kept = [p for i, p in enumerate(self.potions) if (int(pots_kept_mask) >> i) & 1]
            self.potions = kept
            for _ in range(max(0, int(pots_gained))):
                if len(self.potions) < self.max_potion_slots and "SOZU" not in self.relics:
                    p = self._draw_potion()
                    if p:
                        self.potions.append(p)

        # Update persistent setup-relic counters/flags
        if relic_end_vals is not None:
            for r_i, rname in enumerate(SETUP_RELIC_NAME):
                v = int(round(float(relic_end_vals[r_i])))
                if v >= 0 and rname in self.relics:
                    if rname == "LIZARD_TAIL" and self.relic_props.get("LIZARD_TAIL", 0) == 1:
                        continue  # Used Lizard Tail can never resurrect!
                    self.relic_props[rname] = v

        # Stolen/lost cards (Thieving Hopper escape): prefer exact deck index bitmask when available
        if lost_chunks is not None:
            lost_mask = 0
            for ci, ch in enumerate(lost_chunks):
                lost_mask |= (int(round(float(ch))) & 0xFFFFF) << (20 * ci)
            if lost_mask:
                for idx in range(min(len(self.deck), 80) - 1, -1, -1):
                    if (lost_mask >> idx) & 1:
                        self.deck.pop(idx)
        else:
            for _ in range(max(0, int(cards_lost))):
                rems = [i for i, c in enumerate(self.deck) if self._is_removable(c)]
                if rems:
                    self.deck.pop(self.rng.choice(rems))

        # Exact split: upgrades vs permanent growth (Scythe/GA/ShowOff) vs Goopy enchant_inc
        if upgrades is not None or growth is not None or enchant_inc is not None:
            if upgrades and upgrades > 0:
                self._upgrade_random_cards(int(upgrades))
            if growth and growth > 0:
                grow_cards = [c for c in self.deck if c.cid in PERSISTENT_CARD_GROWTH]
                if grow_cards:
                    grow_cards[0].growth += int(growth)
            if enchant_inc and enchant_inc > 0:
                goopy_cards = [c for c in self.deck if c.enchant == "GOOPY"]
                if goopy_cards:
                    goopy_cards[0].enchant_amt += int(enchant_inc)
        else:
            dg = max(0, int(deck_gain))
            if dg > 0:
                grow_cards = [c for c in self.deck if c.cid in PERSISTENT_CARD_GROWTH]
                if grow_cards:
                    grow_cards[0].growth += dg
                else:
                    self._upgrade_random_cards(min(dg, 2))

        # Forbidden Grimoire removals & Battleworn Dummy exact kill rewards (V1 potion, V2 2 upgrades, V3 relic)
        if grimoire and grimoire > 0:
            for _ in range(int(grimoire)):
                self.post_combat_queue.append(("DECK_PICK", ("remove", 0)))
        if dummy and dummy > 0:
            if dummy == 1:
                self._add_potion_or_queue(self._draw_potion())
            elif dummy == 2:
                self._upgrade_random_cards(2)
            elif dummy == 3:
                self._add_relic(self._draw_relic())

        # ---- Post-combat persistent relic & curse hooks ----
        # Countdown relics
        for rk in ("PUMPKIN_CANDLE", "EMBER_TEA", "BONE_TEA", "TEA_OF_DISCOURTESY"):
            if rk in self.relics and self.relic_props.get(rk, 0) > 0:
                self.relic_props[rk] = max(0, self.relic_props[rk] - 1)
        if "VENERABLE_TEA_SET" in self.relics:
            self.relic_props["VENERABLE_TEA_SET"] = 0
        if "FAKE_VENERABLE_TEA_SET" in self.relics:
            self.relic_props["FAKE_VENERABLE_TEA_SET"] = 0
        if "CHOSEN_CHEESE" in self.relics:
            self._gain_max_hp(1)
        if "PAELS_TOOTH" in self.relics and self.paels_tooth_cards:
            c = self.paels_tooth_cards.pop(self.rng.randrange(len(self.paels_tooth_cards)))
            if self._is_upgradable(c):
                c.upgrade += 1
            self.deck.append(c)
        if "TOY_BOX" in self.relics and self.wax_relics:
            tb = self.relic_props.get("TOY_BOX", 0) + 1
            self.relic_props["TOY_BOX"] = tb
            if tb % 3 == 0:
                melted = self.wax_relics.pop(0)
                if melted in self.relics:
                    self.relics.remove(melted)
        if "WONGOS_MYSTERY_TICKET" in self.relics:
            wt = self.relic_props.get("WONGOS_MYSTERY_TICKET", 0) + 1
            self.relic_props["WONGOS_MYSTERY_TICKET"] = wt
            if wt == 5:
                for _ in range(3):
                    self._add_relic(self._draw_relic())
        if kind == "hallway" and "FISHING_ROD" in self.relics:
            fr = self.relic_props.get("FISHING_ROD", 0) + 1
            self.relic_props["FISHING_ROD"] = fr
            if fr % 3 == 0:
                self._upgrade_random_cards(1)
        if kind == "elite" and won:
            if "WAR_HAMMER" in self.relics:
                self._upgrade_random_cards(4)
            if "SWORD_OF_STONE" in self.relics:
                es = self.relic_props.get("SWORD_OF_STONE", 0) + 1
                self.relic_props["SWORD_OF_STONE"] = es
                if es >= 5:
                    idx = self.relics.index("SWORD_OF_STONE")
                    self.relics[idx] = "SWORD_OF_JADE"
        # Guilty curse auto-removes after 5 combats!
        for c in list(self.deck):
            if c.cid == "GUILTY":
                c.guilty_combats += 1
                if c.guilty_combats >= 5:
                    self.deck.remove(c)

        # ---- Encounter Rewards (exact A10 rules!) ----
        if kind == "boss":
            if self.act == 2 and (self.boss_phase == 1 or self.single_boss):
                self.done = True
                self.won = True
                self.stage = "done"
                return
            if self.act == 2 and self.boss_phase == 0:
                # Real STS2 A10 Double Boss (verified 143/143 human replays): no gold/potion/card reward between Boss #1 and Boss #2.
                self.boss_phase = 1
                self._drain_queue_or_map()
                return
            # Act 0 or Act 1 Boss cleared!
            self._gain_gold(75)
            if "AMETHYST_AUBERGINE" in self.relics:
                self._gain_gold(15)
            if self.act == 0 and "LAVA_ROCK" in self.relics and self.relic_props.get("LAVA_ROCK", 0) == 0:
                self.relic_props["LAVA_ROCK"] = 1
                for _ in range(2):
                    self._add_relic(self._draw_relic())
            self._roll_potion_reward("boss")
            self.post_combat_queue.append(("CARD_REWARD", "boss"))
            self._after_boss_advance = True
            self._drain_queue_or_map()
            return

        # Event combat rewards (e.g. BattlewornDummy timeout = 0 reward; kill = V1/V2/V3; PunchOff; LanternKey; FakeMerchant)
        if kind == "event":
            if timed_out:
                self._drain_queue_or_map()
                return
            if pc.get("event_extra"):
                self._apply_event_effects(("event_extra", "", pc["event_extra"]))
            if pc.get("event_rewards") == "none":
                self._drain_queue_or_map()
                return
            reward_kind = "hallway"
        else:
            reward_kind = kind

        # Standard hallway / elite rewards
        lo, hi = GOLD_RANGE_A10[reward_kind]
        self._gain_gold(self.rng.randint(lo, hi))
        if "AMETHYST_AUBERGINE" in self.relics:
            self._gain_gold(15)
        if reward_kind == "elite":
            self._add_relic(self._draw_relic())
            if "BLACK_STAR" in self.relics:
                self._add_relic(self._draw_relic())
            if "WHITE_STAR" in self.relics:
                self.post_combat_queue.append(("CARD_REWARD", "boss"))
        elif reward_kind == "hallway" and "PRAYER_WHEEL" in self.relics:
            self.post_combat_queue.append(("CARD_REWARD", "hallway"))
        self._roll_potion_reward(reward_kind)
        self.post_combat_queue.append(("CARD_REWARD", reward_kind))
        extra_card_rewards = int(hunt) if hunt is not None else max(0, int(extra_rewards))
        for _ in range(extra_card_rewards):
            self.post_combat_queue.append(("CARD_REWARD", "hallway"))
        self._drain_queue_or_map()

    # ---- Step macro decision ----
    def step(self, action: int):
        assert self.stage == "decision" and not self.done
        action = int(action)
        if action < 0 or action >= len(self.options):
            action = 0
        opt = self.options[action]
        scr = self.screen

        if scr == "ANCIENT":
            self._add_relic(opt.payload)
            self._drain_queue_or_map()
        elif scr == "MAP":
            nr, nc, is_jump = opt.payload
            if is_jump:
                self.relic_props["WINGED_BOOTS"] = self.relic_props.get("WINGED_BOOTS", 0) + 1
            self.row, self.col = nr, nc
            self.floor += 1
            if "MAW_BANK" in self.relics and self.relic_props.get("MAW_BANK", 0) == 0:
                self._gain_gold(12)
            rt = self.map["rtype"][(nr, nc)]
            if rt == "?":
                if "PLANISPHERE" in self.relics:
                    self.hp = min(self.max_hp, self.hp + 5)
                # Dowsing quest progression
                has_dowsing = any(c.cid == "DOWSING" for c in self.deck)
                if has_dowsing:
                    self.dowsing_rooms += 1
                force_event = (
                    (self.golden_compass_act == self.act)
                    or (self.act == 2 and any(c.cid == "LANTERN_KEY" for c in self.deck) and "WarHistorianRepy" not in self.visited_events)
                )
                if force_event:
                    rt = "?"
                else:
                    # Blacklist M if Juzu or Dowsing >= 3; blacklist S if last_room == S OR all children are S
                    kids = self.map["edges"][nr][nc]
                    all_kids_shop = bool(kids) and all(self.map["rtype"].get((nr + 1, kc)) == "S" for kc in kids)
                    allow_m = ("JUZU_BRACELET" not in self.relics) and not (has_dowsing and self.dowsing_rooms >= 4)
                    allow_s = (self.last_room != "S") and (not all_kids_shop)
                    pm = self.unknown_odds["M"] if allow_m else 0.0
                    pt = self.unknown_odds["T"]
                    ps = self.unknown_odds["S"] if allow_s else 0.0
                    u = self.rng.random()
                    if u < pm:
                        rt = "M"
                        self.unknown_odds["M"] = 0.10
                        self.unknown_odds["T"] += 0.02
                        if allow_s:
                            self.unknown_odds["S"] += 0.03
                    elif u < pm + pt:
                        rt = "T"
                        self.unknown_odds["T"] = 0.02
                        if allow_m:
                            self.unknown_odds["M"] += 0.10
                        if allow_s:
                            self.unknown_odds["S"] += 0.03
                    elif u < pm + pt + ps:
                        rt = "S"
                        self.unknown_odds["S"] = 0.03
                        if allow_m:
                            self.unknown_odds["M"] += 0.10
                        self.unknown_odds["T"] += 0.02
                    else:
                        rt = "?"
                        if allow_m:
                            self.unknown_odds["M"] += 0.10
                        self.unknown_odds["T"] += 0.02
                        if allow_s:
                            self.unknown_odds["S"] += 0.03
                # Dowsing completes on 4th ? room -> transforms into ABUNDANCE!
                if has_dowsing and self.dowsing_rooms >= 4:
                    for c in self.deck:
                        if c.cid == "DOWSING":
                            c.cid = "ABUNDANCE"
                            break
            self.last_room = rt
            if rt == "M":
                self._enter_combat("hallway", self._pick_encounter("hallway"))
            elif rt == "E":
                self._enter_combat("elite", self._pick_encounter("elite"))
            elif rt == "R":
                self._open_rest(fresh_entry=True)
            elif rt == "S":
                self._open_shop()
            elif rt == "T":
                # SpoilsMap quest completion (+600g + remove SpoilsMap!)
                if self.spoils_act == self.act and any(c.cid == "SPOILS_MAP" for c in self.deck):
                    self._gain_gold(600)
                    for i, c in enumerate(self.deck):
                        if c.cid == "SPOILS_MAP":
                            self.deck.pop(i)
                            break
                    self.spoils_act = -1
                # Silver Crucible skips 1st Treasure chest!
                skip_chest = False
                if "SILVER_CRUCIBLE" in self.relics:
                    self.silver_crucible_chests += 1
                    if self.silver_crucible_chests == 1:
                        skip_chest = True
                if not skip_chest:
                    lo, hi = GOLD_RANGE_A10["treasure_raw"]
                    self._gain_gold(int(self.rng.randint(lo, hi) * POVERTY))
                    self._add_relic(self._draw_relic(shared_only=True))
                self._drain_queue_or_map()
            else:
                self._open_event()
        elif scr == "CARD_REWARD":
            if opt.kind == "REROLL":
                self._card_reward_rerolled = True
                self._open_card_reward(self._card_reward_src, is_reroll=True)
                return self
            if opt.kind == "SACRIFICE":
                pw = self.relic_props.get("PAELS_WING", 0) + 1
                self.relic_props["PAELS_WING"] = pw
                if pw % 2 == 0:
                    self._add_relic(self._draw_relic())
            elif opt.kind == "CARD":
                cid, up, en, ea = opt.payload
                self._add_card(cid, up, en, ea)
            self._drain_queue_or_map()
        elif scr == "REST":
            if opt.kind == "SKIP":
                self._drain_queue_or_map()
            elif opt.kind == "HEAL":
                self.hp = min(self.max_hp, self.hp + int(opt.payload))
                if "STONE_HUMIDIFIER" in self.relics:
                    self._gain_max_hp(5)
                if "DREAM_CATCHER" in self.relics:
                    self.post_combat_queue.append(("CARD_REWARD", "hallway"))
                if "TINY_MAILBOX" in self.relics:
                    for _ in range(2):
                        self._add_potion_or_queue(self._draw_potion())
                self._finish_rest_option("HEAL")
            elif opt.kind == "UPGRADE":
                if opt.payload == "SMITH":
                    self._open_deck_pick("upgrade", cost=0, return_screen="rest_smith")
                else:
                    self.deck[int(opt.payload)].upgrade += 1
                    self._finish_rest_option("SMITH")
            elif opt.kind == "REST_SPECIAL":
                tag = opt.payload
                if tag == "DIG":
                    self._add_relic(self._draw_relic())
                    self._finish_rest_option("DIG")
                elif tag == "LIFT":
                    self.relic_props["GIRYA"] = self.relic_props.get("GIRYA", 0) + 1
                    self._finish_rest_option("LIFT")
                elif tag == "KINDLE":
                    self.relic_props["PUMPKIN_CANDLE"] = self.relic_props.get("PUMPKIN_CANDLE", 0) + 5
                    self._finish_rest_option("KINDLE")
                elif tag == "CLONE":
                    for c in list(self.deck):
                        if c.enchant == "CLONE":
                            self.deck.append(DeckCard(c.cid, c.upgrade, c.enchant, c.enchant_amt, c.growth))
                    self._finish_rest_option("CLONE")
                elif tag == "HATCH":
                    self._add_relic("BYRDPIP")
                    self._finish_rest_option("HATCH")
                elif tag == "EVOLVE":
                    if "BYRDPIP" in self.relics:
                        self.relics[self.relics.index("BYRDPIP")] = "BYRDINE"
                    for c in self.deck:
                        if c.cid == "BYRD_SWOOP":
                            c.cid = "GOD_BYRD"
                    self._finish_rest_option("EVOLVE")
                elif tag == "RESTORE":
                    self.wuppy_hp = self.wuppy_max_hp
                    self._finish_rest_option("RESTORE")
                elif tag == "COOK":
                    self._gain_max_hp(5)
                    self.post_combat_queue.insert(0, ("DECK_PICK", ("remove", 0)))
                    self._open_deck_pick("remove", cost=0, return_screen="rest")
        elif scr == "SHOP":
            if opt.kind == "SKIP":
                self._drain_queue_or_map()
            elif opt.kind == "REMOVE":
                _, rem_cost = opt.payload
                self._open_deck_pick("remove", cost=rem_cost, return_screen="shop")
            else:
                _, idx, eid, cost = opt.payload
                self.gold -= cost
                if cost > 0 and "MAW_BANK" in self.relics:
                    self.relic_props["MAW_BANK"] = 1
                kind, _eid, _bpr, meta = self._shop_items.pop(idx)
                # Courier refills cards, relics, and potions!
                if "THE_COURIER" in self.relics:
                    if kind == "CARD":
                        mode_c, ct = meta
                        rep = self._make_shop_card(ct, mode_c == "colorless", self._shop_seen_cards, sale=False)
                        if rep:
                            self._shop_items.insert(idx, (rep[0], rep[1], rep[2], meta))
                    elif kind == "RELIC":
                        nr = self._draw_relic(None, from_back=True, shop_filter=True)
                        if nr:
                            rar = RELIC_RARITY_OF.get(nr, "Common")
                            pr = int(round(RELIC_PRICE.get(rar, 200) * self.rng.uniform(0.85, 1.15)))
                            self._shop_items.insert(idx, ("RELIC", nr, pr, None))
                    elif kind == "POTION":
                        np_id = self._draw_potion()
                        if np_id:
                            rar = POTION_RARITY_OF.get(np_id, "Common")
                            pr = int(round(POTION_PRICE.get(rar, 75) * self.rng.uniform(0.95, 1.05)))
                            self._shop_items.insert(idx, ("POTION", np_id, pr, None))
                if kind == "CARD":
                    self._add_card(eid, 0)
                elif kind == "RELIC":
                    self._add_relic(eid)
                elif kind == "POTION":
                    if len(self.potions) < self.max_potion_slots:
                        self.potions.append(eid)
                    else:
                        self._open_potion_swap(eid, return_screen="shop")
                        return self
                if self.stage == "decision" and not self.post_combat_queue:
                    self._refresh_shop_options()
                elif self.stage == "decision":
                    self._drain_queue_or_map()
        elif scr == "DECK_PICK":
            if len(opt.payload) >= 5:
                mode, idx, cost, ret, en_spec = opt.payload
            else:
                mode, idx, cost, ret = opt.payload
                en_spec = None
            if idx >= 0 and idx < len(self.deck):
                if cost > 0:
                    self.gold = max(0, self.gold - cost)
                    if "MAW_BANK" in self.relics:
                        self.relic_props["MAW_BANK"] = 1
                if mode == "remove":
                    self.deck.pop(idx)
                    if ret == "shop":
                        self.removals += 1
                        self._shop_removed = True
                elif mode == "upgrade":
                    self.deck[idx].upgrade += 1
                elif mode == "enchant" and en_spec is not None:
                    en_nm, en_amt, _ = en_spec
                    if en_nm in ENCH_ID:
                        self.deck[idx].enchant = en_nm
                        self.deck[idx].enchant_amt = en_amt
                elif mode == "transform":
                    self._transform_card_at(idx, upgrade=False)
                elif mode == "transform_upgrade":
                    self._transform_card_at(idx, upgrade=True)
                elif mode == "duplicate":
                    c = self.deck[idx]
                    self._add_card(c.cid, c.upgrade, c.enchant, c.enchant_amt)
                elif mode == "to_maul":
                    self._transform_card_at(idx, fixed_cid="MAUL")
            if ret == "shop":
                self._refresh_shop_options()
            elif ret == "rest":
                self._finish_rest_option("COOK")
            elif ret == "rest_smith":
                self._finish_rest_option("SMITH")
            else:
                self._drain_queue_or_map()
        elif scr == "EVENT":
            opened_sub = self._apply_event_effects(opt.payload)
            if not opened_sub and self.stage == "decision":
                self._drain_queue_or_map()
        elif scr == "POTION_SWAP":
            ret = "queue"
            if opt.kind == "POTION":
                if len(opt.payload) >= 3:
                    slot, pid, ret = opt.payload
                else:
                    slot, pid = opt.payload
                self.potions[slot] = pid
            elif isinstance(opt.payload, tuple) and len(opt.payload) >= 2:
                ret = opt.payload[1]
            if ret == "shop":
                self._refresh_shop_options()
            else:
                self._drain_queue_or_map()
        return self


# ---- Pluggable Combat Backends ----

class HeuristicBackend:
    """Zero-dependency fast mock combat resolver for unit tests & throughput benchmarks."""

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list=None, rng: np.random.Generator | None = None):
        rng = rng or np.random.default_rng(0)
        for env in envs:
            pc = env.pending_combat
            kind = pc["kind"]
            if pc.get("fur_coat"):
                env.apply_combat_result(won=True, hp_end=env.hp, pots_kept_mask=(1 << len(env.potions)) - 1)
                continue
            p_win = 0.92 if kind == "hallway" else (0.80 if kind == "elite" else 0.72)
            won = bool(rng.random() < p_win)
            dmg = int(rng.integers(2, 16 if kind == "hallway" else 28))
            hp_end = max(1, env.hp - dmg) if won else 0
            mask = (1 << len(env.potions)) - 1
            if won and env.potions and rng.random() < 0.25:
                mask &= ~(1 << int(rng.integers(0, len(env.potions))))
            env.apply_combat_result(won=won, hp_end=hp_end, pots_kept_mask=mask)


class PredictorBackend:
    """Fast GPU Dyna surrogate backend: 1 batched forward pass of Stage 4/5 net per combat (~1,000+ runs/s)."""

    def __init__(self, net, device=None, shuffles: int = 2, batch: int = 2048, compile_net: bool = True, res_net=None):
        import torch
        from model import DEV, EntityTransformer
        self.net = net.eval()
        self.res_net = res_net.eval() if res_net is not None else None
        self.device = device or DEV
        self.shuffles = shuffles
        self.batch = batch
        self.is_eg = isinstance(net, EntityTransformer) and net.entity_goals
        # Precompute CPU obs offsets for zero-sync bucketed (E, L) shape inference
        C = self.net.C
        SEC = self.net.SEC
        self._enemy_off = SEC["enemies"][0]
        self._enemy_stride = C["ENEMY_F"]
        self._enemy_max = C["OBS_MAX_ENEMIES"]
        self._pile_slices = [(SEC[nm][0], SEC[nm][0] + SEC[nm][1]) for nm in ("draw", "discard", "exhaust")]
        self._compile_eg = bool(compile_net and self.device.type == "cuda" and self.is_eg)
        self._static_buckets = (128, 256, 512)
        self._eg_fns: dict[tuple[int, int, int], Any] = {}
        if self._compile_eg:
            torch.backends.cuda.matmul.allow_tf32 = True
            torch.backends.cudnn.allow_tf32 = True

    def _get_eg_fn(self, B_st: int, E: int, L: int):
        import torch
        fn = self._eg_fns.get((B_st, E, L))
        if fn is None:
            def _eg_call(ob, hp_k, gw, pk, rg, _E=E, _L=L):
                return self.net.heads_out_goals(
                    ob,
                    goals={"hp_knots": hp_k, "global_w": gw, "pot_keep": pk, "relic_goals": rg},
                    E=_E, L=_L, has_dec=False,
                )
            fn = torch.compile(_eg_call, dynamic=False)
            self._eg_fns[(B_st, E, L)] = fn
        return fn

    def _bucket_shapes(self, obs_np: np.ndarray) -> tuple[int, int]:
        occ = (obs_np[:, self._enemy_off:self._enemy_off + self._enemy_max * self._enemy_stride:self._enemy_stride] > 0.5).any(0)
        raw_E = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
        E = 4 if raw_E <= 4 else (8 if raw_E <= 8 else self._enemy_max)
        raw_L = 1
        for a, b in self._pile_slices:
            pv = obs_np[:, a:b:2]
            nz = (pv > 0.5).any(0)
            if nz.any():
                raw_L = max(raw_L, int(np.flatnonzero(nz)[-1]) + 1)
        L = 32 if raw_L <= 32 else 64
        return E, L

    @staticmethod
    def _stochastic_int(x: float, rng: np.random.Generator) -> int:
        if x <= 0.0:
            return 0
        lo = int(math.floor(x))
        return lo + (1 if rng.random() < (x - lo) else 0)

    def predict_raw(self, scens: list[dict], sub_goals: dict[str, np.ndarray] | None = None,
                    rng: np.random.Generator | None = None, fixed_seed: int | None = None,
                    shuffles_override: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """Run batched GPU predictor forward pass on combat scenarios and return averaged `(P, PK, SR, R)` arrays."""
        import torch
        rng = rng or np.random.default_rng(0)
        sh = self.shuffles if shuffles_override is None else int(shuffles_override)
        starts = sts2.FightStarts(scens)
        n = len(scens)
        seed0 = int(fixed_seed) if fixed_seed is not None else int(rng.integers(0, 1 << 30))
        M = sh * n
        buf = getattr(self, "_obs_buf", None)
        if buf is None or buf.shape[0] < M:
            buf = np.empty((max(M, 1024), sts2.OBS_SIZE), np.float32)
            self._obs_buf = buf
        obs = buf[:M]
        if hasattr(starts, "observe_shuffles_into"):
            starts.observe_shuffles_into([seed0 + s * 997 for s in range(sh)], obs)
        else:
            for s in range(sh):
                obs[s * n:(s + 1) * n] = starts.observe(seed0 + s * 997)[0]

        P_out = np.empty((M, H.NC), np.float32)
        PK_out = np.ones((M, MAX_POTIONS), np.float32)
        SR_out = np.zeros((M, len(SETUP_RELICS)), np.float32)
        R_out = np.zeros((M, H.N_GLOBAL_W), np.float32)

        goals_tiled = None
        if self.is_eg:
            if sub_goals is not None:
                goals_tiled = {k: np.concatenate([v] * sh, axis=0) for k, v in sub_goals.items()}
            else:
                goals_tiled = {
                    "hp_knots": np.broadcast_to(H.DEFAULT_HP_KNOTS, (M, H.HP_KNOTS)).copy(),
                    "global_w": np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (M, H.N_GLOBAL_W)).copy(),
                    "pot_keep": np.full((M, MAX_POTIONS), 0.06, np.float32),
                    "relic_goals": np.zeros((M, len(SETUP_RELICS), 2), np.float32),
                }

        with torch.no_grad():
            use_amp = (self.device.type == "cuda")
            step_b = self._static_buckets[-1] if self._compile_eg else self.batch
            for b in range(0, M, step_b):
                take = min(step_b, M - b)
                obs_b = obs[b:b + take]
                E_b, L_b = self._bucket_shapes(obs_b)
                b_st = next((x for x in self._static_buckets if x >= take), step_b) if self._compile_eg else take
                if self._compile_eg and take < b_st:
                    pad = b_st - take
                    obs_in = np.concatenate([obs_b, np.repeat(obs_b[:1], pad, axis=0)], axis=0)
                else:
                    obs_in = obs_b
                ob = torch.from_numpy(obs_in).to(self.device, non_blocking=True)
                with torch.autocast(self.device.type, dtype=torch.bfloat16, enabled=use_amp):
                    if self.is_eg:
                        gb = {}
                        for k, v in goals_tiled.items():
                            vb = v[b:b + take]
                            if self._compile_eg and take < b_st:
                                vb = np.concatenate([vb, np.repeat(vb[:1], b_st - take, axis=0)], axis=0)
                            gb[k] = torch.from_numpy(vb).to(self.device, non_blocking=True)
                        if self._compile_eg:
                            ol, rn, pkl, srl, _, _ = self._get_eg_fn(b_st, E_b, L_b)(ob, gb["hp_knots"], gb["global_w"], gb["pot_keep"], gb["relic_goals"])
                            ol, rn, pkl, srl = ol[:take], rn[:take], pkl[:take], srl[:take]
                        else:
                            ol, rn, pkl, srl, _, _ = self.net.heads_out_goals(ob, gb, E=E_b, L=L_b, has_dec=False)
                        P_out[b:b + take] = torch.softmax(ol.float(), 1).cpu().numpy()
                        PK_out[b:b + take] = torch.sigmoid(pkl.float()).cpu().numpy()
                        SR_out[b:b + take] = torch.sigmoid(srl.float()).cpu().numpy()
                        R_out[b:b + take] = (rn.float().cpu().numpy() * H.GLOBAL_SCALE[None, :])
                    else:
                        ol = self.net.heads_out(ob, E=E_b, L=L_b, has_dec=False)
                        P_out[b:b + take] = torch.softmax(ol.float(), 1).cpu().numpy()

        P_avg = P_out.reshape(sh, n, H.NC).mean(0)
        PK_avg = PK_out.reshape(sh, n, MAX_POTIONS).mean(0)
        SR_avg = SR_out.reshape(sh, n, len(SETUP_RELICS)).mean(0)
        R_avg = R_out.reshape(sh, n, H.N_GLOBAL_W).mean(0)
        if self.res_net is not None:
            from .pred_lite import encode_scenarios_lite
            enc_l = encode_scenarios_lite(scens)
            use_amp = (self.device.type == "cuda")
            P_res = np.empty((n, H.NC), np.float32)
            with torch.no_grad():
                for s0 in range(0, n, self.batch):
                    s1 = min(s0 + self.batch, n)
                    bt = {k: torch.from_numpy(v[s0:s1]).to(self.device, non_blocking=True) for k, v in enc_l.items()}
                    gt = ({k: torch.from_numpy(v[s0:s1]).to(self.device, non_blocking=True) for k, v in sub_goals.items()} if sub_goals is not None else None)
                    bp = torch.from_numpy(P_avg[s0:s1]).to(self.device, non_blocking=True)
                    with torch.autocast(self.device.type, dtype=torch.bfloat16, enabled=use_amp):
                        ol_r, _, _, _ = self.res_net(bt, goals=gt, base_P=bp)
                    P_res[s0:s1] = torch.softmax(ol_r.float(), 1).cpu().numpy()
            P_avg = P_res
        return P_avg, PK_avg, SR_avg, R_avg

    @classmethod
    def apply_predicted_one(cls, env: MacroRunEnv, probs: np.ndarray, pk_row: np.ndarray, sr_row: np.ndarray,
                            r_row: np.ndarray, is_eg: bool, rel_tgt_row: np.ndarray | None, rng: np.random.Generator):
        probs = probs / max(float(probs.sum()), 1e-8)
        c_cls = int(rng.choice(H.NC, p=probs))
        if c_cls == 0:
            env.apply_combat_result(won=False, hp_end=0, pots_kept_mask=0)
            return
        bin_hp = float(H.CENTERS0[c_cls])
        if env.max_hp > 150 and c_cls == H.NC - 1:
            hp_end = env.hp
        else:
            hp_end = max(1, min(env.max_hp, int(round(bin_hp))))
        kept_mask = 0
        for k in range(len(env.potions)):
            if rng.random() < pk_row[k]:
                kept_mask |= (1 << k)
        rel_vals = np.full(len(SETUP_RELICS), -1.0, np.float32)
        for r_i, (rid, per) in enumerate(SETUP_RELICS):
            rname = NAMES["relic"][rid]
            if rname not in env.relics:
                continue
            if rname == "LIZARD_TAIL":
                if env.relic_props.get("LIZARD_TAIL", 0) == 1:
                    rel_vals[r_i] = 1.0
                else:
                    p_burn = (1.0 - float(sr_row[r_i])) * (1.0 if hp_end <= max(15, int(0.6 * env.max_hp)) else 0.0)
                    rel_vals[r_i] = 1.0 if (rng.random() < p_burn) else 0.0
            else:
                tgt = int(round(float(rel_tgt_row[r_i]))) if (rel_tgt_row is not None) else (per - 1 if per > 1 else 0)
                if rng.random() < sr_row[r_i]:
                    rel_vals[r_i] = float(tgt)
                else:
                    non_tgt = [v for v in range(max(per, 1)) if v != tgt]
                    rel_vals[r_i] = float(non_tgt[int(rng.integers(0, len(non_tgt)))]) if non_tgt else float(tgt)
        if is_eg:
            pots_g = cls._stochastic_int(float(r_row[0]), rng)
            mhp_d = int(round(float(r_row[1])))
            gold_d = int(round(float(r_row[2])))
            c_lost = cls._stochastic_int(float(r_row[3]), rng)
            deck_g = cls._stochastic_int(float(r_row[4]), rng)
            extra_r = cls._stochastic_int(float(r_row[5]), rng)
        else:
            pots_g = mhp_d = gold_d = c_lost = deck_g = extra_r = 0
        env.apply_combat_result(
            won=True, hp_end=hp_end, pots_kept_mask=kept_mask,
            max_hp_delta=mhp_d, gold_delta=gold_d, pots_gained=pots_g,
            deck_gain=deck_g, extra_rewards=extra_r, relic_end_vals=rel_vals, cards_lost=c_lost,
        )

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list: dict[str, np.ndarray] | None = None, rng: np.random.Generator | None = None):
        if not envs:
            return
        rng = rng or np.random.default_rng(0)
        # Fur Coat nodes: all enemies start at 1 HP -> instant clean win!
        active_idx = []
        for i, e in enumerate(envs):
            if e.pending_combat.get("fur_coat"):
                e.apply_combat_result(won=True, hp_end=e.hp, pots_kept_mask=(1 << len(e.potions)) - 1)
            else:
                active_idx.append(i)
        if not active_idx:
            return
        sub_envs = [envs[i] for i in active_idx]
        sub_goals = ({k: v[active_idx] for k, v in goals_list.items()} if goals_list is not None else None)
        scens = [e.pending_combat["scenario"] for e in sub_envs]
        P_avg, PK_avg, SR_avg, R_avg = self.predict_raw(scens, sub_goals=sub_goals, rng=rng)
        for i, env in enumerate(sub_envs):
            rt = sub_goals["relic_goals"][i, :, 0] if sub_goals is not None else None
            self.apply_predicted_one(env, P_avg[i], PK_avg[i], SR_avg[i], R_avg[i], self.is_eg, rt, rng)


class RealCombatBackend:
    """Exact sts2sim combat backend for true A10 run evaluation & Dyna outer-loop trajectory collection."""

    def __init__(self, net, device=None, use_search: bool = False, M: int = 3, K: int = 8, cover: bool = False,
                 exact_turn: bool = False, batch: int = 256, record: bool = False,
                 adaptive_search: bool = False, deep_K: int = 32, futures: int = 0,
                 roll_net=None, conf_skip: float = 1.0, pred_net=None, record_exit: bool = False, sh: bool = False,
                 boss_search: bool = False, boss_K: int = 4, boss_M: int = 3, boss_futures: int = 0,
                 boss_conf_skip: float = 0.85, boss_min_act: int = 1, boss_cover: bool = False, boss_exact: bool = False,
                 all_search: bool = False, hall_M: int = 2, hall_K: int = 4, hall_conf_skip: float = 0.80):
        from model import DEV, EntityTransformer
        self.net = net.eval()
        self.roll_net = roll_net.eval() if roll_net is not None else None
        self.device = device or DEV
        self.use_search = use_search
        self.M, self.K, self.cover, self.exact_turn = M, K, cover, exact_turn
        self.adaptive_search = bool(adaptive_search)
        self.deep_K = int(deep_K)
        self.futures = int(futures)
        self.conf_skip = float(conf_skip)
        self.sh = bool(sh)
        self.boss_search = bool(boss_search)
        self.boss_K = int(boss_K)
        self.boss_M = int(boss_M)
        self.boss_futures = int(boss_futures)
        self.boss_conf_skip = float(boss_conf_skip)
        self.boss_min_act = int(boss_min_act)
        self.boss_cover = bool(boss_cover)
        self.boss_exact = bool(boss_exact)
        self.all_search = bool(all_search)
        self.hall_M = int(hall_M)
        self.hall_K = int(hall_K)
        self.hall_conf_skip = float(hall_conf_skip)
        self._boss_pending: list[tuple[int, Any, dict[str, np.ndarray] | None, int]] = []
        self._hall_pending: list[tuple[int, Any, dict[str, np.ndarray] | None, int]] = []
        self.pred_backend = PredictorBackend(pred_net, device=self.device, shuffles=1) if pred_net is not None else None
        self.batch = batch
        self.record = record
        self.record_exit = bool(record_exit)
        self.is_eg = isinstance(net, EntityTransformer) and net.entity_goals
        C = self.net.C
        SEC = self.net.SEC
        self._enemy_off = SEC["enemies"][0]
        self._enemy_stride = C["ENEMY_F"]
        self._enemy_max = C["OBS_MAX_ENEMIES"]
        self._pile_slices = [(SEC[nm][0], SEC[nm][0] + SEC[nm][1]) for nm in ("draw", "discard", "exhaust")]
        self._dec_col = SEC["decision"][0]
        self.recorded_scenarios: list[dict] = []
        self.exit_scen: list[dict] = []
        self.exit_F = dict(scen=[], seed=[], cls=[], off=[0], acts=[])
        self.exit_D = dict(fight=[], step=[], opts=[], q=[])
        self._fs_cache: dict[tuple, Any] = {}
        self._pol_graphs: dict[tuple[int, int, int, int], Any] = {}
        self._pol_buckets = (16, 64, 128, 256, 512, 1024)
        self._gpool = None
        self._pin_o = None
        self._pin_m = None
        self._pin_idx = None
        self._pin_rows = None
        self._pin_rw = None
        self._step_pool = None
        self._sq = None
        self._sq_metas = None
        self._stream_g = None
        self._stream_n = 0
        self._stream_rr = 0

    def _get_fs(self, no_w: bool, M: int, K: int, cover: bool, exact_turn: bool, futures: int | None = None, conf_skip: float | None = None, groups: int = 2, record: bool = False, sh: bool | None = None):
        from fastsearch import FastSearch
        fut = self.futures if futures is None else int(futures)
        cs = self.conf_skip if conf_skip is None else float(conf_skip)
        use_sh = self.sh if sh is None else bool(sh)
        grp = max(1, int(groups))
        key = (no_w, M, K, cover, exact_turn, fut, round(cs, 4), bool(record), use_sh, grp)
        fs = self._fs_cache.get(key)
        if fs is None:
            fs = FastSearch(
                self.net, roll_net=self.roll_net, M=M, K=K, cover=cover, exact_turn=exact_turn, futures=fut, hp_cap=True,
                roots=512, groups=grp, amp=(self.device.type == "cuda"), conf_skip=cs, record=bool(record), sh=use_sh,
                pot_cost=(0.06 if no_w else 0.0), stolen_cost=(0.1 if no_w else 0.0),
                gold_cost=(0.0005 if no_w else 0.0), maxhp_cost=(0.008 if no_w else 0.0),
            )
            self._fs_cache[key] = fs
        return fs

    def _obs_caps(self, obs_np: np.ndarray) -> tuple[int, int, bool]:
        occ = (obs_np[:, self._enemy_off:self._enemy_off + self._enemy_max * self._enemy_stride:self._enemy_stride] > 0.5).any(0)
        raw_E = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
        E = 4 if raw_E <= 4 else (8 if raw_E <= 8 else self._enemy_max)
        raw_L = 1
        for a, b in self._pile_slices:
            nz = (obs_np[:, a:b:2] > 0.5).any(0)
            if nz.any():
                raw_L = max(raw_L, int(np.flatnonzero(nz)[-1]) + 1)
        L = 32 if raw_L <= 32 else 64
        has_dec = bool((obs_np[:, self._dec_col] > 0.5).any())
        return E, L, has_dec

    @staticmethod
    def _default_room_goals_meta(room_meta: list[tuple[str, int, int]]) -> dict[str, np.ndarray]:
        n = len(room_meta)
        hp_k = np.broadcast_to(H.DEFAULT_HP_KNOTS, (n, H.HP_KNOTS)).copy()
        gw = np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (n, H.N_GLOBAL_W)).copy()
        pk = np.full((n, MAX_POTIONS), 0.25, np.float32)
        rg = np.zeros((n, len(SETUP_RELICS), 2), np.float32)
        for i, (kind, act, boss_phase) in enumerate(room_meta):
            if kind == "boss" and act == 2 and boss_phase >= 1:
                hp_k[i] = (0.01 * H.HP_KNOT_X).astype(np.float32)
                gw[i] = 0.0
                pk[i] = 0.0
            elif kind == "boss":
                pk[i] = 0.06
            elif kind == "elite":
                pk[i] = 0.12
        return dict(hp_knots=hp_k, global_w=gw, pot_keep=pk, relic_goals=rg)

    @staticmethod
    def _default_room_goals(sub_envs: list[MacroRunEnv]) -> dict[str, np.ndarray]:
        return RealCombatBackend._default_room_goals_meta(
            [(e.pending_combat["kind"], e.act, e.boss_phase) for e in sub_envs]
        )

    def _ensure_pinned(self, obs_dim: int, mask_dim: int):
        import torch
        if self._pin_o is None:
            cap = self._pol_buckets[-1]
            self._pin_o = torch.empty((cap, obs_dim), dtype=torch.float32, pin_memory=True)
            self._pin_m = torch.empty((cap, mask_dim), dtype=torch.uint8, pin_memory=True)
            self._pin_idx = torch.empty((cap,), dtype=torch.int64, pin_memory=True)
            self._pin_rows = torch.zeros((16,), dtype=torch.int64, pin_memory=True)
            self._pin_rw = torch.zeros((16,), dtype=torch.float32, pin_memory=True)
            self._gpool = torch.cuda.graph_pool_handle()
        return self._pin_o, self._pin_m, self._pin_idx

    def _policy_argmax(self, obs: np.ndarray, mask: np.ndarray, g_t: dict[str, Any] | None,
                       idx: np.ndarray, goal_idx: np.ndarray | None = None) -> np.ndarray:
        """Fast batched greedy combat policy with pinned DMA staging & sparse-decision CUDA graphs."""
        import torch
        take = len(idx)
        g_idx = idx if goal_idx is None else goal_idx
        use_amp = (self.device.type == "cuda")
        cap = self._pol_buckets[-1]
        if use_amp and take <= cap:
            pin_o, pin_m, pin_idx = self._ensure_pinned(obs.shape[1], mask.shape[1])
            obs_b = pin_o.numpy()[:take]
            mask_b = pin_m.numpy()[:take]
            if take == len(obs):
                np.copyto(obs_b, obs)
                np.copyto(mask_b, mask)
            else:
                np.take(obs, idx, axis=0, out=obs_b)
                np.take(mask, idx, axis=0, out=mask_b)
            pin_idx.numpy()[:take] = g_idx
            E_b, L_b, dec_b = self._obs_caps(obs_b)
            if self.is_eg and g_t is not None:
                dec_rows = np.flatnonzero(obs_b[:, self._dec_col] > 0.5) if dec_b else None
                n_dec = len(dec_rows) if dec_rows is not None else 0
                dec_mode = 0 if n_dec == 0 else (16 if n_dec <= 16 else -1)
                b_st = next(b for b in self._pol_buckets if b >= take)
                gkey = (b_st, E_b, L_b, dec_mode)
                entry = self._pol_graphs.get(gkey)
                if entry is None:
                    st_o = torch.zeros((b_st, obs.shape[1]), dtype=torch.float32, device=self.device)
                    st_m = torch.ones((b_st, mask.shape[1]), dtype=torch.uint8, device=self.device)
                    st_g = {k: torch.zeros((b_st,) + v.shape[1:], dtype=v.dtype, device=self.device) for k, v in g_t.items()}
                    st_rows = torch.zeros((16,), dtype=torch.int64, device=self.device) if dec_mode == 16 else None
                    st_rw = torch.zeros((16,), dtype=torch.float32, device=self.device) if dec_mode == 16 else None
                    kw = dict(value=False, goals=st_g, E=E_b, L=L_b)
                    if dec_mode == 16:
                        kw["rows"] = st_rows
                        kw["rows_w"] = st_rw
                    else:
                        kw["has_dec"] = (dec_mode < 0)
                    s = torch.cuda.Stream()
                    s.wait_stream(torch.cuda.current_stream())
                    with torch.cuda.stream(s), torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                        for _ in range(3):
                            self.net(st_o, st_m, **kw)[0].argmax(1).to(torch.int32)
                    torch.cuda.current_stream().wait_stream(s)
                    cg = torch.cuda.CUDAGraph()
                    with torch.cuda.graph(cg, pool=self._gpool), torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                        st_out = self.net(st_o, st_m, **kw)[0].argmax(1).to(torch.int32)
                    entry = (cg, st_o, st_m, st_g, st_rows, st_rw, st_out)
                    self._pol_graphs[gkey] = entry
                cg, st_o, st_m, st_g, st_rows, st_rw, st_out = entry
                st_o[:take].copy_(pin_o[:take], non_blocking=True)
                st_m[:take].copy_(pin_m[:take], non_blocking=True)
                idx_t = pin_idx[:take].to(self.device, non_blocking=True)
                for k, v in g_t.items():
                    st_g[k][:take].copy_(v[idx_t], non_blocking=True)
                if dec_mode == 16:
                    rn = self._pin_rows.numpy()
                    rwn = self._pin_rw.numpy()
                    rn.fill(0)
                    rwn.fill(0.0)
                    rn[:n_dec] = dec_rows
                    rwn[:n_dec] = 1.0
                    st_rows.copy_(self._pin_rows, non_blocking=True)
                    st_rw.copy_(self._pin_rw, non_blocking=True)
                cg.replay()
                return st_out[:take].cpu().numpy()
            ot = pin_o[:take].to(self.device, non_blocking=True)
            mt = pin_m[:take].to(self.device, non_blocking=True)
            idx_t = pin_idx[:take].to(self.device, non_blocking=True)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                if self.is_eg and g_t is not None:
                    gb = {k: v[idx_t] for k, v in g_t.items()}
                    lg = self.net(ot, mt, value=False, goals=gb, E=E_b, L=L_b, has_dec=dec_b)[0]
                else:
                    lg = self.net(ot, mt, value=False, E=E_b, L=L_b, has_dec=dec_b)[0]
            return lg.argmax(1).cpu().numpy().astype(np.int32)
        obs_b = obs[idx]
        mask_b = mask[idx]
        E_b, L_b, dec_b = self._obs_caps(obs_b)
        ot = torch.from_numpy(obs_b).to(self.device, non_blocking=True)
        mt = torch.from_numpy(mask_b).to(self.device, non_blocking=True)
        with torch.autocast(self.device.type, dtype=torch.bfloat16, enabled=use_amp):
            if self.is_eg and g_t is not None:
                gb = {k: v[g_idx] for k, v in g_t.items()}
                lg = self.net(ot, mt, value=False, goals=gb, E=E_b, L=L_b, has_dec=dec_b)[0]
            else:
                lg = self.net(ot, mt, value=False, E=E_b, L=L_b, has_dec=dec_b)[0]
        return lg.argmax(1).cpu().numpy().astype(np.int32)

    def _compute_acts_q(self, obs: np.ndarray, mask: np.ndarray, slot_job: np.ndarray, g_t: dict[str, Any] | None) -> np.ndarray:
        n = len(slot_job)
        acts = np.full(n, -1, np.int32)
        active = np.flatnonzero(slot_job >= 0)
        if len(active) == 0:
            return acts
        jobs = slot_job[active].astype(np.int64)
        for b in range(0, len(active), self.batch):
            ix = active[b:b + self.batch]
            jx = jobs[b:b + self.batch]
            acts[ix] = self._policy_argmax(obs, mask, g_t, ix, goal_idx=jx)
        return acts

    def _ensure_sq(self):
        if self._sq is None:
            pin = (self.device.type == "cuda")
            self._sq = [
                sts2.StreamingCombatQueue(n_slots=256, max_steps=600, turn_cap=H.TURN_CAP, pin_cuda=pin),
                sts2.StreamingCombatQueue(n_slots=256, max_steps=600, turn_cap=H.TURN_CAP, pin_cuda=pin),
            ]
            self._sq_metas = [(0, 0, 1, 1, 0), (0, 0, 1, 1, 0)]
        return self._sq

    def _policy_argmax_sq(self, q, g_t: dict[str, Any] | None, meta: tuple[int, int, int, int, int]) -> np.ndarray:
        """Zero-copy pinned GPU policy argmax directly from Rust-compacted StreamingCombatQueue buffers."""
        import torch
        ac, _nd, raw_e, raw_l, n_dec = meta
        if ac <= 0:
            return np.zeros(0, np.int32)
        E_b = 4 if raw_e <= 4 else (8 if raw_e <= 8 else self._enemy_max)
        L_b = 32 if raw_l <= 32 else 64
        use_amp = (self.device.type == "cuda")
        cap = self._pol_buckets[-1]
        if use_amp and q._pinned and ac <= cap and self.is_eg and g_t is not None:
            self._ensure_pinned(q.obs.shape[1], q.mask.shape[1])
            dec_mode = 0 if n_dec == 0 else (16 if n_dec <= 16 else -1)
            b_st = next(b for b in self._pol_buckets if b >= ac)
            gkey = (b_st, E_b, L_b, dec_mode)
            entry = self._pol_graphs.get(gkey)
            if entry is None:
                st_o = torch.zeros((b_st, q.obs.shape[1]), dtype=torch.float32, device=self.device)
                st_m = torch.ones((b_st, q.mask.shape[1]), dtype=torch.uint8, device=self.device)
                st_g = {k: torch.zeros((b_st,) + v.shape[1:], dtype=v.dtype, device=self.device) for k, v in g_t.items()}
                st_rows = torch.zeros((16,), dtype=torch.int64, device=self.device) if dec_mode == 16 else None
                st_rw = torch.zeros((16,), dtype=torch.float32, device=self.device) if dec_mode == 16 else None
                kw = dict(value=False, goals=st_g, E=E_b, L=L_b)
                if dec_mode == 16:
                    kw["rows"] = st_rows
                    kw["rows_w"] = st_rw
                else:
                    kw["has_dec"] = (dec_mode < 0)
                s = torch.cuda.Stream()
                s.wait_stream(torch.cuda.current_stream())
                with torch.cuda.stream(s), torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                    for _ in range(3):
                        self.net(st_o, st_m, **kw)[0].argmax(1).to(torch.int32)
                torch.cuda.current_stream().wait_stream(s)
                cg = torch.cuda.CUDAGraph()
                with torch.cuda.graph(cg, pool=self._gpool), torch.no_grad(), torch.autocast("cuda", dtype=torch.bfloat16):
                    st_out = self.net(st_o, st_m, **kw)[0].argmax(1).to(torch.int32)
                entry = (cg, st_o, st_m, st_g, st_rows, st_rw, st_out)
                self._pol_graphs[gkey] = entry
            cg, st_o, st_m, st_g, st_rows, st_rw, st_out = entry
            st_o[:ac].copy_(q.obs_t[:ac], non_blocking=True)
            st_m[:ac].copy_(q.mask_t[:ac], non_blocking=True)
            idx_t = q.slot_job_t[:ac].to(self.device, non_blocking=True).long()
            for k, v in g_t.items():
                st_g[k][:ac].copy_(v[idx_t], non_blocking=True)
            if dec_mode == 16:
                rn = self._pin_rows.numpy()
                rwn = self._pin_rw.numpy()
                rn.fill(0)
                rwn.fill(0.0)
                rn[:n_dec] = q.dec_rows[:n_dec]
                rwn[:n_dec] = 1.0
                st_rows.copy_(self._pin_rows, non_blocking=True)
                st_rw.copy_(self._pin_rw, non_blocking=True)
            cg.replay()
            return st_out[:ac].cpu().numpy()
        obs_b = q.obs[:ac]
        mask_b = q.mask[:ac]
        ot = (q.obs_t[:ac].to(self.device, non_blocking=True) if q._pinned else torch.from_numpy(obs_b).to(self.device, non_blocking=True))
        mt = (q.mask_t[:ac].to(self.device, non_blocking=True) if q._pinned else torch.from_numpy(mask_b).to(self.device, non_blocking=True))
        with torch.autocast(self.device.type, dtype=torch.bfloat16, enabled=use_amp):
            if self.is_eg and g_t is not None:
                j_t = (q.slot_job_t[:ac].to(self.device, non_blocking=True).long() if q._pinned else torch.from_numpy(q.slot_job[:ac].astype(np.int64)).to(self.device, non_blocking=True))
                gb = {k: v[j_t] for k, v in g_t.items()}
                lg = self.net(ot, mt, value=False, goals=gb, E=E_b, L=L_b, has_dec=(n_dec > 0))[0]
            else:
                lg = self.net(ot, mt, value=False, E=E_b, L=L_b, has_dec=(n_dec > 0))[0]
        return lg.argmax(1).cpu().numpy().astype(np.int32)

    def stream_reset(self, n_envs: int):
        """Reset persistent 2-half streaming queues & fixed `(n_envs, ...)` GPU goals buffer for a rollout."""
        import torch
        qs = self._ensure_sq()
        for q in qs:
            q.clear()
        self._sq_metas = [(0, 0, 1, 1, 0), (0, 0, 1, 1, 0)]
        self._stream_rr = 0
        self._boss_pending.clear()
        self._hall_pending.clear()
        if self.is_eg and (self._stream_g is None or self._stream_n != n_envs):
            self._stream_n = int(n_envs)
            self._stream_g = {
                "hp_knots": torch.zeros((n_envs, H.HP_KNOTS), dtype=torch.float32, device=self.device),
                "global_w": torch.zeros((n_envs, H.N_GLOBAL_W), dtype=torch.float32, device=self.device),
                "pot_keep": torch.zeros((n_envs, MAX_POTIONS), dtype=torch.float32, device=self.device),
                "relic_goals": torch.zeros((n_envs, len(SETUP_RELICS), 2), dtype=torch.float32, device=self.device),
            }

    def stream_active(self) -> int:
        base = int(self._sq_metas[0][0] + self._sq_metas[1][0]) if self._sq_metas is not None else 0
        return base + len(self._boss_pending) + len(self._hall_pending)

    def stream_enqueue(self, job_ids: np.ndarray, scens: list, room_meta: list[tuple[str, int, int]],
                       sub_goals: dict[str, np.ndarray] | None, seeds: np.ndarray):
        """Enqueue newly entered real combats into streaming queues (or Adaptive Micro-Search when `all_search=True`)."""
        import torch
        n = len(scens)
        if n == 0:
            return
        g_np = (sub_goals if sub_goals is not None else self._default_room_goals_meta(room_meta)) if self.is_eg else None
        if self.all_search:
            for i, (kind, _act, _bp) in enumerate(room_meta):
                gi = ({k: v[i] for k, v in g_np.items()} if g_np is not None else None)
                item = (int(job_ids[i]), scens[i], gi, int(seeds[i]))
                if kind in ("boss", "elite"):
                    self._boss_pending.append(item)
                else:
                    self._hall_pending.append(item)
            return
        if self.boss_search:
            boss_i = [i for i, (kind, act, _bp) in enumerate(room_meta) if kind == "boss" and act >= self.boss_min_act]
            if boss_i:
                bset = set(boss_i)
                for i in boss_i:
                    gi = ({k: v[i] for k, v in g_np.items()} if g_np is not None else None)
                    self._boss_pending.append((int(job_ids[i]), scens[i], gi, int(seeds[i])))
                keep = [i for i in range(n) if i not in bset]
                if not keep:
                    return
                k_arr = np.asarray(keep, np.int64)
                job_ids = np.asarray(job_ids)[k_arr]
                scens = [scens[i] for i in keep]
                seeds = np.asarray(seeds)[k_arr]
                if g_np is not None:
                    g_np = {k: v[k_arr] for k, v in g_np.items()}
                n = len(scens)
        qs = self._ensure_sq()
        if self.is_eg and self._stream_g is not None and g_np is not None:
            j_t = torch.from_numpy(np.asarray(job_ids, np.int64)).to(self.device, non_blocking=True)
            for k, v in g_np.items():
                self._stream_g[k][j_t] = torch.from_numpy(v).to(self.device, non_blocking=True)
        # Split across the two 256-slot halves to keep both halves balanced for 2-half Rust/GPU overlap
        ac0, ac1 = self._sq_metas[0][0], self._sq_metas[1][0]
        if n >= 2 and self.device.type == "cuda":
            # Target equalized loads across the two halves
            diff = ac1 - ac0
            n0 = max(0, min(n, (n + diff) // 2))
            if n0 == 0 and ac0 <= ac1:
                n0 = n // 2
            elif n0 == n and ac1 < ac0:
                n0 = n // 2
            if n0 > 0:
                self._sq_metas[0] = qs[0].enqueue(scens[:n0], job_ids[:n0], seeds[:n0])
            if n0 < n:
                self._sq_metas[1] = qs[1].enqueue(scens[n0:], job_ids[n0:], seeds[n0:])
        else:
            h = 0 if ac0 <= ac1 else 1
            self._sq_metas[h] = qs[h].enqueue(scens, job_ids, seeds)

    def _flush_search_queue(self, pend: list, M: int, K: int, conf_skip: float, cover: bool = False, exact_turn: bool = False, futures: int = 0):
        """Resolve a batch of queued fights via Adaptive Micro-Search (`FastSearch`)."""
        m = len(pend)
        j_arr = np.array([p[0] for p in pend], dtype=np.int32)
        sc_list = [p[1] for p in pend]
        sd_arr = np.array([p[3] for p in pend], dtype=np.uint64)
        g_b = None
        if self.is_eg and pend[0][2] is not None:
            g_b = {k: np.stack([p[2][k] for p in pend], axis=0) for k in pend[0][2]}
        fs = self._get_fs(
            no_w=True, M=M, K=K, cover=cover, exact_turn=exact_turn,
            futures=futures, conf_skip=conf_skip, groups=(1 if m < 64 else 2),
        )
        res = fs.run(sc_list, np.arange(m, dtype=np.uint32), sd_arr, goals=g_b)
        oc = np.rint(res[:, 1]).astype(np.int32)
        won = (oc == 1) | (oc == 5)
        hp = np.where(won, np.rint(res[:, 6]).astype(np.int32), 0)
        det = fs.details.astype(np.float32)
        return j_arr, oc, hp, det

    def _flush_boss_search(self):
        """Resolve all queued Boss/Elite fights in a single batched GPU FastSearch call."""
        pend = self._boss_pending
        self._boss_pending = []
        return self._flush_search_queue(
            pend, M=self.boss_M, K=self.boss_K, conf_skip=self.boss_conf_skip,
            cover=self.boss_cover, exact_turn=self.boss_exact, futures=self.boss_futures,
        )

    def stream_step_until(self, min_done: int = 48, max_iters: int = 16):
        """Step persistent 2-half streaming queues with Rust/GPU overlap until >= `min_done` fights complete."""
        import torch
        from concurrent.futures import ThreadPoolExecutor
        if self.all_search:
            outs = []
            if self._hall_pending:
                hp_q = self._hall_pending
                self._hall_pending = []
                outs.append(self._flush_search_queue(hp_q, M=self.hall_M, K=self.hall_K, conf_skip=self.hall_conf_skip))
            if self._boss_pending:
                outs.append(self._flush_boss_search())
            if not outs:
                return (np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros((0, sts2.DETAILS_COLS), np.float32))
            if len(outs) == 1:
                return outs[0]
            return tuple(np.concatenate([o[k] for o in outs], axis=0) for k in range(4))
        qs = self._ensure_sq()
        metas = self._sq_metas
        g_t = self._stream_g if self.is_eg else None
        tot_ac = metas[0][0] + metas[1][0]
        if self._boss_pending and (len(self._boss_pending) >= 64 or tot_ac == 0):
            return self._flush_boss_search()
        tot_done = metas[0][1] + metas[1][1]
        if tot_ac > 0 and tot_done < min_done:
            with torch.no_grad():
                if metas[0][0] > 0 and metas[1][0] > 0 and self.device.type == "cuda":
                    if self._step_pool is None:
                        self._step_pool = ThreadPoolExecutor(max_workers=1)
                    cur, nxt = 0, 1
                    acts = [None, None]
                    acts[cur] = self._policy_argmax_sq(qs[cur], g_t, metas[cur])
                    fut = self._step_pool.submit(qs[cur].step, acts[cur])
                    iters = 0
                    while True:
                        has_nxt = metas[nxt][0] > 0
                        if has_nxt:
                            acts[nxt] = self._policy_argmax_sq(qs[nxt], g_t, metas[nxt])
                        metas[cur] = fut.result()
                        iters += 1
                        tot_ac = metas[0][0] + metas[1][0]
                        tot_done = metas[0][1] + metas[1][1]
                        if tot_ac == 0 or tot_done >= min_done or (iters >= max_iters and tot_done > 0):
                            if has_nxt and metas[nxt][0] > 0:
                                metas[nxt] = qs[nxt].step(acts[nxt])
                            break
                        if has_nxt and metas[nxt][0] > 0:
                            cur, nxt = nxt, cur
                            fut = self._step_pool.submit(qs[cur].step, acts[cur])
                        else:
                            while metas[cur][0] > 0:
                                acts[cur] = self._policy_argmax_sq(qs[cur], g_t, metas[cur])
                                metas[cur] = qs[cur].step(acts[cur])
                                iters += 1
                                tot_done = metas[0][1] + metas[1][1]
                                if tot_done >= min_done or (iters >= max_iters and tot_done > 0):
                                    break
                            break
                else:
                    h = 0 if metas[0][0] > 0 else 1
                    iters = 0
                    while metas[h][0] > 0:
                        a_h = self._policy_argmax_sq(qs[h], g_t, metas[h])
                        metas[h] = qs[h].step(a_h)
                        iters += 1
                        tot_done = metas[0][1] + metas[1][1]
                        if tot_done >= min_done or (iters >= max_iters and tot_done > 0):
                            break
        # Drain all completed fights from both halves
        d_parts = []
        for h in (0, 1):
            if metas[h][1] > 0:
                d_parts.append(qs[h].drain_done())
                m = metas[h]
                metas[h] = (m[0], 0, m[2], m[3], m[4])
        if not d_parts:
            return (np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros((0, sts2.DETAILS_COLS), np.float32))
        if len(d_parts) == 1:
            j, oc, hp, det, _, _ = d_parts[0]
            return j, oc, hp, det
        return (
            np.concatenate([p[0] for p in d_parts], axis=0),
            np.concatenate([p[1] for p in d_parts], axis=0),
            np.concatenate([p[2] for p in d_parts], axis=0),
            np.concatenate([p[3] for p in d_parts], axis=0),
        )

    def _run_vec_policy(self, scens: list[dict], seed: int, g_np: dict[str, np.ndarray] | None, track_ehp: bool = False):
        """Zero-copy persistent pinned StreamingCombatQueue rollout with in-Rust auto-skip and 2-half Rust/GPU overlap."""
        import torch
        from concurrent.futures import ThreadPoolExecutor
        n = len(scens)
        if n == 0:
            return (np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros((0, sts2.DETAILS_COLS), np.float32), None, None)

        qs = self._ensure_sq()
        qs[0].clear()
        qs[1].clear()
        self._sq_metas = [(0, 0, 1, 1, 0), (0, 0, 1, 1, 0)]
        g_t = ({k: torch.from_numpy(v).to(self.device) for k, v in g_np.items()} if (self.is_eg and g_np is not None) else None)

        if n >= 128 and self.device.type == "cuda":
            if self._step_pool is None:
                self._step_pool = ThreadPoolExecutor(max_workers=1)
            mid = n // 2
            j0 = np.arange(0, mid, dtype=np.int32)
            j1 = np.arange(mid, n, dtype=np.int32)
            sd0 = np.full(mid, int(seed), dtype=np.uint64)
            sd1 = np.full(n - mid, int(seed) + 1000003, dtype=np.uint64)
            metas = [
                qs[0].enqueue(scens[:mid], j0, sd0),
                qs[1].enqueue(scens[mid:], j1, sd1),
            ]
            acts = [None, None]
            with torch.no_grad():
                if metas[0][0] > 0 or metas[1][0] > 0:
                    cur = 0 if metas[0][0] > 0 else 1
                    nxt = 1 - cur
                    acts[cur] = self._policy_argmax_sq(qs[cur], g_t, metas[cur])
                    fut = self._step_pool.submit(qs[cur].step, acts[cur])
                    while True:
                        if metas[nxt][0] > 0:
                            acts[nxt] = self._policy_argmax_sq(qs[nxt], g_t, metas[nxt])
                        metas[cur] = fut.result()
                        if metas[0][0] == 0 and metas[1][0] == 0:
                            break
                        if metas[nxt][0] > 0:
                            cur, nxt = nxt, cur
                            fut = self._step_pool.submit(qs[cur].step, acts[cur])
                        else:
                            while metas[cur][0] > 0:
                                acts[cur] = self._policy_argmax_sq(qs[cur], g_t, metas[cur])
                                metas[cur] = qs[cur].step(acts[cur])
                            break
            d0 = qs[0].drain_done()
            d1 = qs[1].drain_done()
            jids = np.concatenate([d0[0], d1[0]], axis=0)
            oc_r = np.concatenate([d0[1], d1[1]], axis=0)
            hp_r = np.concatenate([d0[2], d1[2]], axis=0)
            det_r = np.concatenate([d0[3], d1[3]], axis=0)
            e0_r = np.concatenate([d0[4], d1[4]], axis=0)
            em_r = np.concatenate([d0[5], d1[5]], axis=0)
        else:
            j0 = np.arange(n, dtype=np.int32)
            sd0 = np.full(n, int(seed), dtype=np.uint64)
            meta = qs[0].enqueue(scens, j0, sd0)
            with torch.no_grad():
                while meta[0] > 0:
                    acts = self._policy_argmax_sq(qs[0], g_t, meta)
                    meta = qs[0].step(acts)
            jids, oc_r, hp_r, det_r, e0_r, em_r = qs[0].drain_done()

        oc = np.empty(n, np.int32)
        hp = np.empty(n, np.int32)
        det = np.empty((n, sts2.DETAILS_COLS), np.float32)
        oc[jids] = oc_r
        hp[jids] = hp_r
        det[jids] = det_r
        if track_ehp:
            e0 = np.empty(n, np.float32)
            em = np.empty(n, np.float32)
            e0[jids] = e0_r
            em[jids] = em_r
            return oc, hp, det, e0, em
        return oc, hp, det, None, None

    def _run_blind_subset(self, sub_envs, scens, sub_goals, idxs):
        """Fast blind VecEnv rollout for trivial >=96% hallway fights (~0.01s/fight vs ~0.3s FastSearch)."""
        m = len(idxs)
        p_sc = [scens[i] for i in idxs]
        g_np = ({k: v[idxs] for k, v in sub_goals.items()} if (self.is_eg and sub_goals is not None) else None)
        ocs, hps, det, _, _ = self._run_vec_policy(p_sc, int(sub_envs[idxs[0]].pending_combat["seed"]), g_np, track_ehp=False)
        res = np.zeros((m, 9), np.float32)
        res[:, 1] = ocs.astype(np.float32)
        res[:, 6] = hps.astype(np.float32)
        return res, det

    def resolve_scens_raw(self, scens: list[dict], room_meta: list[tuple[str, int, int]],
                          sub_goals: dict[str, np.ndarray] | None = None, seed: int = 101):
        """Resolve a batch of scenarios and return compact `(ocs, hps, det)` arrays (zero Python dict overhead)."""
        if not scens:
            return np.zeros(0, np.int32), np.zeros(0, np.int32), np.zeros((0, sts2.DETAILS_COLS), np.float32)
        g_np = sub_goals if sub_goals is not None else (self._default_room_goals_meta(room_meta) if self.is_eg else None)
        ocs, hps, det, _, _ = self._run_vec_policy(scens, seed, g_np, track_ehp=False)
        return ocs, hps, det

    def resolve_scens(self, scens: list[dict], room_meta: list[tuple[str, int, int]],
                      sub_goals: dict[str, np.ndarray] | None = None, seed: int = 101) -> list[dict]:
        """Resolve a batch of scenarios with greedy policy and return compact `apply_combat_result` kwargs dicts."""
        if not scens:
            return []
        g_np = sub_goals if sub_goals is not None else (self._default_room_goals_meta(room_meta) if self.is_eg else None)
        ocs, hps, det, _, _ = self._run_vec_policy(scens, seed, g_np, track_ehp=False)
        n_sr = len(SETUP_RELICS)
        off_pot = 16 + n_sr
        off_lost = off_pot + MAX_POTIONS
        has_pots = det.shape[1] >= off_lost
        has_lost = det.shape[1] >= off_lost + 4
        out = []
        for i in range(len(scens)):
            oc = int(ocs[i])
            d = det[i]
            out.append(dict(
                won=(oc == 1), timed_out=(oc == 5), hp_end=int(hps[i]),
                pots_kept_mask=int(d[15]), pots_gained=int(d[1]), max_hp_delta=int(d[2]),
                gold_delta=int(d[3]), cards_lost=int(d[4]), upgrades=int(d[5]),
                growth=int(d[6]), enchant_inc=int(d[7]), hunt=int(d[8]), grimoire=int(d[9]),
                dummy=int(d[10]), lava_lamp_clean=bool(d[11] > 0.5), pet_hp=int(d[12]),
                relic_end_vals=d[16:off_pot].copy(),
                pots_end_ids=d[off_pot:off_lost].copy() if has_pots else None,
                lost_chunks=d[off_lost:off_lost + 4].copy() if has_lost else None,
            ))
        return out

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list: dict[str, np.ndarray] | None = None, rng: np.random.Generator | None = None):
        import torch
        if not envs:
            return
        active_idx = []
        for i, e in enumerate(envs):
            if e.pending_combat.get("fur_coat"):
                e.apply_combat_result(won=True, hp_end=e.hp, pots_kept_mask=(1 << len(e.potions)) - 1)
            else:
                active_idx.append(i)
        if not active_idx:
            return
        sub_envs = [envs[i] for i in active_idx]
        sub_goals = ({k: v[active_idx] for k, v in goals_list.items()} if goals_list is not None else None)
        scens = [e.pending_combat["scenario"] for e in sub_envs]
        rec_start = len(self.recorded_scenarios)
        if self.record:
            for i, sc in enumerate(scens):
                rec = dict(sc)
                if sub_goals is not None:
                    rec["_goals"] = {k: sub_goals[k][i].tolist() for k in sub_goals}
                self.recorded_scenarios.append(rec)
        n = len(scens)
        if self.use_search:
            from .shadow import goals_to_worth
            worth = goals_to_worth(sub_goals, sub_envs) if sub_goals is not None else None
            # Never double-charge resource costs when worth table already carries exact macro shadow prices!
            no_w = worth is None
            seeds = np.array([e.pending_combat["seed"] for e in sub_envs], np.uint64)
            res = np.zeros((n, 9), np.float32)
            det = np.zeros((n, sts2.DETAILS_COLS), np.float32)
            if self.adaptive_search:
                hall_idx = [i for i, e in enumerate(sub_envs)
                            if e.pending_combat["kind"] not in ("boss", "elite") and (e.hp / max(1.0, float(e.max_hp)) >= 0.60)]
                blind_set = set()
                fast_set = set()
                if hall_idx and self.pred_backend is not None:
                    h_sc = [scens[i] for i in hall_idx]
                    h_g = ({k: v[hall_idx] for k, v in sub_goals.items()} if sub_goals is not None else None)
                    P_h, _, _, _ = self.pred_backend.predict_raw(h_sc, sub_goals=h_g, fixed_seed=77, shuffles_override=1)
                    for pos_h, i in enumerate(hall_idx):
                        pw_i = 1.0 - float(P_h[pos_h, 0])
                        if pw_i >= 0.96 and (sub_envs[i].hp / max(1.0, float(sub_envs[i].max_hp)) >= 0.65):
                            blind_set.add(i)
                        elif pw_i >= 0.90:
                            fast_set.add(i)
                else:
                    fast_set = set(hall_idx)
                blind_i = [i for i in range(n) if i in blind_set]
                fast_i = [i for i in range(n) if i in fast_set]
                deep_i = [i for i in range(n) if i not in blind_set and i not in fast_set]
                if blind_i:
                    b_res, b_det = self._run_blind_subset(sub_envs, scens, sub_goals, blind_i)
                    res[blind_i] = b_res
                    det[blind_i] = b_det
                parts = []
                if fast_i:
                    fast_k = min(self.K, 4)
                    fast_fut = min(self.futures, 16) if self.futures else 0
                    fast_cs = min(self.conf_skip, 0.90)
                    parts.append((fast_i, self._get_fs(no_w, min(self.M, 3), fast_k, False, False, futures=fast_fut, conf_skip=fast_cs, groups=(1 if len(fast_i) < 64 else 2))))
                if deep_i:
                    deep_cs = min(self.conf_skip, 0.98) if self.conf_skip < 1.0 else 1.0
                    parts.append((deep_i, self._get_fs(no_w, self.M, self.deep_K, True, True, futures=self.futures, conf_skip=deep_cs, groups=(1 if len(deep_i) < 64 else 2), record=self.record_exit)))
            else:
                parts = [(list(range(n)), self._get_fs(no_w, self.M, self.K, self.cover, self.exact_turn, groups=(1 if n < 64 else 2), record=(self.record_exit and self.cover)))]
            for idxs, fs in parts:
                p_sc = [scens[i] for i in idxs]
                p_sd = seeds[idxs]
                p_w = [worth[i] for i in idxs] if worth is not None else None
                p_g = ({k: v[idxs] for k, v in sub_goals.items()} if (self.is_eg and sub_goals is not None) else None)
                p_res = fs.run(p_sc, np.arange(len(idxs), dtype=np.uint32), p_sd, worth=p_w, goals=p_g)
                res[idxs] = p_res
                det[idxs] = fs.details
                if fs.record and self.record_exit:
                    W_ex = fs.M
                    for r_idx, eng in fs._runs:
                        for jl, j in enumerate(r_idx):
                            oc_e, hp_e = p_res[j, 1], p_res[j, 6]
                            if oc_e not in (1, -1, 2):
                                continue
                            acts_e, searched_e, opts_e, _pe, q_e, legal_e, _xe = eng.moves(jl)
                            sc_i = len(self.exit_scen)
                            self.exit_scen.append(p_sc[j])
                            f_i = len(self.exit_F["scen"])
                            self.exit_F["scen"].append(sc_i)
                            self.exit_F["seed"].append(int(p_sd[j]))
                            self.exit_F["cls"].append(int(H.end_class(oc_e == 1, hp_e)))
                            self.exit_F["acts"].extend(int(x) for x in acts_e)
                            self.exit_F["off"].append(len(self.exit_F["acts"]))
                            for t_e in np.nonzero(searched_e)[0]:
                                ok_e = legal_e[t_e, :W_ex].astype(bool) & np.isfinite(q_e[t_e, :W_ex])
                                if ok_e.sum() < 2:
                                    continue
                                self.exit_D["fight"].append(f_i)
                                self.exit_D["step"].append(int(t_e))
                                self.exit_D["opts"].append(np.where(ok_e, opts_e[t_e, :W_ex], -1).astype(np.int16))
                                self.exit_D["q"].append(np.where(ok_e, q_e[t_e, :W_ex], np.nan).astype(np.float32))
                    fs._runs = []
            n_sr = len(SETUP_RELICS)
            off_pot = 16 + n_sr
            off_lost = off_pot + MAX_POTIONS
            for i, env in enumerate(sub_envs):
                oc = int(round(res[i, 1]))
                won = (oc == 1)
                timed_out = (oc == 5)
                hp_end = int(round(res[i, 6])) if (won or timed_out) else 0
                d = det[i]
                if self.record:
                    self.recorded_scenarios[rec_start + i]["_result"] = dict(
                        oc=oc, hp_end=hp_end, max_hp=env.max_hp, seed=int(seeds[i]), details=d.tolist(),
                    )
                env.apply_combat_result(
                    won=won, timed_out=timed_out, hp_end=hp_end, pots_kept_mask=int(d[15]),
                    pots_gained=int(d[1]), max_hp_delta=int(d[2]), gold_delta=int(d[3]),
                    cards_lost=int(d[4]), upgrades=int(d[5]), growth=int(d[6]), enchant_inc=int(d[7]),
                    hunt=int(d[8]), grimoire=int(d[9]), dummy=int(d[10]),
                    lava_lamp_clean=bool(d[11] > 0.5), pet_hp=int(d[12]),
                    relic_end_vals=d[16:off_pot].copy(),
                    pots_end_ids=d[off_pot:off_lost].copy() if len(d) >= off_lost else None,
                    lost_chunks=d[off_lost:off_lost + 4].copy() if len(d) >= off_lost + 4 else None,
                )
            return

        g_np = sub_goals if sub_goals is not None else (self._default_room_goals(sub_envs) if self.is_eg else None)
        if self.all_search:
            from .shadow import goals_to_worth
            worth = goals_to_worth(sub_goals, sub_envs) if sub_goals is not None else None
            no_w = worth is None
            ocs = np.zeros(n, np.int32)
            hps = np.zeros(n, np.int32)
            det = np.zeros((n, sts2.DETAILS_COLS), np.float32)
            hard_idx = [i for i, e in enumerate(sub_envs) if e.pending_combat["kind"] in ("boss", "elite")]
            hall_idx = [i for i, e in enumerate(sub_envs) if e.pending_combat["kind"] not in ("boss", "elite")]
            for idxs, M_s, K_s, cs_s, cov_s, ex_s, fut_s in (
                (hall_idx, self.hall_M, self.hall_K, self.hall_conf_skip, False, False, 0),
                (hard_idx, self.boss_M, self.boss_K, self.boss_conf_skip, self.boss_cover, self.boss_exact, self.boss_futures),
            ):
                if not idxs:
                    continue
                p_sc = [scens[i] for i in idxs]
                p_sd = np.array([sub_envs[i].pending_combat["seed"] for i in idxs], np.uint64)
                p_g = ({k: v[idxs] for k, v in g_np.items()} if g_np is not None else None)
                p_w = [worth[i] for i in idxs] if worth is not None else None
                fs = self._get_fs(no_w=no_w, M=M_s, K=K_s, cover=cov_s, exact_turn=ex_s, futures=fut_s, conf_skip=cs_s, groups=(1 if len(idxs) < 64 else 2))
                res = fs.run(p_sc, np.arange(len(idxs), dtype=np.uint32), p_sd, worth=p_w, goals=p_g)
                p_oc = np.rint(res[:, 1]).astype(np.int32)
                p_won = (p_oc == 1) | (p_oc == 5)
                p_hp = np.where(p_won, np.rint(res[:, 6]).astype(np.int32), 0)
                p_det = fs.details.astype(np.float32)
                for pos, i in enumerate(idxs):
                    ocs[i], hps[i], det[i] = p_oc[pos], p_hp[pos], p_det[pos]
        else:
            boss_idx = ([i for i, e in enumerate(sub_envs)
                         if e.pending_combat["kind"] == "boss" and e.act >= self.boss_min_act]
                        if self.boss_search else [])
            if boss_idx:
                bset = set(boss_idx)
                fast_idx = [i for i in range(n) if i not in bset]
                ocs = np.zeros(n, np.int32)
                hps = np.zeros(n, np.int32)
                det = np.zeros((n, sts2.DETAILS_COLS), np.float32)
                if fast_idx:
                    f_sc = [scens[i] for i in fast_idx]
                    f_g = ({k: v[fast_idx] for k, v in g_np.items()} if g_np is not None else None)
                    f_oc, f_hp, f_det, _, _ = self._run_vec_policy(f_sc, int(sub_envs[fast_idx[0]].pending_combat["seed"]), f_g, track_ehp=False)
                    for pos, i in enumerate(fast_idx):
                        ocs[i], hps[i], det[i] = f_oc[pos], f_hp[pos], f_det[pos]
                b_sc = [scens[i] for i in boss_idx]
                b_sd = np.array([sub_envs[i].pending_combat["seed"] for i in boss_idx], np.uint64)
                b_g = ({k: v[boss_idx] for k, v in g_np.items()} if g_np is not None else None)
                fs = self._get_fs(
                    no_w=True, M=self.boss_M, K=self.boss_K, cover=self.boss_cover, exact_turn=self.boss_exact,
                    futures=self.boss_futures, conf_skip=self.boss_conf_skip, groups=(1 if len(boss_idx) < 32 else 2),
                )
                res = fs.run(b_sc, np.arange(len(boss_idx), dtype=np.uint32), b_sd, goals=b_g)
                b_oc = np.rint(res[:, 1]).astype(np.int32)
                b_won = (b_oc == 1) | (b_oc == 5)
                b_hp = np.where(b_won, np.rint(res[:, 6]).astype(np.int32), 0)
                b_det = fs.details.astype(np.float32)
                for pos, i in enumerate(boss_idx):
                    ocs[i], hps[i], det[i] = b_oc[pos], b_hp[pos], b_det[pos]
            else:
                ocs, hps, det, _, _ = self._run_vec_policy(scens, int(sub_envs[0].pending_combat["seed"]), g_np, track_ehp=False)
        n_sr = len(SETUP_RELICS)
        off_pot = 16 + n_sr
        off_lost = off_pot + MAX_POTIONS
        has_pots = det.shape[1] >= off_lost
        has_lost = det.shape[1] >= off_lost + 4
        for i, env in enumerate(sub_envs):
            oc = int(ocs[i])
            hp_e = int(hps[i])
            d = det[i]
            if self.record:
                self.recorded_scenarios[rec_start + i]["_result"] = dict(
                    oc=oc, hp_end=hp_e, max_hp=env.max_hp,
                    seed=int(env.pending_combat["seed"]), details=d.tolist(),
                )
            env.apply_combat_result(
                won=(oc == 1), timed_out=(oc == 5), hp_end=hp_e,
                pots_kept_mask=int(d[15]), pots_gained=int(d[1]), max_hp_delta=int(d[2]),
                gold_delta=int(d[3]), cards_lost=int(d[4]), upgrades=int(d[5]),
                growth=int(d[6]), enchant_inc=int(d[7]), hunt=int(d[8]), grimoire=int(d[9]),
                dummy=int(d[10]), lava_lamp_clean=bool(d[11] > 0.5), pet_hp=int(d[12]),
                relic_end_vals=d[16:off_pot].copy(),
                pots_end_ids=d[off_pot:off_lost].copy() if has_pots else None,
                lost_chunks=d[off_lost:off_lost + 4].copy() if has_lost else None,
            )

    def eval_boss_probe(self, scens: list[dict], seed: int = 101) -> np.ndarray:
        """Run 1 batched real sts2sim Boss combat per scenario (all-out goals) and return continuous [0, 1] strength scores.
        Win -> 0.65 + 0.35 * (hp_end / max_hp); Loss -> 0.60 * (1 - min_enemy_hp / initial_enemy_hp)."""
        n = len(scens)
        if n == 0:
            return np.zeros(0, np.float32)
        g_np = None
        if self.is_eg:
            g_np = {
                "hp_knots": np.broadcast_to((0.01 * H.HP_KNOT_X).astype(np.float32), (n, H.HP_KNOTS)).copy(),
                "global_w": np.zeros((n, H.N_GLOBAL_W), np.float32),
                "pot_keep": np.zeros((n, MAX_POTIONS), np.float32),
                "relic_goals": np.zeros((n, len(SETUP_RELICS), 2), np.float32),
            }
        ocs, hps, _, ehp0, min_ehp = self._run_vec_policy(scens, int(seed), g_np, track_ehp=True)
        scores = np.zeros(n, np.float32)
        max_hps = np.array([max(1.0, float(s.get("max_hp", 80))) for s in scens], np.float32)
        for i in range(n):
            oc = int(ocs[i])
            if oc in (1, 5):
                scores[i] = 0.65 + 0.35 * min(1.0, float(hps[i]) / float(max_hps[i]))
            else:
                dmg_frac = float(np.clip(1.0 - float(min_ehp[i]) / float(ehp0[i]), 0.0, 1.0))
                scores[i] = 0.60 * dmg_frac
        return scores


class VecMacroEnv:
    """Vectorized manager for N parallel MacroRunEnvs with batched combat resolution & auto-reset."""

    def __init__(self, n_envs: int, backend, seed: int = 0, character: str | None = None, single_boss: bool = False):
        self.n = n_envs
        self.backend = backend
        self.rng = np.random.default_rng(seed)
        self.character = character
        self.single_boss = bool(single_boss)
        self.ep_ctr = 0
        self.envs = [MacroRunEnv(seed=self._next_seed(), character=character, single_boss=self.single_boss) for _ in range(n_envs)]
        self._resolve_combats()

    def _next_seed(self) -> int:
        self.ep_ctr += 1
        return int(self.rng.integers(0, 1 << 31))

    def _resolve_combats(self, shadow_fn=None):
        completed = []
        for _ in range(64):
            combat_idx = [i for i, e in enumerate(self.envs) if e.stage == "combat"]
            if not combat_idx:
                break
            c_envs = [self.envs[i] for i in combat_idx]
            goals = shadow_fn(c_envs) if shadow_fn is not None else None
            self.backend.resolve_batch(c_envs, goals_list=goals, rng=self.rng)
            for i in combat_idx:
                if self.envs[i].done:
                    completed.append((i, self.envs[i].won, self.envs[i].act, self.envs[i].floor, self.envs[i].combats_fought))
        return completed

    def step(self, actions: np.ndarray, shadow_fn=None, char_probs: np.ndarray | None = None):
        rewards = np.zeros(self.n, np.float32)
        dones = np.zeros(self.n, np.uint8)
        done_floors = np.zeros(self.n, np.float32)
        done_acts = np.zeros(self.n, np.float32)
        done_boss_phase = np.zeros(self.n, np.float32)
        ep_wins, ep_acts, ep_floors, ep_chars = [], [], [], []
        for i, a in enumerate(actions):
            self.envs[i].step(int(a))
            if self.envs[i].done:
                dones[i] = 1
                rewards[i] = 1.0 if self.envs[i].won else 0.0
                done_floors[i] = float(self.envs[i].floor)
                done_acts[i] = float(self.envs[i].act)
                done_boss_phase[i] = float(self.envs[i].boss_phase)
                ep_wins.append(1.0 if self.envs[i].won else 0.0)
                ep_acts.append(self.envs[i].act)
                ep_floors.append(self.envs[i].floor)
                ep_chars.append(self.envs[i].character)
        for i, won, act, floor, _cf in self._resolve_combats(shadow_fn=shadow_fn):
            dones[i] = 1
            rewards[i] = 1.0 if won else 0.0
            done_floors[i] = float(floor)
            done_acts[i] = float(act)
            done_boss_phase[i] = float(self.envs[i].boss_phase)
            ep_wins.append(1.0 if won else 0.0)
            ep_acts.append(act)
            ep_floors.append(floor)
            ep_chars.append(self.envs[i].character)
        for i in range(self.n):
            if dones[i]:
                ch = self.character
                if ch is None and char_probs is not None:
                    ch = CHARACTERS[int(self.rng.choice(len(CHARACTERS), p=char_probs))]
                self.envs[i].reset(seed=self._next_seed(), character=ch)
        return rewards, dones, dict(wins=ep_wins, acts=ep_acts, floors=ep_floors, chars=ep_chars,
                                    done_floors=done_floors, done_acts=done_acts, done_boss_phase=done_boss_phase)
