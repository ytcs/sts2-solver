"""Fast A10 Slay the Spire 2 surrogate run simulator for Stage 6 Macro RL / Dyna loop.

Implements deterministic STS2 non-combat rules (docs/research/game_code.md C1-C10) across all 6 characters
with a pluggable CombatBackend:
  - PredictorBackend: 1 batched GPU forward pass per combat (~1,000+ runs/s) sampling from calibrated Stage 4/5 nets.
  - RealCombatBackend: exact sts2sim combat rollouts (pure policy or FastSearch) for Dyna outer-loop & true A10 eval.
  - HeuristicBackend: zero-dependency fast mock combat resolver for unit tests.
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

CAT = json.load(open(os.path.join(ROOT, "data", "catalog.json")))
ANCIENTS = json.load(open(os.path.join(ROOT, "data", "ancients.json")))
EVENTS_RAW = json.load(open(os.path.join(ROOT, "data", "events.json")))["events"]
EVENT_IDS = [e["id"] for e in EVENTS_RAW]
EVENT_ID = {eid: i for i, eid in enumerate(EVENT_IDS)}
N_EVENTS = len(EVENT_IDS)
ACT_NAMES = ("Overgrowth", "Underdocks", "Hive", "Glory")
ACT_IDX = {a: i for i, a in enumerate(ACT_NAMES)}
EVENT_PET_RELICS = frozenset({"BYRDPIP", "PAELS_LEGION", "WUPPY"})

NAMES = sts2.names()
CARD_ID = {n: i for i, n in enumerate(NAMES["card"])}
RELIC_ID = {n: i for i, n in enumerate(NAMES["relic"])}
POTION_ID = {n: i for i, n in enumerate(NAMES["potion"])}
ENCH_ID = {n: i for i, n in enumerate(NAMES["enchantment"])}
ENC_ID = {n: i for i, n in enumerate(NAMES["encounter"])}
SETUP_RELICS = list(sts2.SETUP_RELICS)
SETUP_RELIC_NAME = [NAMES["relic"][rid] for rid, _ in SETUP_RELICS]
SETUP_RELIC_PERIOD = {NAMES["relic"][rid]: per for rid, per in SETUP_RELICS}

# Character starting state (A10: Ascender's Bane added, start at 80% max HP per C9)
STARTERS = {
    "IRONCLAD": (["STRIKE_IRONCLAD"] * 5 + ["DEFEND_IRONCLAD"] * 4 + ["BASH", "ASCENDERS_BANE"], "BURNING_BLOOD", 80, 3, 0),
    "SILENT": (["STRIKE_SILENT"] * 5 + ["DEFEND_SILENT"] * 5 + ["NEUTRALIZE", "SURVIVOR", "ASCENDERS_BANE"], "RING_OF_THE_SNAKE", 70, 3, 0),
    "DEFECT": (["STRIKE_DEFECT"] * 4 + ["DEFEND_DEFECT"] * 4 + ["ZAP", "DUALCAST", "ASCENDERS_BANE"], "CRACKED_CORE", 75, 3, 3),
    "NECROBINDER": (["STRIKE_NECROBINDER"] * 4 + ["DEFEND_NECROBINDER"] * 4 + ["BODYGUARD", "UNLEASH", "ASCENDERS_BANE"], "BOUND_PHYLACTERY", 66, 3, 0),
    "REGENT": (["STRIKE_REGENT"] * 4 + ["DEFEND_REGENT"] * 4 + ["FALLING_STAR", "VENERATE", "ASCENDERS_BANE"], "DIVINE_RIGHT", 75, 3, 0),
    "FOOL": (["STRIKE_FOOL"] * 5 + ["DEFEND_FOOL"] * 4 + ["FOOLISH_SHOT", "ASCENDERS_BANE"], "SONG_BOW", 77, 3, 0),
}
CHARACTERS = list(STARTERS.keys())

# Exact A10 constants from docs/research/game_code.md C2-C10
RARITIES = ("Common", "Uncommon", "Rare")
CARD_ODDS = {"hallway": (0.0149, 0.37), "elite": (0.05, 0.40), "shop": (0.045, 0.37), "boss": (1.0, 0.0)}
OFFSET_START, OFFSET_STEP, OFFSET_CAP = -0.05, 0.005, 0.40
UPGRADE_PER_ACT = 0.125
GOLD_RANGE = {"hallway": (10, 20), "elite": (35, 45), "boss": (100, 100), "treasure": (42, 52)}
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
SCREENS = ("MAP", "CARD_REWARD", "REST", "SHOP", "ANCIENT", "EVENT", "POTION_SWAP")
SCREEN_IDX = {k: i for i, k in enumerate(SCREENS)}
OPT_KINDS = ("SKIP", "MAP", "CARD", "RELIC", "POTION", "REMOVE", "UPGRADE", "HEAL", "EVENT")
OPT_IDX = {k: i for i, k in enumerate(OPT_KINDS)}
MAX_OPTIONS = 16
MAX_POTIONS = 9
MAX_MAP_ROWS = 16
MAP_COLS = 7
MAX_MAP_TOK = 64

# Build validated content pools (only simulator-known, non-multiplayer cards/relics/potions)
CARD_META = {}
CARD_POOLS: dict[tuple[str, str, str | None], list[str]] = {}
for pool_name, rows in CAT["cards"].items():
    for r in rows:
        cid = r["id"]
        if cid not in CARD_ID or r.get("multiplayer_only"):
            continue
        CARD_META[cid] = r
        CARD_POOLS.setdefault((pool_name, r["rarity"], None), []).append(cid)
        CARD_POOLS.setdefault((pool_name, r["rarity"], r.get("type")), []).append(cid)

RELIC_POOLS: dict[tuple[str, str], list[str]] = {}
for pool_name, rows in CAT["relics"].items():
    for r in rows:
        rid = r["id"]
        if rid not in RELIC_ID:
            continue
        RELIC_POOLS.setdefault((pool_name, r["rarity"]), []).append(rid)

POTION_POOLS: dict[tuple[str, str], list[str]] = {}
for pool_name, rows in CAT["potions"].items():
    for r in rows:
        pid = r["id"]
        if pid not in POTION_ID or r.get("usage") not in ("CombatOnly", "AnyTime"):
            continue
        POTION_POOLS.setdefault((pool_name, r["rarity"]), []).append(pid)

# Filter events to those with >=1 valid option
EVENTS_BY_ACT: dict[str, list[dict]] = {a: [] for a in ("Overgrowth", "Underdocks", "Hive", "Glory")}
for ev in EVENTS_RAW:
    if not ev.get("options"):
        continue
    acts = ev.get("acts") or []
    targets = list(EVENTS_BY_ACT.keys()) if "shared" in acts else [a for a in acts if a in EVENTS_BY_ACT]
    for a in targets:
        EVENTS_BY_ACT[a].append(ev)


def _relic_prop_name(rid: str) -> str | None:
    return {
        "PEN_NIB": "AttacksPlayed",
        "NUNCHAKU": "AttacksPlayed",
        "TUNING_FORK": "SkillsPlayed",
        "IRON_CLUB": "CardsPlayed",
        "JOSS_PAPER": "CardsExhausted",
        "GALACTIC_DUST": "StarsSpent",
        "HAPPY_FLOWER": "TurnsSeen",
        "FAKE_HAPPY_FLOWER": "TurnsSeen",
        "PENDULUM": "TurnsSeen",
        "POLLINOUS_CORE": "TurnsSeen",
        "LIZARD_TAIL": "WasUsed",
    }.get(rid)


def gen_act_map(rng: random.Random, act_name: str):
    """Generate a 7-column STS2 Act DAG matching game_code.md C1 constraints + subtree lookahead stats."""
    info = P.ACTS[act_name]
    rows = info["rooms"]  # 15 / 14 / 13
    cols = 7
    # Build 6 random paths from row 1..rows-1 without crossing edges
    edges: list[dict[int, set[int]]] = [{c: set() for c in range(cols)} for _ in range(rows)]
    active: list[set[int]] = [set() for _ in range(rows)]
    starts = rng.sample(range(cols), 4) + [rng.randrange(cols) for _ in range(2)]
    for s in starts:
        c = s
        active[1].add(c)
        for r in range(1, rows - 1):
            cands = [nc for nc in (c - 1, c, c + 1) if 0 <= nc < cols]
            # Avoid crossing edges
            ok = []
            for nc in cands:
                if nc == c - 1 and c in edges[r].get(c - 1, ()):
                    continue
                if nc == c + 1 and c in edges[r].get(c + 1, ()):
                    continue
                ok.append(nc)
            nc = rng.choice(ok or [c])
            edges[r][c].add(nc)
            active[r + 1].add(nc)
            c = nc
    # Row 0 = Ancient connecting to all active row-1 starts
    active[0].add(3)
    edges[0][3] = set(active[1])
    # Assign room types
    rtype: dict[tuple[int, int], str] = {(0, 3): "A"}
    t_row = rows - 6  # Treasure row per C1
    for c in active[1]:
        rtype[(1, c)] = "M"
    for c in active[t_row]:
        rtype[(t_row, c)] = "T"
    for c in active[rows - 1]:
        rtype[(rows - 1, c)] = "R"
    # Build parent lookup for spacing constraints
    parents: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for r in range(rows - 1):
        for c in active[r]:
            for nc in edges[r][c]:
                parents.setdefault((r + 1, nc), []).append((r, c))
    # Remaining interior nodes
    interior = [(r, c) for r in range(2, rows - 1) if r != t_row for c in sorted(active[r])]
    rng.shuffle(interior)
    n_rest = rng.randint(5, 6) if act_name == "Glory" else 6
    n_shop = 3
    n_elite = 8  # A10
    n_unk = max(8, min(14, int(round(rng.gauss(12, 1))) - (1 if act_name in ("Hive", "Glory") else 0)))
    queue = ["R"] * n_rest + ["S"] * n_shop + ["E"] * n_elite + ["?"] * n_unk

    def valid_type(r: int, c: int, t: str) -> bool:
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
        return True

    for r, c in interior:
        assigned = "M"
        for qi, t in enumerate(queue):
            if valid_type(r, c, t):
                assigned = queue.pop(qi)
                break
        rtype[(r, c)] = assigned

    # Precompute subtree stats per node: max reachable (E, R, S, ?, M) and distance to boss
    # sub[(r, c)] = (max_E, max_R, max_S, max_U, max_M, min_E, dist_boss)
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
    # Precompute fixed-grid lossless Act DAG tensors + per-node reachable masks for MacroNet's MapDAGEncoder
    grid_room = np.zeros((MAX_MAP_ROWS, MAP_COLS), np.int64)
    grid_edges = np.zeros((MAX_MAP_ROWS, MAP_COLS, 3), np.bool_)
    for (r, c), rt in rtype.items():
        grid_room[r, c] = ROOM_IDX[rt] + 1
    for r in range(1, rows - 1):
        for c in active[r]:
            for nc in edges[r][c]:
                d_col = nc - c + 1
                if 0 <= d_col < 3:
                    grid_edges[r, c, d_col] = True
    reach: dict[tuple[int, int], np.ndarray] = {}
    reach_rc: dict[tuple[int, int], np.ndarray] = {}
    for r in range(rows - 1, -1, -1):
        for c in active[r]:
            rm = np.zeros((MAX_MAP_ROWS, MAP_COLS), np.bool_)
            rm[r, c] = True
            for nc in edges[r][c]:
                rm |= reach[(r + 1, nc)]
            reach[(r, c)] = rm
            reach_rc[(r, c)] = np.argwhere(rm).astype(np.int64)
    return dict(
        rows=rows, edges=edges, active=active, rtype=rtype, sub=sub,
        grid_room=grid_room, grid_edges=grid_edges, reach=reach, reach_rc=reach_rc,
    )


@dataclass
class DeckCard:
    cid: str
    upgrade: int = 0
    enchant: str | None = None
    enchant_amt: int = 0

    def to_scenario(self):
        if not self.upgrade and not self.enchant:
            return self.cid
        d: dict[str, Any] = {"id": self.cid, "upgrade": self.upgrade}
        if self.enchant:
            d["enchantment"] = {"id": self.enchant, "amount": max(1, self.enchant_amt)}
        return d


@dataclass
class RunOption:
    kind: str  # in OPT_KINDS
    payload: Any = None
    card_id: int = 0
    upgrade: int = 0
    relic_id: int = 0
    potion_id: int = 0
    event_id: int = 0
    price: int = 0
    nums: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)  # 6 normalized numeric descriptors


class MacroRunEnv:
    """Single full-run A10 macro environment (Act 0 -> Act 1 -> Act 2 double boss)."""

    def __init__(self, seed: int = 0, character: str | None = None):
        self.rng = random.Random(seed)
        self.fixed_char = character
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
        self.hp = max(1, int(round(max_hp * HEAL_ANCIENT)))  # A2+ starts at 80% max HP
        self.gold = 99
        self.max_energy = energy
        self.base_orb_slots = orbs
        self.max_potion_slots = 2  # A10
        self.rarity_offset = OFFSET_START
        self.potion_chance = POTION_BASE
        self.removals = 0
        self.act = 0
        self.floor = 0
        self.darv_seen = False
        self.visited_events: set[str] = set()
        self.boss_phase = 0  # 0 = boss 1, 1 = Act 2 second boss
        self.done = False
        self.won = False
        self.stage = "decision"  # "decision" | "combat" | "done"
        self.screen = "ANCIENT"
        self.options: list[RunOption] = []
        self.pending_combat: dict[str, Any] | None = None
        self.post_combat_queue: list[tuple[str, Any]] = []
        self.combat_seed_ctr = 0
        self.combats_fought = 0
        self.act_order = [self.rng.choice(["Overgrowth", "Underdocks"]), "Hive", "Glory"]
        self._start_act(0)
        return self

    def _start_act(self, act: int):
        self.act = act
        self.act_name = self.act_order[act]
        self.map = gen_act_map(self.rng, self.act_name)
        self.row, self.col = 0, 3
        self.unknown_odds = {"M": 0.10, "T": 0.02, "S": 0.03}
        self.last_room = "A"
        self.weak_left = P.ACTS[self.act_name]["weak_fights"]
        self.used_encounters: set[str] = set()
        # Sample act boss(es) at act start (A10 Glory has 2 distinct bosses!)
        bpool = list(P.pool(self.act_name, "boss"))
        self.rng.shuffle(bpool)
        self.bosses = bpool[:2] if act == 2 else bpool[:1]
        self.boss_phase = 0
        # Choose ancient for this act (C8)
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

    # ---- Helpers for card/relic/potion draws ----
    def _roll_card_rarity(self, source: str) -> str:
        rare, unc = CARD_ODDS[source]
        u = self.rng.random()
        eff_rare = rare + (self.rarity_offset if source != "boss" else 0.0)
        r = "Rare" if u < eff_rare else ("Uncommon" if u < eff_rare + unc else "Common")
        if source in ("hallway", "elite", "boss"):
            self.rarity_offset = OFFSET_START if r == "Rare" else min(OFFSET_CAP, self.rarity_offset + OFFSET_STEP)
        return r

    def _egg_upgrade(self, cid: str) -> bool:
        ty = CARD_META.get(cid, {}).get("type")
        return (
            (ty == "Attack" and "MOLTEN_EGG" in self.relics)
            or (ty == "Skill" and "TOXIC_EGG" in self.relics)
            or (ty == "Power" and "FROZEN_EGG" in self.relics)
        )

    def _draw_cards(self, source: str, n: int = 3, pool_name: str | None = None, fixed_rarity: str | None = None) -> list[tuple[str, int]]:
        pname = pool_name or self.character
        out, seen = [], set()
        for _ in range(n):
            r = fixed_rarity if fixed_rarity in RARITIES else self._roll_card_rarity(source)
            for rr in RARITIES[RARITIES.index(r):] + RARITIES[:RARITIES.index(r)]:
                cands = [c for c in CARD_POOLS.get((pname, rr, None), ()) if c not in seen]
                if cands:
                    cid = self.rng.choice(cands)
                    seen.add(cid)
                    max_up = CARD_META.get(cid, {}).get("max_upgrade", 0)
                    up = 0
                    if max_up > 0:
                        if self._egg_upgrade(cid) or (rr != "Rare" and source != "shop" and self.rng.random() < self.act * UPGRADE_PER_ACT):
                            up = 1
                    out.append((cid, up))
                    break
        return out

    def remaining_elites(self) -> list[str]:
        """Exact list of Act elites still eligible before bag reset (no repeat until all 3 seen)."""
        pool = list(P.pool(self.act_name, "elite"))
        fresh = [e for e in pool if e not in self.used_encounters]
        return fresh if fresh else pool

    def eligible_event_mask(self) -> np.ndarray:
        """Binary mask `(N_EVENTS,)` of currently eligible unvisited events in this Act given current run state."""
        m = np.zeros(N_EVENTS, dtype=np.float32)
        for ev in EVENTS_BY_ACT[self.act_name]:
            if self._event_allowed(ev):
                m[EVENT_ID[ev["id"]]] = 1.0
        return m

    def _draw_relic(self, rarity: str | None = None) -> str | None:
        if rarity is None:
            u = self.rng.random()
            rarity = "Common" if u < RELIC_ODDS[0] else ("Uncommon" if u < RELIC_ODDS[0] + RELIC_ODDS[1] else "Rare")
        owned = set(self.relics)
        cands = [r for r in RELIC_POOLS.get((self.character, rarity), []) + RELIC_POOLS.get(("SHARED", rarity), []) if r not in owned]
        if not cands:
            cands = [r for rr in RARITIES for r in RELIC_POOLS.get(("SHARED", rr), []) if r not in owned]
        return self.rng.choice(cands) if cands else None

    def _draw_potion(self, rarity: str | None = None) -> str | None:
        if rarity is None:
            u = self.rng.random()
            rar = next(r for cut, r in POTION_RARITY if u <= cut)
        else:
            rar = rarity
        cands = POTION_POOLS.get((self.character, rar), []) + POTION_POOLS.get(("SHARED", rar), [])
        return self.rng.choice(cands) if cands else None

    def _add_relic(self, rid: str | None):
        if not rid or rid in self.relics or rid not in RELIC_ID:
            return
        self.relics.append(rid)
        if rid == "POTION_BELT":
            self.max_potion_slots = min(MAX_POTIONS, self.max_potion_slots + 2)
        elif rid == "STRAWBERRY":
            self._gain_max_hp(7)
        elif rid == "PEAR":
            self._gain_max_hp(10)
        elif rid == "MANGO":
            self._gain_max_hp(14)
        elif rid == "OLD_COIN":
            self.gold += 300

    def _gain_max_hp(self, delta: int):
        if delta > 0:
            self.max_hp += delta
            self.hp = min(self.max_hp, self.hp + delta)
        elif delta < 0:
            self.max_hp = max(1, self.max_hp + delta)
            self.hp = min(self.hp, self.max_hp)

    def _add_card(self, cid: str, upgrade: int = 0):
        if cid not in CARD_ID:
            return
        up = max(upgrade, 1 if (CARD_META.get(cid, {}).get("max_upgrade", 0) > 0 and self._egg_upgrade(cid)) else 0)
        self.deck.append(DeckCard(cid, up))

    def _add_potion_or_queue(self, pid: str | None):
        if not pid or pid not in POTION_ID:
            return
        if len(self.potions) < self.max_potion_slots:
            self.potions.append(pid)
        else:
            self.post_combat_queue.append(("POTION_SWAP", pid))

    # ---- Screen builders ----
    def _open_ancient(self):
        pool = [r for r in ANCIENTS["ancients"][self.ancient]["relics"] if r in RELIC_ID and r not in self.relics]
        picks = self.rng.sample(pool, min(3, len(pool))) if pool else []
        if not picks:
            self._open_map()
            return
        self.screen = "ANCIENT"
        self.stage = "decision"
        self.options = [RunOption("RELIC", payload=r, relic_id=RELIC_ID[r] + 1) for r in picks]

    def _open_map(self):
        if self.row == self.map["rows"] - 1:
            # Enter Act Boss
            self._enter_combat("boss", self.bosses[self.boss_phase])
            return
        kids = sorted(self.map["edges"][self.row][self.col])
        self.screen = "MAP"
        self.stage = "decision"
        self.options = []
        for nc in kids:
            nr = self.row + 1
            rt = self.map["rtype"][(nr, nc)]
            sub = self.map["sub"][(nr, nc)]
            self.options.append(RunOption(
                "MAP", payload=(nr, nc),
                nums=(ROOM_IDX[rt] / 7.0, sub[0] / 8.0, sub[1] / 6.0, sub[2] / 3.0, sub[3] / 10.0, sub[6] / 15.0),
            ))

    def _open_card_reward(self, source: str):
        if source in RARITIES:
            cards = self._draw_cards("hallway", 3, fixed_rarity=source)
        else:
            cards = self._draw_cards(source, 3)
        self.screen = "CARD_REWARD"
        self.stage = "decision"
        self.options = [RunOption("SKIP")] + [
            RunOption("CARD", payload=(cid, up), card_id=CARD_ID[cid] + 1, upgrade=up) for cid, up in cards
        ]

    def _open_rest(self):
        self.screen = "REST"
        self.stage = "decision"
        heal_amt = max(1, int(round(self.max_hp * HEAL_REST)))
        self.options = [RunOption("HEAL", payload=heal_amt, nums=(heal_amt / max(1, self.max_hp), self.hp / max(1, self.max_hp), 0, 0, 0, 0))]
        seen = set()
        for idx, c in enumerate(self.deck):
            if c.upgrade < CARD_META.get(c.cid, {}).get("max_upgrade", 0) and (c.cid, c.upgrade) not in seen:
                seen.add((c.cid, c.upgrade))
                self.options.append(RunOption("UPGRADE", payload=idx, card_id=CARD_ID[c.cid] + 1, upgrade=c.upgrade))
                if len(self.options) >= MAX_OPTIONS:
                    break

    def _open_shop(self):
        # Generate shop inventory once per visit (C3)
        items = []
        sale = self.rng.randrange(5)
        for i, ty in enumerate(("Attack", "Attack", "Skill", "Skill", "Power")):
            r = self._roll_card_rarity("shop")
            for rr in RARITIES[RARITIES.index(r):] + RARITIES[:RARITIES.index(r)]:
                cands = CARD_POOLS.get((self.character, rr, ty), ())
                if cands:
                    cid = self.rng.choice(cands)
                    pr = int(CARD_PRICE[rr] * self.rng.uniform(0.95, 1.05) * (0.5 if i == sale else 1.0))
                    items.append(("CARD", cid, pr))
                    break
        for rr in ("Uncommon", "Rare"):
            cands = CARD_POOLS.get(("COLORLESS", rr, None), ())
            if cands:
                cid = self.rng.choice(cands)
                pr = int(CARD_PRICE[rr] * 1.15 * self.rng.uniform(0.95, 1.05))
                items.append(("CARD", cid, pr))
        for i in range(3):
            rr = "Shop" if i == 2 else None
            rid = self._draw_relic(rr)
            if rid:
                pr = int(RELIC_PRICE.get(rr or "Uncommon", 225) * self.rng.uniform(0.85, 1.15))
                items.append(("RELIC", rid, pr))
        for _ in range(3):
            pid = self._draw_potion()
            if pid:
                pr = int(POTION_PRICE["Uncommon"] * self.rng.uniform(0.95, 1.05))
                items.append(("POTION", pid, pr))
        self._shop_items = items
        self._shop_removed = False
        self._refresh_shop_options()

    def _refresh_shop_options(self):
        self.screen = "SHOP"
        self.stage = "decision"
        opts = [RunOption("SKIP")]  # LEAVE shop
        for idx, (kind, eid, pr) in enumerate(self._shop_items):
            if pr > self.gold:
                continue
            if kind == "POTION" and len(self.potions) >= self.max_potion_slots:
                continue
            if kind == "CARD":
                opts.append(RunOption("CARD", payload=("shop", idx, eid, pr), card_id=CARD_ID[eid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            elif kind == "RELIC":
                opts.append(RunOption("RELIC", payload=("shop", idx, eid, pr), relic_id=RELIC_ID[eid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            elif kind == "POTION":
                opts.append(RunOption("POTION", payload=("shop", idx, eid, pr), potion_id=POTION_ID[eid] + 1, price=pr, nums=(pr / 300.0, 0, 0, 0, 0, 0)))
            if len(opts) >= MAX_OPTIONS - 1:
                break
        rem_cost = 100 + 50 * self.removals
        if not self._shop_removed and self.gold >= rem_cost and len(self.deck) > 1:
            # Offer removing the lowest-value starter/curse card (or best removal target)
            rem_idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith(("STRIKE_", "DEFEND_")) and c.upgrade == 0), 0)
            c = self.deck[rem_idx]
            opts.append(RunOption("REMOVE", payload=("shop_rem", rem_idx, rem_cost), card_id=CARD_ID[c.cid] + 1, price=rem_cost, nums=(rem_cost / 300.0, 0, 0, 0, 0, 0)))
        self.options = opts[:MAX_OPTIONS]

    def _event_allowed(self, ev: dict) -> bool:
        if ev["id"] in self.visited_events:
            return False
        cond = ev.get("condition") or {}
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
        if "min_basic_strikes" in cond:
            if sum(1 for c in self.deck if c.cid.startswith("STRIKE_")) < cond["min_basic_strikes"]:
                return False
        if "min_basic_defends" in cond:
            if sum(1 for c in self.deck if c.cid.startswith("DEFEND_")) < cond["min_basic_defends"]:
                return False
        if cond.get("has_basic"):
            if not any(c.cid.startswith(("STRIKE_", "DEFEND_")) for c in self.deck):
                return False
        if "min_removable" in cond:
            rem = sum(1 for c in self.deck if CARD_META.get(c.cid, {}).get("rarity") not in ("Quest", "Curse") and c.cid != "ASCENDERS_BANE")
            if rem < cond["min_removable"]:
                return False
        if "min_transformable" in cond:
            tr = sum(1 for c in self.deck if CARD_META.get(c.cid, {}).get("rarity") not in ("Quest", "Curse") and c.cid != "ASCENDERS_BANE")
            if tr < cond["min_transformable"]:
                return False
        if "min_tradable_relics" in cond:
            trad = sum(1 for r in self.relics[1:] if r not in EVENT_PET_RELICS)
            if trad < cond["min_tradable_relics"]:
                return False
        if cond.get("deck_enchantable"):
            if not any(c.enchant is None for c in self.deck):
                return False
        if cond.get("no_event_pet"):
            if any(r in EVENT_PET_RELICS for r in self.relics):
                return False
        if "not_ancient" in cond:
            if self.ancient == str(cond["not_ancient"]).upper():
                return False
        return True

    def _build_event_options(self, ev_id: str, raw_opts: list[dict]):
        eid = EVENT_ID.get(ev_id, 0) + 1
        self.screen = "EVENT"
        self.stage = "decision"
        self.options = []
        for o in raw_opts[:MAX_OPTIONS]:
            efs = o.get("effects") or []
            g_d, hp_d, mhp_d, has_rel, has_card, has_fight = 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
            cid_tok, rid_tok = 0, 0
            for ef in efs:
                if "gold" in ef:
                    v = ef["gold"]
                    g_d += (v[0] + v[1]) * 0.5 if isinstance(v, list) else float(v)
                if "hp" in ef:
                    v = ef["hp"]
                    hp_d += (v[0] + v[1]) * 0.5 if isinstance(v, list) else float(v)
                if "hp_frac" in ef:
                    hp_d += float(ef["hp_frac"]) * self.max_hp
                if "max_hp" in ef:
                    mhp_d += float(ef["max_hp"])
                if "relic" in ef:
                    has_rel = 1.0
                    if isinstance(ef["relic"], str) and ef["relic"] in RELIC_ID and not rid_tok:
                        rid_tok = RELIC_ID[ef["relic"]] + 1
                if "relic_random" in ef or "relic_one_of" in ef:
                    has_rel = 1.0
                if "card_add" in ef:
                    has_card = 1.0
                    if isinstance(ef["card_add"], str) and ef["card_add"] in CARD_ID and not cid_tok:
                        cid_tok = CARD_ID[ef["card_add"]] + 1
                if "card_add_random" in ef or "card_add_one_of" in ef or "card_upgrade" in ef or "card_upgrade_random" in ef:
                    has_card = 1.0
                if "fight" in ef:
                    has_fight = 1.0
            self.options.append(RunOption(
                "EVENT", payload=(ev_id, efs), card_id=cid_tok, relic_id=rid_tok, event_id=eid,
                nums=(g_d / 100.0, hp_d / 40.0, mhp_d / 15.0, has_rel, has_card, has_fight),
            ))

    def _open_event(self):
        cands = [e for e in EVENTS_BY_ACT[self.act_name] if self._event_allowed(e)]
        if not cands:
            self._open_map()
            return
        ev = self.rng.choice(cands)
        self.visited_events.add(ev["id"])
        # Special factored minigame: CrystalSphere (exact mathematical 11x11 Bayes/geometric solver!)
        if ev["id"] == "CrystalSphere":
            cost = 50 + self.rng.randint(1, 49)
            eid = EVENT_ID["CrystalSphere"] + 1
            debt_cid = CARD_ID.get("DEBT", 0) + 1 if "DEBT" in CARD_ID else 0
            self.screen = "EVENT"
            self.stage = "decision"
            opts = []
            if self.gold >= cost:
                opts.append(RunOption(
                    "EVENT", payload=("CrystalSphere", [{"crystal_sphere": ("gold", cost, 3, False)}]),
                    event_id=eid, price=cost, nums=(-cost / 100.0, 0.0, 0.0, 0.0, 1.0, 0.0),
                ))
                opts.append(RunOption(
                    "EVENT", payload=("CrystalSphere", [{"crystal_sphere": ("gold", cost, 3, True)}]),
                    event_id=eid, price=cost, nums=(-cost / 100.0, 0.0, 0.0, 0.0, 0.5, 0.0),
                ))
            # PaymentPlan: add Debt curse, 6 clicks (exact 2-probe theorem guarantees 100% Relic in greedy mode!)
            opts.append(RunOption(
                "EVENT", payload=("CrystalSphere", [{"crystal_sphere": ("debt", 0, 6, False)}]),
                card_id=debt_cid, event_id=eid, nums=(0.0, 0.0, 0.0, 1.0, 1.0, 0.0),
            ))
            opts.append(RunOption(
                "EVENT", payload=("CrystalSphere", [{"crystal_sphere": ("debt", 0, 6, True)}]),
                card_id=debt_cid, event_id=eid, nums=(0.0, 0.0, 0.0, 0.9, 0.5, 0.0),
            ))
            self.options = opts
            return
        self._build_event_options(ev["id"], ev["options"])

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
                self.gold += 10
            elif it.kind == "GOLD_30":
                self.gold += 30
            elif it.kind == "CURSE_DOUBT":
                self._add_card("DOUBT")

    def _apply_event_effects(self, payload) -> bool:
        """Apply event effects; returns True if a nested sub-choice screen was opened."""
        ev_id, effects = payload if isinstance(payload, tuple) else ("", payload)
        for ef in effects:
            if "crystal_sphere" in ef:
                self._run_crystal_sphere(*ef["crystal_sphere"])
                continue
            if "chance" in ef:
                branch = ef.get("then") or [] if self.rng.random() < float(ef["chance"]) else (ef.get("else") or [])
                if branch and self._apply_event_effects((ev_id, branch)):
                    return True
                if self.stage != "decision":
                    return False
                continue
            if "choice" in ef and ef["choice"]:
                self._build_event_options(ev_id, ef["choice"])
                return True
            if "gold" in ef:
                v = ef["gold"]
                d = self.rng.randint(v[0], v[1]) if isinstance(v, list) else int(v)
                self.gold = max(0, self.gold + d)
            if "gold_set" in ef:
                self.gold = max(0, int(ef["gold_set"]))
            if "max_hp" in ef:
                self._gain_max_hp(int(ef["max_hp"]))
            if "hp" in ef:
                v = ef["hp"]
                d = self.rng.randint(v[0], v[1]) if isinstance(v, list) else int(v)
                self.hp = min(self.max_hp, self.hp + d)
            if "hp_frac" in ef:
                self.hp = min(self.max_hp, self.hp + int(round(float(ef["hp_frac"]) * self.max_hp)))
            if "relic" in ef:
                self._add_relic(ef["relic"])
            if "relic_one_of" in ef and ef["relic_one_of"]:
                cands = [r for r in ef["relic_one_of"] if r in RELIC_ID and r not in self.relics]
                if cands:
                    self._add_relic(self.rng.choice(cands))
            if "relic_random" in ef:
                spec = ef["relic_random"]
                rar = spec.get("rarity") if isinstance(spec, dict) else None
                self._add_relic(self._draw_relic(rar))
            if "relic_remove" in ef and len(self.relics) > 1:
                rem = [i for i, r in enumerate(self.relics) if i > 0 and r not in EVENT_PET_RELICS]
                if rem:
                    self.relics.pop(self.rng.choice(rem))
            if "potion_random" in ef:
                self._add_potion_or_queue(self._draw_potion())
            if "potion_remove" in ef and self.potions:
                self.potions.pop(self.rng.randrange(len(self.potions)))
            if "card_add" in ef:
                c = ef["card_add"]
                if isinstance(c, str):
                    self._add_card(c)
            if "card_add_one_of" in ef and ef["card_add_one_of"]:
                cands = [c for c in ef["card_add_one_of"] if c in CARD_ID]
                if cands:
                    self._add_card(self.rng.choice(cands))
            if "card_add_random" in ef:
                spec = ef["card_add_random"]
                pool_n = spec.get("pool") if isinstance(spec, dict) else None
                rar = spec.get("rarity") if isinstance(spec, dict) else None
                cards = self._draw_cards("hallway", 1, pool_name=pool_n, fixed_rarity=rar)
                if cards:
                    self._add_card(*cards[0])
            if "card_remove" in ef and len(self.deck) > 1:
                rem_idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith(("STRIKE_", "DEFEND_"))), 0)
                self.deck.pop(rem_idx)
            if "card_upgrade_random" in ef or "card_upgrade" in ef:
                ups = [c for c in self.deck if c.upgrade < CARD_META.get(c.cid, {}).get("max_upgrade", 0)]
                if ups:
                    self.rng.choice(ups).upgrade += 1
            if "card_downgrade_random" in ef:
                dns = [c for c in self.deck if c.upgrade > 0]
                if dns:
                    self.rng.choice(dns).upgrade -= 1
            if "card_transform" in ef and self.deck:
                idx = next((i for i, c in enumerate(self.deck) if c.cid.startswith(("STRIKE_", "DEFEND_"))), 0)
                cards = self._draw_cards("hallway", 1)
                if cards:
                    self.deck[idx] = DeckCard(*cards[0])
            if "fight" in ef:
                enc = ef["fight"]
                if isinstance(enc, str) and enc in ENC_ID:
                    self._enter_combat("hallway", enc)
                    return False
        if self.hp <= 0:
            self.hp = 0
            self.done = True
            self.won = False
            self.stage = "done"
        return False

    def _open_potion_swap(self, pid: str):
        self.screen = "POTION_SWAP"
        self.stage = "decision"
        self.options = [RunOption("SKIP", payload=pid, potion_id=POTION_ID[pid] + 1)] + [
            RunOption("POTION", payload=(k, pid), potion_id=POTION_ID[cur] + 1, nums=(k / 4.0, 0, 0, 0, 0, 0))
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
        self._open_map()

    def _pick_encounter(self, kind: str) -> str:
        if kind == "hallway":
            if self.weak_left > 0:
                self.weak_left -= 1
                p = P.pool(self.act_name, "weak")
            else:
                p = P.pool(self.act_name, "regular")
        else:
            p = P.pool(self.act_name, kind)
        fresh = [e for e in p if e not in self.used_encounters]
        if not fresh:
            self.used_encounters -= set(p)
            fresh = list(p)
        enc = self.rng.choice(fresh)
        self.used_encounters.add(enc)
        return enc

    def _enter_combat(self, kind: str, encounter: str):
        self.combat_seed_ctr += 1
        rels = []
        for r in self.relics:
            pname = _relic_prop_name(r)
            if pname and r in self.relic_props:
                val = bool(self.relic_props[r]) if SETUP_RELIC_PERIOD.get(r, 1) == 0 else int(self.relic_props[r])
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
            "deck": [c.to_scenario() for c in self.deck],
            "relics": rels,
            "potions": [{"id": p, "slot": i} for i, p in enumerate(self.potions)],
        }
        self.pending_combat = dict(kind=kind, scenario=sc, seed=self.rng.randrange(1 << 31))
        self.stage = "combat"

    def apply_combat_result(self, won: bool, hp_end: int, pots_kept_mask: int, max_hp_delta: int = 0,
                            gold_delta: int = 0, pots_gained: int = 0, deck_gain: int = 0,
                            extra_rewards: int = 0, relic_end_vals: np.ndarray | None = None):
        """Apply realized or sampled combat outcome and advance to post-combat rewards / next act."""
        assert self.pending_combat is not None
        kind = self.pending_combat["kind"]
        self.pending_combat = None
        self.combats_fought += 1
        if not won:
            self.hp = 0
            self.done = True
            self.won = False
            self.stage = "done"
            return
        self.max_hp = max(1, self.max_hp + int(max_hp_delta))
        self.hp = max(1, min(self.max_hp, int(hp_end)))
        self.gold = max(0, self.gold + int(gold_delta))
        # Update potions from kept bitmask
        kept = [p for i, p in enumerate(self.potions) if (int(pots_kept_mask) >> i) & 1]
        self.potions = kept
        for _ in range(max(0, int(pots_gained))):
            if len(self.potions) < self.max_potion_slots:
                p = self._draw_potion()
                if p:
                    self.potions.append(p)
        # Update persistent setup-relic counters/flags
        if relic_end_vals is not None:
            for r_i, rname in enumerate(SETUP_RELIC_NAME):
                v = int(round(float(relic_end_vals[r_i])))
                if v >= 0 and rname in self.relics:
                    self.relic_props[rname] = v
        # Permanent deck upgrades (Scythe / Lesson Learned / etc.)
        for _ in range(max(0, int(deck_gain))):
            ups = [c for c in self.deck if c.upgrade < CARD_META.get(c.cid, {}).get("max_upgrade", 0)]
            if ups:
                self.rng.choice(ups).upgrade += 1
        # Encounter rewards (C2, C4, C10)
        lo, hi = GOLD_RANGE[kind]
        self.gold += int(self.rng.randint(lo, hi) * POVERTY)
        if kind == "boss":
            if self.act == 2:
                if self.boss_phase == 0 and len(self.bosses) >= 2:
                    # A10 double boss: immediately fight Boss #2 with no heal!
                    self.boss_phase = 1
                    self._enter_combat("boss", self.bosses[1])
                    return
                # Beat Act 3 double boss -> RUN VICTORY!
                self.done = True
                self.won = True
                self.stage = "done"
                return
            # Act 0/1 boss victory -> boss card reward, then advance act (with 80% missing-HP heal)
            self.post_combat_queue.append(("CARD_REWARD", "boss"))
            self._after_boss_advance = True
            self._drain_queue_or_map()
            return
        self._after_boss_advance = False
        if kind == "elite":
            self._add_relic(self._draw_relic())
        # Potion drop roll (C4)
        p_chance = self.potion_chance + (POTION_ELITE if kind == "elite" else 0.0)
        if self.rng.random() < p_chance:
            self.potion_chance -= POTION_STEP
            self._add_potion_or_queue(self._draw_potion())
        else:
            self.potion_chance += POTION_STEP
        self.post_combat_queue.append(("CARD_REWARD", kind))
        for _ in range(max(0, int(extra_rewards))):
            self.post_combat_queue.append(("CARD_REWARD", "hallway"))
        self._drain_queue_or_map()

    def step(self, action_idx: int):
        """Take one macro decision on the current screen."""
        assert self.stage == "decision" and 0 <= action_idx < len(self.options), (self.stage, action_idx, len(self.options))
        opt = self.options[action_idx]
        scr = self.screen
        if scr == "ANCIENT":
            self._add_relic(opt.payload)
            self._open_map()
        elif scr == "MAP":
            self.row, self.col = opt.payload
            self.floor += 1
            rt = self.map["rtype"][(self.row, self.col)]
            if rt == "?":
                # Unknown room roll (C5)
                u = self.rng.random()
                pm, pt, ps = self.unknown_odds["M"], self.unknown_odds["T"], (0.0 if self.last_room == "S" else self.unknown_odds["S"])
                if "JUZU_BRACELET" in self.relics:
                    pm = 0.0
                if u < pm:
                    rt = "M"
                    self.unknown_odds["M"] = 0.10
                    self.unknown_odds["T"] += 0.02
                    self.unknown_odds["S"] += 0.03
                elif u < pm + pt:
                    rt = "T"
                    self.unknown_odds["T"] = 0.02
                    self.unknown_odds["M"] += 0.10
                    self.unknown_odds["S"] += 0.03
                elif u < pm + pt + ps:
                    rt = "S"
                    self.unknown_odds["S"] = 0.03
                    self.unknown_odds["M"] += 0.10
                    self.unknown_odds["T"] += 0.02
                else:
                    rt = "?"
                    self.unknown_odds["M"] += 0.10
                    self.unknown_odds["T"] += 0.02
                    self.unknown_odds["S"] += 0.03
            self.last_room = rt
            if rt == "M":
                self._enter_combat("hallway", self._pick_encounter("hallway"))
            elif rt == "E":
                self._enter_combat("elite", self._pick_encounter("elite"))
            elif rt == "R":
                self._open_rest()
            elif rt == "S":
                self._open_shop()
            elif rt == "T":
                lo, hi = GOLD_RANGE["treasure"]
                self.gold += int(self.rng.randint(lo, hi) * POVERTY)
                self._add_relic(self._draw_relic())
                self._open_map()
            else:
                self._open_event()
        elif scr == "CARD_REWARD":
            if opt.kind == "CARD":
                cid, up = opt.payload
                self._add_card(cid, up)
            if getattr(self, "_after_boss_advance", False) and not self.post_combat_queue:
                self._after_boss_advance = False
                # Act transition heal: 80% of missing HP (C9)
                self.hp = min(self.max_hp, self.hp + int(round((self.max_hp - self.hp) * HEAL_ANCIENT)))
                self._start_act(self.act + 1)
            else:
                self._drain_queue_or_map()
        elif scr == "REST":
            if opt.kind == "HEAL":
                self.hp = min(self.max_hp, self.hp + int(opt.payload))
            elif opt.kind == "UPGRADE":
                self.deck[int(opt.payload)].upgrade += 1
            self._open_map()
        elif scr == "SHOP":
            if opt.kind == "SKIP":
                self._open_map()
            elif opt.kind == "REMOVE":
                _, rem_idx, cost = opt.payload
                self.gold -= cost
                self.removals += 1
                self._shop_removed = True
                self.deck.pop(rem_idx)
                self._refresh_shop_options()
            else:
                _, idx, eid, cost = opt.payload
                self.gold -= cost
                self._shop_items.pop(idx)
                if opt.kind == "CARD":
                    self._add_card(eid, 0)
                elif opt.kind == "RELIC":
                    self._add_relic(eid)
                elif opt.kind == "POTION":
                    self.potions.append(eid)
                self._refresh_shop_options()
        elif scr == "EVENT":
            opened_sub = self._apply_event_effects(opt.payload)
            if not opened_sub and self.stage == "decision":
                self._drain_queue_or_map()
        elif scr == "POTION_SWAP":
            if opt.kind == "POTION":
                slot, pid = opt.payload
                self.potions[slot] = pid
            self._drain_queue_or_map()
        return self


# ---- Pluggable Combat Backends ----

class HeuristicBackend:
    """Zero-dependency fast mock combat resolver for unit tests & throughput benchmarks."""

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list=None, rng: np.random.Generator | None = None):
        rng = rng or np.random.default_rng(0)
        for env in envs:
            kind = env.pending_combat["kind"]
            p_win = 0.92 if kind == "hallway" else (0.80 if kind == "elite" else 0.72)
            won = bool(rng.random() < p_win)
            dmg = int(rng.integers(2, 16 if kind == "hallway" else 28))
            hp_end = max(1, env.hp - dmg) if won else 0
            mask = (1 << len(env.potions)) - 1
            if won and env.potions and rng.random() < 0.25:
                mask &= ~(1 << int(rng.integers(0, len(env.potions))))
            env.apply_combat_result(won=won, hp_end=hp_end, pots_kept_mask=mask)


class PredictorBackend:
    """Fast batched surrogate combat backend using a Stage 4/5 EntityTransformer (~1,000+ runs/s on GPU)."""

    def __init__(self, net, device=None, shuffles: int = 2, batch: int = 2048):
        import torch
        from model import DEV, EntityTransformer
        self.net = net.eval()
        self.device = device or DEV
        self.shuffles = shuffles
        self.batch = batch
        self.is_eg = isinstance(net, EntityTransformer) and net.entity_goals
        self.is_tx = isinstance(net, EntityTransformer)
        self._seed = 1000

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list: dict[str, np.ndarray] | None = None, rng: np.random.Generator | None = None):
        import torch
        if not envs:
            return
        rng = rng or np.random.default_rng(0)
        scens = [e.pending_combat["scenario"] for e in envs]
        n = len(scens)
        fs = sts2.FightStarts(scens)
        self._seed += self.shuffles
        obs_all = np.concatenate([fs.observe(self._seed + s)[0].copy() for s in range(self.shuffles)], axis=0)
        probs = np.empty((len(obs_all), H.NC), np.float32)
        res_pred = np.zeros((len(obs_all), H.N_GLOBAL_W if self.is_eg else H.N_RES), np.float32)
        pk_prob = np.full((len(obs_all), MAX_POTIONS), 0.75, np.float32)
        sr_prob = np.zeros((len(obs_all), len(SETUP_RELICS)), np.float32)

        with torch.no_grad():
            for b in range(0, len(obs_all), self.batch):
                ot = torch.from_numpy(obs_all[b:b + self.batch]).to(self.device)
                if self.is_eg:
                    gt = None
                    if goals_list is not None:
                        idx = np.arange(b, min(b + self.batch, len(obs_all))) % n
                        gt = {k: torch.from_numpy(v[idx]).to(self.device) for k, v in goals_list.items()}
                    mt = torch.ones((len(ot), sts2.ACTIONS), dtype=torch.uint8, device=self.device)
                    _lg, _v, ol, rn, pk_l, sr_l = self.net(ot, mt, goals=gt, resources=True)
                    probs[b:b + self.batch] = torch.softmax(ol.float(), 1).cpu().numpy()
                    res_pred[b:b + self.batch] = rn.float().cpu().numpy() * H.GLOBAL_SCALE[None, :]
                    pk_prob[b:b + self.batch] = torch.sigmoid(pk_l.float()).cpu().numpy()
                    sr_prob[b:b + self.batch] = torch.sigmoid(sr_l.float()).cpu().numpy()
                else:
                    ol = self.net.heads_out(ot)
                    probs[b:b + self.batch] = torch.softmax(ol.float(), 1).cpu().numpy()

        P_avg = probs.reshape(self.shuffles, n, H.NC).mean(0)
        R_avg = res_pred.reshape(self.shuffles, n, -1).mean(0)
        PK_avg = pk_prob.reshape(self.shuffles, n, MAX_POTIONS).mean(0)
        SR_avg = sr_prob.reshape(self.shuffles, n, len(SETUP_RELICS)).mean(0)

        # Sample realized outcomes from predicted distributions
        cdf = np.cumsum(P_avg, axis=1)
        u = rng.random(n)
        cls = np.clip((cdf < u[:, None]).sum(1), 0, H.NC - 1)
        for i, env in enumerate(envs):
            won = bool(cls[i] > 0)
            hp_end = int(round(H.CENTERS0[cls[i]])) if won else 0
            # Sample per-slot potion survival
            kept_mask = 0
            for k in range(len(env.potions)):
                if rng.random() < PK_avg[i, k]:
                    kept_mask |= (1 << k)
            # Sample setup-relic end counters
            rel_vals = np.full(len(SETUP_RELICS), -1.0, np.float32)
            for r_i, (rid, per) in enumerate(SETUP_RELICS):
                rname = NAMES["relic"][rid]
                if rname in env.relics:
                    tgt = int(round(float(goals_list["relic_goals"][i, r_i, 0]))) if (goals_list is not None) else (per - 1 if per > 1 else 0)
                    if rng.random() < SR_avg[i, r_i]:
                        rel_vals[r_i] = float(tgt)
                    else:
                        rel_vals[r_i] = float(1 if per == 0 else int(rng.integers(0, max(per, 1))))
            if self.is_eg:
                pots_g = int(round(max(0.0, float(R_avg[i, 0]))))
                mhp_d = int(round(float(R_avg[i, 1])))
                gold_d = int(round(float(R_avg[i, 2])))
                deck_g = int(round(max(0.0, float(R_avg[i, 4]))))
                extra_r = int(round(max(0.0, float(R_avg[i, 5]))))
            else:
                pots_g = mhp_d = gold_d = deck_g = extra_r = 0
            env.apply_combat_result(
                won=won, hp_end=hp_end, pots_kept_mask=kept_mask,
                max_hp_delta=mhp_d, gold_delta=gold_d, pots_gained=pots_g,
                deck_gain=deck_g, extra_rewards=extra_r, relic_end_vals=rel_vals,
            )


class RealCombatBackend:
    """Exact sts2sim combat backend for true A10 run evaluation & Dyna outer-loop trajectory collection."""

    def __init__(self, net, device=None, use_search: bool = False, M: int = 3, K: int = 8, cover: bool = False, exact_turn: bool = False, batch: int = 256, record: bool = False):
        from model import DEV, EntityTransformer
        self.net = net.eval()
        self.device = device or DEV
        self.use_search = use_search
        self.M, self.K, self.cover, self.exact_turn = M, K, cover, exact_turn
        self.batch = batch
        self.record = record
        self.is_eg = isinstance(net, EntityTransformer) and net.entity_goals
        self.recorded_scenarios: list[dict] = []

    def resolve_batch(self, envs: list[MacroRunEnv], goals_list: dict[str, np.ndarray] | None = None, rng: np.random.Generator | None = None):
        import torch
        if not envs:
            return
        scens = [e.pending_combat["scenario"] for e in envs]
        if self.record:
            for i, sc in enumerate(scens):
                rec = dict(sc)
                if goals_list is not None:
                    rec["_goals"] = {k: goals_list[k][i].tolist() for k in goals_list}
                self.recorded_scenarios.append(rec)
        n = len(scens)
        if self.use_search:
            from fastsearch import FastSearch
            from .shadow import goals_to_worth
            fs = FastSearch(self.net, M=self.M, K=self.K, cover=self.cover, exact_turn=self.exact_turn, hp_cap=True,
                            roots=min(256, max(1, n)), groups=1, amp=(self.device.type == "cuda"),
                            pot_cost=0.06, stolen_cost=0.1, gold_cost=0.0005, maxhp_cost=0.008)
            seeds = np.array([e.pending_combat["seed"] for e in envs], np.uint64)
            worth = goals_to_worth(goals_list, envs) if goals_list is not None else None
            res = fs.run(scens, np.arange(n, dtype=np.uint32), seeds, worth=worth)
            for i, env in enumerate(envs):
                won = bool(res[i, 1] in (1, 5))
                hp_end = int(round(res[i, 6])) if won else 0
                kept_mask = int(res[i, 7])
                env.apply_combat_result(won=won, hp_end=hp_end, pots_kept_mask=kept_mask)
            return

        # Fast batched pure-greedy combat rollout in sts2.VecEnv
        vec = sts2.VecEnv(n, scens, seed=int(envs[0].pending_combat["seed"]), max_steps=300, round_robin=True, turn_cap=H.TURN_CAP)
        obs, mask = vec.reset()
        g_t = {k: torch.from_numpy(v).to(self.device) for k, v in goals_list.items()} if (self.is_eg and goals_list is not None) else None
        finished = np.zeros(n, bool)
        out_rows = [None] * n
        with torch.no_grad():
            for _ in range(305):
                if finished.all():
                    break
                acts = np.zeros(n, np.int32)
                active = np.flatnonzero(~finished)
                for b in range(0, len(active), self.batch):
                    idx = active[b:b + self.batch]
                    ot = torch.from_numpy(obs[idx]).to(self.device)
                    mt = torch.from_numpy(mask[idx]).to(self.device)
                    if self.is_eg and g_t is not None:
                        gb = {k: v[idx] for k, v in g_t.items()}
                        lg = self.net(ot, mt, value=False, goals=gb)[0]
                    else:
                        lg = self.net(ot, mt, value=False)[0]
                    acts[idx] = lg.argmax(1).cpu().numpy().astype(np.int32)
                obs, mask, _, done, info = vec.step(acts)
                newly = (~finished) & (done > 0)
                if newly.any():
                    ei = vec.episode_info()
                    er = vec.episode_resources()
                    eg = vec.episode_goals()
                    for i in np.flatnonzero(newly):
                        oc = int(info["outcome"][i])
                        won = oc in (1, 5)
                        out_rows[i] = dict(
                            won=won, hp_end=int(ei["hp_end_abs"][i]), pots_kept_mask=int(eg[i, 1]),
                            max_hp_delta=int(er[i, 2]), gold_delta=int(er[i, 3]), pots_gained=int(er[i, 1]),
                            deck_gain=int(er[i, 5]), extra_rewards=int(er[i, 6]), relic_end_vals=eg[i, 2:].copy(),
                        )
                        finished[i] = True
        for i, env in enumerate(envs):
            row = out_rows[i] or dict(won=False, hp_end=0, pots_kept_mask=0)
            env.apply_combat_result(**row)


class VecMacroEnv:
    """Vectorized manager for N parallel MacroRunEnvs with batched combat resolution & auto-reset."""

    def __init__(self, n_envs: int, backend, seed: int = 0, character: str | None = None):
        self.n = n_envs
        self.backend = backend
        self.rng = np.random.default_rng(seed)
        self.character = character
        self.ep_ctr = 0
        self.envs = [MacroRunEnv(seed=self._next_seed(), character=character) for _ in range(n_envs)]
        self._resolve_combats()

    def _next_seed(self) -> int:
        self.ep_ctr += 1
        return int(self.rng.integers(0, 1 << 31))

    def _resolve_combats(self, shadow_fn=None):
        """Resolve any pending combats in batches until all envs are at a macro decision (or reset after done)."""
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

    def step(self, actions: np.ndarray, shadow_fn=None):
        """Step all N macro envs, batch-resolve any combats, auto-reset finished runs, return (rewards, dones, info)."""
        rewards = np.zeros(self.n, np.float32)
        dones = np.zeros(self.n, np.uint8)
        ep_wins, ep_acts, ep_floors = [], [], []
        for i, a in enumerate(actions):
            self.envs[i].step(int(a))
            if self.envs[i].done:
                dones[i] = 1
                rewards[i] = 1.0 if self.envs[i].won else 0.0
                ep_wins.append(1.0 if self.envs[i].won else 0.0)
                ep_acts.append(self.envs[i].act)
                ep_floors.append(self.envs[i].floor)
        for i, won, act, floor, _cf in self._resolve_combats(shadow_fn=shadow_fn):
            dones[i] = 1
            rewards[i] = 1.0 if won else 0.0
            ep_wins.append(1.0 if won else 0.0)
            ep_acts.append(act)
            ep_floors.append(floor)
        for i in range(self.n):
            if dones[i]:
                self.envs[i].reset(seed=self._next_seed(), character=self.character)
        return rewards, dones, dict(wins=ep_wins, acts=ep_acts, floors=ep_floors)
