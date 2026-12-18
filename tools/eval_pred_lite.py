#!/usr/bin/env python3
"""Fast 5-second diagnostic & causal X-ray for PredLiteNet (v1/v2) + Deck Anatomy vs Solo Human A10 winners.

Usage:
  python tools/eval_pred_lite.py --pred models/pred_lite_v2_r12.pt \
      --sets human_ho:target/dyna/human_bench_v8b.json r11:target/dyna/dyna_r11_fs_combats.json r10:target/dyna/dyna_r10_fs_combats.json r8:target/dyna/dyna_r8_fs_combats.json
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys

import numpy as np
import torch

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from model import DEV  # noqa: E402
from rl.macro.pred_lite import PredLiteBackend, load_pred_lite  # noqa: E402
from rl.macro.sim import CARD_META  # noqa: E402


def _load_labeled(path: str):
    scens = json.load(open(path))
    stem = path[:-5] if path.endswith(".json") else path
    z = np.load(f"{stem}_meta.npz")
    idx, oc, hp = z["idx"], z["oc"], z["hp_end"]
    keep = np.isin(oc, (1, -1, 5))
    out_s = [scens[int(idx[j])] for j in np.flatnonzero(keep)]
    out_w = ((oc[keep] == 1) | (oc[keep] == 5)).astype(np.float32)
    out_hp = hp[keep].astype(np.int32)
    return out_s, out_w, out_hp


def _kind(enc: str) -> str:
    if "BOSS" in enc:
        return "boss"
    if "ELITE" in enc:
        return "elite"
    return "hall"


def _deck_stats(scens: list[dict]) -> dict[str, float]:
    if not scens:
        return {}
    atk, skl, pwr, cur, bas, upg, dk, rel, pot = [], [], [], [], [], [], [], [], []
    for s in scens:
        cards = s.get("deck", [])
        dk.append(len(cards))
        rel.append(len(s.get("relics", [])))
        pot.append(len(s.get("potions", [])))
        na = ns = npw = nc = nb = nu = 0
        for c in cards:
            cid = c["id"] if isinstance(c, dict) else str(c)
            if isinstance(c, dict) and int(c.get("upgrade", 0)) > 0:
                nu += 1
            if cid.startswith(("STRIKE_", "DEFEND_")):
                nb += 1
            ct = str(CARD_META.get(cid, {}).get("type", "")).upper()
            if ct == "ATTACK":
                na += 1
            elif ct == "SKILL":
                ns += 1
            elif ct == "POWER":
                npw += 1
            elif ct in ("CURSE", "STATUS"):
                nc += 1
        atk.append(na); skl.append(ns); pwr.append(npw); cur.append(nc); bas.append(nb); upg.append(nu)
    return dict(
        n=len(scens), dk=float(np.mean(dk)), atk=float(np.mean(atk)), skl=float(np.mean(skl)),
        pwr=float(np.mean(pwr)), cur=float(np.mean(cur)), bas=float(np.mean(bas)),
        upg=float(np.mean(upg)), rel=float(np.mean(rel)), pot=float(np.mean(pot)),
    )


def _causal_xray(be: PredLiteBackend, ref_scens: list[dict]):
    boss = [s for s in ref_scens if "BOSS" in s.get("encounter", "") and int(s.get("act", 0)) >= 1][:40]
    if not boss:
        return
    base = []
    for s in boss:
        b = copy.deepcopy(s)
        b["hp"] = max(1, int(round(0.65 * b.get("max_hp", 80))))
        base.append(b)
    w0 = float((1.0 - be.predict_raw(base)[0][:, 0]).mean())
    probes = []

    def _add(name, fn):
        xs = [fn(copy.deepcopy(b)) for b in base]
        w = float((1.0 - be.predict_raw(xs)[0][:, 0]).mean())
        probes.append((name, w - w0))

    _add("Heal +25% HP", lambda b: dict(b, hp=min(b.get("max_hp", 80), b["hp"] + int(round(0.25 * b.get("max_hp", 80))))))

    def _upg(k):
        def f(b):
            dk = copy.deepcopy(b["deck"])
            n = 0
            for i, c in enumerate(dk):
                if isinstance(c, str):
                    dk[i] = {"id": c, "upgrade": 1}
                    n += 1
                elif isinstance(c, dict) and int(c.get("upgrade", 0)) == 0:
                    c["upgrade"] = 1
                    n += 1
                if n >= k:
                    break
            b["deck"] = dk
            return b
        return f

    _add("+1 Upgrade", _upg(1))
    _add("+3 Upgrades", _upg(3))

    def _drop_b(k):
        def f(b):
            dk = list(b["deck"])
            out, dropped = [], 0
            for c in dk:
                cid = c["id"] if isinstance(c, dict) else str(c)
                if dropped < k and cid.startswith(("STRIKE_", "DEFEND_")):
                    dropped += 1
                    continue
                out.append(c)
            b["deck"] = out
            return b
        return f

    _add("-1 Basic", _drop_b(1))
    _add("-2 Basics", _drop_b(2))

    def _add_cards(cards_by_ch):
        def f(b):
            ch = b.get("character", "IRONCLAD")
            extra = cards_by_ch.get(ch, cards_by_ch["IRONCLAD"])
            b["deck"] = list(b["deck"]) + [{"id": c, "upgrade": 0} for c in extra]
            return b
        return f

    _add("+2 Common Attacks", _add_cards({
        "IRONCLAD": ["ANGER", "POMMEL_STRIKE"], "SILENT": ["DAGGER_THROW", "SLICE"],
        "DEFECT": ["BALL_LIGHTNING", "BEAM_CELL"], "REGENT": ["FALLING_STAR", "SOLAR_STRIKE"],
        "NECROBINDER": ["BODYGUARD", "UNLEASH"], "FOOL": ["STRIKE_FOOL", "STRIKE_FOOL"],
    }))
    _add("+2 Scaling Powers", _add_cards({
        "IRONCLAD": ["INFLAME", "FEEL_NO_PAIN"], "SILENT": ["FOOTWORK", "WELL_LAID_PLANS"],
        "DEFECT": ["DEFRAGMENT", "LOOP"], "REGENT": ["INFLAME", "FOOTWORK"],
        "NECROBINDER": ["INFLAME", "FOOTWORK"], "FOOL": ["INFLAME", "FOOTWORK"],
    }))
    _add("+2 Relics", lambda b: dict(b, relics=list(b.get("relics", [])) + ["VAJRA", "ODDLY_SMOOTH_STONE"]))
    _add("+1 Str Potion", lambda b: dict(b, potions=(list(b.get("potions", [])) + ["STRENGTH_POTION"])[:4]))

    print(f"\n=== 9-Way Causal X-Ray (n={len(base)} Act 1/2 Bosses @ 65% HP, base={w0:.4f}) ===")
    for name, d in probes:
        print(f"  {name:20s}: {d:+.4f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred", required=True)
    ap.add_argument("--base-fs", default=None, help="optional pred_fs base checkpoint when --pred has res_cap>0")
    ap.add_argument("--sets", nargs="+", required=True, help="name:path/to/combats.json pairs")
    a = ap.parse_args()

    net = load_pred_lite(a.pred, dev=DEV)
    if a.base_fs:
        from model import load as load_combat
        from rl.macro.sim import PredictorBackend
        be = PredictorBackend(load_combat(a.base_fs).to(DEV).eval(), device=DEV, shuffles=2, compile_net=False, res_net=net)
        print(f"Loaded HYBRID {a.base_fs} + {a.pred} (PredLiteNet v{net.version}, res_cap={net.res_cap}, dropout={getattr(net, 'dropout', 0.0)})")
    else:
        be = PredLiteBackend(net, device=DEV, compile_net=False)
        print(f"Loaded {a.pred} (PredLiteNet v{net.version}, dropout={getattr(net, 'dropout', 0.0)})")

    first_scens = None
    for spec in a.sets:
        name, path = spec.split(":", 1)
        scens, y, _ = _load_labeled(path)
        if first_scens is None:
            first_scens = scens
        P, _, _, _ = be.predict_raw(scens)
        pw = 1.0 - P[:, 0]
        brier = float(np.mean((pw - y) ** 2))
        print(f"\n[{name}] ALL n={len(y):4d}: real={y.mean():.3f} pred={pw.mean():.3f} diff={pw.mean()-y.mean():+.3f} brier={brier:.4f}")
        for act in (0, 1, 2):
            for kd in ("hall", "elite", "boss"):
                idx = [i for i, s in enumerate(scens) if int(s.get("act", 0)) == act and _kind(s.get("encounter", "")) == kd]
                if not idx:
                    continue
                yi, pi = y[idx], pw[idx]
                br = float(np.mean((pi - yi) ** 2))
                print(f"  A{act} {kd:5s} (n={len(idx):4d}): real={yi.mean():.3f} pred={pi.mean():.3f} diff={pi.mean()-yi.mean():+.3f} brier={br:.4f}")
        a2b = [s for s in scens if int(s.get("act", 0)) == 2 and _kind(s.get("encounter", "")) == "boss"]
        if a2b:
            ds = _deck_stats(a2b)
            print(f"  A2 Boss Deck (n={ds['n']}): dk={ds['dk']:.1f} [Atk={ds['atk']:.1f} Skl={ds['skl']:.1f} Pwr={ds['pwr']:.1f} Cur={ds['cur']:.1f}] bas={ds['bas']:.1f} upg={ds['upg']:.1f} rel={ds['rel']:.1f} pot={ds['pot']:.1f}")

    if first_scens:
        _causal_xray(be, first_scens)


if __name__ == "__main__":
    main()
