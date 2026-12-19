#!/usr/bin/env python3
"""Supervised Behavioral Cloning + Value Warm-Start for `MacroNet` v2.

Trains `MacroNet` (with pretrained combat embeddings + static card/relic features) on teacher
trajectories collected by `rl/macro/lookahead.py --collect-bc`, initializing both `pi_macro`
and `V_macro` well above the sparse-reward cold-start wall before pure `P(win)` Macro PPO.

Usage:
  python rl/macro/bc.py --data target/dyna/bc_la_r1.npz \
      --combat-ckpt models/ppo_v115_d192_eg_v3f_ema.pt --out models/macro_v2_bc.pt \
      --d 192 --e 48 --layers 4 --nhead 6 --static-feats --epochs 15 --amp
"""
from __future__ import annotations

import argparse
import copy
import math
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "rl"))
from model import DEV  # noqa: E402
from rl.macro.model import MacroNet, load_macro  # noqa: E402
from rl.macro.ppo import save_macro  # noqa: E402

OBS_KEYS = (
    "char_id", "act_id", "glob", "boss_id", "rem_elite_id", "elig_events",
    "deck_cid", "deck_upg", "deck_enc", "deck_cnt", "deck_grow",
    "rel_id", "rel_val", "pot_id",
    "map_room", "map_edges", "map_cur", "map_tok_rc", "map_tok_mask",
    "opt_kind", "opt_cid", "opt_upg", "opt_enc_id", "opt_rid", "opt_pid", "opt_eid",
    "opt_nums", "opt_mask", "opt_map_rc", "opt_is_map",
)


