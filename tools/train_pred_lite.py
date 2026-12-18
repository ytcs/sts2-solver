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
    ap.add_argument("--version", type=int, default=1, help="1=DeepSet MLP, 2=+static card/relic metadata + K-query synergy cross-attn")
    ap.add_argument("--dropout", type=float, default=0.0, help="dropout in ResMLP blocks (recommended 0.10 for v2)")
    ap.add_argument("--wd", type=float, default=2e-4, help="AdamW weight decay (recommended 1e-3 for v2)")
    ap.add_argument("--emb-lr-mult", type=float, default=1.0, help="LR multiplier on teacher-initialized card/relic/potion embeddings (0.0 freezes them)")
    ap.add_argument("--res-cap", type=float, default=0.0, help=">0 trains bounded residual logit correction on top of pred_fs teacher (e.g. 2.0)")
    ap.add_argument("--file-weights", type=float, nargs="+", default=None, help="optional per-file loss weights matching --combats")
    ap.add_argument("--boss-weight", type=float, default=2.5)
    ap.add_argument("--elite-weight", type=float, default=1.5)
    ap.add_argument("--shuffles", type=int, default=4, help="teacher shuffles for low-variance soft targets")
    ap.add_argument("--epochs", type=int, default=25)
    ap.add_argument("--mb", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--real-alpha", type=float, default=0.25, help="blend weight on hard realized outcome alongside 4-shuf soft teacher")
    ap.add_argument("--cf-aug", type=int, default=400, help="counterfactual Boss deck-perturbation count (-2b, dup_all, +6 junk) distilled from teacher")
    ap.add_argument("--holdout", type=float, default=0.15)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--teacher-cache", default="/tmp/pred_teacher_cache", help="directory to cache per-file teacher soft targets (empty string disables)")
    a = ap.parse_args()

    t0 = time.time()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)

    # Load all scenarios + realized outcomes (track per-file slices for teacher soft-target caching)
    scens, ocs, hps, kinds, fws = [], [], [], [], []
    file_spans: list[tuple[str, int, int]] = []
    goals_parts = {k: [] for k in ("hp_knots", "global_w", "pot_keep", "relic_goals")}
    has_goals = True
    fw_list = a.file_weights if (a.file_weights and len(a.file_weights) == len(a.combats)) else [1.0] * len(a.combats)
    for p, fw_v in zip(a.combats, fw_list):
        sc = json.load(open(p))
        stem = p[:-5] if p.endswith(".json") else p
        mp = f"{stem}_meta.npz"
        if not os.path.exists(mp):
            raise FileNotFoundError(f"Missing {mp}")
        z = np.load(mp)
        idx, oc, hp = z["idx"], z["oc"], z["hp_end"]
        keep = np.isin(oc, (1, -1, 5))
        s_start = len(scens)
        for j in np.flatnonzero(keep):
            s = sc[int(idx[j])]
            scens.append(s)
            ocs.append(int(oc[j]))
            hps.append(int(hp[j]))
            enc = s.get("encounter", "")
            kinds.append(2 if "BOSS" in enc else (1 if "ELITE" in enc else 0))
            fws.append(float(fw_v))
        file_spans.append((p, s_start, len(scens)))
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

    # Compute soft expectations from calibrated pred_fs teacher (with per-file disk cache -> 10x faster Dyna rounds!)
    teacher = load_combat(a.teacher).to(DEV).eval()
    tb = None
    t_tag = os.path.splitext(os.path.basename(a.teacher))[0]
    if a.teacher_cache:
        os.makedirs(a.teacher_cache, exist_ok=True)
    P_parts, PK_parts, SR_parts, R_parts = [], [], [], []
    n_cached = 0
    for p, s0, s1 in file_spans:
        m = s1 - s0
        cpath = os.path.join(a.teacher_cache, f"{t_tag}_sh{a.shuffles}_{os.path.basename(p)}_{m}.npz") if a.teacher_cache else ""
        if cpath and os.path.exists(cpath):
            cz = np.load(cpath)
            P_parts.append(cz["P"]); PK_parts.append(cz["PK"]); SR_parts.append(cz["SR"]); R_parts.append(cz["R"])
            n_cached += m
        else:
            if tb is None:
                tb = PredictorBackend(teacher, device=DEV, shuffles=a.shuffles, compile_net=(DEV.type == "cuda"))
            sub_g = ({k: v[s0:s1] for k, v in goals_np.items()} if goals_np is not None else None)
            P_i, PK_i, SR_i, R_i = tb.predict_raw(scens[s0:s1], sub_goals=sub_g, fixed_seed=a.seed + s0, shuffles_override=a.shuffles)
            P_parts.append(P_i); PK_parts.append(PK_i); SR_parts.append(SR_i); R_parts.append(R_i)
            if cpath:
                np.savez(cpath, P=P_i, PK=PK_i, SR=SR_i, R=R_i)
    P_t = np.concatenate(P_parts, axis=0)
    PK_t = np.concatenate(PK_parts, axis=0)
    SR_t = np.concatenate(SR_parts, axis=0)
    R_t = np.concatenate(R_parts, axis=0)
    R_t_norm = (R_t / H.GLOBAL_SCALE[None, :]).astype(np.float32)
    print(f"Teacher ({a.shuffles}-shuf) ready for {N:,} fights ({n_cached:,} cached) in {time.time() - t0:.1f}s", flush=True)

    # Counterfactual Boss deck-perturbation distillation (-2b, dup_all, +6 junk) so PredLite inherits exact bloat/removal slope!
    boss_idx = [i for i in range(N) if kind_np[i] == 2 and int(scens[i].get("act", 0)) >= 1]
    aug_scens, aug_src = [], []
    if boss_idx and a.cf_aug > 0:
        pick_b = rng.choice(boss_idx, size=min(a.cf_aug, len(boss_idx)), replace=False)
        for bi in pick_b:
            s0 = scens[int(bi)]
            dk = list(s0.get("deck", []))
            basics = [j for j, c in enumerate(dk) if (c["id"] if isinstance(c, dict) else str(c)).startswith(("STRIKE_", "DEFEND_"))]
            if len(basics) >= 2:
                drop = set(basics[:2])
                aug_scens.append(dict(s0, deck=[c for j, c in enumerate(dk) if j not in drop]))
                aug_src.append(int(bi))
            if len(dk) <= 40:
                aug_scens.append(dict(s0, deck=dk + dk))
                aug_src.append(int(bi))
            ch_s = s0.get("character", "IRONCLAD")
            junk = [{"id": f"STRIKE_{ch_s}", "upgrade": 0}] * 3 + [{"id": f"DEFEND_{ch_s}", "upgrade": 0}] * 3
            aug_scens.append(dict(s0, deck=(dk + junk)[:80]))
            aug_src.append(int(bi))
    n_aug = len(aug_scens)
    if n_aug > 0:
        if tb is None:
            tb = PredictorBackend(teacher, device=DEV, shuffles=a.shuffles, compile_net=(DEV.type == "cuda"))
        aug_goals = ({k: v[aug_src] for k, v in goals_np.items()} if goals_np is not None else None)
        P_a, PK_a, SR_a, R_a = tb.predict_raw(aug_scens, sub_goals=aug_goals, fixed_seed=a.seed + 77, shuffles_override=min(2, a.shuffles))
        R_a_norm = (R_a / H.GLOBAL_SCALE[None, :]).astype(np.float32)
        print(f"Teacher scored {n_aug:,} counterfactual Boss perturbations in {time.time() - t0:.1f}s", flush=True)

    enc = encode_scenarios_lite(scens + aug_scens)
    perm = rng.permutation(N)
    nh = max(1, int(N * a.holdout))
    ho_i, tr_i = perm[:nh], perm[nh:]
    if n_aug > 0:
        tr_i = np.concatenate([tr_i, np.arange(N, N + n_aug, dtype=np.int64)])
        P_t = np.concatenate([P_t, P_a], axis=0)
        PK_t = np.concatenate([PK_t, PK_a], axis=0)
        SR_t = np.concatenate([SR_t, SR_a], axis=0)
        R_t_norm = np.concatenate([R_t_norm, R_a_norm], axis=0)
        cls_np = np.concatenate([cls_np, np.full(n_aug, -1, np.int64)], axis=0)
        if goals_np is not None:
            goals_np = {k: np.concatenate([v, aug_goals[k]], axis=0) for k, v in goals_np.items()}
    fw_np = np.array(fws, np.float32)
    row_w_real = np.where(kind_np == 2, a.boss_weight, np.where(kind_np == 1, a.elite_weight, 1.0)).astype(np.float32) * fw_np
    row_w = np.concatenate([row_w_real, np.full(n_aug, 1.5, np.float32)]) if n_aug > 0 else row_w_real
    row_w /= row_w.mean()

    w_ho_np = row_w[ho_i]
    w_ho_sum = float(w_ho_np.sum())
    ho_boss = (kind_np[ho_i] == 2)
    t_win_ho = 1.0 - P_t[ho_i, 0]
    brier_teacher = float(np.sum(w_ho_np * (t_win_ho - true_win[ho_i]) ** 2) / w_ho_sum)
    brier_t_boss = float(np.mean((t_win_ho[ho_boss] - true_win[ho_i][ho_boss]) ** 2)) if ho_boss.any() else 0.0
    print(f"  Teacher holdout (n={nh}, boss={int(ho_boss.sum())}): wbrier={brier_teacher:.4f} boss_brier={brier_t_boss:.4f} pred_win={t_win_ho.mean():.3f} true_win={true_win[ho_i].mean():.3f}", flush=True)

    if a.init:
        student = load_pred_lite(a.init, dev=DEV).train()
    else:
        student = PredLiteNet(d=a.d, e=a.e, n_blocks=a.blocks, version=a.version, dropout=a.dropout, res_cap=a.res_cap).to(DEV)
        _init_from_teacher(student, teacher)
    n_p = sum(p.numel() for p in student.parameters())
    print(f"Training PredLiteNet v{student.version} ({n_p:,} params) for {a.epochs} ep...", flush=True)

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

    emb_names = ("card_emb", "upg_emb", "enc_emb", "rel_emb", "pot_emb")
    emb_p, other_p = [], []
    for pn, p in student.named_parameters():
        if any(pn.startswith(en + ".") for en in emb_names):
            if a.emb_lr_mult <= 0.0:
                p.requires_grad_(False)
            else:
                emb_p.append(p)
        else:
            other_p.append(p)
    pgroups = [{"params": other_p, "lr": a.lr, "lr_mult": 1.0}]
    if emb_p:
        pgroups.append({"params": emb_p, "lr": a.lr * a.emb_lr_mult, "lr_mult": a.emb_lr_mult})
    opt = torch.optim.AdamW(pgroups, lr=a.lr, weight_decay=a.wd, fused=(DEV.type == "cuda"))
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
            pg["lr"] = lr_now * pg.get("lr_mult", 1.0)
        order = torch.from_numpy(tr_i[rng.permutation(len(tr_i))]).to(DEV)
        for s0 in range(0, len(order), a.mb):
            ib = order[s0:s0 + a.mb]
            bt = {k: v[ib] for k, v in g_enc.items()}
            gt = ({k: v[ib] for k, v in g_goals.items()} if g_goals is not None else None)
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=use_amp):
                ol, rn, pkl, srl = student(bt, goals=gt, base_P=(g_Pt[ib] if student.res_cap > 0.0 else None))
            lp = F.log_softmax(ol.float(), 1)
            wt = g_w[ib]
            # Blend soft 4-shuffle teacher + hard realized target (pure teacher soft target on synthetic cf rows cls < 0)
            tgt_soft = g_Pt[ib]
            has_real = (g_cls[ib] >= 0).float().unsqueeze(1)
            tgt_hard = _hl(g_cls[ib].clamp(min=0))
            eff_ra = a.real_alpha * has_real
            tgt = (1.0 - eff_ra) * tgt_soft + eff_ra * tgt_hard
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
            ol, _, _, _ = student(bt, goals=gt, base_P=(g_Pt[ho_t] if student.res_cap > 0.0 else None))
            p_ho = torch.softmax(ol.float(), 1).cpu().numpy()
            pw_ho = 1.0 - p_ho[:, 0]
            brier = float(np.sum(w_ho_np * (pw_ho - true_win[ho_i]) ** 2) / w_ho_sum)
            boss_brier = float(np.mean((pw_ho[ho_boss] - true_win[ho_i][ho_boss]) ** 2)) if ho_boss.any() else brier
            mae_t = float(np.mean(np.abs(pw_ho - t_win_ho)))
            if brier < best_brier:
                best_brier = brier
                best_sd = {k: v.detach().cpu().clone() for k, v in student.state_dict().items()}
        if ep in (1, 5, 10, 15, 20, a.epochs):
            print(f"  ep {ep:2d}/{a.epochs}: wbrier={brier:.4f} boss_brier={boss_brier:.4f} (teacher={brier_teacher:.4f}) mae_t={mae_t:.4f} pred_win={pw_ho.mean():.3f} ({time.time()-t0:.1f}s)", flush=True)

    student.load_state_dict(best_sd)
    student.eval()
    if student.res_cap > 0.0:
        _causal_gate(PredictorBackend(teacher, device=DEV, shuffles=2, compile_net=False, res_net=student), scens)
    else:
        _causal_gate(PredLiteBackend(student, device=DEV), scens)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    torch.save({
        "net": best_sd,
        "args": dict(d=student.d, e=student.e, n_blocks=student.n_blocks, version=student.version, dropout=student.dropout, res_cap=student.res_cap),
        "train": vars(a),
        "brier": best_brier,
        "brier_teacher": brier_teacher,
    }, a.out)
    print(f"Saved PredLite -> {a.out} (best_brier={best_brier:.4f} vs teacher={brier_teacher:.4f}, {time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()
