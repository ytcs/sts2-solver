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
            deck_cid[i, j], deck_upg[i, j], deck_enc[i, j], deck_cnt[i, j] = ci, ui, ei, float(np.log1p(cnt) * 0.5)
        rels = sc.get("relics", ())
        for j, r in enumerate(rels[:PL_REL_SLOTS]):
            rs = r["id"] if isinstance(r, dict) else str(r)
            rel_id[i, j] = rel_id_m.get(rs, 0)
        pots = sc.get("potions", ())
        for j, p in enumerate(pots[:MAX_POTIONS]):
            ps = p["id"] if isinstance(p, dict) else str(p)
            pot_id[i, j] = pot_id_m.get(ps, 0)
        inv_n = 1.0 / float(n_tot)
        # Matches Rust `write_pl_row` (`crates/sts2/src/macro_run/encode.rs`) bit-for-bit!
        scal[i] = (
            hp / mhp, np.log1p(max(0.0, hp)) * 0.2, np.log1p(mhp) * 0.2, float(sc.get("act", 0)) * 0.5,
            float(sc.get("total_floor", 1)) * 0.02, float(sc.get("max_energy", 3)) * 0.2,
            float(sc.get("base_orb_slots", 0)) * 0.2, float(sc.get("max_potion_slots", 3)) * 0.2,
            np.log1p(max(0.0, float(sc.get("gold", 0)))) / 7.0, float(n_tot) / 35.0,
            float(n_bas) * inv_n, float(n_upg) * inv_n, float(len(rels)) / 15.0, float(len(pots)) / 4.0,
        )
    return dict(deck_cid=deck_cid, deck_upg=deck_upg, deck_enc=deck_enc, deck_cnt=deck_cnt,
                rel_id=rel_id, pot_id=pot_id, enc_id=enc_id, char_id=char_id, scal=scal)


