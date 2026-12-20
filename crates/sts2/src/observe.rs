// Contract: exactly what a human player sees; hidden state (pile order, RNG streams) never reaches the observation (tests/observe.rs).
use crate::content;
use crate::dec::Dec;
use crate::defs::*;
use crate::hooks::{Kind, Me};
use crate::state::*;
use crate::engine::{LOOK_H, LOOK_NODES};
use crate::types::*;

pub const OBS_MAX_ENEMIES: usize = if V4 { MAX_CREATURES } else { 8 };
pub const OBS_MAX_PILE: usize = 64;
pub const OBS_MAX_CANDS: usize = 64;
pub const OBS_POWERS: usize = if V4 { MAX_POWERS } else { 16 };
pub const OBS_INTENTS: usize = 3;

pub const CARD_F: usize = if V4 { 16 } else { 15 };
pub const POWER_F: usize = 3;
pub const ENEMY_F: usize = 8 + OBS_POWERS * POWER_F + OBS_INTENTS * 3 + 4;
const GLOBAL_F: usize = 10;
const PLAYER_F: usize = 8 + OBS_POWERS * POWER_F;
const RELIC_F: usize = OBS_RELICS * 2;
const POTION_F: usize = MAX_POTIONS * 2;
const REGENT_F: usize = MAX_HAND + OBS_MAX_CANDS;
const DECISION_F: usize = 8 + OBS_MAX_CANDS * (CARD_F + 1);
pub const OSTY_F: usize = 4 + OBS_POWERS * POWER_F + MAX_HAND;
pub const ORB_F: usize = 3;
pub const ORBS_F: usize = MAX_ORBS * ORB_F + 1;
pub const LOOK_F: usize = OBS_MAX_ENEMIES * LOOK_H * (LOOK_NODES + 1);
pub const MOVE_STATE_F: usize = 2;
pub const ENEMY_MOVES_F: usize = OBS_MAX_ENEMIES * MOVE_STATE_F;
pub const DEC_SOURCE_F: usize = 2;
pub const PLAYED_F: usize = CARD_F + 2;

// v3 (feature `obs_v3`) = the v2 bytes unchanged + a tail.
pub const CX_DERIVED: usize = 10;

/// Visible incoming attack hits on the player this enemy turn, one entry per hit (the last entry absorbs any overflow).
pub struct Hits {
    pub d: [i32; 64],
    pub n: usize,
}

impl Hits {
    pub fn push(&mut self, x: i32) {
        if self.n < self.d.len() {
            self.d[self.n] = x;
            self.n += 1;
        } else {
            self.d[self.n - 1] = self.d[self.n - 1].saturating_add(x);
        }
    }
}
pub const CX_F: usize = OBS_POWERS + 2 + CX_DERIVED;
pub const OBS_CREATURES: usize = 1 + OBS_MAX_ENEMIES + 1;
pub const CARDX_F: usize = 2 + 2 * 3;
pub const HAND_TGT_F: usize = MAX_HAND * OBS_MAX_ENEMIES;
pub const PILEX_N: usize = 32;
pub const PILEX_F: usize = if V4 { 13 } else { 9 };
pub const RELICX_F: usize = 2;
pub const V3_TAIL: usize =
    OBS_CREATURES * CX_F + (MAX_HAND + OBS_MAX_CANDS + 1) * CARDX_F + HAND_TGT_F + 3 * PILEX_N * PILEX_F + OBS_RELICS * RELICX_F;
// v4 (feature `obs_v4`, implies `obs_v3`, MAX_POTIONS 9) = the v3 row + what each enemy's death does (`death_x`).
pub const DEATH_F: usize = 10;
// v4 caps equal the state's containers (lossless); v4 adds `enchant_status` to a card row and the shown cost / keywords /
// replay / enchant status to a pile_x row.
const V4: bool = true;
/// gold, melody tags (3), marked pile_x rows (3), History counters (8), this turn's log entries per kind, the log's totals per kind, its 5 counters.
pub const PLAYERX_F: usize = 1 + 3 + 3 + 8 + 2 * crate::engine::HKIND_COUNT + 5;
pub const ARROW_F: usize = MAX_ARROWS;
/// One pet per pet relic (`pets_forge.rs`: Byrdpip, Byrdine, Wuppy, Pael's Legion); Osty has its own section.
pub const OBS_PETS: usize = 4;
pub const PET_F: usize = 4 + OBS_POWERS * POWER_F;
pub const V4_TAIL: usize = OBS_MAX_ENEMIES * DEATH_F + PLAYERX_F + ARROW_F + OBS_PETS * PET_F + OBS_RELICS + KNOWN_TOP_MAX * CARD_F;
pub const OBS_VERSION: usize = 4;
pub const OBS_SIZE: usize = OBS_SIZE_V2 + V3_TAIL + V4_TAIL;

pub mod death_kind {
    pub const REVIVE: f32 = 1.0;
    pub const DEATH_BLOW: f32 = 2.0;
    pub const SPAWN: f32 = 3.0;
    pub const PARTNER_BUFF: f32 = 4.0;
}

pub const OBS_SIZE_V2: usize = GLOBAL_F
    + PLAYER_F
    + RELIC_F
    + POTION_F
    + MAX_HAND * CARD_F
    + OBS_MAX_PILE * 2 * 3
    + 3
    + OBS_MAX_ENEMIES * ENEMY_F
    + DECISION_F
    + REGENT_F
    + OSTY_F
    + ORBS_F
    + LOOK_F
    + ENEMY_MOVES_F
    + DEC_SOURCE_F
    + PLAYED_F;

const _: () = assert!(OBS_MAX_CANDS == crate::engine::MAX_PICK);

struct W<'a> {
    out: &'a mut [f32],
    i: usize,
}

impl W<'_> {
    #[inline(always)]
    fn f(&mut self, v: f32) {
        self.out[self.i] = v;
        self.i += 1;
    }
    #[inline(always)]
    fn n(&mut self, v: i32) {
        self.f(v as f32)
    }
    #[inline(always)]
    fn zeros(&mut self, n: usize) {
        self.i += n;
    }
}

