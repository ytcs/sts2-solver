#!/usr/bin/env python3
"""Stage 5 Predictor Calibration: calibrate a combat net's turn-1 outcome/resource/potion/setup-relic heads
directly against realized FastSearch (or real-run) combat outcomes collected by `rl/macro/dyna.py`.

Eliminates the PPO-vs-FastSearch surrogate gap inside `PredictorBackend` so `MacroNet` trains against the exact
win rate, HP distribution, potion retention, and setup-relic hit rate of the live combat solver.

Usage:
  python rl/macro/calibrate.py --init models/ppo_v115_d192_eg_ema.pt --combats target/dyna_r1_combats.json \
      --out models/pred_r1.pt --epochs 8 --shuffles 2 --amp
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
import heads as H  # noqa: E402
import sts2  # noqa: E402
from model import DEV, EntityTransformer, load as load_combat  # noqa: E402


def hl_gauss(cls: torch.Tensor, sigma: float = 0.75) -> torch.Tensor:
    t = torch.zeros(len(cls), H.NC, device=cls.device)
    win = cls > 0
    t[~win, 0] = 1.0
    if win.any():
        b = torch.arange(1, H.NC, device=cls.device, dtype=torch.float32)
        g = torch.exp(-0.5 * ((b.unsqueeze(0) - cls[win].float().unsqueeze(1)) / sigma) ** 2)
        t[win, 1:] = g / g.sum(1, keepdim=True)
    return t


def load_dataset(combat_paths: list[str], shuffles: int = 2, seed: int = 42, file_weights: list[float] | None = None):
    all_obs, all_cls, all_res, all_p_root, all_p_kept, all_sr, all_fid, all_kind, all_fw = [], [], [], [], [], [], [], [], []
    all_goals = {k: [] for k in ("hp_knots", "global_w", "pot_keep", "relic_goals")}
    has_goals = True
    n_sr = len(sts2.SETUP_RELICS)
    fid_off = 0
    if file_weights is not None and len(file_weights) != len(combat_paths):
        raise ValueError(f"--file-weights has {len(file_weights)} entries for {len(combat_paths)} --combats files")

    for fi, path in enumerate(combat_paths):
        fw_val = float(file_weights[fi]) if file_weights is not None else 1.0
        scens = json.load(open(path))
        stem = path[:-5] if path.endswith(".json") else path
        meta_path = f"{stem}_meta.npz"
        if not os.path.exists(meta_path):
            raise FileNotFoundError(f"Missing calibration sidecar {meta_path}; run dyna.py --save-combats {path}")
        z = np.load(meta_path)
        idx = z["idx"]
        sub_scens = [scens[int(i)] for i in idx]
        oc = z["oc"]
        hp_end = z["hp_end"]
        det = z["details"]
        # Keep only valid terminal fights (win=1, loss=-1, timeout=5)
        keep = np.isin(oc, (1, -1, 5))
        sub_scens = [sub_scens[i] for i in np.flatnonzero(keep)]
        oc = oc[keep]
        hp_end = hp_end[keep]
        det = det[keep]
        if not sub_scens:
            continue
        cls = H.end_class((oc == 1) | (oc == 5), hp_end).astype(np.int64)
        # Global resources matching GLOBAL_RES_IDX: [pots_gained, max_hp_delta, gold_delta, cards_lost, deck_gain, extra_rewards]
        deck_gain = det[:, 5] + det[:, 6] + det[:, 7]
        extra_rew = det[:, 8] + det[:, 9] + (det[:, 10] > 0).astype(np.float32)
        g_res = np.stack([det[:, 1], det[:, 2], det[:, 3], det[:, 4], deck_gain, extra_rew], axis=1).astype(np.float32)
        # Zero resource targets on loss
        g_res[oc == -1] = 0.0
        p_root = det[:, 14].astype(np.int64)
        p_kept = det[:, 15].astype(np.int64)
        sr_end = det[:, 16:16 + n_sr].astype(np.float32)
        fids = np.arange(fid_off, fid_off + len(sub_scens), dtype=np.int64)
        fid_off += len(sub_scens)
        kinds = np.array([2 if "BOSS" in sc["encounter"] else (1 if "ELITE" in sc["encounter"] else 0) for sc in sub_scens], dtype=np.int8)

        starts = sts2.FightStarts(sub_scens)
        seeds_s = [seed + s * 1009 + len(all_obs) for s in range(shuffles)]
        if hasattr(starts, "observe_shuffles_into"):
            obs_all_s = np.empty((shuffles * len(sub_scens), sts2.OBS_SIZE), np.float32)
            starts.observe_shuffles_into(seeds_s, obs_all_s)
            obs_chunks = [obs_all_s[s * len(sub_scens):(s + 1) * len(sub_scens)] for s in range(shuffles)]
        else:
            obs_chunks = [starts.observe(sd)[0].copy() for sd in seeds_s]
        fw_arr = np.full(len(sub_scens), fw_val, np.float32)
        for obs_s in obs_chunks:
            all_obs.append(obs_s)
            all_cls.append(cls)
            all_res.append(g_res)
            all_p_root.append(p_root)
            all_p_kept.append(p_kept)
            all_sr.append(sr_end)
            all_fid.append(fids)
            all_kind.append(kinds)
            all_fw.append(fw_arr)
            if all(k in z.files for k in all_goals):
                for k in all_goals:
                    all_goals[k].append(z[k][keep].astype(np.float32))
            else:
                # Fill default linear/macro goals for exit_*_cal_meta files so mixing them never disables heads_out_goals!
                m_k = len(sub_scens)
                n_pot = sts2.layout()["consts"]["MAX_POTIONS"]
                all_goals["hp_knots"].append(np.broadcast_to(H.DEFAULT_HP_KNOTS, (m_k, H.HP_KNOTS)).copy())
                all_goals["global_w"].append(np.broadcast_to(H.DEFAULT_MACRO_GLOBAL_W, (m_k, H.N_GLOBAL_W)).copy())
                all_goals["pot_keep"].append(np.full((m_k, n_pot), 0.04, np.float32))
                all_goals["relic_goals"].append(np.zeros((m_k, n_sr, 2), np.float32))

    obs = np.concatenate(all_obs, axis=0)
    cls = np.concatenate(all_cls, axis=0)
    g_res = np.concatenate(all_res, axis=0)
    p_root = np.concatenate(all_p_root, axis=0)
    p_kept = np.concatenate(all_p_kept, axis=0)
    sr_end = np.concatenate(all_sr, axis=0)
    fid = np.concatenate(all_fid, axis=0)
    kind = np.concatenate(all_kind, axis=0)
    fw = np.concatenate(all_fw, axis=0)
    goals = {k: np.concatenate(v, axis=0) for k, v in all_goals.items()} if has_goals else None
    return obs, cls, g_res, p_root, p_kept, sr_end, goals, fid, kind, fw


@torch.no_grad()
def eval_metrics(net, obs, cls, goals, idx, kind=None, row_w=None, mb=1024, amp=False):
    net.eval()
    is_eg = isinstance(net, EntityTransformer) and net.entity_goals
    C, SEC = net.C, net.SEC
    e_off, e_stride, e_max = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"]
    p_win = np.empty(len(idx), np.float32)
    nll_arr = np.empty(len(idx), np.float32)
    for s0 in range(0, len(idx), mb):
        ib = idx[s0:s0 + mb]
        ob_np = obs[ib]
        occ = (ob_np[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5).any(0)
        E_b = int(np.flatnonzero(occ)[-1]) + 1 if occ.any() else 1
        ot = torch.from_numpy(ob_np).to(DEV, non_blocking=True)
        ct = torch.from_numpy(cls[ib]).to(DEV, non_blocking=True)
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp and DEV.type == "cuda"):
            if is_eg and goals is not None:
                gb = {k: torch.from_numpy(v[ib]).to(DEV, non_blocking=True) for k, v in goals.items()}
                ol = net.heads_out_goals(ot, gb, E=E_b, L=64, has_dec=False)[0]
            else:
                ol = net.heads_out(ot, E=E_b, L=64, has_dec=False)
        pr = torch.softmax(ol.float(), 1)
        p_win[s0:s0 + len(ib)] = (1.0 - pr[:, 0]).cpu().numpy()
        nll_arr[s0:s0 + len(ib)] = (-(hl_gauss(ct) * F.log_softmax(ol.float(), 1)).sum(1)).cpu().numpy()
    y = (cls[idx] > 0).astype(np.float32)
    w = row_w[idx] if row_w is not None else np.ones(len(idx), np.float32)
    w_sum = float(w.sum()) + 1e-9
    brier = float(np.sum(w * (p_win - y) ** 2) / w_sum)
    nll_w = float(np.sum(w * nll_arr) / w_sum)
    order = np.argsort(p_win)
    dec_bias = []
    for d in range(10):
        sl = order[d * len(idx) // 10:(d + 1) * len(idx) // 10]
        if len(sl):
            dec_bias.append(abs(float(p_win[sl].mean() - y[sl].mean())))
    if not dec_bias:
        dec_bias = [abs(float(p_win.mean() - y.mean()))]
    by_k = {}
    if kind is not None:
        ki = kind[idx]
        for kv, kn in ((0, "hall"), (1, "elite"), (2, "boss")):
            sel = (ki == kv)
            if sel.any():
                by_k[kn] = (float(p_win[sel].mean()), float(y[sel].mean()), int(sel.sum()))
    return dict(nll=nll_w, brier=brier, dec_mean=float(np.mean(dec_bias)), dec_max=float(np.max(dec_bias)),
                pred_win=float(p_win.mean()), true_win=float(y.mean()), by_k=by_k)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init", required=True)
    ap.add_argument("--combats", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--shuffles", type=int, default=2)
    ap.add_argument("--epochs", type=int, default=10)
    ap.add_argument("--mb", type=int, default=512)
    ap.add_argument("--lr", type=float, default=1e-4)
    ap.add_argument("--heads-only", action="store_true", help="freeze transformer backbone and tune only prediction heads")
    ap.add_argument("--body-lr-mult", type=float, default=0.15, help="backbone LR multiplier relative to --lr")
    ap.add_argument("--boss-weight", type=float, default=2.5, help="loss weight multiplier for Boss fights")
    ap.add_argument("--elite-weight", type=float, default=1.5, help="loss weight multiplier for Elite fights")
    ap.add_argument("--file-weights", type=float, nargs="+", default=None, help="optional recency/source weight per --combats file")
    ap.add_argument("--holdout", type=float, default=0.15)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    torch.manual_seed(a.seed)
    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    rng = np.random.default_rng(a.seed)
    ck = torch.load(a.init, map_location="cpu", weights_only=False)
    net = load_combat(a.init).to(DEV)
    is_eg = isinstance(net, EntityTransformer) and net.entity_goals

    t0 = time.time()
    obs, cls, g_res, p_root, p_kept, sr_end, goals, fid, kind, fw = load_dataset(a.combats, shuffles=a.shuffles, seed=a.seed, file_weights=a.file_weights)
    N = len(obs)
    row_w = (np.where(kind == 2, a.boss_weight, np.where(kind == 1, a.elite_weight, 1.0)).astype(np.float32) * fw)
    row_w /= row_w.mean()
    n_base = int(fid.max()) + 1
    perm_base = rng.permutation(n_base)
    n_hold = max(1, int(n_base * a.holdout))
    hold_fids = set(perm_base[:n_hold].tolist())
    is_hold = np.array([int(f) in hold_fids for f in fid], dtype=bool)
    hold_idx = np.flatnonzero(is_hold)
    tr_idx = np.flatnonzero(~is_hold)

    def _fmt_k(m):
        return " ".join(f"{k}={p:.2f}/{t:.2f}(n={n})" for k, (p, t, n) in m.get("by_k", {}).items())

    before = eval_metrics(net, obs, cls, goals, hold_idx, kind=kind, row_w=row_w, mb=a.mb, amp=a.amp)
    print(f"Calibrate {a.init} on {N:,} rows ({n_base:,} fights x {a.shuffles} shuf, load {time.time()-t0:.1f}s)", flush=True)
    print(f"  before: nll={before['nll']:.4f} brier={before['brier']:.4f} dec_bias={before['dec_mean']:.3f}(max {before['dec_max']:.3f}) "
          f"pred_win={before['pred_win']:.3f} true_win={before['true_win']:.3f} | {_fmt_k(before)}", flush=True)

    head_names = ("outcome", "res_head", "pot_keep_head", "relic_hit_head", "pile_mean_enc")
    if a.heads_only:
        for name, p in net.named_parameters():
            p.requires_grad_(any(name.startswith(h + ".") for h in head_names))
        param_groups = [{"params": [p for p in net.parameters() if p.requires_grad], "lr": a.lr}]
    else:
        # Preserve 60M-step backbone generalization with 0.15x backbone LR vs full head LR
        head_p, body_p = [], []
        for name, p in net.named_parameters():
            (head_p if any(name.startswith(h + ".") for h in head_names) else body_p).append(p)
        param_groups = [{"params": head_p, "lr": a.lr}, {"params": body_p, "lr": a.lr * a.body_lr_mult}]
    params = [p for p in net.parameters() if p.requires_grad]
    opt = torch.optim.AdamW(param_groups, weight_decay=1e-4, fused=(DEV.type == "cuda"))
    sc_t = torch.tensor(H.GLOBAL_SCALE.tolist(), device=DEV, dtype=torch.float32)
    K_pot = sts2.names()["worth_pot"]
    bit_shifts = np.arange(K_pot, dtype=np.int64)[None, :]

    C, SEC = net.C, net.SEC
    e_off, e_stride, e_max = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"]
    pile_offs = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))
    # Precompute per-row E, dynamic pile L, & binary masks and move dataset to GPU ONCE (~300-500 MB on 32GB Blackwell)
    occ_all = obs[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5
    e_row_max = np.where(occ_all.any(1), e_max - np.argmax(occ_all[:, ::-1], axis=1), 1).astype(np.int32)
    l_row_max = np.ones(len(obs), np.int32)
    for po in pile_offs:
        l_row_max = np.maximum(l_row_max, (obs[:, po:po + 128:2] > 0).sum(1).astype(np.int32))
    pr_all = ((p_root[:, None] >> bit_shifts) & 1).astype(np.float32)
    pk_all = ((p_kept[:, None] >> bit_shifts) & 1).astype(np.float32)
    win_all = (cls > 0).astype(np.float32)
    sr_own_all = (sr_end >= 0).astype(np.float32) * win_all[:, None]
    sr_tgt_all = goals["relic_goals"][:, :, 0] if goals is not None else np.zeros_like(sr_end)
    sr_hit_all = (np.abs(sr_end - sr_tgt_all) < 0.5).astype(np.float32)

    g_obs = torch.from_numpy(obs).to(DEV, non_blocking=True)
    g_cls = torch.from_numpy(cls).to(DEV, non_blocking=True)
    g_res_t = torch.from_numpy(g_res).to(DEV, non_blocking=True) / sc_t
    g_rw = torch.from_numpy(row_w).to(DEV, non_blocking=True)
    g_pr = torch.from_numpy(pr_all * win_all[:, None]).to(DEV, non_blocking=True)
    g_pk = torch.from_numpy(pk_all).to(DEV, non_blocking=True)
    g_sro = torch.from_numpy(sr_own_all).to(DEV, non_blocking=True)
    g_srh = torch.from_numpy(sr_hit_all).to(DEV, non_blocking=True)
    g_goals = ({k: torch.from_numpy(v).to(DEV, non_blocking=True) for k, v in goals.items()} if goals is not None else None)

    best_nll = before["nll"]
    best_sd = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    for ep in range(1, a.epochs + 1):
        net.train()
        order = tr_idx[rng.permutation(len(tr_idx))]
        order_t = torch.from_numpy(order).to(DEV, non_blocking=True)
        for s0 in range(0, len(order), a.mb):
            s1 = min(s0 + a.mb, len(order))
            ib = order[s0:s1]
            ibt = order_t[s0:s1]
            E_b = int(e_row_max[ib].max())
            L_b = min(64, max(1, int(l_row_max[ib].max())))
            ot = g_obs[ibt]
            ct = g_cls[ibt]
            rt = g_res_t[ibt]
            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=a.amp and DEV.type == "cuda"):
                if is_eg and g_goals is not None:
                    gb = {k: v[ibt] for k, v in g_goals.items()}
                    ol, rn, pkl, srl, _, _ = net.heads_out_goals(ot, gb, E=E_b, L=L_b, has_dec=False)
                else:
                    ol = net.heads_out(ot, E=E_b, L=L_b, has_dec=False)
                    rn = pkl = srl = None
            wt = g_rw[ibt]
            loss = (-(hl_gauss(ct) * F.log_softmax(ol.float(), 1)).sum(1) * wt).mean()
            if rn is not None:
                loss = loss + 0.25 * F.huber_loss(rn.float(), rt, delta=1.0)
            if pkl is not None:
                pr_t = g_pr[ibt]
                pk_t = g_pk[ibt]
                loss = loss + 0.25 * (F.binary_cross_entropy_with_logits(pkl.float(), pk_t, reduction="none") * pr_t).sum() / pr_t.sum().clamp(min=1.0)
                om = g_sro[ibt]
                ht = g_srh[ibt]
                loss = loss + 0.25 * (F.binary_cross_entropy_with_logits(srl.float(), ht, reduction="none") * om).sum() / om.sum().clamp(min=1.0)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            opt.step()

        m_ep = eval_metrics(net, obs, cls, goals, hold_idx, kind=kind, row_w=row_w, mb=a.mb, amp=a.amp)
        if m_ep["nll"] < best_nll:
            best_nll = m_ep["nll"]
            best_sd = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
        if ep in (1, 3, 6, 9, a.epochs):
            print(f"  ep {ep:2d}/{a.epochs}: wnll={m_ep['nll']:.4f} wbrier={m_ep['brier']:.4f} | {_fmt_k(m_ep)}", flush=True)

    net.load_state_dict(best_sd)
    after = eval_metrics(net, obs, cls, goals, hold_idx, kind=kind, row_w=row_w, mb=a.mb, amp=a.amp)
    print(f"  after : nll={after['nll']:.4f} brier={after['brier']:.4f} dec_bias={after['dec_mean']:.3f}(max {after['dec_max']:.3f}) "
          f"pred_win={after['pred_win']:.3f} true_win={after['true_win']:.3f} | {_fmt_k(after)}", flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    torch.save({"net": best_sd, "args": ck.get("args", {}), "calibrated": vars(a)}, a.out)
    print(f"-> {a.out}", flush=True)


if __name__ == "__main__":
    main()
