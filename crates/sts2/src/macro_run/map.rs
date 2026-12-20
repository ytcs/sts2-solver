use super::data::{ACT_ROOMS, ROOM_A, ROOM_E, ROOM_M, ROOM_Q, ROOM_R, ROOM_S, ROOM_T};

pub const MAX_MAP_ROWS: usize = 17;
pub const MAP_COLS: usize = 7;
pub const MAX_MAP_TOK: usize = 64;

#[derive(Clone, Debug)]
pub struct ActMap {
    /// Total rows including row 0 (Ancient) and row `rows - 1` (last room before Boss).
    pub rows: usize,
    /// Room type per `(r, c)`: `0..8` (`ROOM_M..ROOM_B`), `255` = inactive.
    pub rtype: [[u8; MAP_COLS]; MAX_MAP_ROWS],
    /// Outgoing edges `(r, c) -> (r+1, c + dc)` bitmask: bit 0 = dc=-1, bit 1 = dc=0, bit 2 = dc=+1.
    pub edges: [[u8; MAP_COLS]; MAX_MAP_ROWS],
    /// Subtree lookahead stats per `(r, c)`: `[elites, rests, shops, unknowns, monsters, treasures, depth]`.
    pub sub: [[[u8; 7]; MAP_COLS]; MAX_MAP_ROWS],
}

