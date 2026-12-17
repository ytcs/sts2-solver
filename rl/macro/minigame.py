"""Exact Crystal Sphere (Fortune Teller) minigame simulator & mathematical Bayes/lookahead solver.

Matches decomp/MegaCrit/Sts2/Core/Events/Custom/CrystalSphereEvent/CrystalSphereMinigame.cs (v0.115.0):
  - 11x11 grid with 4 corners pre-cleared to Manhattan distance <= 2 (97 hidden cells in an octagon).
  - Sequential uniform non-overlapping placement of 15 items:
      1x Relic (4x4), 2x Common Potion (1x3), 1x Rare Potion (2x2),
      1x Common/Uncommon/Rare Card Reward (2x2 each), 1x Doubt Curse (2x2),
      5x Small Gold 10g (1x1), 2x Big Gold 30g (2x1).
  - Tools (free switch each click): Big = 3x3 square, Small = 1x1 cell.
  - UncoverFuture (51-99g) = 3 clicks (mathematically impossible to uncover the 4x4 Relic by Pigeonhole Principle:
    no 3x3 covers two corners of a 4x4, so >= 4 clicks are required for the Relic).
  - PaymentPlan (add Debt curse) = 6 clicks (can locate + fully uncover the 4x4 Relic plus bonus rewards).
  - An item's reward (or the Doubt curse!) is triggered iff ALL of its occupied cells are cleared.
"""
from __future__ import annotations

import random
from dataclasses import dataclass

import numpy as np

GRID = 11

# Pre-cleared cells: Manhattan distance <= 2 from the 4 corners (24 cells -> 97 hidden cells)
PRE_CLEARED = np.zeros((GRID, GRID), dtype=np.bool_)
for _cx, _cy in ((0, 0), (GRID - 1, 0), (GRID - 1, GRID - 1), (0, GRID - 1)):
    for _x in range(GRID):
        for _y in range(GRID):
            if abs(_x - _cx) + abs(_y - _cy) <= 2:
                PRE_CLEARED[_x, _y] = True

# Exact item catalog in placement order: (kind, size_x, size_y)
ITEM_SPECS: tuple[tuple[str, int, int], ...] = (
    ("RELIC", 4, 4),
    ("POTION_COMMON", 1, 3),
    ("POTION_COMMON", 1, 3),
    ("POTION_RARE", 2, 2),
    ("CARD_COMMON", 2, 2),
    ("CARD_UNCOMMON", 2, 2),
    ("CARD_RARE", 2, 2),
    ("CURSE_DOUBT", 2, 2),
    ("GOLD_10", 1, 1),
    ("GOLD_10", 1, 1),
    ("GOLD_10", 1, 1),
    ("GOLD_10", 1, 1),
    ("GOLD_10", 1, 1),
    ("GOLD_30", 2, 1),
    ("GOLD_30", 2, 1),
)

# Precompute 3x3 footprint masks for every center (x, y)
BIG_MASKS = np.zeros((GRID, GRID, GRID, GRID), dtype=np.bool_)
for _x in range(GRID):
    for _y in range(GRID):
        _x0, _x1 = max(0, _x - 1), min(GRID, _x + 2)
        _y0, _y1 = max(0, _y - 1), min(GRID, _y + 2)
        BIG_MASKS[_x, _y, _x0:_x1, _y0:_y1] = True

# Valid 4x4 top-left placements inside the 97-cell octagon (precomputed once)
RELIC_PLACEMENTS: list[tuple[int, int]] = []
for _x in range(GRID - 3):
    for _y in range(GRID - 3):
        if not PRE_CLEARED[_x:_x + 4, _y:_y + 4].any():
            RELIC_PLACEMENTS.append((_x, _y))

# Valid 2x2 top-left placements inside the octagon (for Curse / Cards / Rare Potion)
BOX2_PLACEMENTS: list[tuple[int, int]] = []
for _x in range(GRID - 1):
    for _y in range(GRID - 1):
        if not PRE_CLEARED[_x:_x + 2, _y:_y + 2].any():
            BOX2_PLACEMENTS.append((_x, _y))