macro_rules! prof {
    ($k:expr, $t:ident, $body:block) => {{
        $body
    }};
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CardPreview {
    pub damage: i32,
    pub block: i32,
    pub count: i32,
    pub osty_damage: Option<i32>,
}

/// The damage / block modifier snapshots of one read-only state, shared by every preview of an observation.
pub struct ModSnaps {
    dmg: crate::engine::Snapshot,
    block: crate::engine::Snapshot,
}

pub mod source_kind {
    pub const CARD: i32 = 1;
    pub const POTION: i32 = 2;
    pub const RELIC: i32 = 3;
    pub const MONSTER: i32 = 4;
}

impl Combat {
    pub fn intent_damage(&self, monster: Cid, base: i32) -> i32 {
        self.modify_damage_value(PLAYER, monster, Dec::int(base as i64), ValueProp::MOVE, NO).trunc().max(0)
    }

    fn intent_damage_with(&self, monster: Cid, base: i32, s: &ModSnaps) -> i32 {
        self.dmg_with(s, PLAYER, monster, Dec::int(base as i64), ValueProp::MOVE, NO).trunc().max(0)
    }

    pub fn mod_snaps(&self) -> ModSnaps {
        let mut s = ModSnaps { dmg: crate::engine::Snapshot::new(), block: crate::engine::Snapshot::new() };
        self.snapshot_into(crate::engine::DMG_MODIFY_MASK, &mut s.dmg);
        self.snapshot_into(crate::engine::BLOCK_MODIFY_MASK, &mut s.block);
        s
    }

    #[inline]
    fn dmg_with(&self, s: &ModSnaps, target: Cid, dealer: Cid, amount: Dec, props: ValueProp, card: CardIdx) -> Dec {
        self.modify_damage_with(&s.dmg, target, dealer, amount, props, card, &mut crate::engine::Mods::new(), crate::engine::DMG_HOOKS_ALL)
    }

    #[inline]
    fn block_with(&self, s: &ModSnaps, target: Cid, amount: Dec, props: ValueProp, card: CardIdx) -> Dec {
        self.modify_block_with(&s.block, target, amount, props, card, &mut crate::engine::Mods::new())
    }

    pub(crate) fn obs_star_cost(&self, c: CardIdx) -> i32 {
        if self.card_has_star_cost_x(c) {
            -2
        } else if self.card_current_star_cost(c) < 0 {
            -1
        } else {
            self.card_star_cost(c)
        }
    }

    pub fn card_preview(&self, c: CardIdx) -> CardPreview {
        self.card_preview_with(c, &self.mod_snaps())
    }

    pub fn card_preview_with(&self, c: CardIdx, s: &ModSnaps) -> CardPreview {
        let d = self.card_def(c);
        let mut p = CardPreview::default();
        let osty = self.osty();
        let me = Me { kind: Kind::Card, owner: PLAYER, idx: c as u16, id: self.cards[c as usize].id, amount: 0 };
        let li = content::listener(&me);
        for v in d.vars.iter() {
            let props = ValueProp(v.props);
            match v.kind {
                VarKind::Damage => p.damage = self.dmg_with(s, NO, PLAYER, Dec::int(self.card_base_damage(c) as i64), props, c).trunc(),
                VarKind::Block => p.block = self.block_with(s, PLAYER, Dec::int(self.card_var(c, VarKind::Block) as i64), props, c).trunc(),
                VarKind::OstyDamage => {
                    if let Some(o) = osty {
                        p.osty_damage = Some(self.dmg_with(s, NO, o, Dec::int(self.card_var(c, VarKind::OstyDamage) as i64), props, c).trunc());
                    }
                }
                VarKind::CalcDamage => {
                    let Some(base) = li.calculated_damage(self, c, NO) else { continue };
                    if d.tags & tag::OSTY_ATTACK != 0 {
                        if let Some(o) = osty {
                            p.osty_damage = Some(self.dmg_with(s, NO, o, base, props, c).trunc().max(0));
                        }
                    } else {
                        p.damage = self.dmg_with(s, NO, PLAYER, base, props, c).trunc().max(0);
                    }
                }
                VarKind::CalcBlock => {
                    if let Some(base) = li.calculated_value(self, c, NO) {
                        let cid = self.cards[c as usize].id;
                        if base == Dec::ZERO && matches!(cid, crate::ids::card::SOVEREIGN_BLADE | crate::ids::card::SACRIFICE) {
                            p.block = 0;
                        } else {
                            p.block = self.block_with(s, PLAYER, base, props, c).trunc();
                        }
                    }
                }
                _ => {}
            }
        }
        if !d.vars.iter().any(|v| v.kind == VarKind::CalcBlock) {
            if let Some(n) = li.calculated_value(self, c, NO) {
                p.count = n.trunc();
            }
        }
        p
    }

    /// The card's damage preview against target `t` (`DamageVar.UpdateCardPreview`: modified damage, then the dry-run results' blocked + unblocked + overkill, dealer always the player); 0 for a card without a damage number.
    pub fn card_damage_vs(&self, c: CardIdx, t: Cid) -> i32 {
        self.card_damage_vs_with(c, t, &self.mod_snaps())
    }

    pub fn card_damage_vs_with(&self, c: CardIdx, t: Cid, s: &ModSnaps) -> i32 {
        let d = self.card_def(c);
        let me = Me { kind: Kind::Card, owner: PLAYER, idx: c as u16, id: self.cards[c as usize].id, amount: 0 };
        let li = content::listener(&me);
        let mut out = 0;
        for v in d.vars.iter() {
            let props = ValueProp(v.props);
            match v.kind {
                VarKind::Damage => out = self.preview_results(t, self.dmg_with(s, t, PLAYER, Dec::int(self.card_base_damage(c) as i64), props, c), props, c),
                VarKind::OstyDamage => {
                    if let Some(o) = self.osty() {
                        out = self.preview_results(t, self.dmg_with(s, t, o, Dec::int(self.card_var(c, VarKind::OstyDamage) as i64), props, c), props, c);
                    }
                }
                VarKind::CalcDamage => {
                    let Some(base) = li.calculated_damage(self, c, t) else { continue };
                    let dealer = if d.tags & tag::OSTY_ATTACK != 0 { self.osty() } else { Some(PLAYER) };
                    if let Some(dl) = dealer {
                        out = self.preview_results(t, self.dmg_with(s, t, dl, base, props, c), props, c).max(0);
                    }
                }
                _ => {}
            }
        }
        out
    }

    fn preview_results(&self, t: Cid, modified: Dec, props: ValueProp, c: CardIdx) -> i32 {
        let d = self.damage_results_dry(t, modified, props, PLAYER, c);
        [Some(d.original), d.block_redirect, d.pre_block_redirect, d.unblocked_redirect].into_iter().flatten().map(|r| r.blocked + r.unblocked + r.overkill).sum()
    }

    pub fn power_display(&self, p: &Power) -> i32 {
        use crate::ids::power as pw;
        let aux = p.aux;
        match p.id {
            pw::AUTOMATION_POWER => 10 - aux,
            pw::CACOPHONY_POWER => 33 - aux,
            pw::FERAL_POWER | pw::HARDENED_SHELL_POWER | pw::ENCORE_POWER => (p.amount - aux).max(0),
            pw::MONOLOGUE_POWER => aux & 0xFFFF,
            pw::ORBIT_POWER => 4 - aux.rem_euclid(4),
            pw::PALE_BLUE_DOT_POWER => (5 - self.hist.cards_finished_this_turn as i32).max(0),
            pw::PANACHE_POWER => 5 - (aux & 0xFF),
            pw::SLOTH_POWER | pw::TENDER_POWER | pw::WITHERING_PRESENCE_POWER => aux,
            pw::SLOW_POWER => aux * 10,
            pw::TAG_TEAM_POWER => 1,
            pw::SURROUNDED_POWER => aux + 1,
            pw::IMPALED_POWER => aux,
            _ => 0,
        }
    }

    fn write_card(&self, w: &mut W, c: CardIdx, playable: Option<bool>, pre: Option<CardPreview>, snaps: &ModSnaps) {
        for x in self.card_feats(c, playable, pre, snaps) {
            w.n(x);
        }
    }

    /// The `CARD_F` numbers a card row shows.
    pub fn card_feats(&self, c: CardIdx, playable: Option<bool>, pre: Option<CardPreview>, snaps: &ModSnaps) -> [i32; CARD_F] {
        let card = &self.cards[c as usize];
        let d = content::card_def(card.id);
        let playable = match playable {
            Some(p) => p as i32,
            None => (self.stage == Stage::AwaitAction && self.player.phase == Phase::Play && self.card_pile_type(c) == PileType::Hand && self.can_play(c)) as i32,
        };
        let p = pre.unwrap_or_else(|| self.card_preview_with(c, snaps));
        let mut kw = self.card_keywords(c);
        if card.flags & cflag::SINGLE_TURN_RETAIN != 0 {
            kw |= kw::RETAIN;
        }
        if card.flags & cflag::SINGLE_TURN_SLY != 0 {
            kw |= kw::SLY;
        }
        let mut f = [0; CARD_F];
        f[..15].copy_from_slice(&[
            card.id as i32 + 1,
            card.upgrade as i32,
            if d.x_cost { -1 } else { self.card_cost(c, true).max(0) },
            playable,
            kw as i32,
            card.enchant as i32,
            p.damage,
            p.block,
            shown_counter(card)[0],
            shown_counter(card)[1],
            card.enchant_amount as i32,
            card.affliction as i32,
            p.count,
            if card.affliction != 0 { card.affliction_amount as i32 } else { 0 },
            self.enchanted_replay_count(c),
        ]);
        if V4 {
            f[CARD_F - 1] = (card.enchant != 0 && card.enchant_status != 0) as i32;
        }
        f
    }

    #[inline(always)]
    fn write_powers(&self, w: &mut W, cr: &Creature) {
        let n = cr.powers.len().min(OBS_POWERS);
        for p in &cr.powers.as_slice()[..n] {
            w.n(p.id as i32 + 1);
            w.n(p.amount);
            w.n(self.power_display(p));
        }
        w.zeros((OBS_POWERS - n) * POWER_F);
    }

    // Sorted over the whole pile, then truncated: a big pile's order stays hidden.
    fn write_pile_list(&self, w: &mut W, pile: &[CardIdx]) {
        let n = pile.len().min(OBS_MAX_PILE);
        let m = pile.len().min(MAX_CARDS);
        let mut keys = [0u32; MAX_CARDS];
        for (k, &c) in pile.iter().take(m).enumerate() {
            let card = &self.cards[c as usize];
            keys[k] = (content::card_def(card.id).rarity as u32) << 24 | (card.id as u32) << 8 | card.upgrade as u32;
        }
        keys[..m].sort_unstable();
        for &key in &keys[..n] {
            w.n(((key >> 8) & 0xFFFF) as i32 + 1);
            w.n((key & 0xFF) as i32);
        }
        w.zeros((OBS_MAX_PILE - n) * 2);
    }

    pub fn decision_source(d: &Decision) -> (i32, i32) {
        let id = (d.purpose & purpose::ID) as i32;
        if d.purpose & purpose::POTION != 0 {
            (source_kind::POTION, (d.purpose & !purpose::POTION) as i32)
        } else if d.purpose & purpose::RELIC != 0 {
            (source_kind::RELIC, id)
        } else if d.purpose & purpose::MONSTER != 0 {
            (source_kind::MONSTER, id)
        } else {
            (source_kind::CARD, id)
        }
    }

    pub fn observe(&self, out: &mut [f32]) -> usize {
        self.observe_ex(out, None)
    }

    pub fn observe_ex(&self, out: &mut [f32], hand_playable: Option<u16>) -> usize {
        self.observe_impl(out, hand_playable, OBS_VERSION >= 3)
    }

    /// The v2 bytes only.
    pub fn observe_v2(&self, out: &mut [f32], hand_playable: Option<u16>) -> usize {
        self.observe_impl(out, hand_playable, false)
    }

    fn observe_impl(&self, out: &mut [f32], hand_playable: Option<u16>, tail: bool) -> usize {
        let size = if tail { OBS_SIZE } else { OBS_SIZE_V2 };
        let out = &mut out[..size];
        // SAFETY: `out` has exactly `size` f32s; all-zero bytes are +0.0.
        unsafe { core::ptr::write_bytes(out.as_mut_ptr(), 0, size) };
        let mut w = W { out, i: 0 };
        let hand_ok = self.stage == Stage::AwaitAction && self.player.phase == Phase::Play;
        let me = self.cr(PLAYER);
        w.n(self.round);
        w.n(self.player.turn_number);
        w.n((self.stage == Stage::AwaitAction) as i32);
        w.n((self.stage == Stage::AwaitChoice) as i32);
        w.n((self.stage == Stage::Over) as i32);
        w.n(matches!(self.outcome, Outcome::Victory) as i32);
        w.n(self.hist.cards_played_this_turn as i32);
        w.n(self.hist.attacks_played_this_turn as i32);
        w.n(self.hist.skills_played_this_turn as i32);
        w.n(self.ascension as i32);
        prof!(5, t5, {
        w.n(me.hp);
        w.n(me.max_hp);
        w.n(me.block);
        w.n(self.player.energy);
        w.n(self.max_energy());
        w.n(self.player.stars);
        w.n(self.player.orb_slots as i32);
        w.n(self.player.potion_slots as i32);
        self.write_powers(&mut w, me);
        let mut n_relics = 0;
        for r in self.player.relics.as_slice().iter().filter(|r| crate::relic_mask::OBSERVED.get(r.id as usize).copied().unwrap_or(true)).take(OBS_RELICS) {
            n_relics += 1;
            w.n(r.id as i32 + 1);
            w.n(crate::content::relic_listener(r.id).meta_display(self, r).unwrap_or(0));
        }
        w.zeros((OBS_RELICS - n_relics) * 2);
        });
        for k in 0..MAX_POTIONS {
            match self.player.potions[k] {
                Some(p) => {
                    w.n(p.id as i32 + 1);
                    w.n(1);
                }
                None => w.zeros(2),
            }
        }
        let snaps = self.mod_snaps();
        let mut hand_pre = [CardPreview::default(); MAX_HAND];
        prof!(1, t1, {
        for (k, c) in self.player.hand.iter().enumerate().take(MAX_HAND) {
            hand_pre[k] = self.card_preview_with(*c, &snaps);
        }
        for k in 0..MAX_HAND {
            match self.player.hand.get(k) {
                Some(c) => {
                    let pre = hand_playable.map(|m| hand_ok && m >> k & 1 != 0);
                    self.write_card(&mut w, c, pre, Some(hand_pre[k]), &snaps)
                }
                None => w.zeros(CARD_F),
            }
        }
        });
        prof!(2, t2, {
        self.write_pile_list(&mut w, self.player.draw.as_slice());
        self.write_pile_list(&mut w, self.player.discard.as_slice());
        self.write_pile_list(&mut w, self.player.exhaust.as_slice());
        });
        w.n(self.player.draw.len() as i32);
        w.n(self.player.discard.len() as i32);
        w.n(self.player.exhaust.len() as i32);
        let mut incoming = Hits { d: [0; 64], n: 0 };
        prof!(3, t3, {
        for k in 0..OBS_MAX_ENEMIES {
            let Some(e) = self.enemies.get(k) else {
                w.zeros(ENEMY_F);
                continue;
            };
            let cr = self.cr(e);
            let ms = &cr.monster;
            w.n(1);
            w.n(e as i32);
            w.n(ms.id as i32 + 1);
            w.n(cr.hp);
            w.n(cr.max_hp);
            w.n(cr.block);
            w.n(cr.is_alive() as i32);
            w.n(self.is_stunned(e) as i32);
            self.write_powers(&mut w, cr);
            let mut n_int = 0;
            if ms.next_move != NO {
                if let Some((_, intents)) = self.move_view(e) {
                    for it in intents.iter().take(OBS_INTENTS) {
                        let (kind, dmg, hits) = match it {
                            Intent::Attack { damage, hits } => (1, self.intent_damage_with(e, damage(self, e), &snaps), hits(self, e)),
                            Intent::Buff => (2, 0, 0),
                            Intent::Debuff => (3, 0, 0),
                            Intent::DebuffStrong => (4, 0, 0),
                            Intent::Defend => (5, 0, 0),
                            Intent::Escape => (6, 0, 0),
                            Intent::Heal => (7, 0, 0),
                            Intent::Hidden => (8, 0, 0),
                            Intent::Summon => (9, 0, 0),
                            Intent::Sleep => (10, 0, 0),
                            Intent::Stun => (11, 0, 0),
                            Intent::StatusCard => (12, 0, 0),
                            Intent::CardDebuff => (13, 0, 0),
                            Intent::DeathBlow => (14, 0, 0),
                            Intent::DeathBlowAttack { damage } => (14, self.intent_damage_with(e, damage(self, e), &snaps), 1),
                        };
                        w.n(kind);
                        w.n(dmg);
                        w.n(hits);
                        if cr.is_alive() {
                            for _ in 0..hits.max(0) {
                                incoming.push(dmg.max(0));
                            }
                        }
                        n_int += 1;
                    }
                }
            }
            w.zeros((OBS_INTENTS - n_int) * 3);
            for j in 0..4 {
                w.n(if ms.performed[j] == NO { 0 } else { ms.performed[j] as i32 + 1 });
            }
        }
        });
        let star_view = self.decision.as_ref().map(|d| self.decision_view(d));
        match &self.decision {
            Some(d) => {
                w.n(1);
                w.n(match d.source {
                    DecisionSource::Hand => 1,
                    DecisionSource::Pile(p) => 1 + p as i32,
                    DecisionSource::Options => 8,
                });
                w.n(d.min as i32);
                w.n(d.max as i32);
                w.n(d.selected.len() as i32);
                w.n(d.confirm_required as i32);
                w.n(d.can_skip as i32);
                w.n(d.cands.len() as i32);
                let view = star_view.as_ref().expect("a view of the pending decision");
                for k in 0..OBS_MAX_CANDS {
                    match view.get(k).map(|vi| (vi, d.cands[vi as usize])) {
                        Some((vi, c)) => {
                            self.write_card(&mut w, c, None, None, &snaps);
                            w.n(d.selected.contains(vi) as i32);
                        }
                        None => w.zeros(CARD_F + 1),
                    }
                }
            }
            None => w.zeros(DECISION_F),
        }
        for k in 0..MAX_HAND {
            match self.player.hand.get(k) {
                Some(c) => w.n(self.obs_star_cost(c)),
                None => w.f(0.0),
            }
        }
        for k in 0..OBS_MAX_CANDS {
            match self.decision.as_ref().and_then(|d| star_view.as_ref().and_then(|v| v.get(k)).map(|vi| d.cands[vi as usize])) {
                Some(c) => w.n(self.obs_star_cost(c)),
                None => w.f(0.0),
            }
        }
        match self.osty() {
            Some(o) => {
                let cr = self.cr(o);
                w.n(1);
                w.n(cr.is_alive() as i32);
                w.n(cr.hp);
                w.n(cr.max_hp);
                self.write_powers(&mut w, cr);
            }
            None => w.zeros(4 + OBS_POWERS * POWER_F),
        }
        for k in 0..MAX_HAND {
            match self.player.hand.get(k) {
                Some(_) => w.n(hand_pre[k].osty_damage.unwrap_or(0)),
                None => w.f(0.0),
            }
        }
        for k in 0..MAX_ORBS {
            match self.player.orbs.get(k) {
                Some(o) => {
                    w.n(o.kind as i32 + 1);
                    w.n(self.orb_passive_val(&o).trunc());
                    w.n(self.orb_evoke_val(&o).trunc());
                }
                None => w.zeros(ORB_F),
            }
        }
        w.n(self.hist_log.lightning_channeled as i32);
        prof!(4, t4, {
        let mut dig = crate::engine::LookDigests::default();
        for k in 0..OBS_MAX_ENEMIES {
            match self.enemies.get(k) {
                Some(e) if self.cr(e).is_alive() => {
                    for row in self.lookahead_shared(e, &mut dig).iter() {
                        for &p in row.prob.iter() {
                            w.f(p);
                        }
                        w.f(row.exp_damage);
                    }
                }
                _ => w.zeros(LOOK_H * (LOOK_NODES + 1)),
            }
        }
        });
        for k in 0..OBS_MAX_ENEMIES {
            match self.enemies.get(k) {
                Some(e) if self.cr(e).monster.next_move != NO => {
                    let ms = &self.cr(e).monster;
                    w.n(ms.next_move as i32 + 1);
                    let stored = match content::monster_def(ms.id).nodes.get(ms.next_move as usize) {
                        _ if ms.next_move == crate::engine::STUN_NODE => true,
                        Some(MonsterNode::Move { follow_up, .. }) => *follow_up == FOLLOW_STORED,
                        _ => false,
                    };
                    w.n(if stored && ms.stun_follow_up != NO { ms.stun_follow_up as i32 + 1 } else { 0 });
                }
                _ => w.zeros(MOVE_STATE_F),
            }
        }
        match &self.decision {
            Some(d) => {
                let (kind, id) = Self::decision_source(d);
                w.n(kind);
                w.n(id + 1);
            }
            None => w.zeros(DEC_SOURCE_F),
        }
        match self.play_stack.last().map(|p| p.play.card).filter(|&c| c != NO) {
            Some(c) => {
                let p = self.card_preview_with(c, &snaps);
                self.write_card(&mut w, c, Some(false), Some(p), &snaps);
                w.n(self.obs_star_cost(c));
                w.n(p.osty_damage.unwrap_or(0));
            }
            None => w.zeros(PLAYED_F),
        }
        debug_assert_eq!(w.i, OBS_SIZE_V2);
        if tail {
            self.write_creature_x(&mut w, Some(PLAYER), &incoming);
            let none = Hits { d: [0; 64], n: 0 };
            for k in 0..OBS_MAX_ENEMIES {
                self.write_creature_x(&mut w, self.enemies.get(k), &none);
            }
            self.write_creature_x(&mut w, self.osty(), &none);
            for k in 0..MAX_HAND {
                match self.player.hand.get(k) {
                    Some(c) => self.write_card_x(&mut w, c),
                    None => w.zeros(CARDX_F),
                }
            }
            for k in 0..OBS_MAX_CANDS {
                match self.decision.as_ref().and_then(|d| star_view.as_ref().and_then(|v| v.get(k)).map(|vi| d.cands[vi as usize])) {
                    Some(c) => self.write_card_x(&mut w, c),
                    None => w.zeros(CARDX_F),
                }
            }
            match self.play_stack.last().map(|p| p.play.card).filter(|&c| c != NO) {
                Some(c) => self.write_card_x(&mut w, c),
                None => w.zeros(CARDX_F),
            }
            for k in 0..MAX_HAND {
                let c = self.player.hand.get(k);
                for j in 0..OBS_MAX_ENEMIES {
                    match (c, self.enemies.get(j)) {
                        (Some(c), Some(e)) if hand_pre[k].damage != 0 || hand_pre[k].osty_damage.is_some_and(|x| x != 0) => {
                            if self.cr(e).is_alive() {
                                w.n(self.card_damage_vs_with(c, e, &snaps))
                            } else {
                                w.f(0.0)
                            }
                        }
                        _ => w.f(0.0),
                    }
                }
            }
            let marked = [self.player.draw, self.player.discard, self.player.exhaust].map(|p| self.write_pile_x(&mut w, p.as_slice(), &snaps));
            let mut n_relics = 0;
            for r in self.player.relics.as_slice().iter().filter(|r| crate::relic_mask::OBSERVED.get(r.id as usize).copied().unwrap_or(true)).take(OBS_RELICS) {
                n_relics += 1;
                let mut k = 0;
                for d in content::relic_listener(r.id).meta_props().iter().filter(|d| d.lit.is_empty() && !d.relic).take(RELICX_F) {
                    w.n(r.get(d.slot));
                    k += 1;
                }
                w.zeros(RELICX_F - k);
            }
            w.zeros((OBS_RELICS - n_relics) * RELICX_F);
            for k in 0..OBS_MAX_ENEMIES {
                match self.enemies.get(k) {
                    Some(e) => {
                        for v in self.death_x(e) {
                            w.f(v);
                        }
                    }
                    None => w.zeros(DEATH_F),
                }
            }
            self.write_v4_x(&mut w, marked, &snaps);
        }
        debug_assert_eq!(w.i, size);
        size
    }

    /// A power's second number the v2 observation does not show (`power_display` covers others), and a stored card (id + 1, upgrade).
    pub fn power_aux2(&self, c: Cid, p: &Power) -> (f32, (i32, i32)) {
        use crate::ids::power as pw;
        let a = p.aux;
        match p.id {
            pw::THE_BOMB_POWER | pw::CRIMSON_MANTLE_POWER | pw::INFERNO_POWER | pw::THIEVERY_POWER | pw::DARK_EMBRACE_POWER
            | pw::STAMPEDE_POWER | pw::ENNUI_POWER => (a as f32, (0, 0)),
            pw::IMPALED_POWER => (self.impaled_arrows(c) as f32, (0, 0)),
            pw::JUGGLING_POWER => ((a & 0xFFFF) as f32, (0, 0)),
            pw::TORIC_TOUGHNESS_POWER => (a as f32 / 4.0, (0, 0)),
            pw::POSSESS_STRENGTH_POWER | pw::POSSESS_SPEED_POWER => (-(a as f32), (0, 0)),
            pw::VOID_FORM_POWER => ((p.amount as i64 - a as i64).max(0) as f32, (0, 0)),
            pw::NEMESIS_POWER | pw::SKITTISH_POWER | pw::CURL_UP_POWER | pw::REATTACH_POWER | pw::RITUAL_POWER | pw::SOULBOUND_POWER | pw::ILLUSION_POWER
            | pw::ADAPTABLE_POWER | pw::CHAINS_OF_BINDING_POWER => ((a != 0) as i32 as f32, (0, 0)),
            pw::NIGHTMARE_POWER if a > 0 && ((a - 1) as usize) < self.cards.len() => {
                let c = &self.cards[(a - 1) as usize];
                (0.0, (c.id as i32 + 1, c.upgrade as i32))
            }
            _ => (0.0, (0, 0)),
        }
    }

    /// Poison damage at the creature's next tick and over its next three ticks (Accelerant of the other side, Noxious Fumes of the other side
    /// between ticks, Intangible caps each hit at 1 while it lasts).
    pub fn poison_projection(&self, c: Cid) -> (i32, i32) {
        use crate::ids::power as pw;
        let cr = self.cr(c);
        let mut cur = cr.power_amount(pw::POISON_POWER);
        let (mut acc, mut fumes) = (0, 0);
        for k in 0..MAX_CREATURES {
            let o = self.cr(k as Cid);
            if o.in_combat && o.is_alive() && o.side != cr.side {
                acc += o.power_amount(pw::ACCELERANT_POWER);
                fumes += o.power_amount(pw::NOXIOUS_FUMES_POWER);
            }
        }
        if cur <= 0 && fumes <= 0 {
            return (0, 0);
        }
        let intang = cr.power_amount(pw::INTANGIBLE_POWER);
        let player_side = cr.side == Side::Player;
        let (mut first, mut total) = (0, 0);
        for k in 0..3 {
            if player_side {
                cur += fumes;
            }
            let capped = intang >= k + 1 + player_side as i32;
            let it = cur.min(1 + acc).max(0);
            let d: i32 = (0..it).map(|i| if capped { 1 } else { cur - i }).sum();
            cur -= it;
            if k == 0 {
                first = d;
            }
            total += d;
            if !player_side {
                cur += fumes;
            }
        }
        (first, total)
    }

    fn write_creature_x(&self, w: &mut W, c: Option<Cid>, incoming: &Hits) {
        let Some(c) = c else {
            w.zeros(CX_F);
            return;
        };
        let cr = self.cr(c);
        let n = cr.powers.len().min(OBS_POWERS);
        let mut card_ref = (0, 0);
        for p in &cr.powers.as_slice()[..n] {
            let (v, r) = self.power_aux2(c, p);
            w.f(v);
            if r.0 != 0 {
                card_ref = r;
            }
        }
        w.zeros(OBS_POWERS - n);
        w.n(card_ref.0);
        w.n(card_ref.1);
        if !cr.is_alive() {
            w.zeros(CX_DERIVED);
            return;
        }
        let d = self.derived(c, incoming);
        for v in d {
            w.n(v);
        }
    }

    /// [doom - hp, doomed, poison next tick, poison over 3 ticks, tick lethal, 3-tick lethal, margin, incoming, hp lost to it, dies without a card].
    /// Enemy margin = hp - poison tick - doom (both ignore block; doom checks after the tick). Player: incoming = visible attack intents after
    /// modifiers (Intangible caps via `intent_damage`), hp lost = after block, then Buffer per hit; margin = hp - hp lost; dies = lost >= hp or doomed.
    pub fn derived(&self, c: Cid, incoming: &Hits) -> [i32; CX_DERIVED] {
        let cr = self.cr(c);
        let hp = cr.hp;
        let doom = cr.power_amount(crate::ids::power::DOOM_POWER);
        let (tick, three) = self.poison_projection(c);
        let doomed = doom > 0 && hp <= doom;
        let mut d = [if doom > 0 { doom - hp } else { 0 }, doomed as i32, tick, three, (tick > 0 && tick >= hp) as i32, (three > 0 && three >= hp) as i32, 0, 0, 0, 0];
        if c == PLAYER {
            use crate::ids::{card as cd, power as pw};
            let (mut block, mut buffer) = (cr.block, cr.power_amount(pw::BUFFER_POWER));
            let mut osty_hp = self
                .osty()
                .filter(|&o| self.cr(o).is_alive() && self.has_power(o, pw::DIE_FOR_YOU_POWER))
                .map(|o| self.cr(o).hp)
                .unwrap_or(0);
            let (mut total, mut lost) = (0i64, 0i64);
            // End-of-player-turn UNPOWERED blockable self-damage (Wither/Burn in hand, DisintegrationPower) hits before enemy attacks and bypasses Osty.
            let apply_unpowered = |h: i32, block: &mut i32, buffer: &mut i32, total: &mut i64, lost: &mut i64| {
                if h <= 0 {
                    return;
                }
                *total += h as i64;
                let a = h.min(*block);
                *block -= a;
                let mut x = h - a;
                if x > 0 && *buffer > 0 {
                    *buffer -= 1;
                    x = 0;
                }
                *lost += x as i64;
            };
            for &hc in self.player.hand.iter() {
                let id = self.cards[hc as usize].id;
                if matches!(id, cd::WITHER | cd::BURN) {
                    apply_unpowered(self.card_base_damage(hc).max(0), &mut block, &mut buffer, &mut total, &mut lost);
                }
            }
            let dis = cr.power_amount(pw::DISINTEGRATION_POWER);
            if dis > 0 {
                apply_unpowered(dis, &mut block, &mut buffer, &mut total, &mut lost);
            }
            // Enemy powered attacks: Player Block -> Osty (DieForYouPower) -> Player Buffer -> Player HP.
            for &h in &incoming.d[..incoming.n] {
                total += h as i64;
                let a = h.min(block);
                block -= a;
                let mut x = h - a;
                if x > 0 && osty_hp > 0 {
                    let oa = x.min(osty_hp);
                    osty_hp -= oa;
                    x -= oa;
                }
                if x > 0 && buffer > 0 {
                    buffer -= 1;
                    x = 0;
                }
                lost += x as i64;
            }
            let lost = lost.min(i32::MAX as i64) as i32;
            d[6] = hp - lost;
            d[7] = total.min(i32::MAX as i64) as i32;
            d[8] = lost;
            d[9] = (lost >= hp || doomed) as i32;
        } else {
            let m = hp - tick - doom;
            d[6] = m;
            d[9] = (m <= 0 && (doom > 0 || tick > 0)) as i32;
        }
        d
    }

    /// Pile cards whose counters / enchantment / affliction / damage bonus are non-zero (the v2 pile list drops them), sorted over the whole pile
    /// by the full key (the pile order stays hidden), the first `PILEX_N`: [id + 1, upgrade, enchant, amount, affliction, amount, counter 0, counter 1,
    /// damage bonus].
    fn write_pile_x(&self, w: &mut W, pile: &[CardIdx], snaps: &ModSnaps) -> usize {
        let mut keys = crate::util::ArrayVec::<[i32; PILEX_F], MAX_CARDS>::new();
        for &c in pile.iter().take(MAX_CARDS) {
            let k = &self.cards[c as usize];
            let bonus = k.dmg_bonus / 10_000;
            let counter = shown_counter(k);
            let plain = k.enchant == 0
                && k.affliction == 0
                && counter == [0, 0]
                && bonus == 0
                && k.mods.is_empty()
                && k.star_mods.is_empty()
                && k.kw_out_add | k.kw_out_remove == 0
                && k.flags & (cflag::SINGLE_TURN_RETAIN | cflag::SINGLE_TURN_SLY) == 0
                && k.base_replay == 0;
            if plain {
                continue;
            }
            let f = self.card_feats(c, Some(false), Some(CardPreview::default()), snaps);
            let mut row = [0; PILEX_F];
            row[..9].copy_from_slice(&[k.id as i32 + 1, k.upgrade as i32, k.enchant as i32, k.enchant_amount as i32, k.affliction as i32, k.affliction_amount as i32,
                                      counter[0], counter[1], bonus]);
            row[9..].copy_from_slice(&[f[2], f[4], f[14], f[15]]);
            keys.push(row);
        }
        keys.as_mut_slice().sort_unstable();
        let n = keys.len().min(PILEX_N);
        for key in &keys.as_slice()[..n] {
            for &v in key {
                w.n(v);
            }
        }
        w.zeros((PILEX_N - n) * PILEX_F);
        keys.len()
    }

    /// The v4 player block (`PLAYERX_F`), the Fool's arrow slots (0 none, 1 retrieved, 2 away; `NFoolArrowUi` draws one per slot),
    /// the non-Osty pets, each relic slot's on-screen status (`relic_status`), the known top draw-pile cards in order.
    fn write_v4_x(&self, w: &mut W, marked: [usize; 3], snaps: &ModSnaps) {
        use crate::engine::HKIND_COUNT;
        w.n(self.gold);
        for t in [tag::WAH, tag::CHO, tag::KI] {
            w.n((self.hist.melody_started_this_turn & t != 0) as i32);
        }
        for m in marked {
            w.n(m as i32);
        }
        let h = &self.hist;
        for x in [h.cards_played_this_turn, h.attacks_played_this_turn, h.skills_played_this_turn, h.cards_exhausted_this_turn, h.cards_finished_this_turn,
                  h.attacks_finished_this_turn, h.skills_finished_this_turn, h.shivs_finished_this_turn] {
            w.n(x as i32);
        }
        let mut turn = [0i32; HKIND_COUNT];
        for e in self.hist_this_turn_iter() {
            turn[e.kind as usize] += 1;
        }
        for x in turn {
            w.n(x);
        }
        let l = &self.hist_log;
        for x in l.total {
            w.n(x as i32);
        }
        for x in [l.ethereal_finished, l.player_hits_taken, l.generated_by_player, l.lightning_channeled, l.sadness_generated_by_player] {
            w.n(x as i32);
        }
        for k in 0..ARROW_F {
            w.n(self.player.arrows.get(k).map_or(0, |a| 1 + (a.status == ArrowStatus::Away) as i32));
        }
        let osty = self.osty();
        let mut n = 0;
        for c in self.allies.iter().copied().filter(|&c| self.cr(c).is_pet && Some(c) != osty).take(OBS_PETS) {
            let cr = self.cr(c);
            w.n(cr.monster.id as i32 + 1);
            w.n(cr.hp);
            w.n(cr.max_hp);
            w.n(cr.block);
            self.write_powers(w, cr);
            n += 1;
        }
        w.zeros((OBS_PETS - n) * PET_F);
        let mut n = 0;
        for r in self.player.relics.as_slice().iter().filter(|r| crate::relic_mask::OBSERVED.get(r.id as usize).copied().unwrap_or(true)).take(OBS_RELICS) {
            w.n(self.relic_status(r));
            n += 1;
        }
        w.zeros(OBS_RELICS - n);
        let k = self.known_top();
        let mut rows: crate::util::ArrayVec<[i32; CARD_F], KNOWN_TOP_MAX> = crate::util::ArrayVec::new();
        for &c in &self.player.draw.as_slice()[..k] {
            rows.push(self.card_feats(c, Some(false), Some(CardPreview::default()), snaps));
        }
        rows.as_mut_slice()[..self.known_top_set()].sort_unstable();
        for r in rows.iter() {
            for &x in r {
                w.n(x);
            }
        }
        w.zeros((KNOWN_TOP_MAX - k) * CARD_F);
    }

    /// `RelicModel.Status` on screen: 0 Normal, 1 Active, 2 Disabled (greyed). EmotionChip and MeatOnTheBone are derived (the game keeps
    /// them as status only); BathRobes' Active (map position) is not modelled.
    pub fn relic_status(&self, r: &Relic) -> i32 {
        use crate::content::gen_relics as g;
        use crate::engine::HKind;
        use crate::ids::relic as rl;
        let (c, f0, f1) = (r.counter, r.flag(0), r.flag(1));
        let cyc = |n: i32| n > 0 && c % n == n - 1;
        let active = match r.id {
            rl::ART_OF_WAR => !f1,
            rl::BELT_BUCKLE => self.in_progress && !self.has_potions(),
            rl::BURNING_STICKS | rl::THROWING_AXE | rl::UNSETTLING_LAMP => !f0,
            rl::EMOTION_CHIP => self.hist_count_this_turn(HKind::DamageReceived, |e| e.actor == PLAYER && e.val > 0) > 0,
            rl::FAKE_HAPPY_FLOWER => c == g::fake_happy_flower::TURNS - 1,
            rl::GALACTIC_DUST => c == g::galactic_dust::STARS - 1,
            rl::HAPPY_FLOWER => c == g::happy_flower::TURNS - 1,
            rl::IRON_CLUB => cyc(g::iron_club::CARDS),
            rl::KUNAI => cyc(g::kunai::CARDS),
            rl::KUSARIGAMA => cyc(g::kusarigama::CARDS),
            rl::LETTER_OPENER => cyc(g::letter_opener::CARDS),
            rl::MEAT_ON_THE_BONE => {
                let me = self.cr(PLAYER);
                me.hp <= (Dec::int(me.max_hp as i64) * Dec::frac(g::meat_on_the_bone::HP_THRESHOLD as i64, 2)).trunc()
            }
            rl::METRONOME => c == g::metronome::ORB_COUNT - 1,
            rl::NUNCHAKU => cyc(g::nunchaku::CARDS),
            rl::ORNAMENTAL_FAN => cyc(g::ornamental_fan::CARDS),
            rl::PAELS_EYE => !f0 && f1 && self.hist_count_this_turn(HKind::CardPlayStarted, |e| e.flags & 1 == 0) == 0,
            rl::PAELS_FLESH | rl::RED_SKULL => f0,
            rl::PAELS_LEGION => c <= 0,
            rl::PEN_NIB => c == 9,
            rl::PENDULUM => c == g::pendulum::TURNS - 1,
            rl::POCKETWATCH => c <= g::pocketwatch::CARD_THRESHOLD,
            rl::POLLINOUS_CORE => c == g::pollinous_core::TURNS - 1,
            rl::RIPPLE_BASIN => self.hist.attacks_played_this_turn == 0,
            rl::SHURIKEN => cyc(g::shuriken::CARDS),
            rl::STONE_CALENDAR => self.turn_number() == g::stone_calendar::DAMAGE_TURN,
            rl::TUNING_FORK => c == g::tuning_fork::CARDS - 1,
            rl::VAMBRACE => r.aux == 0,
            _ => false,
        };
        let disabled = match r.id {
            rl::BATH_ROBES => self.room_type == 2 && f0,
            rl::BONE_TEA | rl::EMBER_TEA | rl::TEA_OF_DISCOURTESY => c <= 0,
            rl::LAVA_ROCK | rl::LIZARD_TAIL | rl::MAW_BANK | rl::SILKEN_TRESS | rl::WONGOS_MYSTERY_TICKET => f0,
            rl::SILVER_CRUCIBLE => c >= g::silver_crucible::CARDS && r.aux > 0,
            rl::TOY_BOX => c >= g::toy_box::COMBATS * g::toy_box::RELICS,
            rl::WINGED_BOOTS => c >= 3,
            _ => false,
        };
        if disabled { 2 } else { active as i32 }
    }

    /// What enemy `e`'s death does, from public knowledge only (the power on screen, the move shown, the game's constants; a spawn's HP is its
    /// def range midpoint plus the stock bonus, never the value `rng.niche` will roll): [kind (`death_kind`), HP back at the next revive / spawn
    /// wave, HP behind in total, revives / spawns left, pending damage (blast, or the spawns' first attack), enemy turns until it lands, dying
    /// (dead or about to blow, still present), Str gain, block gain, gold carried off (Heist)]. Alive or dying, it reads as if it died now.
    pub fn death_x(&self, e: Cid) -> [f32; DEATH_F] {
        use crate::content::monsters::{glory_a, glory_b, phrog, underdocks_a, underdocks_b};
        use crate::ids::{monster as m, power as pw};
        let cr = self.cr(e);
        let ms = &cr.monster;
        let mut x = [0f32; DEATH_F];
        let mid = |id: u16, vars: [i32; 2]| {
            let (lo, hi) = (content::monster_def(id).hp)(self.ascension);
            (lo + hi) as f32 / 2.0 + content::monster_hp_bonus(id, vars) as f32
        };
        let dying = !cr.is_alive();
        let node = |name: &str| content::node_by_name(ms.id, name).unwrap_or(NO);
        if let Some(p) = cr.power(pw::ADAPTABLE_POWER).filter(|_| ms.id == m::TEST_SUBJECT) {
            let done = ms.vars[0];
            let behind: i32 = (done + 1..=2).map(|k| glory_b::ts_revive_hp(self, k)).sum();
            x[..7].copy_from_slice(&[death_kind::REVIVE, glory_b::ts_revive_hp(self, done + 1) as f32, behind as f32, (2 - done).max(0) as f32, 0.0, 1.0,
                                     (dying || p.aux != 0) as i32 as f32]);
        } else if ms.id == m::WATERFALL_GIANT && (cr.power(pw::STEAM_ERUPTION_POWER).is_some() || ms.next_move == node("EXPLODE_MOVE")) {
            let blowing = ms.next_move == underdocks_b::giant::ABOUT_TO_BLOW;
            let exploding = ms.next_move == node("EXPLODE_MOVE");
            let blast = if exploding { ms.vars[1] } else { cr.power_amount(pw::STEAM_ERUPTION_POWER) };
            x[0] = death_kind::DEATH_BLOW;
            x[4] = blast as f32;
            x[5] = if exploding { 1.0 } else { 2.0 };
            x[6] = (blowing || exploding || dying) as i32 as f32;
        } else if let Some(stock) = cr.power(pw::STOCK_POWER).map(|p| p.amount).filter(|&s| s > 0) {
            let next = mid(m::AXEBOT, [stock, 0]);
            let behind: f32 = (1..=stock).map(|k| mid(m::AXEBOT, [k, 0])).sum();
            x = [death_kind::SPAWN, next, behind, stock as f32, glory_a::axebot_uppercut(self) as f32, 2.0, dying as i32 as f32,
                 glory_a::axebot_boot_str(self, 3 - stock) as f32, glory_a::axebot_boot_block(self) as f32, 0.0];
        } else if cr.power(pw::INFESTED_POWER).is_some() {
            let n = phrog::WRIGGLERS as f32;
            let hp = n * mid(m::WRIGGLER, [1, 0]);
            let biters = (0..phrog::WRIGGLERS).filter(|&i| i % 2 == 0).count() as i32;
            x[..7].copy_from_slice(&[death_kind::SPAWN, hp, hp, n, (biters * phrog::wriggler_bite(self)) as f32, 2.0, dying as i32 as f32]);
        } else if cr.power(pw::SURPRISE_POWER).is_some() {
            let hp = mid(m::FAT_GREMLIN, [0, 0]) + mid(m::SNEAKY_GREMLIN, [0, 0]);
            let gold: i32 = cr.powers.iter().filter(|p| p.id == pw::THIEVERY_POWER).map(|p| p.aux).sum();
            x = [death_kind::SPAWN, hp, hp, 2.0, underdocks_a::sneaky_gremlin::tackle(self) as f32, 2.0, dying as i32 as f32, 0.0, 0.0, gold as f32];
        } else if let Some(p) = cr.power(pw::REATTACH_POWER) {
            let others = self.enemies.iter().any(|&o| o != e && self.has_power(o, pw::REATTACH_POWER) && self.cr(o).is_alive());
            if others {
                let turns = if dying && ms.next_move == node("REATTACH_MOVE") { 1.0 } else { 2.0 };
                x[..7].copy_from_slice(&[death_kind::REVIVE, p.amount as f32, p.amount as f32, 1.0, 0.0, turns, dying as i32 as f32]);
            }
        } else if cr.power(pw::ILLUSION_POWER).is_some() {
            x[..7].copy_from_slice(&[death_kind::REVIVE, cr.max_hp as f32, cr.max_hp as f32, 1.0, 0.0, 1.0, dying as i32 as f32]);
        } else if self.enemies.iter().any(|&o| o != e && self.cr(o).is_alive() && self.has_power(o, pw::CRAB_RAGE_POWER)) {
            use crate::content::powers::hive_b::{CRAB_RAGE_BLOCK, CRAB_RAGE_STR};
            x = [death_kind::PARTNER_BUFF, 0.0, 0.0, 0.0, 0.0, 0.0, dying as i32 as f32, CRAB_RAGE_STR as f32, CRAB_RAGE_BLOCK as f32, 0.0];
        }
        x
    }

    fn write_card_x(&self, w: &mut W, c: CardIdx) {
        let card = &self.cards[c as usize];
        let d = content::card_def(card.id);
        w.n(d.ctype as i32);
        w.n(d.rarity as i32);
        let enemy = (0..self.enemies.len()).filter_map(|k| self.enemies.get(k)).find(|&e| self.cr(e).is_alive());
        for &(p1, tgt, a0, a1) in crate::card_powers::CARD_POWERS[card.id as usize].iter() {
            if p1 == 0 {
                w.zeros(3);
                continue;
            }
            let base = a0 as i32 + (a1 as i32 - a0 as i32) * card.upgrade as i32;
            let target = if tgt == 1 { Some(PLAYER) } else { enemy };
            let amount = match target {
                Some(t) => self.modify_power_amount_given(p1 - 1, PLAYER, Dec::int(base as i64), t, c).0.trunc(),
                None => base,
            };
            w.n(p1 as i32);
            w.n(amount);
            w.n(tgt as i32);
        }
    }
}

/// A card's counters as its face shows them: Beat Down and Decisions, Decisions keep play scratch there (picked card indices).
fn shown_counter(k: &Card) -> [i32; 2] {
    match k.id {
        crate::ids::card::BEAT_DOWN | crate::ids::card::DECISIONS_DECISIONS => [0, 0],
        _ => [k.counter[0] as i32, k.counter[1] as i32],
    }
}

pub fn layout() -> Vec<(&'static str, usize, usize)> {
    let sizes = [
        ("global", GLOBAL_F),
        ("player", PLAYER_F),
        ("relics", RELIC_F),
        ("potions", POTION_F),
        ("hand", MAX_HAND * CARD_F),
        ("draw", OBS_MAX_PILE * 2),
        ("discard", OBS_MAX_PILE * 2),
        ("exhaust", OBS_MAX_PILE * 2),
        ("pile_sizes", 3),
        ("enemies", OBS_MAX_ENEMIES * ENEMY_F),
        ("decision", DECISION_F),
        ("regent", REGENT_F),
        ("osty", OSTY_F),
        ("orbs", ORBS_F),
        ("look", LOOK_F),
        ("enemy_moves", ENEMY_MOVES_F),
        ("dec_source", DEC_SOURCE_F),
        ("played", PLAYED_F),
        ("creature_x", OBS_CREATURES * CX_F),
        ("hand_x", MAX_HAND * CARDX_F),
        ("cand_x", OBS_MAX_CANDS * CARDX_F),
        ("played_x", CARDX_F),
        ("hand_tgt", HAND_TGT_F),
        ("draw_x", PILEX_N * PILEX_F),
        ("discard_x", PILEX_N * PILEX_F),
        ("exhaust_x", PILEX_N * PILEX_F),
        ("relic_x", OBS_RELICS * RELICX_F),
        ("enemy_death_x", OBS_MAX_ENEMIES * DEATH_F),
        ("player_x", PLAYERX_F),
        ("arrows", ARROW_F),
        ("pets", OBS_PETS * PET_F),
        ("relic_status", OBS_RELICS),
        ("known_top", KNOWN_TOP_MAX * CARD_F),
    ];
    let mut out = vec![];
    let mut off = 0;
    for (n, sz) in sizes {
        if off >= OBS_SIZE {
            break;
        }
        out.push((n, off, sz));
        off += sz;
    }
    out.push(("end", off, 0));
    out
}

pub fn layout_consts() -> Vec<(&'static str, usize)> {
    use crate::engine::{ACTION_SPACE, MAX_PICK};
    vec![
        ("OBS_SIZE", OBS_SIZE),
        ("OBS_SIZE_V2", OBS_SIZE_V2),
        ("OBS_VERSION", OBS_VERSION),
        ("CX_F", CX_F),
        ("CX_DERIVED", CX_DERIVED),
        ("DEATH_F", DEATH_F),
        ("PILEX_F", PILEX_F),
        ("PILEX_N", PILEX_N),
        ("PLAYERX_F", PLAYERX_F),
        ("OBS_PETS", OBS_PETS),
        ("PET_F", PET_F),
        ("HKIND_COUNT", crate::engine::HKIND_COUNT),
        ("KNOWN_TOP_MAX", KNOWN_TOP_MAX),
        ("CARDX_F", CARDX_F),
        ("OBS_CREATURES", OBS_CREATURES),
        ("ACTION_SPACE", ACTION_SPACE),
        ("CARD_F", CARD_F),
        ("POWER_F", POWER_F),
        ("ENEMY_F", ENEMY_F),
        ("GLOBAL_F", GLOBAL_F),
        ("PLAYER_F", PLAYER_F),
        ("DECISION_F", DECISION_F),
        ("PLAYED_F", PLAYED_F),
        ("OBS_MAX_ENEMIES", OBS_MAX_ENEMIES),
        ("OBS_MAX_PILE", OBS_MAX_PILE),
        ("OBS_MAX_CANDS", OBS_MAX_CANDS),
        ("OBS_POWERS", OBS_POWERS),
        ("OBS_INTENTS", OBS_INTENTS),
        ("MAX_HAND", MAX_HAND),
        ("MAX_POTIONS", MAX_POTIONS),
        ("MAX_RELICS", OBS_RELICS),
        ("MAX_ORBS", MAX_ORBS),
        ("MAX_CREATURES", MAX_CREATURES),
        ("MAX_PICK", MAX_PICK),
        ("LOOK_H", LOOK_H),
        ("LOOK_NODES", LOOK_NODES),
        ("MOVE_STATE_F", MOVE_STATE_F),
        ("N_CARDS", crate::ids::card::COUNT),
        ("N_POWERS", crate::ids::power::COUNT),
        ("N_RELICS", crate::ids::relic::COUNT),
        ("N_POTIONS", crate::ids::potion::COUNT),
        ("N_MONSTERS", crate::ids::monster::COUNT),
        ("N_ENCHANTMENTS", crate::ids::enchantment::COUNT),
        ("N_AFFLICTIONS", crate::ids::affliction::COUNT),
        ("N_ORBS", crate::ids::orb::COUNT),
        ("OFF_PLAY", 1),
        ("OFF_POTION", 1 + MAX_HAND * (MAX_CREATURES + 1)),
        ("OFF_DISCARD", 1 + MAX_HAND * (MAX_CREATURES + 1) + MAX_POTIONS * (MAX_CREATURES + 1)),
        ("OFF_PICK", 1 + MAX_HAND * (MAX_CREATURES + 1) + MAX_POTIONS * (MAX_CREATURES + 1) + MAX_POTIONS),
        ("OFF_CONFIRM", 1 + MAX_HAND * (MAX_CREATURES + 1) + MAX_POTIONS * (MAX_CREATURES + 1) + MAX_POTIONS + MAX_PICK),
    ]
}
