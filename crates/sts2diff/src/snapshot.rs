use serde_json::{json, Map, Value};
use sts2sim::defs::Intent;
use sts2sim::ids;
use sts2sim::state::*;
use sts2sim::types::*;

fn phase(p: Phase) -> &'static str {
    match p {
        Phase::None => "None",
        Phase::Start => "Start",
        Phase::AutoPrePlay => "AutoPrePlay",
        Phase::Play => "Play",
        Phase::AutoPostPlay => "AutoPostPlay",
        Phase::End => "End",
    }
}

fn powers(cx: &Combat, c: Cid) -> Value {
    Value::Array(
        cx.cr(c)
            .powers
            .iter()
            .map(|p| {
                let mut m = Map::new();
                m.insert("id".into(), json!(ids::power::NAMES[p.id as usize]));
                m.insert("amount".into(), json!(p.amount));
                if p.amount_on_turn_start != p.amount {
                    m.insert("amount_on_turn_start".into(), json!(p.amount_on_turn_start));
                }
                if p.id == ids::power::IMPALED_POWER {
                    m.insert("hit_counter".into(), json!(p.aux));
                    m.insert("arrows".into(), json!(cx.impaled_arrows(c)));
                }
                Value::Object(m)
            })
            .collect(),
    )
}

fn card(cx: &Combat, c: CardIdx, with_cost: bool) -> Value {
    let k = &cx.cards[c as usize];
    let mut m = Map::new();
    m.insert("id".into(), json!(ids::card::NAMES[k.id as usize]));
    m.insert("upgrade".into(), json!(k.upgrade));
    if k.affliction != 0 {
        m.insert("affliction".into(), json!({"id": ids::affliction::NAMES[(k.affliction - 1) as usize], "amount": k.affliction_amount}));
    }
    if with_cost {
        m.insert("cost".into(), json!(if cx.card_def(c).x_cost { -1 } else { cx.card_cost(c, true).max(0) }));
        let kws = cx.card_keywords(c);
        let mut names: Vec<&str> = vec![];
        for (bit, n) in [(kw::EXHAUST, "Exhaust"), (kw::ETHEREAL, "Ethereal"), (kw::INNATE, "Innate"), (kw::UNPLAYABLE, "Unplayable"), (kw::RETAIN, "Retain"), (kw::SLY, "Sly"), (kw::ETERNAL, "Eternal")] {
            if kws & bit != 0 {
                names.push(n);
            }
        }
        names.sort();
        m.insert("keywords".into(), json!(names));
        if k.enchant != 0 {
            m.insert("enchantment".into(), json!({"id": ids::enchantment::NAMES[(k.enchant - 1) as usize], "amount": k.enchant_amount}));
        }
        if cx.card_has_star_cost_x(c) {
            m.insert("star_cost".into(), json!(-1));
        } else if cx.card_current_star_cost(c) >= 0 {
            m.insert("star_cost".into(), json!(cx.card_star_cost(c)));
        }
        if k.id == ids::card::SOVEREIGN_BLADE || k.id == ids::card::KINGLY_PUNCH {
            m.insert("base_damage".into(), json!(cx.card_base_damage(c)));
        }
    }
    Value::Object(m)
}

fn pile(cx: &Combat, p: &Pile, with_cost: bool) -> Value {
    Value::Array(p.iter().map(|&c| card(cx, c, with_cost)).collect())
}

fn rng(r: &sts2sim::rng::Rng) -> Value {
    let s = r.state();
    json!({"counter": r.counter, "s0": s[0], "s1": s[1], "s2": s[2], "s3": s[3]})
}