def load_bc_data(paths: list[str]):
    parts = [np.load(p) for p in paths]
    obs = {k: np.concatenate([z[k] for z in parts], axis=0) for k in OBS_KEYS}
    act = np.concatenate([z["action"] for z in parts], axis=0).astype(np.int64)
    won = np.concatenate([z["won"] for z in parts], axis=0).astype(np.float32)
    floor = np.concatenate([z["floor"] for z in parts], axis=0).astype(np.float32)
    act_end = np.concatenate([z["act_end"] for z in parts], axis=0).astype(np.float32)
    return obs, act, won, floor, act_end


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", nargs="+", required=True)
    ap.add_argument("--combat-ckpt", default=None)
    ap.add_argument("--init", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--d", type=int, default=192)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--layers", type=int, default=4)
    ap.add_argument("--nhead", type=int, default=6)
    ap.add_argument("--ffn-mult", type=int, default=2)
    ap.add_argument("--static-feats", action="store_true")
    ap.add_argument("--map-ctx", action="store_true", help="condition MapDAGEncoder on run state (HP/gold/relics/deck/boss)")
    ap.add_argument("--epochs", type=int, default=15)
    ap.add_argument("--mb", type=int, default=512)
    ap.add_argument("--lr", type=float, default=4e-4)
    ap.add_argument("--wd", type=float, default=1e-4)
    ap.add_argument("--vf-coef", type=float, default=0.5)
    ap.add_argument("--label-smooth", type=float, default=0.02)
    ap.add_argument("--win-upweight", type=float, default=2.0, help="upweight decisions from winning/deep runs")
    ap.add_argument("--ema", type=float, default=0.99)
    ap.add_argument("--amp", action="store_true")
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    obs, act, won, floor, act_end = load_bc_data(a.data)
    N = len(act)
    # Filter valid option mask rows
    valid = obs["opt_mask"][np.arange(N), act]
    if not valid.all():
        keep = np.flatnonzero(valid)
        obs = {k: v[keep] for k, v in obs.items()}
        act, won, floor, act_end = act[keep], won[keep], floor[keep], act_end[keep]
        N = len(act)

    # Outcome target: pure won if win rate >= 2%, else mild floor-progress blend so V_macro has clean gradient
    w_rate = float(won.mean())
    if w_rate >= 0.02:
        v_tgt = won.copy()
    else:
        v_tgt = np.where(won > 0.5, 1.0, 0.45 * np.minimum(1.0, (floor / 52.0 + 0.15 * act_end) / 1.30)).astype(np.float32)
    # Sample weights: emphasize deeper & winning runs
    sw = 1.0 + (a.win_upweight - 1.0) * np.maximum(won, np.clip(floor / 50.0, 0.0, 1.0))
    sw = (sw / sw.mean()).astype(np.float32)

    perm_all = rng.permutation(N)
    n_val = max(1, min(4096, N // 10))
    val_idx, tr_idx = perm_all[:n_val], perm_all[n_val:]

    if a.init:
        net = load_macro(a.init, dev=DEV, force_map_ctx=a.map_ctx).train()
        net_args = dict(torch.load(a.init, map_location="cpu", weights_only=False).get("args", {}))
        if a.map_ctx:
            net_args["map_ctx"] = True
    else:
        net = MacroNet(
            d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
            static_feats=a.static_feats, map_ctx=a.map_ctx,
        ).to(DEV)
        net_args = dict(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, ffn_mult=a.ffn_mult,
                        static_feats=a.static_feats, map_ctx=a.map_ctx)
        if a.combat_ckpt:
            net.init_from_combat(a.combat_ckpt)
            print(f"Initialized MacroNet v2 embeddings from {a.combat_ckpt}", flush=True)

    ema_net = copy.deepcopy(net).eval() if a.ema > 0 else None
    if ema_net is not None:
        for p in ema_net.parameters():
            p.requires_grad_(False)

    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=a.wd, eps=1e-5)
    amp = a.amp and DEV.type == "cuda"
    print(f"Macro BC start: N={N:,} (tr={len(tr_idx):,}, val={len(val_idx):,}), win_rate={w_rate:.3f}, mean_floor={floor.mean():.1f}, params={sum(p.numel() for p in net.parameters()):,}", flush=True)

    t0 = time.time()
    step = 0
    for ep in range(1, a.epochs + 1):
        frac = (ep - 1) / max(1, a.epochs)
        lr_now = a.lr * max(0.05, 0.5 * (1.0 + math.cos(math.pi * frac)))
        for pg in opt.param_groups:
            pg["lr"] = lr_now

        net.train()
        p_tr = rng.permutation(tr_idx)
        tr_ce, tr_vf, tr_acc, nb = 0.0, 0.0, 0.0, 0
        for s0 in range(0, len(p_tr), a.mb):
            ib = p_tr[s0:s0 + a.mb]
            bt = {k: torch.from_numpy(v[ib]).to(DEV, non_blocking=True) for k, v in obs.items()}
            at = torch.from_numpy(act[ib]).to(DEV, non_blocking=True)
            vt = torch.from_numpy(v_tgt[ib]).to(DEV, non_blocking=True)
            wt = torch.from_numpy(sw[ib]).to(DEV, non_blocking=True)

            with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                lg, vl = net(bt, policy=True)
                _, vl_s = net(bt, policy=False, state_only=True)

            lg_f = lg.float()
            n_leg = bt["opt_mask"].sum(1).clamp(min=1).float()
            lp = F.log_softmax(lg_f, dim=-1)
            nll = -lp.gather(1, at.unsqueeze(1)).squeeze(1)
            if a.label_smooth > 0.0:
                mean_lp = (lp.masked_fill(~bt["opt_mask"], 0.0)).sum(1) / n_leg
                ce_i = (1.0 - a.label_smooth) * nll - a.label_smooth * mean_lp
            else:
                ce_i = nll
            ce_loss = (ce_i * wt).mean()
            vf_loss = 0.5 * (F.binary_cross_entropy_with_logits(vl.float(), vt) + F.binary_cross_entropy_with_logits(vl_s.float(), vt))
            loss = ce_loss + a.vf_coef * vf_loss

            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()

            if ema_net is not None:
                step += 1
                decay = min(a.ema, (1.0 + step) / (10.0 + step))
                with torch.no_grad():
                    for pe, p in zip(ema_net.parameters(), net.parameters()):
                        pe.mul_(decay).add_(p, alpha=1.0 - decay)

            tr_ce += ce_loss.item()
            tr_vf += vf_loss.item()
            tr_acc += (lg_f.argmax(1) == at).float().mean().item()
            nb += 1

        # Validation
        ev_net = ema_net if ema_net is not None else net
        ev_net.eval()
        v_ce, v_vf, v_acc, v_nb = 0.0, 0.0, 0.0, 0
        with torch.no_grad():
            for s0 in range(0, len(val_idx), a.mb):
                ib = val_idx[s0:s0 + a.mb]
                bt = {k: torch.from_numpy(v[ib]).to(DEV, non_blocking=True) for k, v in obs.items()}
                at = torch.from_numpy(act[ib]).to(DEV, non_blocking=True)
                vt = torch.from_numpy(v_tgt[ib]).to(DEV, non_blocking=True)
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    lg, vl = ev_net(bt, policy=True)
                lg_f = lg.float()
                v_ce += F.cross_entropy(lg_f, at).item()
                v_vf += F.binary_cross_entropy_with_logits(vl.float(), vt).item()
                v_acc += (lg_f.argmax(1) == at).float().mean().item()
                v_nb += 1
        print(f"ep {ep:2d}/{a.epochs} ({time.time()-t0:5.1f}s) | tr ce={tr_ce/nb:.4f} acc={tr_acc/nb:.3f} vf={tr_vf/nb:.4f} | "
              f"val ce={v_ce/v_nb:.4f} acc={v_acc/v_nb:.3f} vf={v_vf/v_nb:.4f} lr={lr_now:.2e}", flush=True)

    save_macro(a.out, net, net_args, step)
    if ema_net is not None:
        stem, ext = os.path.splitext(a.out)
        save_macro(f"{stem}_ema{ext}", ema_net, net_args, step)
    print(f"Saved BC MacroNet -> {a.out}", flush=True)


if __name__ == "__main__":
    main()
