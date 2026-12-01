use sts2env::exact::finders::{find, find_at, find_hooked, potion_mask, Finder, Hook};
use sts2env::exact::{key, solve, BruteCfg, End, Enum, Front, Outcome, Price, Root};
use sts2sim::engine::{ActionBuf, DamageResult, HistEntry, HIST_CAP};
use sts2sim::hooks::{CardPlay, Kind, Me};
use sts2sim::rng::Rng;
use sts2sim::state::*;
use sts2sim::types::{CardLocation, CardPilePosition, Outcome as Res, Phase, PileType, Side};
use sts2sim::util::ArrayVec;
use sts2sim::Action;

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

fn json_enc(mut v: serde_json::Value, enc: &str) -> serde_json::Value {
    v["encounter"] = enc.into();
    v
}

fn silent(deck: &[&str], hp: i32, seed: &str) -> serde_json::Value {
    let mut v = ironclad(deck, &[], hp, seed);
    v["character"] = "SILENT".into();
    v
}

fn scenarios() -> Vec<(&'static str, Combat, i32)> {
    vec![
        ("strikes", tiny(ironclad(&["STRIKE_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 12, "a"), 14), 4),
        ("bash", tiny(ironclad(&["BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 9, "b"), 20), 4),
        ("potion", tiny(ironclad(&["STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &["FIRE_POTION", "BLOCK_POTION"], 8, "c"), 16), 3),
        ("armaments", tiny(ironclad(&["ARMAMENTS", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD"], &[], 10, "d"), 18), 3),
        ("true_grit", tiny(ironclad(&["TRUE_GRIT", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD", "BASH"], &[], 10, "e"), 22), 3),
        ("purity", tiny(ironclad(&["PURITY", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 10, "g"), 6), 1),
        ("reshuffle", tiny(ironclad(&["STRIKE_IRONCLAD", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "STRIKE_IRONCLAD"], &[], 14, "h"), 30), 2),
        ("boomerang", tiny(json_enc(ironclad(&["SWORD_BOOMERANG", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 12, "i"), "SLIMES_WEAK"), 9), 3),
        ("infernal", tiny(ironclad(&["INFERNAL_BLADE", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"], &[], 12, "j"), 16), 2),
        ("brew", tiny(ironclad(&["STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "BASH"], &["GAMBLERS_BREW"], 12, "k"), 20), 2),
        ("acrobatics", tiny(silent(&["ACROBATICS", "STRIKE_SILENT", "DEFEND_SILENT", "STRIKE_SILENT", "DEFEND_SILENT", "NEUTRALIZE"], 12, "l"), 22), 2),
        ("hopeless", tiny(ironclad(&["DEFEND_IRONCLAD", "DEFEND_IRONCLAD"], &["BLOCK_POTION"], 3, "f"), 300), 3),
    ]
}

fn cfg(turn_cap: i32, e: Enum) -> BruteCfg {
    BruteCfg { price: Price { turn_cap, ..Price::default() }, enumerate: e, node_budget: 2_000_000, ..BruteCfg::default() }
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
            "{name} ({} enemies): value {:.4} {:?} hp {} pots_gone {} line {} | raw nodes {} leaves {} branch {:.2} choice {}/{:.2} depth {} cycles {} aborts {} | reduced nodes {} value {:.4}",
            cx.enemies.len(),
            raw.value,
            raw.out.end,
            raw.out.hp,
            raw.out.pots_gone(),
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
        assert!(raw.proved && red.proved, "{name}: aborts {} {}", raw.stats.aborts, red.stats.aborts);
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
    let o = Outcome { end: End::Win, hp: 30, max_hp: 40, turns: 3, pots_root: 0b11, pots_kept: 0b10, cards_held: 1, gold_delta: -20, max_hp_delta: -2, ..Outcome::default() };
    assert_eq!(o.price(&lin), 1.0 + 0.5 * 0.75);
    assert_eq!(o.price(&Price::default()), 1.0 + 0.5 * 0.75 - (0.06 + 0.1 + 0.0005 * 20.0 + 0.008 * 2.0));
    assert_eq!(Outcome { end: End::Loss, ..o }.price(&lin), -1.0);
    assert_eq!(Outcome { end: End::Abort, ..o }.price(&lin), -1.0);
    // gains are kept signed in the vector and never priced as losses
    assert_eq!(Outcome { gold_delta: 20, max_hp_delta: 2, ..o }.price(&Price::default()), 1.0 + 0.5 * 0.75 - (0.06 + 0.1));
    // a time-out survives: HP valued, no win bonus
    assert_eq!(Outcome { end: End::Timeout, ..o }.price(&lin), 0.5 * 0.75);
    assert_eq!(Outcome { end: End::Timeout, ..o }.price(&Price::default()), 0.5 * 0.75 - (0.06 + 0.1 + 0.0005 * 20.0 + 0.008 * 2.0));
}

#[test]
fn outcome_dominance() {
    let w = Outcome { end: End::Win, hp: 30, max_hp: 40, turns: 3, pots_root: 0b11, pots_kept: 0b01, gold_share: 1.0, ..Outcome::default() };
    let d = |a: &Outcome, b: &Outcome| (a.dominates(b), b.dominates(a));
    assert_eq!(d(&w, &w), (false, false), "equal vectors");
    assert_eq!(d(&w, &Outcome { turns: 9, ..w }), (false, false), "turns is not an axis");
    assert_eq!(d(&Outcome { hp: 31, ..w }, &w), (true, false));
    assert_eq!(d(&Outcome { hp: 31, gold_delta: -1, ..w }, &w), (false, false), "trade-off");
    assert_eq!(d(&Outcome { max_hp_delta: 3, ..w }, &w), (true, false), "max HP gain is better");
    assert_eq!(d(&Outcome { gold_delta: 5, ..w }, &w), (true, false), "gold gain is better");
    assert_eq!(d(&Outcome { pots_kept: 0b11, ..w }, &w), (true, false), "a root potion kept");
    assert_eq!(d(&Outcome { pots_kept: 0b10, ..w }, &w), (false, false), "different root potion kept");
    let mut g = w;
    g.pots_end[1] = 7;
    assert_eq!(d(&g, &w), (true, false), "potion gained");
    let mut g2 = w;
    g2.pots_end[1] = 8;
    assert_eq!(d(&g, &g2), (false, false), "different potion gained");
    let mut g3 = g;
    g3.pots_end[1] = u16::MAX;
    g3.pots_end[2] = 7;
    assert_eq!(d(&g, &g3), (false, false), "same potion, other slot: equal");
    assert_eq!(d(&w, &Outcome { lost: 0b100, cards_held: 1, ..w }), (true, false), "fewer cards lost");
    assert_eq!(d(&Outcome { lost: 0b010, cards_held: 1, ..w }, &Outcome { lost: 0b100, cards_held: 1, ..w }), (false, false), "different card lost");
    for better in [
        Outcome { upgrades: 1, ..w },
        Outcome { growth: 2, ..w },
        Outcome { enchant_inc: 1, ..w },
        Outcome { hunt: 1, ..w },
        Outcome { grimoire: 1, ..w },
        Outcome { royalties: 10, ..w },
        Outcome { heist: 20, ..w },
        Outcome { lava_lamp: true, ..w },
        Outcome { dummy: 2, ..w },
        Outcome { pet_hp: 5, ..w },
    ] {
        assert_eq!(d(&better, &w), (true, false), "{better:?}");
    }
    assert_eq!(d(&w, &Outcome { gold_share: 0.5, ..w }), (true, false), "gold share");
    assert_eq!(d(&w, &Outcome { lizard_used: true, ..w }), (true, false), "Lizard Tail kept");
    assert_eq!(d(&w, &Outcome { relics: 1, ..w }), (false, false), "relic state has no direction");
    assert_eq!(d(&Outcome { hp: 31, max_hp: 50, max_hp_delta: 10, ..w }, &w), (false, false), "more HP at a lower HP fraction");
    let t = Outcome { end: End::Timeout, ..w };
    assert_eq!(d(&Outcome { hp: 40, ..w }, &t), (false, false), "win vs time-out is not ordered");
    assert_eq!(d(&Outcome { end: End::Timeout, hp: 31, ..w }, &t), (true, false));
    let dead = Outcome { end: End::Loss, hp: 0, ..w };
    assert_eq!(d(&Outcome { hp: 1, max_hp_delta: -30, gold_delta: -99, ..w }, &dead), (true, false), "death is worst");
    assert_eq!(d(&t, &dead), (true, false));
    assert_eq!(d(&Outcome { end: End::Abort, ..w }, &dead), (false, false), "an abort dominates nothing");
    assert_eq!(d(&Outcome { end: End::Abort, ..w }, &w), (false, true));
}

fn json_char(mut v: serde_json::Value, ch: &str) -> serde_json::Value {
    v["character"] = ch.into();
    v
}

fn first_play(cx: &Combat) -> Option<Action> {
    let mut buf = ActionBuf::new();
    cx.clone().legal_actions(&mut buf);
    buf.iter().copied().find(|a| matches!(a, Action::PlayCard { .. }))
}

/// Plays the first playable card (at the first enemy) or ends the turn, first option in a prompt, until the fight ends.
fn play_out(cx: &mut Combat, attack: bool) -> End {
    let p = Price::default();
    let mut buf = ActionBuf::new();
    for _ in 0..400 {
        if let Some(e) = sts2env::exact::objective::end_of(cx, &p) {
            return e;
        }
        cx.legal_actions(&mut buf);
        let a = if cx.stage == Stage::AwaitChoice {
            buf[0]
        } else if attack {
            buf.iter().copied().find(|a| matches!(a, Action::PlayCard { .. })).unwrap_or(Action::EndTurn)
        } else {
            Action::EndTurn
        };
        assert!(cx.step(a));
    }
    panic!("fight did not end");
}

fn set_enemy_hp(cx: &mut Combat, hp: i32) {
    for e in cx.enemies.clone().iter() {
        cx.cr_mut(*e).set_hp(hp);
    }
}

fn end_vector(cx: &Combat, attack: bool) -> Outcome {
    let root = Root::of(cx);
    let mut c = cx.clone();
    let e = play_out(&mut c, attack);
    Outcome::of(&c, &root, e)
}

fn power(cx: &mut Combat, id: u16, n: i64) {
    cx.apply_power(id, PLAYER, sts2sim::dec::Dec::int(n), PLAYER, sts2sim::types::NO);
}

#[test]
fn reward_the_hunt() {
    let o = end_vector(&tiny(silent(&["THE_HUNT"; 5], 30, "h1"), 5), true);
    assert_eq!((o.end, o.hunt), (End::Win, 1));
    // the first Hunt is not fatal, the second is
    let o = end_vector(&tiny(silent(&["THE_HUNT"; 5], 30, "h1"), 12), true);
    assert_eq!((o.end, o.hunt), (End::Win, 1));
    assert_eq!(end_vector(&tiny(silent(&["STRIKE_SILENT"; 5], 30, "h1"), 5), true).hunt, 0);
}

#[test]
fn reward_royalties_grimoire_paid_on_win_only() {
    let mut cx = tiny(ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "r1"), 5);
    power(&mut cx, sts2sim::ids::power::ROYALTIES_POWER, 30);
    power(&mut cx, sts2sim::ids::power::FORBIDDEN_GRIMOIRE_POWER, 2);
    let o = end_vector(&cx, true);
    assert_eq!((o.end, o.royalties, o.grimoire, o.gold_share), (End::Win, 30, 2, 1.0));
    let mut dying = cx.clone();
    dying.cr_mut(PLAYER).set_hp(1);
    set_enemy_hp(&mut dying, 300);
    let o = end_vector(&dying, false);
    assert_eq!((o.end, o.royalties, o.grimoire), (End::Loss, 0, 0));
}

#[test]
fn reward_heist_and_merc_gold_share() {
    let start = tiny(json_enc(ironclad(&["STRIKE_IRONCLAD"; 8], &[], 40, "m1"), "GREMLIN_MERC_NORMAL"), 60);
    let root = Root::of(&start);
    let p = Price::default();
    let mut c = start.clone();
    c.step(Action::EndTurn);
    let stolen = 99 - c.gold;
    assert!(stolen > 0, "the merc steals on its first move");
    // kill the merc: Surprise brings the Fat Gremlin (Heist = stolen gold) and the Sneaky Gremlin
    set_enemy_hp(&mut c, 1);
    let merc = sts2sim::ids::monster::GREMLIN_MERC;
    while c.enemies.iter().any(|&e| c.cr(e).monster.id == merc && c.cr(e).is_alive()) {
        let a = first_play(&c).unwrap_or(Action::EndTurn);
        assert!(c.step(a));
    }
    assert!(c.run.merc_stole);
    let mut fled = c.clone();
    set_enemy_hp(&mut c, 1);
    let e = play_out(&mut c, true);
    let o = Outcome::of(&c, &root, e);
    assert_eq!((o.end, o.heist, o.gold_delta, o.gold_share), (End::Win, stolen, -stolen, 1.0));
    assert_eq!(o.price(&p), Outcome { heist: 0, ..o }.price(&p), "returned gold is an axis, not priced");
    // the Fat Gremlin escapes with the gold: no Heist, share 0 (GremlinMercNormal override)
    let fat = fled.enemies.iter().copied().find(|&e| fled.cr(e).monster.id == sts2sim::ids::monster::FAT_GREMLIN).unwrap();
    fled.escape(fat);
    assert!(fled.run.fat_escaped);
    set_enemy_hp(&mut fled, 1);
    let e = play_out(&mut fled, true);
    let o = Outcome::of(&fled, &root, e);
    assert_eq!((o.end, o.heist, o.gold_share), (End::Win, 0, 0.0));
}

#[test]
fn hopper_escape_loses_the_card() {
    let mut v = json_enc(ironclad(&["STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD"], &[], 400, "t1"), "THIEVING_HOPPER_WEAK");
    v["max_hp"] = 400.into();
    let cx = tiny(v, 500);
    let o = end_vector(&cx, false);
    assert_eq!(o.end, End::Win, "the hopper escaping ends the fight");
    // one creature escaped of one monster type spawned: share 0
    assert_eq!((o.cards_held, o.lost.count_ones(), o.gold_share), (1, 1, 0.0));
    assert!((o.lost.trailing_zeros() as usize) < cx.deck_len as usize);
}

#[test]
fn hopper_killed_returns_the_card() {
    let mut v = json_enc(ironclad(&["STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "STRIKE_IRONCLAD"], &[], 400, "t1"), "THIEVING_HOPPER_WEAK");
    v["max_hp"] = 400.into();
    let cx = tiny(v, 500);
    let root = Root::of(&cx);
    let mut c = cx.clone();
    c.step(Action::EndTurn);
    assert_eq!(c.enemies.iter().map(|&m| c.cr(m).power_amount(sts2sim::ids::power::SWIPE_POWER)).sum::<i32>(), 1, "stolen on the first move");
    set_enemy_hp(&mut c, 1);
    let e = play_out(&mut c, true);
    let o = Outcome::of(&c, &root, e);
    assert_eq!((o.end, o.lost, o.cards_held, c.run.returned.count_ones()), (End::Win, 0, 0, 1), "back as a SpecialCardReward");
}

#[test]
fn lava_lamp_and_dummy() {
    let mut v = ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "l1");
    v["relics"] = serde_json::json!(["LAVA_LAMP"]);
    assert!(end_vector(&tiny(v.clone(), 5), true).lava_lamp, "won before taking damage");
    let mut hurt = tiny(v, 5);
    hurt.cr_mut(PLAYER).set_hp(29);
    let lamp = hurt.player.relics.iter().position(|r| r.id == sts2sim::ids::relic::LAVA_LAMP).unwrap();
    hurt.player.relics[lamp].flags |= 1;
    assert!(!end_vector(&hurt, true).lava_lamp, "took damage");
    for (enc, ver) in [("BATTLEWORN_DUMMY_EVENT_V1_ENCOUNTER", 1), ("BATTLEWORN_DUMMY_EVENT_V2_ENCOUNTER", 2), ("BATTLEWORN_DUMMY_EVENT_V3_ENCOUNTER", 3)] {
        let mut cx = tiny(json_enc(ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "d1"), enc), 1);
        power(&mut cx, sts2sim::ids::power::ROYALTIES_POWER, 30);
        let o = end_vector(&cx, true);
        assert_eq!((o.end, o.dummy, o.royalties), (End::Win, ver, 30));
        let o = end_vector(&cx, false);
        assert_eq!((o.end, o.dummy, o.royalties, o.hp), (End::Timeout, 0, 0, 30), "time-out: survived, extra rewards dropped");
        assert_eq!(o.price(&Price::linear()), 0.5 * (30.0 / 40.0));
    }
}

#[test]
fn relic_axis_is_the_saved_state() {
    let mut v = ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "r1");
    v["relics"] = serde_json::json!(["HAPPY_FLOWER", "NUNCHAKU"]);
    let cx = tiny(v, 5);
    let rel = |c: &Combat| Outcome::of(c, &Root::of(&cx), End::Win).relics;
    let at = |id: u16| cx.player.relics.iter().position(|r| r.id == id).unwrap();
    let (flower, nunchaku) = (at(sts2sim::ids::relic::HAPPY_FLOWER), at(sts2sim::ids::relic::NUNCHAKU));
    let mut c = cx.clone();
    c.player.relics[flower].flags ^= 1;
    assert_eq!(rel(&c), rel(&cx), "Happy Flower's grant-energy-this-turn flag is combat-local");
    c.player.relics[nunchaku].counter += 10;
    assert_eq!(rel(&c), rel(&cx), "Nunchaku counts attacks modulo 10");
    c.player.relics[nunchaku].counter += 1;
    assert_ne!(rel(&c), rel(&cx), "Nunchaku's count carries to the next fight");
    let mut c = cx.clone();
    c.player.relics[flower].counter += 1;
    assert_ne!(rel(&c), rel(&cx), "Happy Flower's TurnsSeen carries to the next fight");
}

#[test]
fn deck_growth_upgrades_and_signed_gains() {
    let mut cx = tiny(json_char(ironclad(&["GENETIC_ALGORITHM", "GENETIC_ALGORITHM", "STRIKE_DEFECT", "STRIKE_DEFECT", "STRIKE_DEFECT"], &[], 30, "g1"), "DEFECT"), 1);
    power(&mut cx, sts2sim::ids::power::IMPROVEMENT_POWER, 2);
    let root = Root::of(&cx);
    let mut c = cx.clone();
    let mut buf = ActionBuf::new();
    c.legal_actions(&mut buf);
    let ga = buf.iter().copied().find(|a| matches!(a, Action::PlayCard { hand_pos, .. } if c.cards[c.player.hand[*hand_pos as usize] as usize].id == sts2sim::ids::card::GENETIC_ALGORITHM)).unwrap();
    assert!(c.step(ga));
    c.gold += 25;
    c.cr_mut(PLAYER).max_hp += 4;
    let e = play_out(&mut c, true);
    let o = Outcome::of(&c, &root, e);
    assert_eq!(o.end, End::Win);
    assert!(o.growth > 0, "Genetic Algorithm grew its deck card");
    assert_eq!(o.upgrades, 2, "Improvement upgraded two deck cards");
    assert_eq!((o.gold_delta, o.max_hp_delta), (25, 4));
    assert_eq!(o.price(&Price::default()), Outcome { gold_delta: 0, max_hp_delta: 0, ..o }.price(&Price::default()));
}

#[test]
fn transformed_deck_card_keeps_its_index() {
    let cx0 = tiny(ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "x1"), 50);
    let mut cx = cx0.clone();
    let c = cx.player.hand[0];
    assert!((c as usize) < cx.deck_len as usize && cx.cards[c as usize].deck_idx == c);
    let out = cx.transform_cards(&[c], &[Some((sts2sim::ids::card::BASH, 0))]);
    let n = out[0];
    assert_eq!(cx.cards[c as usize].id, sts2sim::ids::card::STRIKE_IRONCLAD, "deck card untouched (the game transforms the combat copy only)");
    assert_eq!(cx.cards[n as usize].deck_idx, sts2sim::types::NO);
    assert_eq!(Root::of(&cx).upgrades, Root::of(&cx0).upgrades);
}

#[test]
fn root_sees_start_of_combat_potions() {
    let mut v = ironclad(&["STRIKE_IRONCLAD"; 5], &[], 30, "p1");
    v["relics"] = serde_json::json!(["PETRIFIED_TOAD"]);
    let cx = tiny(v, 50);
    let rock = sts2sim::ids::potion::POTION_SHAPED_ROCK;
    assert!(Root::of(&cx).pots.contains(&rock), "Root::of runs after the combat-start hooks: the rock is a root potion");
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
        ("card cost mod", |c| c.cards[3].mods.push(CostMod::new(-1, true, false, 2))),
        ("history counter", |c| c.hist.skills_finished_this_turn += 1),
        ("finished card", |c| c.hist.finished_cards[0] ^= 1 << 5),
        ("ring suffix entry", |c| {
            let n = (c.hist_log.n as usize - 1) % HIST_CAP;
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
        ("round", |c| c.round += 1),
        ("side", |c| c.side = Side::Enemy),
        ("in progress", |c| c.in_progress ^= true),
        ("is starting", |c| c.is_starting ^= true),
        ("pending loss", |c| c.pending_loss ^= true),
        ("stage", |c| c.stage = Stage::AwaitChoice),
        ("outcome", |c| c.outcome = Res::Defeat),
        ("creature active", |c| c.creatures[11].active ^= true),
        ("creature side", |c| c.creatures[PLAYER as usize].side = Side::Enemy),
        ("creature is player", |c| c.creatures[1].is_player ^= true),
        ("creature is pet", |c| c.creatures[1].is_pet ^= true),
        ("creature in combat", |c| c.creatures[1].in_combat ^= true),
        ("creature owner", |c| c.creatures[1].owner ^= 1),
        ("creature slot", |c| c.creatures[1].slot ^= 1),
        ("creature attacking", |c| c.creatures[1].is_attacking ^= true),
        ("monster id", |c| c.creatures[1].monster.id ^= 1),
        ("monster state", |c| c.creatures[1].monster.cur_state ^= 1),
        ("monster performed first", |c| c.creatures[1].monster.performed_first ^= true),
        ("monster spawned", |c| c.creatures[1].monster.spawned_this_turn ^= true),
        ("monster performing", |c| c.creatures[1].monster.is_performing ^= true),
        ("monster log", |c| c.creatures[1].monster.log[3] ^= 1),
        ("monster log len", |c| c.creatures[1].monster.log_len += 1),
        ("monster ever logged", |c| c.creatures[1].monster.ever_logged ^= 1 << 40),
        ("monster performed once", |c| c.creatures[1].monster.performed_once ^= 1 << 50),
        ("monster performed", |c| c.creatures[1].monster.performed[3] ^= 1),
        ("monster stun follow up", |c| c.creatures[1].monster.stun_follow_up ^= 1),
        ("monster stunned", |c| c.creatures[1].monster.stunned ^= true),
        ("monster stun performed", |c| c.creatures[1].monster.stun_performed ^= true),
        ("monster stun move", |c| c.creatures[1].monster.stun_move = Some(mv)),
        ("monster var 5", |c| c.creatures[1].monster.vars[5] += 1),
        ("power", |c| c.creatures[0].powers.push(Power::default())),
        ("power id", |c| c.creatures[0].powers.push(Power { id: 3, ..Power::default() })),
        ("power uid", |c| c.creatures[0].powers.push(Power { uid: 3, ..Power::default() })),
        ("power amount", |c| c.creatures[0].powers.push(Power { amount: 3, ..Power::default() })),
        ("power amount at turn start", |c| c.creatures[0].powers.push(Power { amount_on_turn_start: 3, ..Power::default() })),
        ("power aux", |c| c.creatures[0].powers.push(Power { aux: 3, ..Power::default() })),
        ("power applier", |c| c.creatures[0].powers.push(Power { applier: 3, ..Power::default() })),
        ("power skip tick", |c| c.creatures[0].powers.push(Power { skip_next_tick: true, ..Power::default() })),
        ("allies", |c| c.allies.push(5)),
        ("enemies", |c| c.enemies.push(5)),
        ("removed power", |c| c.removed_powers.push(RemovedPower::default())),
        ("removed power owner", |c| c.removed_powers.push(RemovedPower { owner: 1, ..RemovedPower::default() })),
        ("removed power amount", |c| c.removed_powers.push(RemovedPower { p: Power { amount: 2, ..Power::default() }, ..RemovedPower::default() })),
        ("max energy", |c| c.player.max_energy += 1),
        ("stars", |c| c.player.stars += 1),
        ("phase", |c| c.player.phase = Phase::End),
        ("exhaust pile", |c| c.player.exhaust.push(0)),
        ("play pile", |c| c.player.play.push(0)),
        ("relic", |c| c.player.relics.push(Relic::default())),
        ("relic id", |c| c.player.relics.push(Relic { id: 2, ..Relic::default() })),
        ("relic counter", |c| c.player.relics.push(Relic { counter: 2, ..Relic::default() })),
        ("relic flags", |c| c.player.relics.push(Relic { flags: 2, ..Relic::default() })),
        ("relic aux", |c| c.player.relics.push(Relic { aux: 2, ..Relic::default() })),
        ("potion slots", |c| c.player.potion_slots += 1),
        ("orb", |c| c.player.orbs.push(Orb::default())),
        ("orb kind", |c| c.player.orbs.push(Orb { kind: 2, ..Orb::default() })),
        ("orb uid", |c| c.player.orbs.push(Orb { uid: 2, ..Orb::default() })),
        ("orb val", |c| c.player.orbs.push(Orb { val: 2, ..Orb::default() })),
        ("orb slots", |c| c.player.orb_slots += 1),
        ("next orb uid", |c| c.player.next_orb_uid += 1),
        ("effect depth", |c| c.player.effect_depth += 1),
        ("arrow", |c| c.player.arrows.push(ArrowSlot::default())),
        ("arrow status", |c| c.player.arrows.push(ArrowSlot { status: ArrowStatus::Away, ..ArrowSlot::default() })),
        ("arrow impaled", |c| c.player.arrows.push(ArrowSlot { impaled: 1, ..ArrowSlot::default() })),
        ("arrow detached", |c| c.player.arrows.push(ArrowSlot { detached: true, ..ArrowSlot::default() })),
        ("arrow seq", |c| c.player.arrows.push(ArrowSlot { seq: 2, ..ArrowSlot::default() })),
        ("arrow seq counter", |c| c.player.arrow_seq += 1),
        ("card id", |c| c.cards[4].id ^= 1),
        ("card pile", |c| c.cards[4].pile ^= 1),
        ("card flags", |c| c.cards[4].flags ^= 1),
        ("card kw add", |c| c.cards[4].kw_add ^= 1),
        ("card kw remove", |c| c.cards[4].kw_remove ^= 1),
        ("card kw out add", |c| c.cards[4].kw_out_add ^= 1),
        ("card kw out remove", |c| c.cards[4].kw_out_remove ^= 1),
        ("card enchant", |c| c.cards[4].enchant ^= 1),
        ("card enchant amount", |c| c.cards[4].enchant_amount += 1),
        ("card enchant status", |c| c.cards[4].enchant_status ^= 1),
        ("card enchant aux", |c| c.cards[4].enchant_aux += 1),
        ("card affliction", |c| c.cards[4].affliction ^= 1),
        ("card affliction amount", |c| c.cards[4].affliction_amount += 1),
        ("card base replay", |c| c.cards[4].base_replay += 1),
        ("card cost base", |c| c.cards[4].cost_base -= 1),
        ("card x value", |c| c.cards[4].x_value += 1),
        ("card star mod", |c| c.cards[4].star_mods.push(CostMod::new(-1, true, false, 2))),
        ("card cost mod reduce only", |c| c.cards[3].mods.push(CostMod::new(-1, true, true, 2))),
        ("card cost mod expire", |c| c.cards[3].mods.push(CostMod::new(-1, true, false, 4))),
        ("card counter 0", |c| c.cards[4].counter[0] += 1),
        ("card deck idx", |c| c.cards[4].deck_idx ^= 1),
        ("card dupe of", |c| c.cards[4].dupe_of ^= 1),
        ("card dampen saved", |c| c.cards[4].dampen_saved ^= 1),
        ("n cards", |c| c.n_cards += 1),
        ("cards played this turn", |c| c.hist.cards_played_this_turn += 1),
        ("attacks played this turn", |c| c.hist.attacks_played_this_turn += 1),
        ("skills played this turn", |c| c.hist.skills_played_this_turn += 1),
        ("cards exhausted this turn", |c| c.hist.cards_exhausted_this_turn += 1),
        ("cards finished this turn", |c| c.hist.cards_finished_this_turn += 1),
        ("attacks finished this turn", |c| c.hist.attacks_finished_this_turn += 1),
        ("shivs finished this turn", |c| c.hist.shivs_finished_this_turn += 1),
        ("melody", |c| c.hist.melody_started_this_turn ^= 1),
        ("finished card 200", |c| c.hist.finished_cards[3] ^= 1 << 7),
        ("play amount", |c| c.hist.play_amounts.push(PlayAmount::default())),
        ("play amount uid", |c| c.hist.play_amounts.push(PlayAmount { uid: 1, ..PlayAmount::default() })),
        ("play amount card", |c| c.hist.play_amounts.push(PlayAmount { card: 1, ..PlayAmount::default() })),
        ("play amount amount", |c| c.hist.play_amounts.push(PlayAmount { amount: 1, ..PlayAmount::default() })),
        ("play ctx", |c| c.play_stack.push(pc())),
        ("play serial in ctx", |c| c.play_stack.push(PlayCtx { play: CardPlay { serial: 1, ..pc().play }, ..pc() })),
        ("play card", |c| c.play_stack.push(PlayCtx { play: CardPlay { card: 1, ..pc().play }, ..pc() })),
        ("play target", |c| c.play_stack.push(PlayCtx { play: CardPlay { target: 1, ..pc().play }, ..pc() })),
        ("play auto", |c| c.play_stack.push(PlayCtx { play: CardPlay { is_auto: true, ..pc().play }, ..pc() })),
        ("play index", |c| c.play_stack.push(PlayCtx { play: CardPlay { play_index: 1, ..pc().play }, ..pc() })),
        ("play count", |c| c.play_stack.push(PlayCtx { play: CardPlay { play_count: 1, ..pc().play }, ..pc() })),
        ("play result pile", |c| c.play_stack.push(PlayCtx { play: CardPlay { result_pile: PileType::Hand, ..pc().play }, ..pc() })),
        ("play energy spent", |c| c.play_stack.push(PlayCtx { play: CardPlay { energy_spent: 1, ..pc().play }, ..pc() })),
        ("play stars spent", |c| c.play_stack.push(PlayCtx { play: CardPlay { stars_spent: 1, ..pc().play }, ..pc() })),
        ("play energy value", |c| c.play_stack.push(PlayCtx { play: CardPlay { energy_value: 1, ..pc().play }, ..pc() })),
        ("play step", |c| c.play_stack.push(PlayCtx { step: PlayStep::OnPlay(1), ..pc() })),
        ("play step arg", |c| c.play_stack.push(PlayCtx { step: PlayStep::OnPlay(2), ..pc() })),
        ("play ctx count", |c| c.play_stack.push(PlayCtx { count: 1, ..pc() })),
        ("play result", |c| c.play_stack.push(PlayCtx { result: CardLocation::new(PileType::Hand, CardPilePosition::Bottom), ..pc() })),
        ("play result pos", |c| c.play_stack.push(PlayCtx { result: CardLocation::new(PileType::Discard, CardPilePosition::Top), ..pc() })),
        ("play hook resume", |c| c.play_stack.push(PlayCtx { hook_resume: Some(sp()), ..pc() })),
        ("potion ctx", |c| c.potion_ctx = Some(PotionCtx { potion: 0, target: 0, phase: 0 })),
        ("potion ctx potion", |c| c.potion_ctx = Some(PotionCtx { potion: 1, target: 0, phase: 0 })),
        ("potion ctx target", |c| c.potion_ctx = Some(PotionCtx { potion: 0, target: 1, phase: 0 })),
        ("potion ctx phase", |c| c.potion_ctx = Some(PotionCtx { potion: 0, target: 0, phase: 1 })),
        ("decision", |c| c.decision = Some(dec())),
        ("decision source", |c| c.decision = Some(Decision { source: DecisionSource::Pile(PileType::Draw), ..dec() })),
        ("decision pile", |c| c.decision = Some(Decision { source: DecisionSource::Pile(PileType::Discard), ..dec() })),
        ("decision min", |c| c.decision = Some(Decision { min: 1, ..dec() })),
        ("decision max", |c| c.decision = Some(Decision { max: 2, ..dec() })),
        ("decision cands", |c| c.decision = Some(Decision { cands: ArrayVec::new(), ..dec() })),
        ("decision selected", |c| {
            let mut d = dec();
            d.selected.push(0);
            c.decision = Some(d)
        }),
        ("decision confirm", |c| c.decision = Some(Decision { confirm_required: false, ..dec() })),
        ("decision skip", |c| c.decision = Some(Decision { can_skip: true, ..dec() })),
        ("decision purpose", |c| c.decision = Some(Decision { purpose: 7, ..dec() })),
        ("choice", |c| c.choice.cards.push(1)),
        ("hook ctx kind", |c| c.hook_ctx = Some((Me { kind: Kind::Relic, ..Me::default() }, 0))),
        ("hook ctx owner", |c| c.hook_ctx = Some((Me { owner: 1, ..Me::default() }, 0))),
        ("hook ctx idx", |c| c.hook_ctx = Some((Me { idx: 1, ..Me::default() }, 0))),
        ("hook ctx id", |c| c.hook_ctx = Some((Me { id: 1, ..Me::default() }, 0))),
        ("hook ctx amount", |c| c.hook_ctx = Some((Me { amount: 1, ..Me::default() }, 0))),
        ("hook ctx arg", |c| c.hook_ctx = Some((Me::default(), 1))),
        ("draw resume n", |c| c.draw_resume = Some((2, false))),
        ("draw resume flag", |c| c.draw_resume = Some((1, true))),
        ("drawing hand", |c| c.drawing_hand ^= true),
        ("draw depth", |c| c.draw_depth += 1),
        ("draw nosuspend", |c| c.draw_nosuspend += 1),
        ("hook shuffle", |c| c.hook_shuffle ^= true),
        ("strat possible", |c| c.strat_possible ^= true),
        ("replay", |c| c.replay = Some(Box::new(rp(c)))),
        ("replay s0", |c| {
            let mut r = rp(c);
            r.s0.gold += 1;
            c.replay = Some(Box::new(r))
        }),
        ("replay action", |c| c.replay = Some(Box::new(Replay { action: Action::Confirm, ..rp(c) }))),
        ("replay answers", |c| {
            let mut r = rp(c);
            r.answers.push(ArrayVec::new());
            c.replay = Some(Box::new(r))
        }),
        ("replay pos", |c| c.replay = Some(Box::new(Replay { pos: 1, ..rp(c) }))),
        ("replay at prompt", |c| c.replay = Some(Box::new(Replay { at_prompt: true, ..rp(c) }))),
        ("replay done", |c| c.replay = Some(Box::new(Replay { done: true, ..rp(c) }))),
        ("replay capture", |c| c.replay = Some(Box::new(Replay { capture: Some(Box::new(c.clone())), ..rp(c) }))),
        ("turn cont", |c| c.turn_cont += 1),
        ("susp", |c| c.susp.push(sp())),
        ("susp bit", |c| c.susp.push(SuspPass { bit: 1, ..sp() })),
        ("susp me", |c| c.susp.push(SuspPass { me: Me { id: 1, ..Me::default() }, ..sp() })),
        ("susp pos", |c| c.susp.push(SuspPass { pos: 1, ..sp() })),
        ("susp full", |c| c.susp.push(SuspPass { full: true, ..sp() })),
        ("susp rest", |c| {
            let mut s = sp();
            s.rest.push(Me::default());
            c.susp.push(s)
        }),
        ("draw pass", |c| c.draw_pass = Some((0, 0))),
        ("draw pass card", |c| c.draw_pass = Some((1, 0))),
        ("draw pass arg", |c| c.draw_pass = Some((0, 1))),
        ("enemy cont list", |c| {
            let mut l = ArrayVec::new();
            l.push(1);
            c.enemy_cont = Some((l, 0, 0))
        }),
        ("enemy cont a", |c| c.enemy_cont = Some((Default::default(), 1, 0))),
        ("enemy cont b", |c| c.enemy_cont = Some((Default::default(), 0, 1))),
        ("end turn resume", |c| c.end_turn_resume = Some(Me::default())),
        ("missing", |c| c.missing = Some((Kind::Card, 0))),
        ("missing kind", |c| c.missing = Some((Kind::Relic, 0))),
        ("missing id", |c| c.missing = Some((Kind::Card, 1))),
        ("hook depth", |c| c.hook_depth += 1),
        ("player hooks active", |c| c.player_hooks_active ^= true),
        ("escaped", |c| c.escaped += 1),
        ("ran out of time", |c| c.ran_out_of_time ^= true),
        ("hunt rewards", |c| c.run.hunt += 1),
        ("grimoire removals", |c| c.run.grimoire += 1),
        ("royalties gold", |c| c.run.royalties += 1),
        ("heist gold", |c| c.run.heist += 1),
        ("merc stole", |c| c.run.merc_stole ^= true),
        ("fat escaped", |c| c.run.fat_escaped ^= true),
        ("spawned types", |c| c.run.spawned ^= 1 << 100),
        ("cards lost", |c| c.run.lost ^= 1 << 70),
        ("cards returned", |c| c.run.returned ^= 1 << 3),
        ("extra turn", |c| c.extra_turn ^= true),
        ("dmg card", |c| c.dmg_card ^= 1),
        ("dmg receiver", |c| c.dmg_result.receiver ^= 1),
        ("dmg unblocked", |c| c.dmg_result.unblocked += 1),
        ("dmg overkill", |c| c.dmg_result.overkill += 1),
        ("dmg killed", |c| c.dmg_result.killed ^= true),
        ("dmg blocked", |c| c.dmg_result.blocked += 1),
        ("dmg block broken", |c| c.dmg_result.block_broken ^= true),
        ("dmg fully blocked", |c| c.dmg_result.fully_blocked ^= true),
        ("dmg hit", |c| c.dmg_result.hit ^= 1),
        ("attack results", |c| c.attack_results.push(DamageResult::default())),
        ("attack hit sizes", |c| c.attack_hit_sizes.push(1)),
        ("attack unblocked hits", |c| c.attack_unblocked_hits += 1),
        ("attack player hits", |c| c.attack_player_hits += 1),
        ("autoplay", |c| c.autoplay_stack.push(aq())),
        ("autoplay cards", |c| {
            let mut q = aq();
            q.cards.push(1);
            c.autoplay_stack.push(q)
        }),
        ("autoplay force exhaust", |c| c.autoplay_stack.push(AutoQueue { force_exhaust: true, ..aq() })),
        ("autoplay sly", |c| c.autoplay_stack.push(AutoQueue { sly: true, ..aq() })),
        ("autoplay plain", |c| c.autoplay_stack.push(AutoQueue { plain: true, ..aq() })),
        ("autoplay owner", |c| c.autoplay_stack.push(AutoQueue { owner: 1, ..aq() })),
        ("ethereal finished", |c| c.hist_log.ethereal_finished += 1),
        ("player hits taken", |c| c.hist_log.player_hits_taken += 1),
        ("generated by player", |c| c.hist_log.generated_by_player += 1),
        ("lightning channeled", |c| c.hist_log.lightning_channeled += 1),
        ("sadness generated", |c| c.hist_log.sadness_generated_by_player += 1),
        ("ring kind", |c| last(c).kind = sts2sim::engine::HKind::ArrowShot),
        ("ring side", |c| last(c).side = Side::Enemy),
        ("ring flags", |c| last(c).flags ^= 1),
        ("ring props", |c| last(c).props ^= 1),
        ("ring round", |c| last(c).round += 1),
        ("ring turn", |c| last(c).turn += 1),
        ("ring actor", |c| last(c).actor ^= 1),
        ("ring other", |c| last(c).other ^= 1),
        ("ring card", |c| last(c).card ^= 1),
        ("ring aux", |c| last(c).aux ^= 1),
        ("ring id", |c| last(c).id ^= 1),
        ("deck enchant", |c| c.deck_enchant_inc[3] += 1),
        ("deck len", |c| c.deck_len += 1),
        ("deck upgradable low", |c| c.deck_upgradable ^= 1),
        ("cur power card", |c| c.cur_power_card ^= 1),
        ("auto select", |c| c.auto_select ^= true),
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

fn mv(_: &mut Combat, _: u8) {}

fn pc() -> PlayCtx {
    let play = CardPlay { serial: 0, card: 0, target: 0, is_auto: false, play_index: 0, play_count: 0, result_pile: PileType::Discard, energy_spent: 0, stars_spent: 0, energy_value: 0 };
    PlayCtx { play, step: PlayStep::Before, count: 0, result: CardLocation::new(PileType::Discard, CardPilePosition::Bottom), hook_resume: None }
}

fn sp() -> SuspPass {
    SuspPass { bit: 0, me: Me::default(), pos: 0, full: false, rest: ArrayVec::new() }
}

fn dec() -> Decision {
    let mut cands = ArrayVec::new();
    cands.push(0);
    Decision { source: DecisionSource::Hand, min: 0, max: 1, cands, selected: ArrayVec::new(), confirm_required: true, can_skip: false, purpose: 0 }
}

fn aq() -> AutoQueue {
    AutoQueue { cards: ArrayVec::new(), force_exhaust: false, sly: false, plain: false, owner: 0 }
}

fn rp(c: &Combat) -> Replay {
    Replay { s0: c.clone(), action: Action::EndTurn, answers: ArrayVec::new(), pos: 0, at_prompt: false, done: false, capture: None }
}

fn last(c: &mut Combat) -> &mut HistEntry {
    &mut c.hist_log.entries[(c.hist_log.n as usize - 1) % HIST_CAP]
}

#[test]
fn key_repeats_after_pick_toggle() {
    let (_, cx, _) = scenarios().into_iter().find(|s| s.0 == "purity").unwrap();
    let mut c = cx.clone();
    let pos = c.player.hand.iter().position(|&k| sts2sim::ids::card::NAMES[c.cards[k as usize].id as usize] == "PURITY").unwrap();
    assert!(c.step(Action::PlayCard { hand_pos: pos as u8, target: sts2sim::types::NO }));
    let d = c.decision.as_ref().expect("Purity asks");
    assert!(d.max >= 2, "multi-select");
    let k0 = key(&c);
    assert!(c.step(Action::Pick { idx: 0 }));
    assert_ne!(key(&c), k0);
    assert!(c.step(Action::Pick { idx: 0 }));
    assert_eq!(key(&c), k0, "deselect returns to the same state");
    let mut direct = c.clone();
    assert!(direct.step(Action::Pick { idx: 1 }));
    for a in [Action::Pick { idx: 0 }, Action::Pick { idx: 1 }, Action::Pick { idx: 0 }] {
        assert!(c.step(a));
    }
    assert_eq!(key(&c), key(&direct), "a deselect leaves the remaining picks in order");
}

#[test]
fn any_abort_unproves() {
    let (_, cx, cap) = scenarios().remove(0);
    let s = solve(&cx, &BruteCfg { node_budget: 10, ..cfg(cap, Enum::Raw) });
    assert!(s.stats.aborts > 0 && !s.proved);
    let s = solve(&cx, &BruteCfg { max_depth: 3, ..cfg(cap, Enum::Raw) });
    assert!(s.stats.aborts > 0 && !s.proved);
    let mut broken = cx.clone();
    broken.overflow |= 1;
    assert!(!solve(&broken, &cfg(cap, Enum::Raw)).proved);
}

// Fights whose optimum needs a multi-card selection: Purity exhausting two Burns, Prepared+ discarding two Burns.
fn multi_pick_fights() -> Vec<(&'static str, Combat, i32)> {
    let burns = |mut v: serde_json::Value| {
        v["max_hp"] = 20.into();
        v
    };
    let prepared = serde_json::json!([{"id": "PREPARED", "upgrade": 1}, "BURN", "BURN", "STRIKE_SILENT", "STRIKE_SILENT", "STRIKE_SILENT"]);
    let mut silent_v = burns(silent(&[], 12, "p"));
    silent_v["deck"] = prepared;
    vec![
        ("purity_burns", tiny(burns(ironclad(&["PURITY", "BURN", "BURN", "STRIKE_IRONCLAD", "STRIKE_IRONCLAD"], &[], 12, "o")), 18), 2),
        ("prepared_burns", tiny(silent_v, 20), 2),
    ]
}

fn has_multi_pick(line: &[Action]) -> bool {
    line.windows(2).any(|w| matches!(w, [Action::Pick { .. }, Action::Pick { .. }]))
}

#[test]
fn multi_pick_optimum_raw_equals_reduced() {
    for (name, cx, cap) in multi_pick_fights() {
        let raw = solve(&cx, &cfg(cap, Enum::Ordered));
        let red = solve(&cx, &cfg(cap, Enum::Reduced));
        println!("{name}: raw {:.4} ({} nodes) reduced {:.4} ({} nodes) lines {:?} {:?}", raw.value, raw.stats.nodes, red.value, red.stats.nodes, raw.line, red.line);
        assert!(raw.proved && red.proved, "{name}: aborts {} {}", raw.stats.aborts, red.stats.aborts);
        assert_eq!(raw.value, red.value, "{name}");
        assert!(has_multi_pick(&raw.line) && has_multi_pick(&red.line), "{name}: optimum without a multi-pick");
    }
}

pub const FINDERS: [(&str, Finder); 5] = [
    ("random", Finder::Random),
    ("nrpa", Finder::Nrpa { level: 2, iters: 32 }),
    ("go-explore", Finder::GoExplore { explore: 20 }),
    ("ge-nrpa", Finder::GeNrpa { explore: 20, level: 2, iters: 32 }),
    ("ge-win", Finder::GeWin { explore: 20, level: 2, iters: 32 }),
];

#[test]
fn finders_reach_the_optimum_on_tiny_fights() {
    let mut misses = Vec::new();
    for (name, cx, cap) in scenarios().into_iter().chain(multi_pick_fights()) {
        let c = cfg(cap, Enum::Reduced);
        let opt = solve(&cx, &c).value;
        for (fname, f) in FINDERS {
            let r = find(&cx, f, &c.price, 100_000, 1);
            if !r.line.is_empty() {
                assert_eq!(replay(&cx, &r.line, &c.price).price(&c.price), r.value, "{name} {fname}: line does not replay to its value");
            }
            assert!(r.value <= opt, "{name} {fname} beats the brute-force optimum");
            println!("{name:<16} {fname:<10} {:.4} / {:.4} steps {}", r.value, opt, r.steps);
            if r.value < opt {
                misses.push(format!("{name} {fname}"));
            }
        }
    }
    assert!(misses.iter().all(|m| m.ends_with("random")), "missed optimum: {misses:?}");
}

#[test]
fn find_at_marks_equal_separate_budgets() {
    for (name, cx, cap) in scenarios().into_iter().chain(multi_pick_fights()) {
        let p = cfg(cap, Enum::Reduced).price;
        for (fname, f) in FINDERS.into_iter().filter(|(n, _)| *n != "ge-nrpa") {
            let (at, _) = find_at(&cx, f, &p, &[700, 3_000, 20_000], 7);
            for (k, m) in [700, 3_000, 20_000].into_iter().enumerate() {
                let r = find(&cx, f, &p, m, 7);
                assert_eq!((at[k].value, &at[k].line), (r.value, &r.line), "{name} {fname} mark {m}");
            }
        }
    }
}

#[test]
fn front_keeps_non_dominated() {
    let p = Price::default();
    let w = Outcome { end: End::Win, hp: 30, max_hp: 40, pots_root: 0b11, pots_kept: 0b11, ..Outcome::default() };
    let mut f = Front::default();
    assert!(f.insert(&Outcome::default(), &[Action::EndTurn], 1, &p), "a death while nothing survived");
    assert!(!f.insert(&Outcome { turns: 2, ..Outcome::default() }, &[], 2, &p), "one death stands for all");
    assert!(f.insert(&Outcome { hp: 20, ..w }, &[], 3, &p));
    assert_eq!(f.pts.len(), 1, "a survive evicts the death");
    assert!(f.insert(&Outcome { hp: 35, pots_kept: 0b01, ..w }, &[], 4, &p), "trade-off kept");
    assert!(!f.insert(&Outcome { hp: 20, turns: 5, ..w }, &[], 5, &p), "an equal vector keeps the first");
    assert!(f.insert(&Outcome { hp: 36, ..w }, &[], 6, &p));
    assert_eq!((f.pts.len(), f.pts[0].steps), (1, 6), "dominated points evicted");
    assert!(f.insert(&Outcome { hp: 36, relics: 1, ..w }, &[], 7, &p), "relic state: equal or incomparable");
    assert_eq!((f.pts.len(), f.no_relic_front().len()), (2, 1));
}

#[test]
fn hooked_finder_keeps_forbidden_potions() {
    let (_, cx, cap) = scenarios().into_iter().find(|s| s.0 == "potion").unwrap();
    let p = Price { turn_cap: cap, ..Price::default() };
    let root = Root::of(&cx);
    for mask in [0u16, 0b01, 0b10, u16::MAX] {
        let allow = potion_mask(root, mask);
        let hook = Hook { allow: Some(&allow), ..Hook::default() };
        let (_, ends) = find_hooked(&cx, Finder::GeWin { explore: 20, level: 2, iters: 32 }, &p, &[100_000], 1, hook);
        assert!(!ends.front.pts.is_empty());
        for q in &ends.front.pts {
            assert_eq!(replay(&cx, &q.line, &p), q.out, "kept point replays");
            assert_eq!(q.out.pots_root & !q.out.pots_kept & !mask, 0, "mask {mask:b}: a forbidden root potion spent");
        }
    }
}

#[test]
fn ge_win_switches_on_the_win_predicate() {
    for (name, cx, cap) in scenarios() {
        let p = Price { turn_cap: cap, ..Price::default() };
        let never = |_: &Outcome| false;
        let (h, _) = find_hooked(&cx, Finder::GeWin { explore: 20, level: 2, iters: 32 }, &p, &[20_000], 3, Hook { win: &never, ..Hook::default() });
        let (g, _) = find_at(&cx, Finder::GoExplore { explore: 20 }, &p, &[20_000], 3);
        assert_eq!((h[0].value, &h[0].line), (g[0].value, &g[0].line), "{name}: no win on offer = Go-Explore throughout");
    }
}

#[test]
fn blind_decision_reads_only_the_visible_state() {
    use sts2env::exact::blind::{decide, play, sample, Pimc};
    let deck = ["STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "BASH", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD", "ARMAMENTS", "TRUE_GRIT", "STRIKE_IRONCLAD", "DEFEND_IRONCLAD"];
    let start = tiny(ironclad(&deck, &["FIRE_POTION"], 30, "bl"), 40);
    let p = Price::default();
    let cfg = Pimc { n: 3, s: 4000, blind: true, ..Pimc::default() };
    for cx in [start.clone(), mid_fight()] {
        // same visible state, other hidden state (pile orders, every RNG stream)
        let mut twin = cx.clone();
        assert!(twin.determinize(777));
        assert_ne!(key(&twin), key(&cx));
        for s in 0..4 {
            assert_eq!(key(&sample(&cx, s)), key(&sample(&twin, s)), "a sample depends on the hidden state");
        }
        let root = Root::of(&cx);
        for seed in 0..3 {
            let (a, b) = (decide(&cx, root, &p, None, cfg, seed), decide(&twin, root, &p, None, cfg, seed));
            assert!(a.legal > 1);
            assert_eq!(a.action, b.action);
        }
    }
    // a whole blind game on two hidden states agrees for as long as the visible states do (here: the first decision)
    let mut twin = start.clone();
    assert!(twin.determinize(5));
    let (a, b) = (play(&start, &p, None, cfg, 9), play(&twin, &p, None, cfg, 9));
    assert_eq!(a.line[0], b.line[0]);
    assert!(a.decisions > 0 && a.steps > 0);
}

#[test]
fn dead_end_start_returns_and_is_never_chosen() {
    use sts2env::exact::blind::{decide, Pimc};
    // Charge: pick exactly 2 draw-pile cards; picking the last candidate first leaves no ascending completion
    let deck = ["CHARGE"; 5].iter().chain(["STRIKE_REGENT"; 6].iter()).copied().collect::<Vec<_>>();
    let cx = tiny(json_char(ironclad(&deck, &[], 30, "dead"), "REGENT"), 60);
    let mut buf = ActionBuf::new();
    let charge = (0..cx.player.hand.len()).find(|&i| cx.cards[cx.player.hand[i] as usize].id == sts2sim::ids::card::CHARGE).expect("a Charge in hand");
    let mut at = cx.clone();
    assert!(at.step(Action::PlayCard { hand_pos: charge as u8, target: sts2sim::types::NO }));
    let d = at.decision.as_ref().expect("Charge asks");
    assert_eq!((d.min, d.max), (2, 2));
    let last = (at.decision_view(d).len() - 1) as u8;
    let mut dead = at.clone();
    assert!(dead.step(Action::Pick { idx: last }));
    assert!(sts2env::exact::brute::actions(&dead, Enum::Reduced, &mut buf).is_empty(), "dead end");
    let p = Price::default();
    for f in [Finder::Random, Finder::Nrpa { level: 1, iters: 8 }, Finder::GoExplore { explore: 20 }, sts2env::exact::finders::LABEL] {
        assert_eq!(find(&dead, f, &p, 1000, 1).value, p.loss);
    }
    for blind in [true, false] {
        let r = decide(&at, Root::of(&cx), &p, None, Pimc { n: 2, s: 2000, blind, ..Pimc::default() }, 3);
        assert!(r.legal > 1 && r.action != Some(Action::Pick { idx: last }));
    }
}

#[test]
fn blind_at_a_replayed_prompt_takes_the_first_action() {
    use sts2env::exact::blind::{decide, Pimc};
    // Stratagem's shuffle prompt inside a card's draw cannot pause: the sim replays it (`engine/replay.rs`), and a state
    // at that prompt cannot be determinized
    let deck = ["STRATAGEM", "POMMEL_STRIKE", "SHRUG_IT_OFF", "BATTLE_TRANCE", "POMMEL_STRIKE", "SHRUG_IT_OFF", "BURNING_PACT", "STRIKE_IRONCLAD"];
    let p = Price::default();
    let mut buf = ActionBuf::new();
    let mut found = 0;
    for seed in 0..200u64 {
        let mut cx = tiny(ironclad(&deck, &[], 40, &format!("rp{seed}")), 300);
        let root = Root::of(&cx);
        let mut rng = Rng::new(seed);
        for _ in 0..60 {
            if sts2env::exact::objective::end_of(&cx, &p).is_some() {
                break;
            }
            let acts = sts2env::exact::brute::actions(&cx, Enum::Reduced, &mut buf);
            if cx.replay.is_some() && acts.len() > 1 {
                let d = decide(&cx, root, &p, None, Pimc { n: 2, s: 400, blind: true, ..Pimc::default() }, seed);
                assert!(d.replayed && d.steps == 0 && d.action == Some(acts[0]));
                assert!(!decide(&cx, root, &p, None, Pimc { n: 2, s: 400, blind: false, ..Pimc::default() }, seed).replayed);
                found += 1;
                break;
            }
            let Some(&a) = acts.get(rng.next_int(acts.len() as i32) as usize) else { break };
            assert!(cx.step(a));
        }
    }
    assert!(found > 0, "no replayed prompt reached");
}
