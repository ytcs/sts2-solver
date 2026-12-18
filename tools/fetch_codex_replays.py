#!/usr/bin/env python3
"""Fetch & parse proven-winnable real human A10 v0.115.0 replays from Spire Codex API.

Produces validated sts2sim scenario JSONs split cleanly by run_hash into:
  - <out_dir>/human_a10_train.json  (80% of runs: Boss/Elite/Hallway training pool)
  - <out_dir>/human_a10_bench.json  (20% of runs: strictly held-out human A10 benchmark)
  - <out_dir>/human_a10_bosses.json (all Boss fights across fetched runs, with human_hp_lost metadata)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import sts2  # noqa: E402
import fuzz_gen_mix as fg  # noqa: E402

CHARS = ("IRONCLAD", "SILENT", "DEFECT", "REGENT", "NECROBINDER", "FOOL")
API_BASE = "https://spire-codex.com/api"
UA = "sts2-solver-research/1.0"


import subprocess


def _get_bytes(url: str, timeout: float = 25.0) -> bytes:
    for attempt in range(4):
        res = subprocess.run(
            ["curl", "-sSfL", "--compressed", "--max-time", str(int(timeout)), url],
            capture_output=True,
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout
        time.sleep(1.5 * (attempt + 1))
    res = subprocess.run(
        ["curl", "-sSfL", "--compressed", "--max-time", str(int(timeout)), url],
        capture_output=True,
        check=True,
    )
    return res.stdout


def fetch_run_list(ch: str, build_id: str, ascension: int, want: int) -> list[dict]:
    out = []
    page = 1
    while len(out) < want and page <= 8:
        q = urllib.parse.urlencode({
            "build_id": build_id,
            "ascension": ascension,
            "win": "true",
            "character": ch,
            "per_page": 30,
            "page": page,
        })
        data = json.loads(_get_bytes(f"{API_BASE}/replays?{q}"))
        runs = data.get("runs", [])
        if not runs:
            break
        for r in runs:
            if r.get("game_mode") == "standard" and r.get("win") and not r.get("was_abandoned"):
                out.append(r)
                if len(out) >= want:
                    break
        if len(runs) < 30:
            break
        page += 1
        time.sleep(0.5)
    return out


def parse_replay(raw_text: str, run_hash: str, known_cards: set[str], known_relics: set[str],
                 known_potions: set[str], known_encs: set[str], known_enchants: set[str]) -> list[dict]:
    lines = [json.loads(l) for l in raw_text.splitlines() if l.strip()]
    if not lines:
        return []
    hdr = next((x for x in lines if x.get("t") == "header"), None)
    if not hdr:
        return []
    if hdr.get("game_mode") != "standard" or hdr.get("modifiers"):
        return []
    if int(hdr.get("player_count", 1) or 1) != 1:
        return []
    if any(m.get("affects_gameplay") for m in hdr.get("mods") or []):
        return []
    ch = hdr.get("character", "")
    if ch not in fg.STARTERS:
        return []
    _, starter_relic, hp0, base_energy, base_orbs = fg.STARTERS[ch]
    max_hp = int(hdr.get("starting_max_hp", hp0))
    hp = max_hp
    gold = 99
    deck: list[dict] = []
    relics: list[str] = [starter_relic] if starter_relic in known_relics else []
    relic_counters: dict[str, int] = {}
    potions: list[str] = []
    in_combat = False

    # Pre-scan combat_end & first energy/turn after each combat_start index
    scenarios: list[dict] = []
    n = len(lines)
    for i, ev in enumerate(lines):
        t = ev.get("t")
        if t == "resume":
            if "hp" in ev:
                hp = int(ev["hp"])
            if "max_hp" in ev:
                max_hp = int(ev["max_hp"])
            if "gold" in ev:
                gold = int(ev["gold"])
            if isinstance(ev.get("relics"), list):
                relics = [r.get("id") if isinstance(r, dict) else r for r in ev["relics"]]
                relics = [r for r in relics if r and r in known_relics]
            if isinstance(ev.get("potions"), list):
                potions = [p.get("id") if isinstance(p, dict) else p for p in ev["potions"] if p]
                potions = [p for p in potions if p and p in known_potions]
        elif t == "deck":
            # Only trust full deck snapshots emitted outside combat (or before combat_start)
            if not in_combat and isinstance(ev.get("cards"), list):
                deck = ev["cards"]
        elif t == "hp":
            if ev.get("dst") == "player" and "hp" in ev:
                hp = int(ev["hp"])
        elif t == "max_hp":
            if ev.get("dst") == "player":
                if "max_hp" in ev:
                    max_hp = int(ev["max_hp"])
                if "hp" in ev:
                    hp = int(ev["hp"])
        elif t == "gold" and "gold" in ev:
            gold = int(ev["gold"])
        elif t == "relic":
            rid = ev.get("id")
            if rid and rid in known_relics and rid not in relics:
                relics.append(rid)
        elif t == "relic_lost" or t == "relic_remove":
            rid = ev.get("id")
            if rid in relics:
                relics.remove(rid)
        elif t == "relic_counter":
            rid = ev.get("id")
            if rid and "n" in ev:
                try:
                    relic_counters[rid] = int(ev["n"])
                except (TypeError, ValueError):
                    pass
        elif t == "potion_got":
            pid = ev.get("id")
            p_cap = 2 + (2 if "POTION_BELT" in relics else 0)
            if pid and pid in known_potions and len(potions) < p_cap:
                potions.append(pid)
        elif t in ("potion_dropped", "potion_used"):
            pid = ev.get("id")
            if pid in potions:
                potions.remove(pid)
        elif t == "combat_start":
            in_combat = True
            enc = ev.get("encounter", "")
            if enc not in known_encs or not deck:
                continue
            # Look ahead for matching combat_end (keep max_energy = base_energy so sts2sim applies energy relics once)
            max_e = base_energy
            end_ev = None
            for j in range(i + 1, min(n, i + 4000)):
                ej = lines[j]
                tj = ej.get("t")
                if tj == "combat_end" and ej.get("combat_id") == ev.get("combat_id"):
                    end_ev = ej
                    break
                elif tj == "combat_start":
                    break
            if end_ev is None or end_ev.get("result") != "victory":
                continue

            # Build sts2sim deck
            sim_deck = []
            bad_card = False
            for c in deck:
                cid = c.get("id", "")
                if cid not in known_cards:
                    bad_card = True
                    break
                up = int(c.get("up", 0) or 0)
                ench = c.get("enchantment")
                if up or (ench and ench in known_enchants):
                    cd: dict = {"id": cid, "upgrade": up}
                    if ench and ench in known_enchants:
                        cd["enchantment"] = {"id": ench, "amount": int(c.get("amount", 1) or 1)}
                    sim_deck.append(cd)
                else:
                    sim_deck.append(cid)
            if bad_card or not sim_deck:
                continue

            # Relics & potions (strict solo slot cap: A4 TightBelt=2, +2 with Potion Belt)
            sim_relics = list(relics)
            p_slots = 2 + (2 if "POTION_BELT" in sim_relics else 0)
            sim_pots = [{"id": pid, "slot": idx} for idx, pid in enumerate(potions[:p_slots])]

            act0 = max(0, min(2, int(ev.get("act", 1)) - 1))
            floor_num = int(ev.get("floor", 1))
            cur_hp = max(1, min(max_hp, hp))
            # Check how many potions human actually used in this combat
            pots_used_human = 0
            for j in range(i + 1, min(n, i + 4000)):
                ej = lines[j]
                if ej.get("t") == "potion_used":
                    pots_used_human += 1
                elif ej.get("t") in ("combat_end", "combat_start"):
                    break

            scenarios.append({
                "name": f"codex_{run_hash[:8]}_f{floor_num}_{enc}",
                "ascension": 10,
                "encounter": enc,
                "character": ch,
                "hp": cur_hp,
                "max_hp": max_hp,
                "max_energy": max_e,
                "base_orb_slots": base_orbs,
                "max_potion_slots": p_slots,
                "gold": max(0, gold),
                "seed": f"cx-{run_hash[:8]}-{floor_num}-{ev.get('attempt_id', 0)}",
                "total_floor": floor_num,
                "act": act0,
                "deck": sim_deck,
                "relics": sim_relics,
                "potions": sim_pots,
                "meta": {
                    "source": "spire_codex",
                    "run_hash": run_hash,
                    "human_hp_lost": int(end_ev.get("hp_lost_total", 0) or 0),
                    "human_turns": int(end_ev.get("turns", 0) or 0),
                    "human_pots_used": pots_used_human,
                    "attempt_id": int(ev.get("attempt_id", 0) or 0),
                    "variant": f"human_a{act0}",
                },
            })
        elif t == "combat_end":
            in_combat = False

    # Deduplicate same combat_id if save-scummed (keep last winning entry)
    dedup = {}
    for sc in scenarios:
        key = (sc["total_floor"], sc["encounter"])
        dedup[key] = sc
    return list(dedup.values())


def validate_all(scens: list[dict]) -> list[dict]:
    out = []
    for s0 in range(0, len(scens), 256):
        stack = [scens[s0:s0 + 256]]
        while stack:
            g = stack.pop()
            if not g:
                continue
            try:
                sts2.VecEnv(1, g, seed=0)
                out.extend(g)
            except Exception:
                if len(g) > 1:
                    h = len(g) // 2
                    stack.append(g[h:])
                    stack.append(g[:h])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs-per-char", type=int, default=15)
    ap.add_argument("--build-id", default="v0.115.0")
    ap.add_argument("--ascension", type=int, default=10)
    ap.add_argument("--out-dir", default="target/codex")
    ap.add_argument("--bench-frac", type=float, default=0.20)
    a = ap.parse_args()

    raw_dir = os.path.join(a.out_dir, "raw")
    os.makedirs(raw_dir, exist_ok=True)
    names = sts2.names()
    known_cards = set(names["card"])
    known_relics = set(names["relic"])
    known_potions = set(names["potion"])
    known_encs = set(names["encounter"])
    known_enchants = set(names.get("enchantment", []))

    all_scens: list[dict] = []
    ok_runs = 0
    for ch in CHARS:
        runs = fetch_run_list(ch, a.build_id, a.ascension, a.runs_per_char)
        ch_n = 0
        for r in runs:
            rh = r["run_hash"]
            cache = os.path.join(raw_dir, f"{rh}.ndjson")
            if not os.path.exists(cache):
                try:
                    raw = _get_bytes(f"{API_BASE}/runs/{rh}/replay", timeout=25.0)
                    open(cache, "wb").write(raw)
                    time.sleep(0.35)
                except Exception as e:
                    print(f"  WARN fetch {rh}: {e}", flush=True)
                    continue
            try:
                txt = open(cache, "r", encoding="utf-8", errors="ignore").read()
                sc = parse_replay(txt, rh, known_cards, known_relics, known_potions, known_encs, known_enchants)
                if sc:
                    all_scens.extend(sc)
                    ok_runs += 1
                    ch_n += len(sc)
            except Exception as e:
                print(f"  WARN parse {rh}: {e}", flush=True)
        print(f"  {ch:12s}: {len(runs)} runs fetched -> {ch_n} raw combats", flush=True)

    valid = validate_all(all_scens)
    print(f"Validated {len(valid)}/{len(all_scens)} human A10 combats from {ok_runs} winning runs", flush=True)

    train_s, bench_s, bosses_s = [], [], []
    for sc in valid:
        rh = sc["meta"]["run_hash"]
        h = int(hashlib.md5(rh.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        if h < a.bench_frac:
            bench_s.append(sc)
        else:
            train_s.append(sc)
        if "BOSS" in sc["encounter"]:
            bosses_s.append(sc)

    json.dump(train_s, open(os.path.join(a.out_dir, "human_a10_train.json"), "w"))
    json.dump(bench_s, open(os.path.join(a.out_dir, "human_a10_bench.json"), "w"))
    json.dump(bosses_s, open(os.path.join(a.out_dir, "human_a10_bosses.json"), "w"))

    print(f"Saved -> {a.out_dir}/human_a10_{{train({len(train_s)}),bench({len(bench_s)}),bosses({len(bosses_s)})}}.json", flush=True)
    print(f"  Bosses by act : {dict(sorted(Counter(s['act'] for s in bosses_s).items()))}", flush=True)
    print(f"  Bosses by char: {dict(sorted(Counter(s['character'] for s in bosses_s).items()))}", flush=True)
    print(f"  Deck stats (Bosses): mean_deck={sum(len(s['deck']) for s in bosses_s)/max(len(bosses_s),1):.1f} "
          f"mean_relics={sum(len(s['relics']) for s in bosses_s)/max(len(bosses_s),1):.1f} "
          f"mean_pots={sum(len(s['potions']) for s in bosses_s)/max(len(bosses_s),1):.2f}", flush=True)


if __name__ == "__main__":
    main()