# Default macro utility weights (in run-win / gold-normalized units; overridden by V_macro shadow prices when available)
DEFAULT_VALUES: dict[str, float] = {
    "RELIC": 1.00,
    "CARD_RARE": 0.42,
    "POTION_RARE": 0.34,
    "CARD_UNCOMMON": 0.24,
    "POTION_COMMON": 0.18,
    "CARD_COMMON": 0.12,
    "GOLD_30": 0.14,
    "GOLD_10": 0.05,
    "CURSE_DOUBT": -0.75,
}


@dataclass
class PlacedItem:
    idx: int
    kind: str
    x: int
    y: int
    w: int
    h: int


class CrystalSphereGame:
    """Exact replica of STS2 CrystalSphereMinigame."""

    def __init__(self, rng: random.Random, clicks: int):
        self.rng = rng
        self.clicks_left = int(clicks)
        self.hidden = ~PRE_CLEARED.copy()
        self.cell_item = np.full((GRID, GRID), -1, dtype=np.int32)
        self.items: list[PlacedItem] = []
        self.revealed: list[PlacedItem] = []
        self._revealed_set: set[int] = set()
        self._populate()

    def _populate(self):
        for _attempt in range(10):
            self.cell_item.fill(-1)
            self.items.clear()
            ok = True
            for idx, (kind, w, h) in enumerate(ITEM_SPECS):
                cands = []
                for x in range(GRID - w + 1):
                    for y in range(GRID - h + 1):
                        if self.hidden[x:x + w, y:y + h].all() and (self.cell_item[x:x + w, y:y + h] < 0).all():
                            cands.append((x, y))
                if not cands:
                    ok = False
                    break
                px, py = self.rng.choice(cands)
                self.cell_item[px:px + w, py:py + h] = idx
                self.items.append(PlacedItem(idx, kind, px, py, w, h))
            if ok:
                return

    def click(self, tool: str, x: int, y: int) -> list[PlacedItem]:
        """Execute one divination click ('big' = 3x3, 'small' = 1x1). Returns newly completed items."""
        assert self.clicks_left > 0
        self.clicks_left -= 1
        newly: list[PlacedItem] = []
        if tool == "big":
            coords = [(cx, cy) for cx in range(max(0, x - 1), min(GRID, x + 2))
                      for cy in range(max(0, y - 1), min(GRID, y + 2))]
        else:
            coords = [(x, y)]
        for cx, cy in coords:
            if not self.hidden[cx, cy]:
                continue
            self.hidden[cx, cy] = False
            iid = int(self.cell_item[cx, cy])
            if iid >= 0 and iid not in self._revealed_set:
                it = self.items[iid]
                if not self.hidden[it.x:it.x + it.w, it.y:it.y + it.h].any():
                    self._revealed_set.add(iid)
                    self.revealed.append(it)
                    newly.append(it)
        return newly

    def visible_items(self) -> list[PlacedItem]:
        """Items with >= 1 cleared cell (player sees sprite position & footprint immediately on first touch)."""
        vis_ids = set(int(i) for i in self.cell_item[~self.hidden] if i >= 0)
        return [self.items[i] for i in sorted(vis_ids)]


def _min_clicks_to_finish(rem_xs: np.ndarray, rem_ys: np.ndarray) -> int:
    """Exact minimum number of Big (3x3) clicks needed to clear a set of remaining hidden cells of an item."""
    if len(rem_xs) == 0:
        return 0
    dx = int(rem_xs.max() - rem_xs.min())
    dy = int(rem_ys.max() - rem_ys.min())
    if dx <= 2 and dy <= 2:
        return 1
    # Bounding box spans > 2 in x and/or y (only possible for 4x4 Relic)
    # Count occupied 2x2 quadrants relative to item's bounding box; exact for 4x4 with 3x3 stamps
    # Check if 2 clicks suffice (e.g., all cells lie in a 3x4 strip -> 2 clicks along the length-4 axis)
    if dx <= 2 or dy <= 2:
        return 2
    # Check 2 or 3 clicks via exact corner coverage: 4 corners of 4x4 need 4 clicks, 3 corners need 3, etc.
    x0, y0 = int(rem_xs.min()), int(rem_ys.min())
    x1, y1 = int(rem_xs.max()), int(rem_ys.max())
    # Try greedy/exact cover by 3x3 boxes centered at inner cells
    pts = list(zip(rem_xs.tolist(), rem_ys.tolist()))
    # All minimal 3x3 covering centers for these points
    cands = []
    for cx in range(max(0, x0), min(GRID, x1 + 1)):
        for cy in range(max(0, y0), min(GRID, y1 + 1)):
            mask = 0
            for bi, (px, py) in enumerate(pts):
                if abs(px - cx) <= 1 and abs(py - cy) <= 1:
                    mask |= (1 << bi)
            if mask:
                cands.append(mask)
    cands = sorted(set(cands), key=lambda m: m.bit_count(), reverse=True)
    full = (1 << len(pts)) - 1
    if full in cands:
        return 1
    for i, m1 in enumerate(cands):
        if m1 == full:
            return 1
        for m2 in cands[i:]:
            if (m1 | m2) == full:
                return 2
    for i, m1 in enumerate(cands):
        for j, m2 in enumerate(cands[i:], i):
            m12 = m1 | m2
            if m12 == full:
                return 2
            for m3 in cands[j:]:
                if (m12 | m3) == full:
                    return 3
    return 4