impl ActMap {
    pub fn generate(act_idx: usize, rng: &mut u64) -> ActMap {
        let n_rooms = ACT_ROOMS[act_idx.min(3)];
        let rows = n_rooms + 1; // row 0 = Ancient, rows 1..=n_rooms = rooms
        let mut rtype = [[255u8; MAP_COLS]; MAX_MAP_ROWS];
        let mut edges = [[0u8; MAP_COLS]; MAX_MAP_ROWS];
        let mut active = [[false; MAP_COLS]; MAX_MAP_ROWS];

        active[0][3] = true;
        rtype[0][3] = ROOM_A;

        // Generate 7 paths matching StandardActMap.cs (with crossing prevention)
        let mut starts = [0usize; 7];
        for p in 0..7 {
            let mut c = next_usize(rng, MAP_COLS);
            if p == 1 && c == starts[0] {
                c = (c + 1 + next_usize(rng, MAP_COLS - 1)) % MAP_COLS;
            }
            starts[p] = c;
            active[1][c] = true;
            // Connect Ancient (0, 3) -> row 1 via virtual row-0 fanout stored in active[1]
            let mut cur = c;
            for r in 1..n_rooms {
                let lo = cur.saturating_sub(1);
                let hi = (cur + 1).min(MAP_COLS - 1);
                let mut cands = [0usize; 3];
                let mut nc = 0usize;
                for nxt in lo..=hi {
                    // No-crossing check against existing edges at row r
                    let crosses = (nxt < cur && edges[r][nxt] & 4 != 0)
                        || (nxt > cur && edges[r][nxt] & 1 != 0);
                    if !crosses {
                        cands[nc] = nxt;
                        nc += 1;
                    }
                }
                let nxt = if nc > 0 { cands[next_usize(rng, nc)] } else { cur };
                let bit = match nxt as isize - cur as isize {
                    -1 => 1u8,
                    0 => 2u8,
                    _ => 4u8,
                };
                edges[r][cur] |= bit;
                active[r + 1][nxt] = true;
                cur = nxt;
            }
        }

        // MapPathPruning (matches MapPathPruning.cs: prune redundant middle edges when a node has >=2 incoming and >=2 outgoing)
        for r in 2..n_rooms {
            for c in 0..MAP_COLS {
                if !active[r][c] {
                    continue;
                }
                let out_deg = edges[r][c].count_ones();
                if out_deg < 2 {
                    continue;
                }
                // Count incoming edges to (r, c)
                let mut in_deg = 0u32;
                for dc in [-1isize, 0, 1] {
                    let pc = c as isize + dc;
                    if (0..MAP_COLS as isize).contains(&pc) {
                        let bit = match -dc { -1 => 1, 0 => 2, _ => 4 };
                        if edges[r - 1][pc as usize] & bit != 0 {
                            in_deg += 1;
                        }
                    }
                }
                if in_deg >= 2 && next_f32(rng) < 0.35 {
                    // Drop one edge whose target still has another incoming edge
                    for (b_i, dc) in [(0u8, -1isize), (1, 0), (2, 1)] {
                        if edges[r][c] & (1 << b_i) == 0 {
                            continue;
                        }
                        let tc = (c as isize + dc) as usize;
                        let mut tgt_in = 0u32;
                        for d2 in [-1isize, 0, 1] {
                            let pc = tc as isize + d2;
                            if (0..MAP_COLS as isize).contains(&pc) {
                                let b2 = match -d2 { -1 => 1, 0 => 2, _ => 4 };
                                if edges[r][pc as usize] & b2 != 0 {
                                    tgt_in += 1;
                                }
                            }
                        }
                        if tgt_in >= 2 {
                            edges[r][c] &= !(1 << b_i);
                            break;
                        }
                    }
                }
            }
        }

        // Fixed rows: row 1 = M, treasure row = T (9 / 8 / 7), last row = R
        let treasure_row = match n_rooms {
            15 => 9,
            14 => 8,
            _ => 7,
        };
        let mut free_nodes: Vec<(usize, usize)> = Vec::with_capacity(64);
        for r in 1..rows {
            for c in 0..MAP_COLS {
                if !active[r][c] {
                    continue;
                }
                if r == 1 {
                    rtype[r][c] = ROOM_M;
                } else if r == treasure_row {
                    rtype[r][c] = ROOM_T;
                } else if r == n_rooms {
                    rtype[r][c] = ROOM_R;
                } else {
                    free_nodes.push((r, c));
                }
            }
        }

        // Exact STS2 A10 room counts (`MapPointTypeCounts.cs` + A1 `SwarmingElites`: round(5*1.6)=8 elites!)
        let nf = free_nodes.len();
        let n_re = (if n_rooms <= 13 { 5 + next_usize(rng, 2) } else { 6 + next_usize(rng, 2) }).min(nf);
        let n_sh = 3usize.min(nf);
        let n_el = 8usize.min(nf);
        let n_un = (if n_rooms >= 15 { 10 + next_usize(rng, 5) } else { 9 + next_usize(rng, 5) }).min(nf);
        // Priority placement order matching StandardActMap.cs: Rest -> Shop -> Elite -> Unknown
        let mut bag: Vec<u8> = Vec::with_capacity(nf);
        for _ in 0..n_re { bag.push(ROOM_R); }
        for _ in 0..n_sh.min(nf.saturating_sub(bag.len())) { bag.push(ROOM_S); }
        for _ in 0..n_el.min(nf.saturating_sub(bag.len())) { bag.push(ROOM_E); }
        for _ in 0..n_un.min(nf.saturating_sub(bag.len())) { bag.push(ROOM_Q); }
        while bag.len() < nf { bag.push(ROOM_M); }

        // Shuffle free_nodes and place with STS2 constraints:
        // E >= row 6, R >= row 5 & r < n_rooms - 2 (no rests on last 2 rows before final Rest!), no adjacent E/R/S, sibling uniqueness
        for i in (1..free_nodes.len()).rev() {
            let j = next_usize(rng, i + 1);
            free_nodes.swap(i, j);
        }
        for &(r, c) in &free_nodes {
            rtype[r][c] = ROOM_M;
        }
        for &rt in &bag {
            if rt == ROOM_M {
                continue;
            }
            let mut placed = false;
            // Pass 1: enforce all constraints incl. sibling uniqueness
            for &(r, c) in &free_nodes {
                if rtype[r][c] != ROOM_M { continue; }
                if rt == ROOM_E && r < 6 { continue; }
                if rt == ROOM_R && (r < 5 || r + 2 >= n_rooms) { continue; }
                if matches!(rt, ROOM_E | ROOM_R | ROOM_S) && has_adj_same(r, c, rt, &rtype, &edges, rows) { continue; }
                if has_sibling_same(r, c, rt, &rtype, &edges) { continue; }
                rtype[r][c] = rt;
                placed = true;
                break;
            }
            // Pass 2: relax sibling uniqueness, keep adjacency & row bounds
            if !placed {
                for &(r, c) in &free_nodes {
                    if rtype[r][c] != ROOM_M { continue; }
                    if rt == ROOM_E && r < 6 { continue; }
                    if rt == ROOM_R && (r < 5 || r + 2 >= n_rooms) { continue; }
                    if matches!(rt, ROOM_E | ROOM_R | ROOM_S) && has_adj_same(r, c, rt, &rtype, &edges, rows) { continue; }
                    rtype[r][c] = rt;
                    placed = true;
                    break;
                }
            }
            // Pass 3: relax adjacency if needed, keep row bounds
            if !placed {
                for &(r, c) in &free_nodes {
                    if rtype[r][c] == ROOM_M && (rt != ROOM_E || r >= 6) && (rt != ROOM_R || (r >= 5 && r + 1 < n_rooms)) {
                        rtype[r][c] = rt;
                        break;
                    }
                }
            }
        }

        let mut map = ActMap { rows, rtype, edges, sub: [[[0; 7]; MAP_COLS]; MAX_MAP_ROWS] };
        map.compute_subtrees();
        map
    }