fn enemy(cx: &Combat, e: Cid) -> Value {
    let cr = cx.cr(e);
    let ms = &cr.monster;
    let mut m = Map::new();
    m.insert("id".into(), json!(ids::monster::NAMES[ms.id as usize]));
    m.insert("hp".into(), json!(cr.hp));
    m.insert("max_hp".into(), json!(cr.max_hp));
    m.insert("block".into(), json!(cr.block));
    m.insert("alive".into(), json!(cr.is_alive()));
    m.insert("powers".into(), powers(cx, e));
    if ms.next_move != NO {
        if let Some((id, intents)) = cx.move_view(e) {
            m.insert("next_move".into(), json!(id));
            let mut list = vec![];
            for it in intents.iter() {
                list.push(match it {
                    Intent::Attack { damage, hits } => {
                        let d = cx.intent_damage(e, damage(cx, e));
                        let h = hits(cx, e);
                        json!({"type": "Attack", "damage": d, "hits": h, "total_damage": d * h})
                    }
                    Intent::Buff => json!({"type": "Buff"}),
                    Intent::Debuff => json!({"type": "Debuff"}),
                    Intent::DebuffStrong => json!({"type": "DebuffStrong"}),
                    Intent::Defend => json!({"type": "Defend"}),
                    Intent::Escape => json!({"type": "Escape"}),
                    Intent::Heal => json!({"type": "Heal"}),
                    Intent::Hidden => json!({"type": "Hidden"}),
                    Intent::Summon => json!({"type": "Summon"}),
                    Intent::Sleep => json!({"type": "Sleep"}),
                    Intent::Stun => json!({"type": "Stun"}),
                    Intent::StatusCard => json!({"type": "StatusCard"}),
                    Intent::CardDebuff => json!({"type": "CardDebuff"}),
                    Intent::DeathBlow => json!({"type": "DeathBlow"}),
                    Intent::DeathBlowAttack { damage } => {
                        let d = cx.intent_damage(e, damage(cx, e));
                        json!({"type": "DeathBlow", "damage": d, "hits": 1, "total_damage": d})
                    }
                });
            }
            m.insert("intents".into(), Value::Array(list));
        }
    }
    Value::Object(m)
}

fn relic(cx: &Combat, r: &Relic) -> Value {
    let l = sts2sim::content::relic_listener(r.id);
    let mut m = Map::new();
    m.insert("id".into(), json!(ids::relic::NAMES[r.id as usize]));
    let mut props = Map::new();
    for d in l.meta_props() {
        if !d.lit.is_empty() {
            props.insert(d.name.into(), serde_json::from_str(d.lit).expect("bad PropDef literal"));
            continue;
        }
        let v = r.get(d.slot);
        if d.skip_default && v == 0 {
            continue;
        }
        props.insert(
            d.name.into(),
            if d.relic {
                json!(format!("RELIC.{}", ids::relic::NAMES.get(v as usize - 1).copied().unwrap_or("NONE")))
            } else if d.boolean {
                json!(v != 0)
            } else {
                json!(v)
            },
        );
    }
    if !props.is_empty() {
        m.insert("props".into(), Value::Object(props));
    }
    if let Some(c) = l.meta_display(cx, r) {
        m.insert("counter".into(), json!(c));
    }
    Value::Object(m)
}

/// Fight-end run effects (the player survived; oracle `Dump.RunEnd`): extra rewards, gold share, time-out, and each
/// fight-start deck card's end state (deck card `i` = `cx.cards[i]`).
fn run_end(cx: &Combat) -> Value {
    let r = &cx.run;
    // War Hammer (elite) / Fishing Rod (every 3rd monster fight) upgrade deck cards after the fight: not modelled (fixed by
    // the encounter, macro's), so the deck upgrades are not compared when one fired
    let relic_upgrades = cx.player.relics.iter().any(|q| {
        (q.id == ids::relic::WAR_HAMMER && cx.room_type == 1) || (q.id == ids::relic::FISHING_ROD && cx.room_type == 0 && q.counter % sts2sim::content::gen_relics::fishing_rod::COMBATS == 0)
    });
    let deck: Vec<Value> = (0..(cx.deck_len as usize).min(MAX_DECK))
        .map(|i| {
            let k = &cx.cards[i];
            let mut m = json!({"id": ids::card::NAMES[k.id as usize], "in_deck": (r.lost | r.returned) & 1u128 << i == 0, "enchant_inc": cx.deck_enchant_inc[i]});
            if !relic_upgrades {
                m["upgrade"] = json!(cx.deck_upgrade[i]);
            }
            let grown = match k.id {
                ids::card::GENETIC_ALGORITHM => Some("IncreasedBlock"),
                ids::card::THE_SCYTHE => Some("IncreasedDamage"),
                ids::card::SHOW_OFF => Some("IncreasedAim"),
                _ => None,
            };
            if let Some(n) = grown {
                m["props"] = json!({n: k.counter[0]});
            }
            m
        })
        .collect();
    json!({
        "extra_rewards": {"card": r.hunt, "removal": r.grimoire, "gold": r.royalties, "gold_stolen_back": r.heist, "special_card": r.returned.count_ones(), "other": 0},
        "gold_share_e6": (cx.gold_share() as f64 * 1e6).round() as i64,
        "ran_out_of_time": cx.ran_out_of_time,
        "deck": deck,
    })
}

