"""Human A10 Macro Behavior Cloning (`MacroNet` policy + value warm-start).

Trains directly on `target/codex/human_macro_bc_v7.npz` (screen-balanced cross-entropy + EMA + cosine LR).

Usage:
  python -m rl.macro.train_bc --data target/codex/human_macro_bc_v7.npz --out models/macro_bc.pt --amp
"""

from __future__ import annotations

import argparse
import time

import numpy as np
import torch
import torch.nn.functional as F

from rl.common.ckpt import save_ckpt
from rl.common.device import DEV, amp_ctx, configure_cuda, to_device
from rl.common.ema import EMA
from rl.common.losses import cosine_lr, masked_logp, z_loss
from .models import GLOBAL_DIM, MacroNet, load_macro

OBS_KEYS = (
    "char_id", "act_id", "glob", "boss_id", "rem_elite_id", "elig_events",
    "deck_cid", "deck_upg", "deck_enc", "deck_cnt", "deck_grow",
    "rel_id", "rel_val", "pot_id",
    "map_room", "map_edges", "map_cur", "map_tok_rc", "map_tok_mask",
    "opt_kind", "opt_cid", "opt_upg", "opt_enc_id", "opt_rid", "opt_pid", "opt_eid",
    "opt_nums", "opt_mask", "opt_map_rc", "opt_is_map",
)


def train(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    z = np.load(a.data, allow_pickle=True)
    obs = {k: z[k] for k in OBS_KEYS if k in z.files}
    acts = z["act"].astype(np.int64)
    scr_id = z["scr_id"].astype(np.int64)
    is_val = z["is_val"].astype(bool)
    n_ev = int(obs["elig_events"].shape[1])
    g_dim = int(obs["glob"].shape[1])

    tr_i = np.flatnonzero(~is_val)
    va_i = np.flatnonzero(is_val)
    # Balance BOTH screens (inverse-sqrt) AND characters (exact 1/6 inverse frequency) so Ironclad (40%) never drowns Fool (8%)/Necro (11%)
    cnt = np.bincount(scr_id[tr_i], minlength=int(scr_id.max()) + 1).astype(np.float32)
    sw = np.where(cnt > 0, (cnt.max() / np.maximum(cnt, 1.0)) ** 0.5, 1.0)
    cid_all = obs["char_id"].astype(np.int64)
    c_cnt = np.bincount(cid_all[tr_i], minlength=6).astype(np.float32)
    cw = np.where(c_cnt > 0, c_cnt.mean() / np.maximum(c_cnt, 1.0), 1.0)
    sample_w = sw[scr_id] * cw[cid_all]
    sample_w /= float(sample_w[tr_i].mean())

    if a.init:
        net = load_macro(a.init, DEV).train()
    else:
        net = MacroNet(d=a.d, e=a.e, layers=a.layers, nhead=a.nhead, glob_dim=g_dim, n_events=n_ev).to(DEV)
    m_args = dict(
        d=net.d, e=net.e, layers=net.layers, nhead=net.nhead, ffn_mult=net.ffn_mult,
        static_feats=net.static_feats, map_ctx=net.map_ctx, glob_dim=net.glob_dim,
        opt_enc_feat=net.opt_enc_feat, n_events=net.n_events,
    )
    ema = EMA(net, decay=a.ema) if a.ema > 0 else None
    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=a.wd, fused=(DEV.type == "cuda"))

    total_steps = a.epochs * ((len(tr_i) + a.mb - 1) // a.mb)
    step = 0
    best_val = 1e9

    for ep in range(1, a.epochs + 1):
        t0 = time.time()
        net.train()
        sh = rng.permutation(tr_i)
        tr_loss = tr_acc = 0.0
        nb = 0
        for b0 in range(0, len(sh), a.mb):
            ib = sh[b0:b0 + a.mb]
            lr = cosine_lr(step, total_steps, a.lr, 0.05)
            for g in opt.param_groups:
                g["lr"] = lr
            bt = to_device({k: v[ib] for k, v in obs.items()}, DEV)
            at = torch.from_numpy(acts[ib]).to(DEV, non_blocking=True)
            wt = torch.from_numpy(sample_w[ib]).to(DEV, non_blocking=True)
            with amp_ctx(use_amp, DEV):
                lg, _ = net(bt, policy=True)
            lp = masked_logp(lg, bt["opt_mask"])
            ce = -lp.gather(1, at.unsqueeze(1)).squeeze(1)
            loss = (ce * wt).sum() / wt.sum().clamp(min=1.0) + a.z_coef * z_loss(lg, bt["opt_mask"])
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            if ema is not None:
                ema.update(net)
            tr_loss += float(ce.mean().item())
            tr_acc += float((lg.argmax(1) == at).float().mean().item())
            nb += 1
            step += 1

        ev_net = ema.module if ema is not None else net
        ev_net.eval()
        val_l = val_a = 0.0
        with torch.no_grad():
            for b0 in range(0, len(va_i), a.mb):
                ib = va_i[b0:b0 + a.mb]
                bt = to_device({k: v[ib] for k, v in obs.items()}, DEV)
                at = torch.from_numpy(acts[ib]).to(DEV, non_blocking=True)
                with amp_ctx(use_amp, DEV):
                    lg, _ = ev_net(bt, policy=True)
                lp = masked_logp(lg, bt["opt_mask"])
                val_l += float((-lp.gather(1, at.unsqueeze(1)).squeeze(1)).sum().item())
                val_a += float((lg.argmax(1) == at).float().sum().item())
        val_l /= max(1, len(va_i))
        val_a /= max(1, len(va_i))
        print(f"ep {ep:2d}/{a.epochs} tr_ce={tr_loss / max(1, nb):.4f} tr_acc={tr_acc / max(1, nb) * 100:.1f}% | val_ce={val_l:.4f} val_acc={val_a * 100:.1f}% lr={lr:.2e} ({time.time() - t0:.1f}s)", flush=True)
        if val_l < best_val:
            best_val = val_l
            save_ckpt(a.out, ev_net, args=m_args, extra={"val_ce": val_l, "val_acc": val_a, "epoch": ep})
    print(f"best val_ce={best_val:.4f} -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--init", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--epochs", type=int, default=20)
    ap.add_argument("--mb", type=int, default=256)
    ap.add_argument("--lr", type=float, default=3e-4)
    ap.add_argument("--wd", type=float, default=1e-2)
    ap.add_argument("--z-coef", type=float, default=1e-3)
    ap.add_argument("--ema", type=float, default=0.995)
    ap.add_argument("--d", type=int, default=192)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--layers", type=int, default=4)
    ap.add_argument("--nhead", type=int, default=6)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--amp", action="store_true")
    train(ap.parse_args())


if __name__ == "__main__":
    main()