    /// Exact `GoldenPathActMap.cs` (for `GoldenCompass`): 16-room single-lane path (4 Rest, 2 Treasure, 2 Elite, 1 Shop, 4 Unknown, 3 Monster).
    pub fn generate_golden_path(act_idx: usize, rng: &mut u64) -> ActMap {
        let n_rooms = ACT_ROOMS[act_idx.min(3)];
        let rows = n_rooms + 1;
        let mut rtype = [[255u8; MAP_COLS]; MAX_MAP_ROWS];
        let mut edges = [[0u8; MAP_COLS]; MAX_MAP_ROWS];
        rtype[0][3] = ROOM_A;
        let treasure_row = match n_rooms { 15 => 9, 14 => 8, _ => 7 };
        for r in 1..rows {
            if r + 1 < rows {
                edges[r][3] = 2; // straight center column
            }
            rtype[r][3] = if r == 1 {
                ROOM_M
            } else if r == treasure_row {
                ROOM_T
            } else if r == n_rooms {
                ROOM_R
            } else {
                ROOM_M
            };
        }
        // Assign remaining center-lane rooms: 1 extra Treasure, 2 Elite, 3 Rest (4 total), 1 Shop, 4 Unknown, rest Monster
        let mut free_r: Vec<usize> = (2..n_rooms).filter(|&r| r != treasure_row).collect();
        for i in (1..free_r.len()).rev() {
            let j = next_usize(rng, i + 1);
            free_r.swap(i, j);
        }
        let picks = [ROOM_T, ROOM_S, ROOM_E, ROOM_E, ROOM_R, ROOM_R, ROOM_R, ROOM_Q, ROOM_Q, ROOM_Q, ROOM_Q];
        for (&r, &rt) in free_r.iter().zip(picks.iter()) {
            rtype[r][3] = rt;
        }
        let mut map = ActMap { rows, rtype, edges, sub: [[[0; 7]; MAP_COLS]; MAX_MAP_ROWS] };
        map.compute_subtrees();
        map
    }

    pub fn next_options(&self, row: usize, col: usize) -> Vec<(usize, usize)> {
        let mut out = Vec::with_capacity(MAP_COLS);
        if row == 0 {
            for c in 0..MAP_COLS {
                if self.rtype[1][c] != 255 {
                    out.push((1, c));
                }
            }
            return out;
        }
        if row + 1 >= self.rows {
            return out;
        }
        let m = self.edges[row][col];
        for (bit, dc) in [(1u8, -1isize), (2, 0), (4, 1)] {
            if m & bit != 0 {
                let nc = (col as isize + dc) as usize;
                if nc < MAP_COLS && self.rtype[row + 1][nc] != 255 {
                    out.push((row + 1, nc));
                }
            }
        }
        out
    }

    pub fn reachable_from(&self, row: usize, col: usize) -> Vec<(u8, u8)> {
        let mut seen = [[false; MAP_COLS]; MAX_MAP_ROWS];
        let mut q = Vec::with_capacity(MAX_MAP_TOK);
        if row == 0 {
            for c in 0..MAP_COLS {
                if self.rtype[1][c] != 255 {
                    seen[1][c] = true;
                    q.push((1u8, c as u8));
                }
            }
        } else {
            for (nr, nc) in self.next_options(row, col) {
                seen[nr][nc] = true;
                q.push((nr as u8, nc as u8));
            }
        }
        let mut head = 0;
        while head < q.len() {
            let (r, c) = (q[head].0 as usize, q[head].1 as usize);
            head += 1;
            if r + 1 >= self.rows {
                continue;
            }
            let m = self.edges[r][c];
            for (bit, dc) in [(1u8, -1isize), (2, 0), (4, 1)] {
                if m & bit != 0 {
                    let nc = (c as isize + dc) as usize;
                    if nc < MAP_COLS && self.rtype[r + 1][nc] != 255 && !seen[r + 1][nc] {
                        seen[r + 1][nc] = true;
                        q.push(((r + 1) as u8, nc as u8));
                    }
                }
            }
        }
        q.sort_unstable();
        q
    }

