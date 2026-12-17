use crate::content;
use crate::dec::Dec;
use crate::hooks::*;
use crate::state::*;
use crate::types::*;
use crate::util::ArrayVec;

impl Combat {
    pub fn lose_combat(&mut self) {
        if self.in_progress && !self.pending_loss {
            self.pending_loss = true;
        }
    }

    pub fn kill(&mut self, victims: &[Cid]) {
        self.kill_ex(victims, false);
    }

    pub fn kill_ex(&mut self, victims: &[Cid], force: bool) {
        self.kill_src(victims, NO, force);
    }

    /// `CreatureCmd.Kill(creatures, cardSource, force)`: `AfterDeath` listeners read `cardSource` from `cx.dmg_card`.
    pub fn kill_src(&mut self, victims: &[Cid], card: CardIdx, force: bool) {
        if victims.is_empty() {
            return;
        }
        let mut list: ArrayVec<Cid, MAX_CREATURES> = ArrayVec::new();
        for &v in victims {
            list.push(v);
        }
        for &v in list.iter() {
            self.kill_without_check(v, card, force, 0);
        }
        if self.cr(PLAYER).is_dead() && self.in_progress {
            self.lose_combat();
        }
    }

    fn kill_without_check(&mut self, c: Cid, card: CardIdx, force: bool, recursion: u8) {
        if !self.cr(c).in_combat && c != PLAYER {
            return;
        }
        let hp = self.cr(c).hp();
        if hp > 0 {
            self.lose_hp_internal(c, Dec::int(hp as i64));
            self.dispatch_u(hookbit::after_current_hp_changed, |cx, me, l| l.after_current_hp_changed(cx, me, c, -hp));
        }
        self.dispatch_u(hookbit::before_death, |cx, me, l| l.before_death(cx, me, c));
        let mut preventer: Option<Me> = None;
        let dies = force || self.cr(c).max_hp <= 0 || {
            preventer = self.find_death_preventer(c);
            preventer.is_none()
        };
        if dies {
            let should_remove = self.cr(c).in_combat && self.should_creature_be_removed_after_death(c);
            if self.cr(c).side == Side::Enemy
                && (!should_remove || self.any_true(hookbit::should_stop_combat_from_ending, |cx, me, l| me.owner == c && l.should_stop_combat_from_ending(cx, me)))
            {
                self.held_deaths = self.held_deaths.saturating_add(1);
            }
            self.dispatch_u(hookbit::after_death, |cx, me, l| {
                cx.dmg_card = card;
                l.after_death(cx, me, c, false)
            });
            let side = self.cr(c).side;
            let mut teammates: ArrayVec<Cid, MAX_CREATURES> = ArrayVec::new();
            let pool: ArrayVec<Cid, MAX_CREATURES> = {
                let mut p = ArrayVec::new();
                let src = if side == Side::Player { self.allies.as_slice() } else { self.enemies.as_slice() };
                for &t in src {
                    p.push(t);
                }
                p
            };
            for &t in pool.iter() {
                if t != c && self.cr(t).is_alive() {
                    teammates.push(t);
                }
            }
            let defer = self.cr(c).monster.is_performing || self.cr(c).is_attacking;
            if should_remove && side == Side::Enemy && self.enemies.contains(c) {
                self.remove_creature_from_combat_defer(c, defer);
            }
            let is_primary = self.is_primary_enemy(c);
            if !defer || self.cr(c).is_alive() {
                let removed = self.remove_all_powers_after_death(c);
                for p in removed.iter() {
                    let me = Me { kind: Kind::Power, owner: c, idx: p.uid, id: p.id, amount: p.amount };
                    content::listener(&me).after_removed(self, me, c);
                }
            }
            if side == Side::Enemy {
                if is_primary && !teammates.is_empty() && teammates.iter().all(|&t| !self.is_primary_enemy(t)) {
                    self.kill_src(teammates.as_slice(), card, false);
                }
            } else if c == PLAYER {
                self.player.orbs.clear();
                self.player.orb_slots = 0;
                if let Some(o) = self.osty() {
                    if self.cr(o).is_alive() {
                        self.kill(&[o]);
                    }
                }
                if !self.cr(c).is_attacking {
                    self.player_hooks_active = false;
                }
            }
        } else {
            assert!(recursion < 10, "Combat is ending, but something is continually preventing the last creature from being killed!");
            self.dispatch_u(hookbit::after_death, |cx, me, l| {
                cx.dmg_card = card;
                l.after_death(cx, me, c, true)
            });
            if let Some(p) = preventer {
                if self.still_live(&p) {
                    content::listener(&p).after_preventing_death(self, p, c);
                }
            }
            if self.cr(c).is_dead() {
                self.kill_without_check(c, card, force, recursion + 1);
            }
        }
    }