def collect_oracle_data(a) -> None:
    """Collect zero-JSON `(PredLite inputs, real exit_v16 outcomes, pot_kept)` via streaming self-play rollouts."""
    from rl.combat.models import load_combat
    from .backends import RealCombatBackend
    from .models import CHARACTERS, load_macro, snap_k_pack

    configure_cuda()
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")
    cnet = load_combat(a.combat, DEV)
    backend = RealCombatBackend(
        cnet, mode="search", M=3, K=8, roots=256, cover=True, futures=a.futures,
        exact_turn=True, conf_skip=1.0, leaf_turns=a.leaf_turns,
        boss_futures=a.futures, boss_leaf_turns=a.leaf_turns, boss_exact_turn=True,
        boss_conf_skip=1.0, force_potions=True, dev=DEV,
    )
    oracle = CombatOracle(load_pred_lite(a.init, DEV), DEV) if a.init else None
    macros = [load_macro(p, DEV).eval() for p in a.macros]
    snaps_a2 = json.load(open(a.mix_a2)) if a.mix_a2 else None
    snaps_a3 = json.load(open(a.mix_a3)) if a.mix_a3 else None

    def _by_char(s_list):
        if not s_list:
            return []
        by_c = [[] for _ in range(len(CHARACTERS))]
        cm = {c: i for i, c in enumerate(CHARACTERS)}
        all_j = []
        for s in s_list:
            js = json.dumps(s)
            all_j.append(js)
            ci = cm.get(str(s.get("character", "")).upper(), -1)
            if 0 <= ci < len(CHARACTERS):
                by_c[ci].append(js)
        for ci in range(len(CHARACTERS)):
            if not by_c[ci]:
                by_c[ci] = all_j
        return by_c

    a2_by_c = _by_char(snaps_a2)
    a3_by_c = _by_char(snaps_a3)

    N = a.envs
    n_a2 = int(round(N * a.mix_frac_a2)) if snaps_a2 else 0
    n_a3 = int(round(N * a.mix_frac_a3)) if snaps_a3 else 0
    n_f1 = max(0, N - n_a2 - n_a3)
    slot_sa = np.zeros(N, dtype=np.int64)
    slot_sa[n_f1:n_f1 + n_a2] = 1
    slot_sa[n_f1 + n_a2:] = 2
    slot_ch = np.zeros(N, dtype=np.int64)
    slot_ch[:n_f1] = np.arange(n_f1) % len(CHARACTERS)
    slot_ch[n_f1:n_f1 + n_a2] = np.arange(n_a2) % len(CHARACTERS)
    slot_ch[n_f1 + n_a2:] = np.arange(N - n_f1 - n_a2) % len(CHARACTERS)
    slot_m = np.arange(N) % len(macros)
    # Mix greedy (temp=0.0), mild (0.8), and exploratory (1.25) so oracle sees BOTH strong and weak decks!
    temps = np.array([0.0, 0.75, 1.15], dtype=np.float32)
    slot_t = temps[np.arange(N) % len(temps)]

    menv = sts2.BatchMacroEnv(N, seed=a.seed)
    seed_ctr = a.seed + 50_000

    def _reset(idxs: list[int]) -> None:
        nonlocal seed_ctr
        f1 = [ei for ei in idxs if slot_sa[ei] == 0]
        a2 = [ei for ei in idxs if slot_sa[ei] == 1]
        a3 = [ei for ei in idxs if slot_sa[ei] == 2]
        if f1:
            menv.reset_indices(f1, [seed_ctr + i for i in range(len(f1))], [int(slot_ch[ei]) for ei in f1])
            seed_ctr += len(f1)
        if a2 and a2_by_c:
            ch = [a2_by_c[int(slot_ch[ei])][int(rng.integers(0, len(a2_by_c[int(slot_ch[ei])])))] for ei in a2]
            menv.reset_from_snapshots(a2, ch, [seed_ctr + i for i in range(len(a2))])
            seed_ctr += len(a2)
        if a3 and a3_by_c:
            ch = [a3_by_c[int(slot_ch[ei])][int(rng.integers(0, len(a3_by_c[int(slot_ch[ei])])))] for ei in a3]
            menv.reset_from_snapshots(a3, ch, [seed_ctr + i for i in range(len(a3))])
            seed_ctr += len(a3)

    _reset(list(range(N)))
    backend.stream_open()
    in_flight: set[int] = set()
    pending_pl: dict[int, dict[str, np.ndarray]] = {}
    pending_kind: dict[int, int] = {}
    pl_rows: list[dict[str, np.ndarray]] = []
    oc_rows, hp_rows, pk_rows, kind_rows = [], [], [], []
    off_pot = 16 + len(sts2.SETUP_RELICS)
    t0 = time.time()
    n_tot = 0
    try:
        while n_tot < a.n_fights:
            mac, com, done = menv.stages()
            if done:
                _reset(done)
                continue
            if mac:
                if oracle is not None:
                    oracle.attach(menv, mac)
                # Group by macro checkpoint for clean batched forward
                by_m: dict[int, list[int]] = {}
                for ei in mac:
                    by_m.setdefault(int(slot_m[ei]), []).append(ei)
                for mi, grp in by_m.items():
                    obs = menv.encode_indices(grp)
                    with torch.no_grad(), amp_ctx(use_amp, DEV):
                        bt = to_device(obs, DEV)
                        lg, _ = macros[mi](bt, policy=True, k_pack=snap_k_pack(obs))
                        lg = lg.float().masked_fill(~bt["opt_mask"].bool(), -1e9)
                    acts = np.empty(len(grp), np.int32)
                    lg_np = lg.cpu().numpy()
                    for r, ei in enumerate(grp):
                        tp = float(slot_t[ei])
                        if tp <= 0.0:
                            acts[r] = int(np.argmax(lg_np[r]))
                        else:
                            z = lg_np[r] / tp
                            z = z - z.max()
                            p = np.exp(z)
                            p /= max(float(p.sum()), 1e-12)
                            acts[r] = int(rng.choice(len(p), p=p))
                    menv.step_indices(grp, acts)
            elif com:
                new_com = [ei for ei in com if ei not in in_flight]
                if new_com:
                    pl_c = menv.encode_pending_combats(new_com)
                    meta = {ei: k for ei, k, _, _ in menv.pending_combat_meta(new_com)}
                    for rk, ei in enumerate(new_com):
                        pending_pl[ei] = {k: v[rk:rk + 1] for k, v in pl_c.items()}
                        pending_kind[ei] = int(meta.get(ei, 0))
                    backend.stream_enqueue(menv, new_com)
                    in_flight.update(new_com)
                if not in_flight:
                    break
                done_eis, ocs, hps, det = backend.stream_step_until_done(min_done=max(1, min(16, len(in_flight) // 4)))
                if done_eis:
                    for k, ei in enumerate(done_eis):
                        row_pl = pending_pl.pop(ei, None)
                        rk_i = pending_kind.pop(ei, 0)
                        if row_pl is None:
                            continue
                        pl_rows.append(row_pl)
                        oc_rows.append(int(ocs[k]))
                        hp_rows.append(int(hps[k]))
                        kind_rows.append(rk_i)
                        end_pids = [int(round(float(det[k, off_pot + j]))) for j in range(MAX_POTIONS)]
                        end_pids = [p for p in end_pids if p >= 0]
                        pk = np.zeros((1, MAX_POTIONS), dtype=np.float32)
                        for j in range(MAX_POTIONS):
                            pid = int(row_pl["pot_id"][0, j]) - 1
                            if pid >= 0 and pid in end_pids:
                                pk[0, j] = 1.0
                                end_pids.remove(pid)
                        pk_rows.append(pk)
                        n_tot += 1
                    menv.apply_combat_rows(done_eis, ocs, hps, det)
                    in_flight.difference_update(done_eis)
                    if n_tot % 1000 < len(done_eis):
                        oc_a = np.array(oc_rows)
                        wr = float(((oc_a == 1) | (oc_a == 5)).mean())
                        print(f"collect {n_tot}/{a.n_fights} win={wr*100:.1f}% ({time.time()-t0:.1f}s, {n_tot/max(1e-3,time.time()-t0):.1f} fights/s)", flush=True)
    finally:
        backend.stream_clear()

    out_d = {k: np.concatenate([r[k] for r in pl_rows], axis=0) for k in pl_rows[0].keys()}
    out_d["oc"] = np.array(oc_rows, dtype=np.int8)
    out_d["hp_end"] = np.array(hp_rows, dtype=np.int32)
    out_d["pot_kept"] = np.concatenate(pk_rows, axis=0)
    out_d["room_kind"] = np.array(kind_rows, dtype=np.uint8)
    np.savez_compressed(a.out_npz, **out_d)
    print(f"saved {n_tot} real fights -> {a.out_npz} ({time.time()-t0:.1f}s)", flush=True)


def train_oracle(a) -> None:
    """Train/calibrate `PredLiteNet` on zero-JSON `.npz` datasets and/or legacy `_cal.json` + `_cal_meta.npz` pairs."""
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    use_amp = bool(a.amp and DEV.type == "cuda")

    enc_parts: list[dict[str, np.ndarray]] = []
    ocs, hps, pks = [], [], []
    if a.npz:
        for npz_p in a.npz:
            z = np.load(npz_p)
            enc_parts.append({k: z[k] for k in _PL_KEYS})
            ocs.append(z["oc"])
            hps.append(z["hp_end"])
            pks.append(z["pot_kept"] if "pot_kept" in z else np.full((len(z["oc"]), MAX_POTIONS), -1.0, np.float32))
    if a.cal_json and a.cal_meta:
        scens = []
        for jp, mp in zip(a.cal_json, a.cal_meta):
            s_list = json.load(open(jp))
            z = np.load(mp)
            for i in z["idx"]:
                scens.append(s_list[int(i)])
            ocs.append(z["oc"])
            hps.append(z["hp_end"])
            pks.append(np.full((len(z["oc"]), MAX_POTIONS), -1.0, np.float32))
        enc_parts.append(encode_scenarios_lite(scens))
    assert enc_parts, "provide --npz and/or --cal-json + --cal-meta"
    enc = {k: np.concatenate([p[k] for p in enc_parts], axis=0) for k in _PL_KEYS}
    oc = np.concatenate(ocs)
    hp_end = np.concatenate(hps)
    pk_t = np.concatenate(pks, axis=0)
    cls_t = H.end_class((oc == 1) | (oc == 5), hp_end)
    print(f"loaded n={len(cls_t)} fights (win={float((cls_t>0).mean())*100:.1f}%)", flush=True)

    net = load_pred_lite(a.init, DEV).train() if a.init else PredLiteNet(d=a.d, e=a.e, n_blocks=a.blocks, version=2, dropout=a.dropout).to(DEV)
    m_args = dict(d=net.d, e=net.e, n_blocks=net.n_blocks, version=net.version, dropout=net.dropout, res_cap=net.res_cap)
    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))

    n = len(cls_t)
    perm = rng.permutation(n)
    n_val = max(1, int(n * 0.1))
    val_i, tr_i = perm[:n_val], perm[n_val:]
    total_steps = a.epochs * ((len(tr_i) + a.mb - 1) // a.mb)
    step = 0
    best_val = 1e9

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
            pkt = torch.from_numpy(pk_t[ib]).to(DEV)
            pkm = (bt["pot_id"] > 0) & (pkt >= 0.0)
            with amp_ctx(use_amp, DEV):
                ol, _, pkl, _ = net(bt)
            loss = -(tv * F.log_softmax(ol.float(), 1)).sum(1).mean()
            if bool(pkm.any()):
                loss = loss + 0.25 * F.binary_cross_entropy_with_logits(pkl.float()[pkm], pkt[pkm])
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            tr_l += float(loss.item())
            nb += 1
            step += 1

        net.eval()
        with torch.no_grad():
            vl_sum, brier_sum, pw_sum, won_sum = 0.0, 0.0, 0.0, 0.0
            for b0 in range(0, len(val_i), a.mb):
                ib = val_i[b0:b0 + a.mb]
                bt = to_device({k: enc[k][ib] for k in _PL_KEYS}, DEV)
                tv = H.hl_gauss_bins(torch.from_numpy(cls_t[ib]).to(DEV), sigma=0.75)
                with amp_ctx(use_amp, DEV):
                    ol, _, _, _ = net(bt)
                p = torch.softmax(ol.float(), 1)
                vl_sum += float((-(tv * F.log_softmax(ol.float(), 1)).sum(1)).sum().item())
                won = (torch.from_numpy(cls_t[ib]).to(DEV) > 0).float()
                pw = 1.0 - p[:, 0]
                brier_sum += float(((pw - won) ** 2).sum().item())
                pw_sum += float(pw.sum().item())
                won_sum += float(won.sum().item())
            v_ce = vl_sum / len(val_i)
        print(f"ep {ep}/{a.epochs} tr_ce={tr_l / max(1, nb):.4f} val_ce={v_ce:.4f} val_brier={brier_sum / len(val_i):.4f} pred_win={100*pw_sum/len(val_i):.1f}% true_win={100*won_sum/len(val_i):.1f}% ({time.time() - t0:.1f}s)", flush=True)
        if v_ce < best_val:
            best_val = v_ce
            save_ckpt(a.out, net, args=m_args)
    print(f"saved best (val_ce={best_val:.4f}) -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--collect", action="store_true", help="Collect zero-JSON self-play real-combat oracle dataset")
    ap.add_argument("--macros", nargs="+", default=None)
    ap.add_argument("--combat", default=None)
    ap.add_argument("--mix-a2", default=None)
    ap.add_argument("--mix-a3", default=None)
    ap.add_argument("--mix-frac-a2", type=float, default=0.25)
    ap.add_argument("--mix-frac-a3", type=float, default=0.25)
    ap.add_argument("--envs", type=int, default=144)
    ap.add_argument("--n-fights", type=int, default=12000)
    ap.add_argument("--futures", type=int, default=64)
    ap.add_argument("--leaf-turns", type=int, default=2)
    ap.add_argument("--out-npz", default=None)
    ap.add_argument("--npz", nargs="+", default=None)
    ap.add_argument("--cal-json", nargs="+", default=None)
    ap.add_argument("--cal-meta", nargs="+", default=None)
    ap.add_argument("--init", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--mb", type=int, default=1024)
    ap.add_argument("--lr", type=float, default=5e-4)
    ap.add_argument("--d", type=int, default=256)
    ap.add_argument("--e", type=int, default=48)
    ap.add_argument("--blocks", type=int, default=3)
    ap.add_argument("--dropout", type=float, default=0.05)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--amp", action="store_true")
    args = ap.parse_args()
    if args.collect:
        collect_oracle_data(args)
    else:
        train_oracle(args)


if __name__ == "__main__":
    main()
