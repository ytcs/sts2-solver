use sts2env::exact::{key, solve, BruteCfg, End, Enum, Outcome, Price, Root};
use sts2sim::engine::ActionBuf;
use sts2sim::hooks::Me;
use sts2sim::rng::Rng;
use sts2sim::state::{Power, PLAYER};
use sts2sim::{Action, Combat};

fn tiny(v: serde_json::Value, enemy_hp: i32) -> Combat {
    let (sc, ex) = sts2diff::convert::scenario_ex(&v).unwrap();
    sc.validate().unwrap();
    let mut cx = Combat::try_new_with(&sc, &ex).unwrap();
    for e in cx.enemies.clone().iter() {
        let c = cx.cr_mut(*e);
        c.max_hp = enemy_hp;
        c.set_hp(enemy_hp);
    }
    cx
}

fn ironclad(deck: &[&str], potions: &[&str], hp: i32, seed: &str) -> serde_json::Value {
    serde_json::json!({"character": "IRONCLAD", "encounter": "SHRINKER_BEETLE_WEAK", "ascension": 10, "hp": hp, "max_hp": 40, "max_energy": 3,
        "max_potion_slots": 2, "gold": 99, "seed": seed, "deck": deck, "relics": [], "potions": potions})
}

fn scenarios() -> Vec<(&'static str, Combat, i32)> {
    vec![
        ("strikes", tiny(ironclad(&["STRIKE_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 12, "a"), 14), 4),
        ("bash", tiny(ironclad(&["BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 9, "b"), 20), 4),
        ("potion", tiny(ironclad(&["STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &["FIRE_POTION", "BLOCK_POTION"], 8, "c"), 16), 3),
        ("armaments", tiny(ironclad(&["ARMAMENTS", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD"], &[], 10, "d"), 18), 3),
        ("true_grit", tiny(ironclad(&["TRUE_GRIT", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD", "BASH"], &[], 10, "e"), 22), 3),
        ("hopeless", tiny(ironclad(&["DEFEND_IRONCLAD", "DEFEND_IRONCLAD"], &["BLOCK_POTION"], 3, "f"), 300), 3),
    ]
}

fn cfg(turn_cap: i32, e: Enum) -> BruteCfg {
    BruteCfg { price: Price { turn_cap, ..Price::default() }, enumerate: e, ..BruteCfg::default() }
}

fn replay(cx: &Combat, line: &[Action], p: &Price) -> Outcome {
    let root = Root::of(cx);
    let mut c = cx.clone();
    for &a in line {
        assert!(sts2env::exact::objective::end_of(&c, p).is_none(), "line continues past the end");
        assert!(c.step(a), "illegal {a:?}");
    }
    let end = sts2env::exact::objective::end_of(&c, p).expect("line ends the fight");
    Outcome::of(&c, &root, end)
}

#[test]
fn brute_force_tiny_scenarios() {
    for (name, cx, cap) in scenarios() {
        let raw = solve(&cx, &cfg(cap, Enum::Raw));
        let red = solve(&cx, &cfg(cap, Enum::Reduced));
        let s = &raw.stats;
        println!(
            "{name}: value {:.4} {:?} hp {} pots_gone {} line {} | raw nodes {} leaves {} branch {:.2} choice {}/{:.2} depth {} cycles {} aborts {} | reduced nodes {} value {:.4}",
            raw.value,
            raw.out.end,
            raw.out.hp,
            raw.out.pots_gone,
            raw.line.len(),
            s.nodes,
            s.leaves,
            s.branch_sum as f64 / s.nodes as f64,
            s.choice_nodes,
            s.choice_branch_sum as f64 / s.choice_nodes.max(1) as f64,
            s.max_depth,
            s.cycles,
            s.aborts,
            red.stats.nodes,
            red.value
        );
        assert!(raw.proved && red.proved, "{name}");
        assert_eq!(raw.value, red.value, "{name}: reduced enumeration changed the root value");
        let p = cfg(cap, Enum::Raw).price;
        assert_eq!(replay(&cx, &raw.line, &p), raw.out, "{name}");
        assert_eq!(replay(&cx, &red.line, &p), red.out, "{name}");
        assert_eq!(raw.out.price(&p), raw.value);
        // no random line beats the optimum
        let mut rng = Rng::new(7);
        let mut buf = ActionBuf::new();
        let root = Root::of(&cx);
        for _ in 0..300 {
            let mut c = cx.clone();
            let end = loop {
                if let Some(e) = sts2env::exact::objective::end_of(&c, &p) {
                    break e;
                }
                c.legal_actions(&mut buf);
                if buf.is_empty() || c.player.turn_number > 50 {
                    break End::Abort;
                }
                c.step(buf[rng.next_int(buf.len() as i32) as usize]);
            };
            assert!(Outcome::of(&c, &root, end).price(&p) <= raw.value, "{name}: a random line beats the brute-force optimum");
        }
    }
    let (_, hopeless, cap) = scenarios().pop().unwrap();
    let s = solve(&hopeless, &cfg(cap, Enum::Raw));
    assert_eq!(s.out.end, End::Loss);
    let (_, strikes, cap) = scenarios().remove(0);
    assert_eq!(solve(&strikes, &cfg(cap, Enum::Raw)).out.end, End::Win);
}

#[test]
fn default_price_is_linear_plus_engine_costs() {
    let lin = Price::linear();
    assert_eq!((lin.win, lin.loss, lin.hp_bonus, lin.pot_cost, lin.stolen_cost, lin.gold_cost, lin.maxhp_cost), (1.0, -1.0, 0.5, 0.0, 0.0, 0.0, 0.0));
    let o = Outcome { end: End::Win, hp: 30, max_hp: 40, turns: 3, pots_gone: 1, cards_held: 1, gold_lost: 20, max_hp_lost: 2 };
    assert_eq!(o.price(&lin), 1.0 + 0.5 * 0.75);
    assert_eq!(o.price(&Price::default()), 1.0 + 0.5 * 0.75 - (0.06 + 0.1 + 0.0005 * 20.0 + 0.008 * 2.0));
    assert_eq!(Outcome { end: End::Loss, ..o }.price(&lin), -1.0);
    assert_eq!(Outcome { end: End::Abort, ..o }.price(&lin), -1.0);
}

// A mid-turn state with a ring suffix, cards in every pile and an old ring entry before the suffix.
fn mid_fight() -> Combat {
    let deck = ["STRIKE_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "ARMAMENTS", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"];
    let mut cx = tiny(ironclad(&deck, &["FIRE_POTION"], 40, "m"), 500);
    for _ in 0..3 {
        assert!(cx.step(Action::EndTurn));
    }
    let mut buf = ActionBuf::new();
    cx.legal_actions(&mut buf);
    let a = buf.iter().copied().find(|a| matches!(a, Action::PlayCard { .. })).unwrap();
    assert!(cx.step(a));
    if cx.decision.is_some() {
        cx.legal_actions(&mut buf);
        assert!(cx.step(buf[0]));
    }
    assert!(cx.player.hand.len() >= 2 && cx.player.draw.len() >= 2 && cx.player.discard.len() >= 2, "piles too small");
    cx
}

#[test]
fn key_equal_on_copies() {
    let cx = mid_fight();
    assert_eq!(key(&cx), key(&cx.clone()));
    let mut dirty = tiny(ironclad(&["BASH"; 7], &["BLOCK_POTION"], 20, "z"), 50);
    dirty.step(Action::EndTurn);
    dirty.clone_from(&cx);
    assert_eq!(key(&cx), key(&dirty));
    let mut moved = cx.clone();
    moved.step(Action::EndTurn);
    assert_ne!(key(&cx), key(&moved));
}

type Mutation = (&'static str, fn(&mut Combat));

#[test]
fn key_sees_every_included_field() {
    let cx = mid_fight();
    let k0 = key(&cx);
    let changes: &[Mutation] = &[
        ("gold", |c| c.gold += 1),
        ("rng shuffle counter", |c| c.rng.shuffle = Rng::from_state(c.rng.shuffle.counter + 1, c.rng.shuffle.state())),
        ("rng counters not summed", |c| {
            c.rng.niche = Rng::from_state(c.rng.niche.counter + 1, c.rng.niche.state());
            c.rng.monster_ai = Rng::from_state(c.rng.monster_ai.counter - 1, c.rng.monster_ai.state());
        }),
        ("rng state", |c| {
            let mut s = c.rng.combat_orbs.state();
            s[0] ^= 1;
            c.rng.combat_orbs = Rng::from_state(c.rng.combat_orbs.counter, s);
        }),
        ("non-combat rng", |c| c.rng.non_combat_generation = Rng::from_state(c.rng.non_combat_generation.counter + 1, c.rng.non_combat_generation.state())),
        ("player hp", |c| c.cr_mut(PLAYER).hp -= 1),
        ("player max hp", |c| c.cr_mut(PLAYER).max_hp += 1),
        ("enemy block", |c| c.creatures[c.enemies[0] as usize].block += 1),
        ("enemy power", |c| c.creatures[c.enemies[0] as usize].powers.push(Power { id: 1, amount: 1, ..Power::default() })),
        ("monster next move", |c| c.creatures[c.enemies[0] as usize].monster.next_move ^= 1),
        ("monster var", |c| c.creatures[c.enemies[0] as usize].monster.vars[0] += 1),
        ("inactive creature slot", |c| c.creatures[11].hp += 1),
        ("hand order", |c| {
            let h = c.player.hand.as_mut_slice();
            h.swap(0, 1);
        }),
        ("draw order", |c| c.player.draw.as_mut_slice().swap(0, 1)),
        ("discard order", |c| c.player.discard.as_mut_slice().swap(0, 1)),
        ("energy", |c| c.player.energy += 1),
        ("turn number", |c| c.player.turn_number += 1),
        ("potion", |c| c.player.potions[1] = c.player.potions[0]),
        ("card upgrade", |c| c.cards[0].upgrade += 1),
        ("card dmg bonus", |c| c.cards[1].dmg_bonus += 1),
        ("card counter", |c| c.cards[2].counter[1] += 1),
        ("card cost mod", |c| c.cards[3].mods.push(sts2sim::state::CostMod::new(-1, true, false, 2))),
        ("history counter", |c| c.hist.skills_finished_this_turn += 1),
        ("finished card", |c| c.hist.finished_cards[0] ^= 1 << 5),
        ("ring suffix entry", |c| {
            let n = (c.hist_log.n as usize - 1) % sts2sim::engine::HIST_CAP;
            c.hist_log.entries[n].val += 1;
        }),
        ("ring total", |c| c.hist_log.total[3] += 1),
        ("play serial", |c| c.play_serial += 1),
        ("power uid counter", |c| c.next_power_uid += 1),
        ("deck upgrade", |c| c.deck_upgrade[0] += 1),
        ("deck upgradable", |c| c.deck_upgradable ^= 1 << 70),
        ("cards escaped", |c| c.cards_escaped += 1),
        ("end turn requested", |c| c.end_turn_requested ^= true),
        ("draw resume", |c| c.draw_resume = Some((1, false))),
        ("hook ctx", |c| c.hook_ctx = Some((Me::default(), 0))),
        ("hook after", |c| c.hook_after = Some((Me::default(), 0))),
        ("enemy cont", |c| c.enemy_cont = Some((Default::default(), 0, 0))),
        ("held deaths", |c| c.held_deaths += 1),
        ("overflow", |c| c.overflow |= 1),
    ];
    let mut keys = vec![k0];
    for (name, f) in changes {
        let mut c = cx.clone();
        f(&mut c);
        let k = key(&c);
        assert_ne!(k, k0, "{name} does not change the key");
        assert!(!keys.contains(&k), "{name} collides with another mutation");
        keys.push(k);
    }
    let ignored: &[Mutation] = &[
        ("pristine", |c| c.creatures[c.enemies[0] as usize].pristine ^= 1),
        ("decision seq", |c| c.decision_seq += 1),
        ("work", |c| c.work += 1),
        ("step turns", |c| c.step_turns += 1),
        ("ring entry before the suffix", |c| {
            assert!((c.hist_log.entries[0].turn as i32) < c.player.turn_number - 1);
            c.hist_log.entries[0].val += 1;
        }),
        ("stale card slot", |c| {
            let n = c.n_cards as usize;
            c.cards[n].id += 1;
        }),
    ];
    for (name, f) in ignored {
        let mut c = cx.clone();
        f(&mut c);
        assert_eq!(key(&c), k0, "{name} changes the key");
    }
}
