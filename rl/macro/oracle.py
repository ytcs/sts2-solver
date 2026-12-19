"""Fast GPU `CombatOracle` over Rust `BatchMacroEnv.encode_oracle_probes` + `PredLiteNet` trainer.

Computes the 10-d micro combat-readiness vector in ~1ms/batch directly from Rust probe batches,
both for live `BatchMacroEnv` states (`attach_micro_feats`) and for forked Afterstates (`eval_probes`).
"""

from __future__ import annotations

import argparse
import json
import time

import numpy as np
import torch
import torch.nn.functional as F

import sts2
from rl.combat import heads as H
from rl.common.ckpt import save_ckpt
from rl.common.device import DEV, amp_ctx, configure_cuda, to_device
from rl.common.losses import cosine_lr
from .models import MAX_POTIONS, PL_DECK_SLOTS, PL_REL_SLOTS, PL_SCALAR_DIM, PredLiteNet, load_pred_lite

_PL_KEYS = ("deck_cid", "deck_upg", "deck_enc", "deck_cnt", "rel_id", "pot_id", "enc_id", "char_id", "scal")


def _p_to_win_hploss(P: np.ndarray, hps: np.ndarray, max_hps: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    p_win = np.clip(1.0 - P[:, 0], 0.0, 1.0).astype(np.float32)
    mhp = np.maximum(max_hps.astype(np.float32), 1.0)
    cap_c = np.minimum(H.CENTERS[None, :], mhp[:, None])
    e_hp = (P[:, 1:] * cap_c).sum(1)
    hp_loss = np.clip((hps.astype(np.float32) - e_hp) / mhp, 0.0, 1.0).astype(np.float32)
    return p_win, hp_loss


class CombatOracle:
    """Fast GPU combat outcome oracle wrapping `PredLiteNet` (with static-bucket `torch.compile`, 2.4x faster!)."""

    _BUCKETS = (256, 512, 1024, 2048, 4096)

    def __init__(self, net: PredLiteNet | None = None, dev: torch.device = DEV, batch: int = 4096, amp: bool = True, compile_net: bool = True):
        self.net = net.to(dev).eval() if net is not None else None
        self.dev = dev
        self.batch = batch
        self.amp = bool(amp and dev.type == "cuda")
        self._use_compile = bool(compile_net and self.net is not None and dev.type == "cuda")
        self._g_scale_t = torch.tensor(H.GLOBAL_SCALE, device=dev, dtype=torch.float32)[None, :]
        self._comp_nog: dict[int, object] = {}
        self._comp_g: dict[int, object] = {}

    def _forward_packed(self, bt: dict[str, torch.Tensor], gt: dict[str, torch.Tensor] | None) -> torch.Tensor:
        n = int(bt["enc_id"].shape[0])
        if self._use_compile and n <= self._BUCKETS[-1]:
            bk = next(b for b in self._BUCKETS if b >= n)
            if bk > n:
                pad = bk - n
                bt_p = {k: torch.cat([v, v[:1].expand((pad,) + v.shape[1:])], dim=0) for k, v in bt.items()}
                gt_p = {k: torch.cat([v, v[:1].expand((pad,) + v.shape[1:])], dim=0) for k, v in gt.items()} if gt is not None else None
            else:
                bt_p, gt_p = bt, gt
            if gt_p is None:
                fn = self._comp_nog.get(bk)
                if fn is None:
                    def _f(b_):
                        ol, rn, pkl, srl = self.net(b_, goals=None)
                        return torch.cat([torch.softmax(ol.float(), 1), torch.sigmoid(pkl.float()), torch.sigmoid(srl.float()), rn.float() * self._g_scale_t], dim=1)
                    fn = torch.compile(_f, dynamic=False)
                    self._comp_nog[bk] = fn
                with amp_ctx(self.amp, self.dev):
                    return fn(bt_p)[:n]
            fn = self._comp_g.get(bk)
            if fn is None:
                def _fg(b_, g_):
                    ol, rn, pkl, srl = self.net(b_, goals=g_)
                    return torch.cat([torch.softmax(ol.float(), 1), torch.sigmoid(pkl.float()), torch.sigmoid(srl.float()), rn.float() * self._g_scale_t], dim=1)
                fn = torch.compile(_fg, dynamic=False)
                self._comp_g[bk] = fn
            with amp_ctx(self.amp, self.dev):
                return fn(bt_p, gt_p)[:n]
        with amp_ctx(self.amp, self.dev):
            ol, rn, pkl, srl = self.net(bt, goals=gt)
        return torch.cat([torch.softmax(ol.float(), 1), torch.sigmoid(pkl.float()), torch.sigmoid(srl.float()), rn.float() * self._g_scale_t], dim=1)

    @torch.no_grad()
    def predict_batch(self, pl_dict: dict[str, np.ndarray], goals: dict[str, np.ndarray] | None = None):
        n = int(pl_dict["enc_id"].shape[0])
        w_sr = len(sts2.SETUP_RELICS)
        if n == 0 or self.net is None:
            P = np.zeros((n, H.NC), np.float32)
            P[:, 0] = 0.2
            P[:, 40] = 0.8
            return P, np.full((n, MAX_POTIONS), 0.7, np.float32), np.full((n, w_sr), 0.5, np.float32), np.zeros((n, H.N_GLOBAL_W), np.float32)
        w_tot = H.NC + MAX_POTIONS + w_sr + H.N_GLOBAL_W
        packed = np.empty((n, w_tot), np.float32)
        for s0 in range(0, n, self.batch):
            s1 = min(s0 + self.batch, n)
            bt = {k: torch.from_numpy(pl_dict[k][s0:s1]).to(self.dev, non_blocking=True) for k in _PL_KEYS}
            gt = {k: torch.from_numpy(v[s0:s1]).to(self.dev, non_blocking=True) for k, v in goals.items()} if goals is not None else None
            packed[s0:s1] = self._forward_packed(bt, gt).cpu().numpy()
        c0, c1, c2 = H.NC, H.NC + MAX_POTIONS, H.NC + MAX_POTIONS + w_sr
        return (
            np.ascontiguousarray(packed[:, :c0]),
            np.ascontiguousarray(packed[:, c0:c1]),
            np.ascontiguousarray(packed[:, c1:c2]),
            np.ascontiguousarray(packed[:, c2:]),
        )

    def eval_probes(self, pl_dict: dict[str, np.ndarray], probe_meta) -> np.ndarray:
        """Compute `(N_states, 10)` micro features from a Rust `(pl_dict, ProbeMetaBatch)` pair."""
        if self.net is None:
            n_p = int(pl_dict["enc_id"].shape[0])
            return probe_meta.pack_micro(np.full(n_p, 0.5, np.float32), np.full(n_p, 0.15, np.float32))
        P, _, _, _ = self.predict_batch(pl_dict)
        pw, hl = _p_to_win_hploss(P, pl_dict["hps"], pl_dict["max_hps"])
        return probe_meta.pack_micro(pw, hl)

    def attach(self, menv: sts2.BatchMacroEnv, idxs: list[int]) -> np.ndarray:
        """Evaluate oracle probes in Rust+GPU and write 10-d micro features directly into `menv`."""
        if not idxs:
            return np.zeros((0, 10), np.float32)
        pl_dict, pmeta = menv.encode_oracle_probes(idxs)
        vecs = self.eval_probes(pl_dict, pmeta)
        menv.set_micro_feats(idxs, vecs)
        return vecs


def encode_scenarios_lite(scens: list[dict]) -> dict[str, np.ndarray]:
    """Encode JSON scenario dicts into `PredLiteNet` input arrays for training/calibration."""
    nm = sts2.names()
    card_id = {c: i + 1 for i, c in enumerate(nm["card"])}
    rel_id_m = {r: i + 1 for i, r in enumerate(nm["relic"])}
    pot_id_m = {p: i + 1 for i, p in enumerate(nm["potion"])}
    enc_id_m = {e: i + 1 for i, e in enumerate(nm["encounter"])}
    ench_id_m = {e: i + 1 for i, e in enumerate(nm["enchantment"])}
    char_m = {c: i for i, c in enumerate(sts2.macro_consts()["CHARACTERS"])}

    B = len(scens)
    deck_cid = np.zeros((B, PL_DECK_SLOTS), np.int16)
    deck_upg = np.zeros((B, PL_DECK_SLOTS), np.uint8)
    deck_enc = np.zeros((B, PL_DECK_SLOTS), np.uint8)
    deck_cnt = np.zeros((B, PL_DECK_SLOTS), np.float32)
    rel_id = np.zeros((B, PL_REL_SLOTS), np.int16)
    pot_id = np.zeros((B, MAX_POTIONS), np.int16)
    enc_id = np.zeros(B, np.int16)
    char_id = np.zeros(B, np.uint8)
    scal = np.zeros((B, PL_SCALAR_DIM), np.float32)

    for i, sc in enumerate(scens):
        enc_id[i] = enc_id_m.get(sc.get("encounter", ""), 1)
        char_id[i] = char_m.get(sc.get("character", "IRONCLAD"), 0)
        hp = float(sc.get("hp", 70))
        mhp = max(1.0, float(sc.get("max_hp", 70)))
        deck = sc.get("deck", ())
        n_tot = max(1, len(deck))
        n_bas = n_upg = 0
        counts: dict[tuple[int, int, int], int] = {}
        for c in deck:
            if isinstance(c, dict):
                cid_s = c["id"]
                up = min(3, max(0, int(c.get("upgrade", 0))))
                er = c.get("enchantment") or c.get("enchant")
                es = er.get("id") if isinstance(er, dict) else er
                en = ench_id_m.get(es, 0) if es else 0
            else:
                cid_s, up, en = str(c), 0, 0
            if cid_s.startswith(("STRIKE_", "DEFEND_")):
                n_bas += 1
            if up > 0:
                n_upg += 1
            k = (card_id.get(cid_s, 1), up, en)
            counts[k] = counts.get(k, 0) + 1
        for j, ((ci, ui, ei), cnt) in enumerate(counts.items()):
            if j >= PL_DECK_SLOTS:
                break
            deck_cid[i, j], deck_upg[i, j], deck_enc[i, j], deck_cnt[i, j] = ci, ui, ei, float(cnt)
        rels = sc.get("relics", ())
        for j, r in enumerate(rels[:PL_REL_SLOTS]):
            rs = r["id"] if isinstance(r, dict) else str(r)
            rel_id[i, j] = rel_id_m.get(rs, 0)
        pots = sc.get("potions", ())
        for j, p in enumerate(pots[:MAX_POTIONS]):
            ps = p["id"] if isinstance(p, dict) else str(p)
            pot_id[i, j] = pot_id_m.get(ps, 0)
        inv_n = 1.0 / float(n_tot)
        scal[i] = (
            hp / 100.0, mhp / 100.0, hp / mhp, float(sc.get("act", 0)) / 2.0,
            float(sc.get("total_floor", 1)) / 50.0, (float(sc.get("max_energy", 3)) - 3.0) / 2.0,
            float(sc.get("base_orb_slots", 0)) / 4.0, np.log1p(max(0.0, float(sc.get("gold", 0)))) / 6.0,
            float(n_tot) / 30.0, inv_n * 10.0, float(n_bas) * inv_n, float(n_upg) * inv_n,
            float(len(rels)) / 20.0, float(len(pots)) / 5.0,
        )
    return dict(deck_cid=deck_cid, deck_upg=deck_upg, deck_enc=deck_enc, deck_cnt=deck_cnt,
                rel_id=rel_id, pot_id=pot_id, enc_id=enc_id, char_id=char_id, scal=scal)


def train_oracle(a) -> None:
    """Train/calibrate `PredLiteNet` on real FastSearch `_cal.json` + `_cal_meta.npz` pairs."""
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    scens, ocs, hps, dets = [], [], [], []
    for jp, mp in zip(a.cal_json, a.cal_meta):
        s_list = json.load(open(jp))
        z = np.load(mp)
        idx = z["idx"]
        for i in idx:
            scens.append(s_list[int(i)])
        ocs.append(z["oc"])
        hps.append(z["hp_end"])
        dets.append(z["details"])
    oc = np.concatenate(ocs)
    hp_end = np.concatenate(hps)
    det = np.concatenate(dets)
    cls_t = H.end_class((oc == 1) | (oc == 5), hp_end)
    enc = encode_scenarios_lite(scens)

    net = load_pred_lite(a.init, DEV).train() if a.init else PredLiteNet(d=a.d, e=a.e, n_blocks=a.blocks, version=2, dropout=a.dropout).to(DEV)
    m_args = dict(d=net.d, e=net.e, n_blocks=net.n_blocks, version=net.version, dropout=net.dropout, res_cap=net.res_cap)
    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))

    n = len(cls_t)
    perm = rng.permutation(n)
    n_val = max(1, int(n * 0.1))
    val_i, tr_i = perm[:n_val], perm[n_val:]
    total_steps = a.epochs * ((len(tr_i) + a.mb - 1) // a.mb)
    step = 0

    for ep in range(1, a.epochs + 1):
        t0 = time.time()
        net.train()
        sh = rng.permutation(tr_i)
        tr_l = 0.0
        nb = 0
        for b0 in range(0, len(sh), a.mb):
            ib = sh[b0:b0 + a.mb]
            lr = cosine_lr(step, total_steps, a.lr, 0.05)
            for g in opt.param_groups:
                g["lr"] = lr
            bt = to_device({k: enc[k][ib] for k in _PL_KEYS}, DEV)
            tv = H.hl_gauss_bins(torch.from_numpy(cls_t[ib]).to(DEV), sigma=0.75)
            with amp_ctx(use_amp, DEV):
                ol, _, _, _ = net(bt)
            loss = -(tv * F.log_softmax(ol.float(), 1)).sum(1).mean()
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            tr_l += float(loss.item())
            nb += 1
            step += 1

        net.eval()
        with torch.no_grad():
            vl_sum, brier_sum = 0.0, 0.0
            for b0 in range(0, len(val_i), a.mb):
                ib = val_i[b0:b0 + a.mb]
                bt = to_device({k: enc[k][ib] for k in _PL_KEYS}, DEV)
                tv = H.hl_gauss_bins(torch.from_numpy(cls_t[ib]).to(DEV), sigma=0.75)
                with amp_ctx(use_amp, DEV):
                    ol, _, _, _ = net(bt)
                p = torch.softmax(ol.float(), 1)
                vl_sum += float((-(tv * F.log_softmax(ol.float(), 1)).sum(1)).sum().item())
                won = (torch.from_numpy(cls_t[ib]).to(DEV) > 0).float()
                brier_sum += float((((1.0 - p[:, 0]) - won) ** 2).sum().item())
        print(f"ep {ep}/{a.epochs} tr_ce={tr_l / max(1, nb):.4f} val_ce={vl_sum / len(val_i):.4f} val_brier={brier_sum / len(val_i):.4f} ({time.time() - t0:.1f}s)", flush=True)
        save_ckpt(a.out, net, args=m_args)
    print(f"saved -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cal-json", nargs="+", required=True)
    ap.add_argument("--cal-meta", nargs="+", required=True)
    ap.add_argument("--init", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--mb", type=int, default=1024)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--d", type=int, default=256)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--blocks", type=int, default=3)
    ap.add_argument("--dropout", type=float, default=0.05)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--amp", action="store_true")
    train_oracle(ap.parse_args())


if __name__ == "__main__":
    main()