pub fn snapshot(cx: &Combat) -> Value {
    let me = cx.cr(PLAYER);
    let over = cx.stage == Stage::Over;
    let mut o = Map::new();
    o.insert("round".into(), json!(cx.round));
    o.insert("side".into(), json!(if cx.side == Side::Player { "player" } else { "enemy" }));
    o.insert("turn".into(), json!(cx.player.turn_number));
    o.insert("phase".into(), json!(phase(cx.player.phase)));
    o.insert("energy".into(), json!(cx.player.energy));
    o.insert("max_energy".into(), json!(cx.max_energy()));
    o.insert("stars".into(), json!(cx.player.stars));
    o.insert("gold".into(), json!(cx.gold));
    o.insert("combat_in_progress".into(), json!(cx.in_progress));
    o.insert("combat_over".into(), json!(over));
    o.insert("player".into(), json!({"hp": me.hp, "max_hp": me.max_hp, "block": me.block, "alive": me.is_alive(), "powers": powers(cx, PLAYER)}));
    o.insert(
        "pets".into(),
        Value::Array(
            cx.allies
                .iter()
                .skip(1)
                .filter(|&&c| cx.cr(c).is_pet && cx.outcome != Outcome::Victory)
                .map(|&c| {
                    let cr = cx.cr(c);
                    json!({"id": ids::monster::NAMES[cr.monster.id as usize], "hp": cr.hp, "max_hp": cr.max_hp, "block": cr.block,
                           "alive": cr.is_alive(), "powers": powers(cx, c)})
                })
                .collect(),
        ),
    );
    o.insert("enemies".into(), Value::Array(cx.enemies.iter().map(|&e| enemy(cx, e)).collect()));
    if !over {
        o.insert(
            "orbs".into(),
            Value::Array(
                cx.player
                    .orbs
                    .iter()
                    .map(|b| json!({"id": ids::orb::NAMES[b.kind as usize], "passive": cx.orb_passive_val(b).trunc(), "evoke": cx.orb_evoke_val(b).trunc()}))
                    .collect(),
            ),
        );
        o.insert("orb_capacity".into(), json!(cx.player.orb_slots));
        if !cx.player.arrows.is_empty() {
            o.insert(
                "arrows".into(),
                Value::Array(
                    cx.player
                        .arrows
                        .iter()
                        .map(|a| {
                            json!(match a.status {
                                ArrowStatus::Retrieved => "Retrieved",
                                ArrowStatus::Away => "Away",
                            })
                        })
                        .collect(),
                ),
            );
        }
        if cx.character == character::FOOL {
            o.insert(
                "melody".into(),
                json!({"wah": cx.melody_played_this_turn(tag::WAH), "cho": cx.melody_played_this_turn(tag::CHO), "ki": cx.melody_played_this_turn(tag::KI)}),
            );
        }
        o.insert("hand".into(), pile(cx, &cx.player.hand, true));
        o.insert("draw".into(), pile(cx, &cx.player.draw, false));
        o.insert("discard".into(), pile(cx, &cx.player.discard, false));
        o.insert("exhaust".into(), pile(cx, &cx.player.exhaust, false));
    }
    o.insert("relics".into(), Value::Array(cx.player.relics.iter().map(|r| relic(cx, r)).collect()));
    o.insert(
        "potions".into(),
        Value::Array(cx.player.potions.iter().enumerate().filter_map(|(i, p)| p.map(|p| json!({"slot": i, "id": ids::potion::NAMES[p.id as usize]}))).collect()),
    );
    if over && cx.outcome == Outcome::Victory {
        o.insert("run".into(), run_end(cx));
    }
    let r = &cx.rng;
    o.insert(
        "rng".into(),
        json!({"shuffle": rng(&r.shuffle), "combat_card_generation": rng(&r.combat_card_generation),
               "combat_potion_generation": rng(&r.combat_potion_generation), "combat_card_selection": rng(&r.combat_card_selection),
               "combat_energy_costs": rng(&r.combat_energy_costs), "combat_targets": rng(&r.combat_targets),
               "monster_ai": rng(&r.monster_ai), "niche": rng(&r.niche), "combat_orbs": rng(&r.combat_orbs)}),
    );
    Value::Object(o)
}
