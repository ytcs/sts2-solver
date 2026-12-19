"""Combat Expert Iteration (`collect` + `train`) over `FastSearch` and `EntityTransformer`.

Usage:
  python -m rl.combat.train_exit collect --ckpt models/exit_v14.pt --fights target/codex/human_a10_bosses.json --cover --exact-turn --out target/exit/v16
  python -m rl.combat.train_exit train --init models/exit_v14.pt --data target/exit/v16_*.npz --out models/exit_v16.pt --amp
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time

import numpy as np
import torch
import torch.nn.functional as F

import sts2
from rl.common.ckpt import save_ckpt
from rl.common.device import DEV, amp_ctx, configure_cuda
from rl.common.losses import cosine_lr
from . import heads as H
from .models import C, SEC, load_combat
from .search import FastSearch

DEATH_ENCOUNTERS = frozenset({
    "TEST_SUBJECT_BOSS", "WATERFALL_GIANT_BOSS", "AXEBOTS_NORMAL", "PHROG_PARASITE_ELITE",
    "GREMLIN_MERC_NORMAL", "DECIMILLIPEDE_ELITE", "KAISER_CRAB_BOSS", "FOGMOG_NORMAL", "THE_OBSCURA_NORMAL",
})


def _save_part(path: str, scen: list, F_: dict, D: dict, cover: bool = False, starts=None) -> None:
    extra = {"cover": np.array(1)} if cover else {}
    if starts is not None and any(s is not None for s in starts):
        extra["starts"] = np.array(json.dumps(starts))
    np.savez_compressed(
        path,
        scenarios=np.array(json.dumps(scen)),
        f_scen=np.array(F_["scen"], np.int32),
        f_seed=np.array(F_["seed"], np.uint64),
        f_cls=np.array(F_["cls"], np.int16),
        f_off=np.array(F_["off"], np.int64),
        acts=np.array(F_["acts"], np.int16),
        d_fight=np.array(D["fight"], np.int32),
        d_step=np.array(D["step"], np.int32),
        d_opts=np.array(D["opts"], np.int16),
        d_q=np.array(D["q"], np.float32),
        **extra,
    )


def collect(a) -> None:
    configure_cuda()
    scen = [s for f in a.fights for s in json.load(open(f))]
    starts = json.load(open(a.starts)) if a.starts else [None] * len(scen)
    assert len(starts) == len(scen), f"--starts has {len(starts)} states for {len(scen)} scenarios"

    net = load_combat(a.ckpt, DEV)
    roll_net = load_combat(a.roll_ckpt, DEV) if a.roll_ckpt else None
    fs = FastSearch(
        net, roll_net=roll_net, M=a.M, K=a.K, record=True, roots=a.roots, amp=True,
        cover=a.cover, futures=a.futures, exact_turn=a.exact_turn, conf_skip=a.conf_skip,
        sh=a.sh, force_potions=a.force_potions, leaf_turns=a.leaf_turns,
    )
    W = fs.M
    fs.warm()

    jobs = [(i, att) for att in range(a.attempts) for i in range(len(scen))]
    stem = a.out[:-4] if a.out.endswith(".npz") else a.out
    os.makedirs(os.path.dirname(os.path.abspath(stem)), exist_ok=True)
    t_all, times, state = time.time(), [], {"start": None, "chunk": None, "scen": None}

    def watchdog():
        while True:
            time.sleep(10)
            st = state["start"]
            if st is None:
                continue
            limit = (a.first_timeout * 60) if len(times) < 2 else (a.chunk_timeout * float(np.median(times)))
            if time.time() - st > limit:
                bad = f"{stem}_stuck_{state['chunk']:03d}.json"
                json.dump(state["scen"], open(bad, "w"))
                print(f"WATCHDOG: chunk {state['chunk']} ran {time.time() - st:.0f}s > {limit:.0f}s -> {bad}", flush=True)
                os._exit(2)

    threading.Thread(target=watchdog, daemon=True).start()
    n_chunks = (len(jobs) + a.chunk - 1) // a.chunk
    ran = 0
    for k in range(n_chunks):
        if os.path.exists(f"{stem}_{k:03d}.npz") or (a.skip_stuck and os.path.exists(f"{stem}_stuck_{k:03d}.json")):
            continue
        if ran >= a.chunks_per_process:
            print(f"{n_chunks - k} chunks left: exiting (code 3) for fresh process", flush=True)
            sys.exit(3)
        ran += 1
        if time.time() - t_all > a.max_minutes * 60:
            print(f"deadline {a.max_minutes}m reached after {k}/{n_chunks} chunks", flush=True)
            break
        part = jobs[k * a.chunk:(k + 1) * a.chunk]
        cs = [scen[i] for i, _ in part]
        ss = [starts[i] for i, _ in part]
        js = np.arange(len(cs), dtype=np.uint32)
        jd = np.array([np.uint64(a.seed) * np.uint64(1_000_003) + np.uint64(att * len(scen) + i) for i, att in part], dtype=np.uint64)
        state.update(start=time.time(), chunk=k, scen=cs)
        roots_l = [None if st is None else sts2.Sim.from_state(json.dumps(sc), int(sd), json.dumps(st)) for sc, st, sd in zip(cs, ss, jd)]
        res = fs.run(cs, js, jd, starts=roots_l if any(r is not None for r in roots_l) else None)
        dt = time.time() - state["start"]
        state["start"] = None
        times.append(dt)

        F_ = dict(scen=[], seed=[], cls=[], off=[0], acts=[])
        D = dict(fight=[], step=[], opts=[], q=[])
        for idx, eng in fs._runs:
            for jl, j in enumerate(idx):
                oc, hp_end = res[j, 1], res[j, 6]
                if oc not in (1, -1, 2):
                    continue
                acts, searched, opts, _p, q, legal, _x = eng.moves(jl)
                f = len(F_["scen"])
                F_["scen"].append(int(js[j]))
                F_["seed"].append(int(jd[j]))
                F_["cls"].append(int(H.end_class(oc == 1, hp_end)))
                F_["acts"].extend(int(x) for x in acts)
                F_["off"].append(len(F_["acts"]))
                for t in np.nonzero(searched)[0]:
                    ok = legal[t, :W].astype(bool) & np.isfinite(q[t, :W])
                    if ok.sum() < 2:
                        continue
                    D["fight"].append(f)
                    D["step"].append(int(t))
                    D["opts"].append(np.where(ok, opts[t, :W], -1).astype(np.int16))
                    D["q"].append(np.where(ok, q[t, :W], np.nan).astype(np.float32))
        fs._runs = []
        _save_part(f"{stem}_{k:03d}.npz", cs, F_, D, cover=a.cover, starts=ss)
        if a.save_cal_meta and fs.details is not None:
            json.dump(cs, open(f"{stem}_{k:03d}_cal.json", "w"))
            oc_c = np.rint(res[:, 1]).astype(np.int8)
            won_c = (oc_c == 1) | (oc_c == 5)
            hp_c = np.where(won_c, np.rint(res[:, 6]).astype(np.int32), 0)
            np.savez_compressed(
                f"{stem}_{k:03d}_cal_meta.npz",
                idx=np.arange(len(cs), dtype=np.int32), oc=oc_c, hp_end=hp_c, seed=jd, details=fs.details.astype(np.float32),
            )
        rate = len(cs) / max(dt, 1e-6)
        eta = (len(jobs) - (k + 1) * a.chunk) / max(rate, 1e-9) / 60
        print(f"chunk {k + 1}/{n_chunks}: {len(cs)} fights in {dt:.0f}s ({rate:.1f}/s) win={np.mean(res[:, 1] == 1):.3f} decs={len(D['fight'])} ETA={eta:.0f}m", flush=True)
    print(f"collect done in {(time.time() - t_all) / 60:.1f}m -> {stem}_NNN.npz", flush=True)


class ExItDataset:
    def __init__(self, paths: list[str]):
        self.parts = []
        self.bad: set[tuple[int, int]] = set()
        for p in paths:
            z = np.load(p)
            scen = json.loads(str(z["scenarios"]))
            q = z["d_q"].astype(np.float64)
            ok = np.isfinite(q)
            lo = np.nanmin(np.where(ok, q, np.nan), 1, keepdims=True)
            hi = np.nanmax(np.where(ok, q, np.nan), 1, keepdims=True)
            qn = np.where(ok, (q - lo) / np.maximum(hi - lo, 1e-6), np.nan)
            qn = np.where(ok, qn - np.nanmean(qn, 1, keepdims=True), 0.0).astype(np.float32)
            gap = np.where(np.isfinite(hi - lo), hi - lo, 0.0).reshape(-1)
            qw = np.clip(gap / 0.15, 0.25, 2.0).astype(np.float32)
            order = np.argsort(z["d_fight"], kind="stable")
            starts = json.loads(str(z["starts"])) if "starts" in z.files else None
            death = np.array([sc["encounter"] in DEATH_ENCOUNTERS for sc in scen], bool)
            part = dict(
                scen=scen, starts=starts, death=death,
                f_scen=z["f_scen"], f_seed=z["f_seed"], f_cls=z["f_cls"], f_off=z["f_off"],
                acts=z["acts"].astype(np.int32),
                d_fight=z["d_fight"][order], d_step=z["d_step"][order], d_opts=z["d_opts"][order],
                qn=qn[order], qw=qw[order],
            )
            part["d_lo"] = np.searchsorted(part["d_fight"], np.arange(len(z["f_cls"]) + 1))
            self.parts.append(part)
        m = max(p["d_opts"].shape[1] for p in self.parts)
        for p in self.parts:
            k = m - p["d_opts"].shape[1]
            if k:
                p["d_opts"] = np.pad(p["d_opts"], ((0, 0), (0, k)), constant_values=-1)
                p["qn"] = np.pad(p["qn"], ((0, 0), (0, k)))
        self.index = [(pi, f) for pi, p in enumerate(self.parts) for f in range(len(p["f_cls"]))]

    def __len__(self) -> int:
        return len(self.index)

    def _replay(self, p: dict, fs: list[int]):
        uniq, inv = np.unique(p["f_scen"][fs], return_inverse=True)
        acts, off, steps, soff, sel = [], [0], [], [0], []
        for f in fs:
            acts.append(p["acts"][p["f_off"][f]:p["f_off"][f + 1]])
            off.append(off[-1] + len(acts[-1]))
            lo, hi = p["d_lo"][f], p["d_lo"][f + 1]
            steps.append(p["d_step"][lo:hi])
            soff.append(soff[-1] + hi - lo)
            sel.append(np.arange(lo, hi))
        st = None
        if p["starts"] is not None:
            seed = dict(zip(p["f_scen"][fs].tolist(), p["f_seed"][fs].tolist()))
            st = [None if p["starts"][u] is None else sts2.Sim.from_state(json.dumps(p["scen"][u]), int(seed[int(u)]), json.dumps(p["starts"][u])) for u in uniq]
        o, m = sts2.replay_rows([p["scen"][u] for u in uniq], inv, p["f_seed"][fs], np.concatenate(acts), off, np.concatenate(steps), soff, st)
        return o, m, np.concatenate(sel), soff

    def rows(self, fights: list[tuple[int, int]]):
        out = [[] for _ in range(8)]
        by: dict[int, list[int]] = {}
        for pi, f in fights:
            by.setdefault(pi, []).append(f)
        for pi, fs in by.items():
            p = self.parts[pi]
            fs = [f for f in fs if p["d_lo"][f] < p["d_lo"][f + 1] and (pi, f) not in self.bad]
            if not fs:
                continue
            try:
                o, m, sel, soff = self._replay(p, fs)
            except ValueError:
                continue
            out[0].append(o)
            out[1].append(m)
            out[2].append(p["d_opts"][sel])
            out[3].append(np.repeat(p["f_cls"][fs], np.diff(soff)))
            out[4].append(p["qn"][sel])
            last = np.zeros(len(sel), bool)
            last[np.asarray(soff[1:]) - 1] = True
            out[5].append(last)
            out[6].append(np.repeat(p["death"][p["f_scen"][fs]], np.diff(soff)))
            out[7].append(p["qw"][sel])
        return [np.concatenate(x) for x in out] if out[0] else []


def td_backup(T: np.ndarray, P: np.ndarray, last: np.ndarray, lam) -> np.ndarray:
    n = len(T)
    lam = np.broadcast_to(np.asarray(lam, np.float64), (n,))[:, None]
    ends = np.flatnonzero(np.r_[last[:-1], True]) if n else np.zeros(0, np.int64)
    d = ends[np.searchsorted(ends, np.arange(n))] - np.arange(n)
    order = np.argsort(d, kind="stable")
    cut = np.searchsorted(d[order], np.arange(1, int(d.max(initial=0)) + 2))
    for k in range(len(cut) - 1):
        i = order[cut[k]:cut[k + 1]]
        T[i] = (1 - lam[i]) * P[i + 1] + lam[i] * T[i + 1]
    return T.astype(np.float32)


def _row_meta(obs_np: np.ndarray):
    e_off, e_stride, e_max, dec_col = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"], SEC["decision"][0]
    pile_offs = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))
    occ = obs_np[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5
    e_r = np.where(occ.any(1), e_max - np.argmax(occ[:, ::-1], axis=1), 1).astype(np.int32)
    l_r = np.ones(len(obs_np), np.int32)
    for po in pile_offs:
        l_r = np.maximum(l_r, (obs_np[:, po:po + 128:2] > 0).sum(1).astype(np.int32))
    return e_r, l_r, obs_np[:, dec_col] > 0.5


def _shp_from_meta(e_r: np.ndarray, l_r: np.ndarray, dec_r: np.ndarray) -> dict:
    E = int(e_r.max())
    L = min(64, max(1, int(l_r.max())))
    d_rows = np.flatnonzero(dec_r)
    if len(d_rows) == 0:
        return dict(E=E, L=L, has_dec=False)
    return dict(E=E, L=L, rows=torch.from_numpy(d_rows).to(DEV, non_blocking=True))


def train(a) -> None:
    configure_cuda()
    torch.manual_seed(a.seed)
    rng = np.random.default_rng(a.seed)
    net = load_combat(a.init, DEV).train()
    prior = load_combat(a.init, DEV).eval()
    init_args = torch.load(a.init, map_location="cpu", weights_only=False).get("args", {})
    use_amp = bool(a.amp and DEV.type == "cuda")

    t0 = time.time()
    data = ExItDataset(a.data)
    perm = rng.permutation(len(data))
    n_hold = max(1, int(len(data) * a.holdout))
    hold = [data.index[i] for i in perm[:n_hold]]
    tr = [data.index[i] for i in perm[n_hold:]]

    @torch.no_grad()
    def _cache(fights: list[tuple[int, int]], use_td: bool) -> dict:
        obs_l, mask_l, tp_l, tv_l, qw_l, e_l, l_l, dec_l = ([] for _ in range(8))
        for c0 in range(0, len(fights), a.chunk):
            r = data.rows(fights[c0:c0 + a.chunk])
            if not r:
                continue
            o_c, m_c, op_c, cl_c, qn_c, last_c, death_c, qw_c = r
            e_r, l_r, dec_r = _row_meta(o_c)
            n_c = len(o_c)
            tp_c = np.empty((n_c, m_c.shape[1]), np.float16)
            p_out_c = np.empty((n_c, H.NC), np.float32) if use_td else None
            for b0 in range(0, n_c, a.mb):
                b1 = min(b0 + a.mb, n_c)
                shp = _shp_from_meta(e_r[b0:b1], l_r[b0:b1], dec_r[b0:b1])
                ob = torch.from_numpy(o_c[b0:b1]).to(DEV, non_blocking=True)
                mk = torch.from_numpy(m_c[b0:b1]).to(DEV, non_blocking=True)
                op = torch.from_numpy(op_c[b0:b1].astype(np.int64)).to(DEV, non_blocking=True)
                sh = a.c * torch.from_numpy(qn_c[b0:b1]).to(DEV, non_blocking=True)
                with amp_ctx(use_amp, DEV):
                    if use_td:
                        pl0, _, ol0 = prior(ob, mk, outcome=True, **shp)[:3]
                    else:
                        pl0, ol0 = prior(ob, mk, value=False, **shp)[0], None
                pl0 = pl0.float()
                shift = torch.zeros_like(pl0).scatter_add_(1, op.clamp(min=0), torch.where(op >= 0, sh, 0.0))
                tp_c[b0:b1] = torch.softmax(pl0 + shift, 1).cpu().numpy().astype(np.float16)
                if use_td and ol0 is not None:
                    p_out_c[b0:b1] = torch.softmax(ol0.float(), 1).cpu().numpy()
            tv_raw = H.hl_gauss_bins(torch.from_numpy(cl_c.astype(np.int64)), a.sigma).numpy()
            tv_c = (td_backup(tv_raw, p_out_c, last_c, np.where(death_c, a.lam_death, a.lam)) if use_td else tv_raw).astype(np.float16)
            obs_l.append(o_c); mask_l.append(m_c); tp_l.append(tp_c); tv_l.append(tv_c); qw_l.append(qw_c)
            e_l.append(e_r); l_l.append(l_r); dec_l.append(dec_r)
        o_all = np.concatenate(obs_l)
        m_all = np.concatenate(mask_l)
        tp_all = np.concatenate(tp_l)
        tv_all = np.concatenate(tv_l)
        qw_all = np.concatenate(qw_l)
        on_gpu = DEV.type == "cuda" and o_all.nbytes <= 6 * (1 << 30)
        return dict(
            on_gpu=on_gpu,
            obs=torch.from_numpy(o_all).to(DEV) if on_gpu else o_all,
            mask=torch.from_numpy(m_all).to(DEV) if on_gpu else m_all,
            tp=torch.from_numpy(tp_all).to(DEV) if on_gpu else tp_all,
            tv=torch.from_numpy(tv_all).to(DEV) if on_gpu else tv_all,
            qw=torch.from_numpy(qw_all).to(DEV) if on_gpu else qw_all,
            e=np.concatenate(e_l), l=np.concatenate(l_l), dec=np.concatenate(dec_l),
        )

    tr_c = _cache(tr, use_td=(a.value_target == "td"))
    ho_c = _cache(hold, use_td=False)
    del prior
    if DEV.type == "cuda":
        torch.cuda.empty_cache()

    opt = torch.optim.AdamW(net.parameters(), lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))
    print(f"cached {len(tr_c['obs']):,} train / {len(ho_c['obs']):,} holdout rows in {time.time() - t0:.1f}s", flush=True)

    use_compile = bool(getattr(a, "compile", True) and DEV.type == "cuda")
    comp_fns: dict[tuple[int, int, bool], object] = {}

    def _net_fwd(ob, mk, E_b: int, L_b: int, has_dec: bool, allow_compile: bool):
        if not (use_compile and allow_compile and ob.shape[0] == a.mb):
            return net(ob, mk, outcome=True, E=E_b, L=L_b, has_dec=has_dec)[:3]
        key = (E_b, L_b, has_dec)
        fn = comp_fns.get(key)
        if fn is None:
            fn = torch.compile(lambda o, m, _e=E_b, _l=L_b, _hd=has_dec: net(o, m, outcome=True, E=_e, L=_l, has_dec=_hd)[:3], dynamic=False)
            comp_fns[key] = fn
        return fn(ob, mk)

    def _mb_loss(cd: dict, ib, use_qw: bool):
        E_b = 8 if int(cd["e"][ib].max()) > 4 else 4
        L_b = 64 if int(cd["l"][ib].max()) > 32 else 32
        has_dec = bool(cd["dec"][ib].any())
        if cd["on_gpu"]:
            ibt = ib if isinstance(ib, slice) else torch.from_numpy(ib).to(DEV, non_blocking=True)
            ob, mk, tp, tv = cd["obs"][ibt], cd["mask"][ibt], cd["tp"][ibt].float(), cd["tv"][ibt].float()
            qw = cd["qw"][ibt] if (use_qw and a.qgap_weight) else None
        else:
            ob = torch.from_numpy(cd["obs"][ib]).to(DEV, non_blocking=True)
            mk = torch.from_numpy(cd["mask"][ib]).to(DEV, non_blocking=True)
            tp = torch.from_numpy(cd["tp"][ib]).to(DEV, non_blocking=True).float()
            tv = torch.from_numpy(cd["tv"][ib]).to(DEV, non_blocking=True).float()
            qw = torch.from_numpy(cd["qw"][ib]).to(DEV, non_blocking=True) if (use_qw and a.qgap_weight) else None
        with amp_ctx(use_amp, DEV):
            lg, _, ol = _net_fwd(ob, mk, E_b, L_b, has_dec, allow_compile=use_qw)
        pl_row = -(tp * F.log_softmax(lg.float(), 1).clamp(min=-30)).sum(1)
        pl = (pl_row * qw).sum() / qw.sum().clamp(min=1e-6) if qw is not None else pl_row.mean()
        vl = -(tv * F.log_softmax(ol.float(), 1)).sum(1).mean()
        return pl, vl

    @torch.no_grad()
    def _eval_ho():
        net.eval()
        tot = torch.zeros(2, device=DEV, dtype=torch.float64)
        n_ho = len(ho_c["obs"])
        for b0 in range(0, n_ho, a.mb):
            ib = slice(b0, min(b0 + a.mb, n_ho))
            pl, vl = _mb_loss(ho_c, ib, use_qw=False)
            bs = min(b0 + a.mb, n_ho) - b0
            tot[0] += pl * bs
            tot[1] += vl * bs
        net.train()
        r = (tot / max(n_ho, 1)).cpu().numpy()
        return float(r[0]), float(r[1])

    print("holdout before: pol=%.4f val=%.4f" % _eval_ho(), flush=True)
    n_tr = len(tr_c["obs"])
    total_steps = a.epochs * ((n_tr + a.mb - 1) // a.mb)
    step = 0
    for ep in range(a.epochs):
        t_ep = time.time()
        sh = rng.permutation(n_tr)
        acc = torch.zeros(2, device=DEV, dtype=torch.float64)
        nb = 0
        for b0 in range(0, n_tr, a.mb):
            lr = cosine_lr(step, total_steps, a.lr, a.lr_floor)
            for g in opt.param_groups:
                g["lr"] = lr
            pl, vl = _mb_loss(tr_c, sh[b0:b0 + a.mb], use_qw=True)
            loss = a.pol * pl + vl
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            acc[0] += pl.detach()
            acc[1] += vl.detach()
            nb += 1
            step += 1
        st = (acc / max(nb, 1)).cpu().numpy()
        ho_p, ho_v = _eval_ho()
        print(f"ep {ep + 1}/{a.epochs} pol={st[0]:.4f} val={st[1]:.4f} | ho={ho_p:.4f}/{ho_v:.4f} lr={lr:.2e} ({time.time() - t_ep:.1f}s)", flush=True)
        save_ckpt(a.out, net, args=init_args, extra={"exit": vars(a) | {"epoch": ep}})
    print(f"saved -> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--ckpt", required=True)
    c.add_argument("--roll-ckpt", default=None)
    c.add_argument("--fights", nargs="+", required=True)
    c.add_argument("--starts", default=None)
    c.add_argument("--out", required=True)
    c.add_argument("--M", type=int, default=3)
    c.add_argument("--K", type=int, default=8)
    c.add_argument("--attempts", type=int, default=2)
    c.add_argument("--cover", action="store_true")
    c.add_argument("--exact-turn", action="store_true")
    c.add_argument("--futures", type=int, default=0)
    c.add_argument("--roots", type=int, default=2048)
    c.add_argument("--seed", type=int, default=101)
    c.add_argument("--chunk", type=int, default=2048)
    c.add_argument("--chunks-per-process", type=int, default=3)
    c.add_argument("--max-minutes", type=float, default=120)
    c.add_argument("--chunk-timeout", type=float, default=5.0)
    c.add_argument("--first-timeout", type=float, default=30.0)
    c.add_argument("--skip-stuck", action="store_true")
    c.add_argument("--save-cal-meta", action="store_true")
    c.add_argument("--conf-skip", type=float, default=1.0)
    c.add_argument("--sh", action="store_true")
    c.add_argument("--leaf-turns", type=int, default=2)
    c.add_argument("--force-potions", action=argparse.BooleanOptionalAction, default=True)

    t = sub.add_parser("train")
    t.add_argument("--init", required=True)
    t.add_argument("--data", nargs="+", required=True)
    t.add_argument("--out", required=True)
    t.add_argument("--epochs", type=int, default=4)
    t.add_argument("--chunk", type=int, default=2048)
    t.add_argument("--mb", type=int, default=2048)
    t.add_argument("--lr", type=float, default=1e-4)
    t.add_argument("--lr-floor", type=float, default=0.1)
    t.add_argument("--sigma", type=float, default=0.75)
    t.add_argument("--pol", type=float, default=1.0)
    t.add_argument("--c", type=float, default=2.0)
    t.add_argument("--value-target", choices=["realized", "td"], default="td")
    t.add_argument("--lam", type=float, default=0.8)
    t.add_argument("--lam-death", type=float, default=None)
    t.add_argument("--holdout", type=float, default=0.05)
    t.add_argument("--seed", type=int, default=0)
    t.add_argument("--amp", action="store_true")
    t.add_argument("--compile", action=argparse.BooleanOptionalAction, default=True)
    t.add_argument("--qgap-weight", action=argparse.BooleanOptionalAction, default=True)

    a = ap.parse_args()
    if a.cmd == "train" and a.lam_death is None:
        a.lam_death = a.lam
    collect(a) if a.cmd == "collect" else train(a)


if __name__ == "__main__":
    main()