    fn find_death_preventer(&self, c: Cid) -> Option<Me> {
        if !self.listen.has(hookbit::should_die) && !self.listen.has(hookbit::should_die_late) {
            return None;
        }
        for bit in [hookbit::should_die, hookbit::should_die_late] {
            if !self.listen.has(bit) {
                continue;
            }
            let mut snap = crate::engine::Snapshot::new();
            self.snapshot_into(Mask::bit(bit), &mut snap);
            for e in snap.iter() {
                if !self.still_live(&e.me) {
                    continue;
                }
                let l = content::listener(&e.me);
                let ok = if bit == hookbit::should_die { l.should_die(self, e.me, c) } else { l.should_die_late(self, e.me, c) };
                if !ok {
                    return Some(e.me);
                }
            }
        }
        None
    }

    pub fn death_pending(&self) -> bool {
        self.enemies.iter().any(|&e| {
            let cr = self.cr(e);
            cr.in_combat
                && (cr.is_dead()
                    || (self.is_primary_enemy(e)
                        && self.move_view(e).is_some_and(|(_, intents)| intents.iter().any(|i| matches!(i, crate::defs::Intent::DeathBlow | crate::defs::Intent::DeathBlowAttack { .. })))))
        })
    }

    pub fn should_creature_be_removed_after_death(&self, c: Cid) -> bool {
        if !self.listen.has(hookbit::should_creature_be_removed_from_combat_after_death) {
            return true;
        }
        let mut snap = crate::engine::Snapshot::new();
        self.snapshot_into(Mask::bit(hookbit::should_creature_be_removed_from_combat_after_death), &mut snap);
        for e in snap.iter() {
            if self.still_live(&e.me) && !content::listener(&e.me).should_creature_be_removed_from_combat_after_death(self, e.me, c) {
                return false;
            }
        }
        true
    }

    fn should_power_be_removed_on_death(&self, owner: Cid, power_id: u16) -> bool {
        if !self.listen.has(hookbit::should_power_be_removed_on_death) {
            return true;
        }
        let mut snap = crate::engine::Snapshot::new();
        self.snapshot_into(Mask::bit(hookbit::should_power_be_removed_on_death), &mut snap);
        for e in snap.iter() {
            if self.still_live(&e.me) && !content::listener(&e.me).should_power_be_removed_on_death(self, e.me, owner, power_id) {
                return false;
            }
        }
        true
    }

    pub(crate) fn remove_all_powers_after_death(&mut self, c: Cid) -> ArrayVec<Power, MAX_POWERS> {
        let mut removed: ArrayVec<Power, MAX_POWERS> = ArrayVec::new();
        let mut kept: ArrayVec<Power, MAX_POWERS> = ArrayVec::new();
        let all = self.cr(c).powers;
        for p in all.iter() {
            let me = Me { kind: Kind::Power, owner: c, idx: p.uid, id: p.id, amount: p.amount };
            let keep = !content::listener(&me).should_power_be_removed_after_owner_death(self, me) || !self.should_power_be_removed_on_death(c, p.id);
            if keep {
                kept.push(*p);
            } else {
                removed.push(*p);
                self.record_removed_power(c, p);
            }
        }
        self.cr_mut(c).powers = kept;
        self.sync_secondary(c);
        removed
    }