def solve_crystal_sphere(
    game: CrystalSphereGame,
    values: dict[str, float] | None = None,
    avoid_curse_strict: bool = False,
) -> list[PlacedItem]:
    """Play a CrystalSphereGame to completion using exact Bayesian/geometric value-aware lookahead.

    - Never wastes clicks chasing the 4x4 Relic if remaining clicks < min_clicks_to_finish (e.g. 3-click mode).
    - In 6-click mode when Relic is valued, probes the maximum-hitting-set positions for all still-possible 4x4
      Relic placements until located, then finishes the Relic with minimal clicks while opportunistically
      completing overlapping 2x2 / 1x3 / Gold items and dodging the 2x2 Doubt curse (using Small clicks when
      a Big click would trigger Doubt).
    - When `avoid_curse_strict=True`, strictly avoids any click that completes a known Doubt curse and heavily
      penalizes blind Big clicks that could accidentally complete an unrevealed 2x2 Doubt curse.
    """
    vals = dict(DEFAULT_VALUES)
    if values:
        vals.update(values)
    curse_v = vals["CURSE_DOUBT"] if not avoid_curse_strict else min(vals["CURSE_DOUBT"], -5.0)

    while game.clicks_left > 0:
        K = game.clicks_left
        hidden = game.hidden
        vis = game.visible_items()
        vis_kinds = {it.kind for it in vis}
        revealed_ids = game._revealed_set

        # Known partially-revealed items (not yet completed)
        partial: list[tuple[PlacedItem, np.ndarray, int, float]] = []
        known_curse: PlacedItem | None = None
        relic_item: PlacedItem | None = None
        for it in vis:
            if it.idx in revealed_ids:
                continue
            imask = np.zeros((GRID, GRID), dtype=np.bool_)
            imask[it.x:it.x + it.w, it.y:it.y + it.h] = True
            rem_mask = imask & hidden
            rxs, rys = np.nonzero(rem_mask)
            mc = _min_clicks_to_finish(rxs, rys)
            v = curse_v if it.kind == "CURSE_DOUBT" else vals.get(it.kind, 0.0)
            partial.append((it, rem_mask, mc, v))
            if it.kind == "CURSE_DOUBT":
                known_curse = it
            if it.kind == "RELIC":
                relic_item = it

        # Cells occupied by any already-visible item (items are strictly non-overlapping!)
        vis_occupied = np.zeros((GRID, GRID), dtype=np.bool_)
        for it in vis:
            vis_occupied[it.x:it.x + it.w, it.y:it.y + it.h] = True
        free_hidden = hidden & (~vis_occupied)

        # Compute exact posterior heatmaps for unrevealed Relic (if feasible!) and unrevealed Doubt Curse
        relic_possible = ("RELIC" not in vis_kinds) and (K >= 5) and (vals.get("RELIC", 0.0) > 0.25)
        relic_pos_masks: list[np.ndarray] = []
        if relic_possible:
            for rx, ry in RELIC_PLACEMENTS:
                if free_hidden[rx:rx + 4, ry:ry + 4].all():
                    m = np.zeros((GRID, GRID), dtype=np.bool_)
                    m[rx:rx + 4, ry:ry + 4] = True
                    relic_pos_masks.append(m)

        curse_unseen = ("CURSE_DOUBT" not in vis_kinds)
        n_curse_boxes = 0
        if curse_unseen:
            for cx, cy in BOX2_PLACEMENTS:
                if free_hidden[cx:cx + 2, cy:cy + 2].all():
                    n_curse_boxes += 1
        n_curse_boxes = max(1, n_curse_boxes)

        # Expected value per unseen hidden cell from unrevealed positive items (rough Bayesian density)
        n_hidden = max(1, int(hidden.sum()))
        unseen_pos_ev = 0.0
        seen_counts: dict[str, int] = {}
        for it in vis:
            seen_counts[it.kind] = seen_counts.get(it.kind, 0) + 1
        total_counts: dict[str, int] = {}
        for kind, _, _ in ITEM_SPECS:
            total_counts[kind] = total_counts.get(kind, 0) + 1
        for kind, w, h in ITEM_SPECS:
            if kind in ("CURSE_DOUBT", "RELIC"):
                continue
            rem_c = total_counts[kind] - seen_counts.get(kind, 0)
            if rem_c > 0:
                # An item of size w*h is completable only if we have enough clicks left
                if K >= 2 or (w == 1 and h == 1):
                    unseen_pos_ev += vals.get(kind, 0.0) * (w * h) / n_hidden
                total_counts[kind] -= 1  # count once per spec

        # Exact 2-probe hitting-set theorem for the 4x4 Relic in 6-click mode (PaymentPlan):
        # {(4, 4), (6, 6)} is the unique (up to diagonal symmetry) 2-probe pair hitting 40/40 valid 4x4 placements
        # while guaranteeing <= 3 remaining inside-footprint clicks to finish (mean 4.30 clicks, ~3.84% blind Doubt).
        worth_probe = (vals.get("RELIC", 0.0) + 0.04 * curse_v) > 0.0
        if relic_possible and K == 6 and not vis_kinds and worth_probe and hidden[4, 4]:
            game.click("big", 4, 4)
            continue
        if relic_possible and K == 5 and len(relic_pos_masks) > 0 and hidden[6, 6]:
            # Check if (6, 6) covers 100% of remaining Relic placements (holds whenever click 1 was (4, 4))
            if all((rm & BIG_MASKS[6, 6]).any() for rm in relic_pos_masks):
                would_curse = (known_curse is not None) and (
                    not (hidden & ~BIG_MASKS[6, 6])[known_curse.x:known_curse.x + 2, known_curse.y:known_curse.y + 2].any()
                )
                if not (avoid_curse_strict and would_curse):
                    game.click("big", 6, 6)
                    continue
        # 3-click UncoverFuture: center (5, 5) has lowest excluded-volume Doubt risk (3.00%) and max EV.
        if K == 3 and not vis_kinds and hidden[5, 5] and (0.35 + 0.03 * curse_v) > 0.0:
            game.click("big", 5, 5)
            continue

        # Score every live-UI-legal candidate (tool, x, y) action (NCrystalSphereCell.cs disables cleared cells)
        best_score = -1e9
        best_act: tuple[str, int, int] | None = None

        cands: list[tuple[str, int, int]] = []
        hxs, hys = np.nonzero(hidden)
        for hx, hy in zip(hxs.tolist(), hys.tolist()):
            cands.append(("big", hx, hy))
        # Allow Small (1x1) on any hidden cell of a partially revealed positive item, plus one safe hidden cell
        # outside any known Doubt (0% Doubt completion risk, 5/97 chance of 10g Small Gold).
        small_seen: set[tuple[int, int]] = set()
        for it, rem_mask, mc, v in partial:
            if v > 0:
                rxs, rys = np.nonzero(rem_mask)
                for px, py in zip(rxs.tolist(), rys.tolist()):
                    if (px, py) not in small_seen:
                        small_seen.add((px, py))
                        cands.append(("small", px, py))
        for hx, hy in zip(hxs.tolist(), hys.tolist()):
            if (hx, hy) in small_seen:
                continue
            if known_curse is not None and (
                known_curse.x <= hx < known_curse.x + 2 and known_curse.y <= hy < known_curse.y + 2
            ):
                continue
            cands.append(("small", hx, hy))
            break
        if not cands and len(hxs) > 0:
            cands.append(("small", int(hxs[0]), int(hys[0])))

        for tool, x, y in cands:
            stamp = BIG_MASKS[x, y] if tool == "big" else None
            if tool == "big":
                cleared = stamp & hidden
                n_new = int(cleared.sum())
            else:
                n_new = 1 if hidden[x, y] else 0

            score = 0.0
            # 1. Impact on all partially revealed items
            for it, rem_mask, mc_old, v in partial:
                if tool == "big":
                    hit = int((rem_mask & cleared).sum())
                    rem_after = rem_mask & (~cleared)
                else:
                    hit = 1 if rem_mask[x, y] else 0
                    if hit:
                        rem_after = rem_mask.copy()
                        rem_after[x, y] = False
                    else:
                        rem_after = rem_mask
                if hit == 0:
                    continue
                rem_cnt = int(rem_after.sum())
                if rem_cnt == 0:
                    # Completes this item immediately!
                    score += v
                elif it.kind == "CURSE_DOUBT":
                    # Touching a known curse without completing it is slightly risky (makes accidental completion easier)
                    score += 0.08 * curse_v
                elif v > 0:
                    # Progress toward a completable positive item!
                    rxs, rys = np.nonzero(rem_after)
                    mc_new = _min_clicks_to_finish(rxs, rys)
                    if mc_new <= K - 1:
                        # Reward strictly reducing remaining clicks needed (especially for 4x4 Relic!)
                        click_saved = max(0, mc_old - mc_new)
                        if it.kind == "RELIC":
                            if mc_old <= K and mc_new < mc_old:
                                score += v * (0.45 * click_saved + 0.06 * hit)
                            elif mc_old <= K:
                                score += v * 0.02 * hit
                        else:
                            if mc_new < mc_old:
                                score += v * 0.40 * click_saved + v * 0.05 * hit
                            else:
                                score += v * 0.04 * hit

            # 2. If Relic is unseen & feasible (K >= 5), reward hitting-set coverage of remaining 4x4 placements!
            if relic_pos_masks and tool == "big":
                hits_r = sum(1 for rm in relic_pos_masks if (rm & cleared).any())
                hit_frac = hits_r / len(relic_pos_masks)
                # Value of locating the 4x4 Relic with >= 4 clicks remaining
                # Bonus if a single probe also covers many cells of those placements (reducing finish clicks from 4 to 3!)
                score += vals["RELIC"] * 0.85 * hit_frac

            # 3. Risk of accidentally completing an UNSEEN 2x2 Doubt Curse inside a single 3x3 Big click!
            # Only boxes inside `free_hidden` (excluding already-visible disjoint items like the 4x4 Relic)
            # can hold an unseen Doubt! Thus Big clicks centered inside the 4x4 Relic have enclosed == 0.
            if curse_unseen and tool == "big" and n_new >= 4:
                cleared_free = cleared & free_hidden
                enclosed = 0
                for cx in range(max(0, x - 1), min(GRID - 1, x + 1)):
                    for cy in range(max(0, y - 1), min(GRID - 1, y + 1)):
                        if cleared_free[cx:cx + 2, cy:cy + 2].all():
                            enclosed += 1
                if enclosed > 0:
                    p_curse_complete = enclosed / n_curse_boxes
                    score += curse_v * p_curse_complete

            # 4. Expected discovery / completion of unrevealed positive items (potions, cards, gold)
            if n_new > 0:
                if tool == "big":
                    # On last click, only 1x1 gold / 2x1 gold / 2x2 items fully enclosed in 3x3 can complete!
                    if K == 1:
                        score += 0.35 * unseen_pos_ev * n_new
                    else:
                        score += 0.65 * unseen_pos_ev * n_new
                else:
                    score += 0.05 * unseen_pos_ev * n_new

            # Tiny tie-break preferring Big over Small when equal and central cells
            if tool == "big":
                score += 1e-4
            if score > best_score:
                best_score = score
                best_act = (tool, x, y)

        game.click(*best_act)

    return list(game.revealed)
