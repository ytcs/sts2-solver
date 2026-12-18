#!/usr/bin/env python3
"""Distill `PredLiteNet` from a calibrated `pred_fs` teacher (4-shuffle expectations + real outcomes) with hard Brier & causal gates.

Usage:
  python tools/train_pred_lite.py --teacher models/pred_fs_v8.pt \
      --combats target/dyna/dyna_r6_fs_combats.json target/dyna/deck_pairs_v8.json ... \
      --out models/pred_lite_v8.pt --epochs 25 --shuffles 4
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
from model import DEV, load as load_combat  # noqa: E402
from rl.macro.pred_lite import PredLiteBackend, PredLiteNet, encode_scenarios_lite, load_pred_lite  # noqa: E402
from rl.macro.sim import PredictorBackend, SETUP_RELICS  # noqa: E402


def _init_from_teacher(student: PredLiteNet, teacher):
    """Transfer card/upg/ench/relic/potion embeddings from EntityTransformer teacher."""
    sd = teacher.state_dict()

    def _copy(dst, src, keep_pad=True):
        n = min(dst.weight.shape[0], src.shape[0])
        w = src[:n].float().clone()
        dd, ds = dst.weight.shape[1], w.shape[1]
        if ds > dd:
            w = w[:, :dd]
        elif ds < dd:
            w = torch.cat([w, torch.zeros(n, dd - ds, device=w.device, dtype=w.dtype)], dim=1)
        if keep_pad:
            w[0].zero_()
        with torch.no_grad():
            dst.weight[:n].copy_(w.to(dst.weight.device, dtype=dst.weight.dtype))

    if "card.card.weight" in sd:
        _copy(student.card_emb, sd["card.card.weight"])
    if "card.upg.weight" in sd:
        _copy(student.upg_emb, sd["card.upg.weight"], keep_pad=False)
    if "card.ench.weight" in sd:
        _copy(student.enc_emb, sd["card.ench.weight"])
    if "relic.emb.weight" in sd:
        _copy(student.rel_emb, sd["relic.emb.weight"])
    if "potion.weight" in sd:
        _copy(student.pot_emb, sd["potion.weight"])


def _causal_gate(backend: PredLiteBackend, scens: list[dict]):
    """Run Act 1 & Act 2 causal deck-tightening / bloat sanity probes."""
    for act_t, enc_t in ((1, "KNOWLEDGE_DEMON_BOSS"), (2, "AEONGLASS_BOSS")):
        cand = [sc for sc in scens if int(sc.get("act", 0)) == act_t and "BOSS" in sc.get("encounter", "")]
        if len(cand) < 10:
            continue
        cand = cand[:40]
        raw, m2, m4, dup, j6 = [], [], [], [], []
        for sc in cand:
            b = copy.deepcopy(sc)
            b["encounter"] = enc_t
            b["hp"] = max(1, int(round(0.85 * b.get("max_hp", 80))))
            ch = b["character"]
            dk = list(b["deck"])[:56]
            b["deck"] = dk
            raw.append(b)
            basics = [c for c in dk if (c["id"] if isinstance(c, dict) else c).startswith(("STRIKE_", "DEFEND_"))]
            rest = [c for c in dk if not (c["id"] if isinstance(c, dict) else c).startswith(("STRIKE_", "DEFEND_"))]
            v2 = copy.deepcopy(b); v2["deck"] = (rest + basics[min(2, len(basics)):])[:56]; m2.append(v2)
            v4 = copy.deepcopy(b); v4["deck"] = (rest + basics[min(4, len(basics)):])[:56]; m4.append(v4)
            vd = copy.deepcopy(b); vd["deck"] = (dk + dk + ["BAD_LUCK"])[:56]; dup.append(vd)
            vj = copy.deepcopy(b); vj["deck"] = (dk + [f"STRIKE_{ch}", f"DEFEND_{ch}"] * 3)[:56]; j6.append(vj)
        w_r = (1.0 - backend.predict_raw(raw)[0][:, 0]).mean()
        w_2 = (1.0 - backend.predict_raw(m2)[0][:, 0]).mean()
        w_4 = (1.0 - backend.predict_raw(m4)[0][:, 0]).mean()
        w_d = (1.0 - backend.predict_raw(dup)[0][:, 0]).mean()
        w_j = (1.0 - backend.predict_raw(j6)[0][:, 0]).mean()
        print(f"  [PredLite causal Act {act_t} {enc_t}] raw={w_r:.4f} | -2b={w_2-w_r:+.4f} -4b={w_4-w_r:+.4f} dup_all={w_d-w_r:+.4f} junk6={w_j-w_r:+.4f}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teacher", required=True, help="calibrated pred_fs_*.pt checkpoint")
    ap.add_argument("--combats", nargs="+", required=True)
    ap.add_argument("--init", default=None, help="optional previous pred_lite checkpoint for warm-start")
    ap.add_argument("--out", required=True)
    ap.add_argument("--d", type=int, default=256)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--blocks", type=int, default=3)
    ap.add_argument("--shuffles", type=int, default=4, help="teacher shuffles for low-variance soft targets")
    ap.add_argument("--epochs", type=int, default=25)
    ap.add_argument("--mb", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--real-alpha", type=float, default=0.25, help="blend weight on hard realized outcome alongside 4-shuf soft teacher")
    ap.add_argument("--holdout", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    t0 = time.time()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)

    # Load all scenarios + realized outcomes
    scens, ocs, hps, kinds = [], [], [], []
    goals_parts = {k: [] for k in ("hp_knots", "global_w", "pot_keep", "relic_goals")}
    has_goals = True
    for p in a.combats:
        sc = json.load(open(p))
        stem = p[:-5] if p.endswith(".json") else p
        mp = f"{stem}_meta.npz"
        if not os.path.exists(mp):
            raise FileNotFoundError(f"Missing {mp}")
        z = np.load(mp)
        idx, oc, hp = z["idx"], z["oc"], z["hp_end"]
        keep = np.isin(oc, (1, -1, 5))
        for j in np.flatnonzero(keep):
            s = sc[int(idx[j])]
            scens.append(s)
            ocs.append(int(oc[j]))
            hps.append(int(hp[j]))
            enc = s.get("encounter", "")
            kinds.append(2 if "BOSS" in enc else (1 if "ELITE" in enc else 0))
        if all(k in z.files for k in goals_parts):
            for k in goals_parts:
                goals_parts[k].append(z[k][keep].astype(np.float32))
        else:
            m_k = int(keep.sum())
            goals_parts["hp_knots"].append(np.broadcast_to(H.DEFAULT_HP_KNOTS, (m_k, H.HP_KNOTS)).copy())
            goals_parts["global_w"].append(np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (m_k, H.N_GLOBAL_W)).copy())
            goals_parts["pot_keep"].append(np.full((m_k, 9), 0.04, np.float32))
            goals_parts["relic_goals"].append(np.zeros((m_k, len(SETUP_RELICS), 2), np.float32))

    N = len(scens)
    oc_np = np.array(ocs, np.int8)
    hp_np = np.array(hps, np.int32)
    kind_np = np.array(kinds, np.int8)
    true_win = ((oc_np == 1) | (oc_np == 5)).astype(np.float32)
    cls_np = H.end_class((oc_np == 1) | (oc_np == 5), hp_np).astype(np.int64)
    goals_np = ({k: np.concatenate(v, axis=0) for k, v in goals_parts.items()} if has_goals else None)

    # Compute 4-shuffle soft expectations from calibrated pred_fs teacher
    teacher = load_combat(a.teacher).to(DEV).eval()
    tb = PredictorBackend(teacher, device=DEV, shuffles=a.shuffles, compile_net=False)
    P_t, PK_t, SR_t, R_t = tb.predict_raw(scens, sub_goals=goals_np, fixed_seed=a.seed, shuffles_override=a.shuffles)
    R_t_norm = (R_t / H.GLOBAL_SCALE[None, :]).astype(np.float32)
    print(f"Teacher ({a.shuffles}-shuf) scored {N:,} fights in {time.time() - t0:.1f}s", flush=True)

    enc = encode_scenarios_lite(scens)
    perm = rng.permutation(N)
    nh = max(1, int(N * a.holdout))
    ho_i, tr_i = perm[:nh], perm[nh:]
    row_w = np.where(kind_np == 2, 2.5, np.where(kind_np == 1, 1.5, 1.0)).astype(np.float32)
    row_w /= row_w.mean()

    t_win_ho = 1.0 - P_t[ho_i, 0]
    brier_teacher = float(np.mean((t_win_ho - true_win[ho_i]) ** 2))
    print(f"  Teacher holdout (n={nh}): brier={brier_teacher:.4f} pred_win={t_win_ho.mean():.3f} true_win={true_win[ho_i].mean():.3f}", flush=True)

    if a.init:
        student = load_pred_lite(a.init, dev=DEV).train()
    else:
        student = PredLiteNet(d=a.d, e=a.e, n_blocks=a.blocks).to(DEV)
        _init_from_teacher(student, teacher)
    n_p = sum(p.numel() for p in student.parameters())
    print(f"Training PredLiteNet ({n_p:,} params) for {a.epochs} ep...", flush=True)

    # Move entire dataset to GPU once (~50 MB!) -> ultra-fast epochs (~0.2s/ep!)
    g_enc = {k: torch.from_numpy(v).to(DEV) for k, v in enc.items()}
    g_goals = ({k: torch.from_numpy(v).to(DEV) for k, v in goals_np.items()} if goals_np is not None else None)
    g_Pt = torch.from_numpy(P_t).to(DEV)
    g_PKt = torch.from_numpy(PK_t).to(DEV)
    g_SRt = torch.from_numpy(SR_t).to(DEV)
    g_Rt = torch.from_numpy(R_t_norm).to(DEV)
    g_cls = torch.from_numpy(cls_np).to(DEV)
    g_w = torch.from_numpy(row_w).to(DEV)
    ho_t = torch.from_numpy(ho_i).to(DEV)

    opt = torch.optim.AdamW(student.parameters(), lr=a.lr, weight_decay=2e-4, fused=(DEV.type == "cuda"))
    use_amp = (DEV.type == "cuda")
    best_brier = 1e9
    best_sd = None

    def _hl(c):
        t = torch.zeros(len(c), H.NC, device=DEV)
        win = c > 0
        t[~win, 0] = 1.0
        if win.any():
            b = torch.arange(1, H.NC, device=DEV, dtype=torch.float32)
            g = torch.exp(-0.5 * ((b.unsqueeze(0) - c[win].float().unsqueeze(1)) / 0.75) ** 2)
            t[win, 1:] = g / g.sum(1, keepdim=True)
        return t

    for ep in range(1, a.epochs + 1):
        student.train()
        lr_now = a.lr * max(0.05, 0.5 * (1.0 + np.cos(np.pi * (ep - 1) / max(a.epochs, 1))))
        for pg in opt.param_groups:
            pg["lr"] = lr_now
        order = torch.from_numpy(tr_i[rng.permutation(len(tr_i))]).to(DEV)
        for s0 in range(0, len(order), a.mb):
            ib = order[s0:s0 + a.mb]
            bt = {k: v[ib] for k, v in g_enc.items()}
            gt = ({k: v[ib] for k, v in g_goals.items()} if g_goals is not None else None)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                ol, rn, pkl, srl = student(bt, goals=gt)
            lp = F.log_softmax(ol.float(), 1)
            wt = g_w[ib]
            # Blend soft 4-shuffle teacher + hard realized target
            tgt_soft = g_Pt[ib]
            tgt_hard = _hl(g_cls[ib])
            tgt = (1.0 - a.real_alpha) * tgt_soft + a.real_alpha * tgt_hard
            loss_o = (-(tgt * lp).sum(1) * wt).mean()
            loss_r = F.huber_loss(rn.float(), g_Rt[ib], delta=1.0)
            loss_pk = F.binary_cross_entropy_with_logits(pkl.float(), g_PKt[ib])
            loss_sr = F.binary_cross_entropy_with_logits(srl.float(), g_SRt[ib])
            loss = loss_o + 0.25 * loss_r + 0.25 * loss_pk + 0.25 * loss_sr
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(student.parameters(), 1.0)
            opt.step()

        student.eval()
        with torch.no_grad():
            bt = {k: v[ho_t] for k, v in g_enc.items()}
            gt = ({k: v[ho_t] for k, v in g_goals.items()} if g_goals is not None else None)
            ol, _, _, _ = student(bt, goals=gt)
            p_ho = torch.softmax(ol.float(), 1).cpu().numpy()
            pw_ho = 1.0 - p_ho[:, 0]
            brier = float(np.mean((pw_ho - true_win[ho_i]) ** 2))
            mae_t = float(np.mean(np.abs(pw_ho - t_win_ho)))
            if brier < best_brier:
                best_brier = brier
                best_sd = {k: v.detach().cpu().clone() for k, v in student.state_dict().items()}
        if ep in (1, 5, 10, 15, 20, a.epochs):
            print(f"  ep {ep:2d}/{a.epochs}: brier={brier:.4f} (teacher={brier_teacher:.4f}, d={brier-brier_teacher:+.4f}) mae_vs_teacher={mae_t:.4f} pred_win={pw_ho.mean():.3f} ({time.time()-t0:.1f}s)", flush=True)

    student.load_state_dict(best_sd)
    student.eval()
    _causal_gate(PredLiteBackend(student, device=DEV), scens)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    torch.save({
        "net": best_sd,
        "args": dict(d=student.d, e=student.e, n_blocks=student.n_blocks),
        "train": vars(a),
        "brier": best_brier,
        "brier_teacher": brier_teacher,
    }, a.out)
    print(f"Saved PredLite -> {a.out} (best_brier={best_brier:.4f} vs teacher={brier_teacher:.4f}, {time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