    pub fn compute_subtrees(&mut self) {
        self.sub = [[[0; 7]; MAP_COLS]; MAX_MAP_ROWS];
        for r in (1..self.rows).rev() {
            for c in 0..MAP_COLS {
                let rt = self.rtype[r][c];
                if rt == 255 {
                    continue;
                }
                let mut best = [0u8; 7];
                if r + 1 < self.rows {
                    let m = self.edges[r][c];
                    for (bit, dc) in [(1u8, -1isize), (2, 0), (4, 1)] {
                        if m & bit != 0 {
                            let nc = (c as isize + dc) as usize;
                            if nc < MAP_COLS && self.rtype[r + 1][nc] != 255 {
                                let ch = self.sub[r + 1][nc];
                                for k in 0..7 {
                                    best[k] = best[k].max(ch[k]);
                                }
                            }
                        }
                    }
                }
                match rt {
                    ROOM_E => best[0] = best[0].saturating_add(1),
                    ROOM_R => best[1] = best[1].saturating_add(1),
                    ROOM_S => best[2] = best[2].saturating_add(1),
                    ROOM_Q => best[3] = best[3].saturating_add(1),
                    ROOM_M => best[4] = best[4].saturating_add(1),
                    ROOM_T => best[5] = best[5].saturating_add(1),
                    _ => {}
                }
                best[6] = best[6].saturating_add(1);
                self.sub[r][c] = best;
            }
        }
        let mut s0 = [0u8; 7];
        for c in 0..MAP_COLS {
            if self.rtype[1][c] != 255 {
                for k in 0..7 {
                    s0[k] = s0[k].max(self.sub[1][c][k]);
                }
            }
        }
        self.sub[0][3] = s0;
    }
}

fn has_sibling_same(r: usize, c: usize, rt: u8, rtype: &[[u8; MAP_COLS]; MAX_MAP_ROWS], edges: &[[u8; MAP_COLS]; MAX_MAP_ROWS]) -> bool {
    if r <= 1 {
        return false;
    }
    for dc_p in [-1isize, 0, 1] {
        let pc = c as isize + dc_p;
        if !(0..MAP_COLS as isize).contains(&pc) {
            continue;
        }
        let bit_to_me = match -dc_p { -1 => 1u8, 0 => 2, _ => 4 };
        let em = edges[r - 1][pc as usize];
        if em & bit_to_me == 0 {
            continue;
        }
        for (bit, dc_c) in [(1u8, -1isize), (2, 0), (4, 1)] {
            if em & bit != 0 {
                let sib = (pc + dc_c) as usize;
                if sib != c && sib < MAP_COLS && rtype[r][sib] == rt {
                    return true;
                }
            }
        }
    }
    false
}

fn has_adj_same(r: usize, c: usize, rt: u8, rtype: &[[u8; MAP_COLS]; MAX_MAP_ROWS], edges: &[[u8; MAP_COLS]; MAX_MAP_ROWS], rows: usize) -> bool {
    if r > 1 {
        for dc in [-1isize, 0, 1] {
            let pc = c as isize + dc;
            if (0..MAP_COLS as isize).contains(&pc) {
                let bit = match -dc { -1 => 1, 0 => 2, _ => 4 };
                if edges[r - 1][pc as usize] & bit != 0 && rtype[r - 1][pc as usize] == rt {
                    return true;
                }
            }
        }
    }
    if r + 1 < rows {
        let m = edges[r][c];
        for (bit, dc) in [(1u8, -1isize), (2, 0), (4, 1)] {
            if m & bit != 0 {
                let nc = (c as isize + dc) as usize;
                if nc < MAP_COLS && rtype[r + 1][nc] == rt {
                    return true;
                }
            }
        }
    }
    false
}

#[inline]
pub fn splitmix64(state: &mut u64) -> u64 {
    *state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    let mut z = *state;
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

#[inline]
pub fn next_usize(state: &mut u64, n: usize) -> usize {
    if n <= 1 { return 0; }
    (splitmix64(state) as usize) % n
}

#[inline]
pub fn next_f32(state: &mut u64) -> f32 {
    ((splitmix64(state) >> 40) as f32) * (1.0 / ((1u64 << 24) as f32))
}

#[inline]
pub fn next_range_i32(state: &mut u64, lo: i32, hi: i32) -> i32 {
    if hi <= lo { return lo; }
    lo + next_usize(state, (hi - lo + 1) as usize) as i32
}