    pub fn remove_creature_from_combat(&mut self, c: Cid) {
        let defer = self.cr(c).monster.is_performing || self.cr(c).is_attacking;
        self.remove_creature_from_combat_defer(c, defer);
    }

    fn remove_creature_from_combat_defer(&mut self, c: Cid, defer: bool) {
        if !self.cr(c).is_player && self.cr(c).side == Side::Enemy {
            let me = Me { kind: Kind::Monster, owner: c, idx: 0, id: self.cr(c).monster.id, amount: 0 };
            content::listener(&me).before_removed_from_room(self, me);
        }
        if defer {
            return;
        }
        self.detach_creature(c);
    }

    pub fn after_died_to_doom(&mut self, creatures: &[Cid]) {
        if !self.listen.has(hookbit::after_died_to_doom) {
            return;
        }
        let mut snap = crate::engine::Snapshot::new();
        self.snapshot_into(Mask::bit(hookbit::after_died_to_doom), &mut snap);
        for e in snap.iter() {
            if self.still_live(&e.me) {
                content::listener(&e.me).after_died_to_doom(self, e.me, creatures);
            }
        }
    }

    pub fn all_powers_trigger_fatal(&self, c: Cid) -> bool {
        self.cr(c).powers.iter().all(|p| {
            let me = Me { kind: Kind::Power, owner: c, idx: p.uid, id: p.id, amount: p.amount };
            content::listener(&me).should_owner_death_trigger_fatal(self, me)
        })
    }

    pub fn should_allow_targeting(&self, c: Cid) -> bool {
        self.first_veto_g(hookbit::should_allow_targeting, |cx, me, l| l.should_allow_targeting(cx, me, c)).is_none()
    }

    pub fn escape(&mut self, c: Cid) {
        if self.cr(c).is_dead() || !self.cr(c).in_combat || !self.in_progress {
            return;
        }
        self.dislodge_on_escape(c);
        let held = self.cr(c).power_amount(crate::ids::power::SWIPE_POWER).max(0);
        self.cards_escaped = self.cards_escaped.saturating_add(held as u8);
        let lost = self.cr(c).powers.iter().filter(|p| p.id == crate::ids::power::SWIPE_POWER).map(|p| self.cards[p.aux as usize].deck_idx).filter(|&d| (d as usize) < MAX_DECK).fold(0u128, |m, d| m | 1u128 << d);
        self.run.lost |= lost;
        if self.cr(c).monster.id == crate::ids::monster::FAT_GREMLIN {
            self.run.fat_escaped = true;
        }
        let all = self.cr(c).powers;
        for p in all.iter() {
            self.record_removed_power(c, p);
        }
        self.cr_mut(c).powers.clear();
        self.sync_secondary(c);
        let me = Me { kind: Kind::Monster, owner: c, idx: 0, id: self.cr(c).monster.id, amount: 0 };
        content::listener(&me).before_removed_from_room(self, me);
        self.escaped += 1;
        self.detach_creature(c);
    }

    /// `CombatRoom.GoldProportion` (`EncounterModel.CalculateGoldProportion` at combat end, f32 as the game): the share of a
    /// monster room's gold reward kept; distinct monster types spawned, escaped creatures counted one each.
    pub fn gold_share(&self) -> f32 {
        let r = &self.run;
        if r.encounter == crate::ids::encounter::GREMLIN_MERC_NORMAL {
            return if !r.fat_escaped { 1.0 } else if !r.merc_stole { 0.5 } else { 0.0 };
        }
        1.0 - self.escaped as f32 / r.spawned.count_ones() as f32
    }
}
