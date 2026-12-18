#!/usr/bin/env python3
import argparse, concurrent.futures, json, os, sys, time

import numpy as np
import torch
import torch.nn.functional as F

_RL_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_RL_DIR))
sys.path.insert(0, _RL_DIR)
import sts2  # noqa: E402
import heads as H  # noqa: E402

# an enemy's death here does not end it (revive, death blow, spawns, partner rage): TD targets bootstrap from a prior blind to that before v4
DEATH_ENCOUNTERS = frozenset({"TEST_SUBJECT_BOSS", "WATERFALL_GIANT_BOSS", "AXEBOTS_NORMAL", "PHROG_PARASITE_ELITE", "GREMLIN_MERC_NORMAL", "DECIMILLIPEDE_ELITE",
                              "KAISER_CRAB_BOSS", "FOGMOG_NORMAL", "THE_OBSCURA_NORMAL"})


def root(sc, seed, start):
    """a fight root at a recorded state, rebuilt the same way at collection and at every replay: a bench recipe (tools/leaf_bench.py `build_state` ops from its `seed`: monster vars
    and moves a sync cannot set) or a sync state (`Sim.from_state`); then the hidden piles and RNG are resampled from the fight's seed (the
    human's draw order and RNG future stay hidden)"""
    if "build" in start:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
        from leaf_bench import build_state
        s = build_state(dict(scenario=sc, seed=start["seed"], ops=start["build"]))
        assert s.determinize(int(seed)), "a root mid-card cannot be resampled"
        return s
    return sts2.Sim.from_state(json.dumps(sc), int(seed), json.dumps(start))


def _save(path, scen, F_, D, cover=False, starts=None):
    extra = {"cover": np.array(1)} if cover else {}
    if starts is not None and any(s is not None for s in starts):
        extra["starts"] = np.array(json.dumps(starts))
    np.savez_compressed(path, scenarios=np.array(json.dumps(scen)), f_scen=np.array(F_["scen"], np.int32), f_seed=np.array(F_["seed"], np.uint64),
                        f_cls=np.array(F_["cls"], np.int16), f_off=np.array(F_["off"], np.int64), acts=np.array(F_["acts"], np.int16),
                        d_fight=np.array(D["fight"], np.int32), d_step=np.array(D["step"], np.int32), d_opts=np.array(D["opts"], np.int16), d_q=np.array(D["q"], np.float32),
                        **extra)


def collect(a):
    import threading
    from fastsearch import FastSearch
    from model import load
    scen = [s for f in a.fights for s in json.load(open(f))]
    starts = json.load(open(a.starts)) if a.starts else [None] * len(scen)
    assert len(starts) == len(scen), f"--starts lists {len(starts)} states for {len(scen)} scenarios"
    if a.pred_ckpt and a.win_band is not None:
        from macro.sim import PredictorBackend
        lo, hi = float(a.win_band[0]), float(a.win_band[1])
        pnet = load(a.pred_ckpt)
        pb = PredictorBackend(pnet, shuffles=1)
        P_pre, _, _, _ = pb.predict_raw(scen, fixed_seed=a.seed, shuffles_override=1)
        pw = 1.0 - P_pre[:, 0]
        keep = [i for i in range(len(scen)) if lo <= float(pw[i]) <= hi]
        print(f"win-band [{lo:.2f}, {hi:.2f}] filter: kept {len(keep)}/{len(scen)} scenarios (mean pred_win {float(pw[keep].mean()) if keep else 0.0:.3f})", flush=True)
        scen = [scen[i] for i in keep]
        starts = [starts[i] for i in keep]
        del pb, pnet
    roll_net = load(a.roll_ckpt) if a.roll_ckpt else None
    fs = FastSearch(load(a.ckpt), roll_net=roll_net, M=a.M, K=a.K, record=True, roots=a.roots, amp=True,
                    cover=a.cover, futures=a.futures, exact_turn=a.exact_turn, conf_skip=a.conf_skip, sh=a.sh)
    W = fs.M
    fs.warm()
    jobs = [(i, att) for att in range(a.attempts) for i in range(len(scen))]
    stem = a.out[:-4] if a.out.endswith(".npz") else a.out
    os.makedirs(os.path.dirname(os.path.abspath(stem)), exist_ok=True)
    t_all, times, state = time.time(), [], {"start": None, "chunk": None}

    def watchdog():
        while True:
            time.sleep(10)
            st = state["start"]
            if st is None or len(times) < 2:
                limit = a.first_timeout * 60
            else:
                limit = a.chunk_timeout * float(np.median(times))
            if st is not None and time.time() - st > limit:
                bad = stem + f"_stuck_{state['chunk']:03d}.json"
                json.dump(state["scen"], open(bad, "w"))
                print(f"WATCHDOG: chunk {state['chunk']} ran {time.time() - st:.0f}s > limit {limit:.0f}s; its scenarios -> {bad}; exiting", flush=True)
                os._exit(2)
    threading.Thread(target=watchdog, daemon=True).start()
    n_chunks = (len(jobs) + a.chunk - 1) // a.chunk
    ran = 0
    for k in range(n_chunks):
        if os.path.exists(f"{stem}_{k:03d}.npz") or (a.skip_stuck and os.path.exists(f"{stem}_stuck_{k:03d}.json")):
            continue
        if ran >= a.chunks_per_process:
            print(f"{n_chunks - k} chunks left: exiting for a fresh process (exit code 3)", flush=True)
            sys.exit(3)
        ran += 1
        if time.time() - t_all > a.max_minutes * 60:
            print(f"deadline: {a.max_minutes} min reached after {k} of {n_chunks} chunks; stopping (parts saved so far are complete)", flush=True)
            break
        part = jobs[k * a.chunk:(k + 1) * a.chunk]
        cs = [scen[i] for i, _ in part]
        ss = [starts[i] for i, _ in part]
        js = np.arange(len(cs), dtype=np.uint32)
        jd = np.array([np.uint64(a.seed) * np.uint64(1_000_003) + np.uint64(att * len(scen) + i) for i, att in part], dtype=np.uint64)
        state.update(start=time.time(), chunk=k, scen=cs)
        # one scenario per job: a recorded-state root is rebuilt from its job's seed (replay_rows rebuilds it the same way)
        roots = [None if st is None else root(sc, sd, st) for sc, st, sd in zip(cs, ss, jd)]
        res = fs.run(cs, js, jd, starts=roots if any(r is not None for r in roots) else None)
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
                F_["scen"].append(int(js[j])); F_["seed"].append(int(jd[j])); F_["cls"].append(int(H.end_class(oc == 1, hp_end)))
                F_["acts"].extend(int(x) for x in acts); F_["off"].append(len(F_["acts"]))
                for t in np.nonzero(searched)[0]:
                    ok = legal[t, :W].astype(bool) & np.isfinite(q[t, :W])
                    if ok.sum() < 2:
                        continue
                    D["fight"].append(f); D["step"].append(int(t))
                    D["opts"].append(np.where(ok, opts[t, :W], -1).astype(np.int16)); D["q"].append(np.where(ok, q[t, :W], np.nan).astype(np.float32))
        eng = None
        fs._runs = []
        _save(f"{stem}_{k:03d}.npz", cs, F_, D, cover=a.cover, starts=ss)
        if a.save_cal_meta and fs.details is not None:
            cal_json = f"{stem}_{k:03d}_cal.json"
            cal_meta = f"{stem}_{k:03d}_cal_meta.npz"
            json.dump(cs, open(cal_json, "w"))
            oc_c = np.rint(res[:, 1]).astype(np.int8)
            won_c = (oc_c == 1) | (oc_c == 5)
            hp_c = np.where(won_c, np.rint(res[:, 6]).astype(np.int32), 0)
            np.savez_compressed(
                cal_meta,
                idx=np.arange(len(cs), dtype=np.int32),
                oc=oc_c, hp_end=hp_c, seed=jd, details=fs.details.astype(np.float32),
            )
        lens = res[:, 4]
        top = np.argsort(-lens)[:3]
        rate = len(cs) / dt
        eta = (len(jobs) - (k + 1) * a.chunk) / max(rate, 1e-9) / 60
        print(f"chunk {k + 1}/{n_chunks}: {len(cs)} fights in {dt:.0f}s ({rate:.1f}/s), win {np.mean(res[:, 1] == 1):.3f}, {len(D['fight'])} decisions; "
              f"length mean {lens.mean():.0f} max {lens.max():.0f} ({', '.join(cs[i]['encounter'] for i in top)}); outcomes {dict(zip(*np.unique(res[:, 1], return_counts=True)))}; "
              f"ETA {eta:.0f} min", flush=True)
    print(f"done in {(time.time() - t_all) / 60:.1f} min -> {stem}_NNN.npz", flush=True)


class Data:
    def __init__(self, paths):
        self.parts = []
        self.bad = set()
        self.roots = {}
        for p in paths:
            z = np.load(p)
            scen = json.loads(str(z["scenarios"]))
            q = z["d_q"].astype(np.float64)
            ok = np.isfinite(q)
            lo, hi = np.nanmin(np.where(ok, q, np.nan), 1, keepdims=True), np.nanmax(np.where(ok, q, np.nan), 1, keepdims=True)
            qn = np.where(ok, (q - lo) / np.maximum(hi - lo, 1e-6), np.nan)
            qn = np.where(ok, qn - np.nanmean(qn, 1, keepdims=True), 0.0).astype(np.float32)
            gap = np.where(np.isfinite(hi - lo), hi - lo, 0.0).reshape(-1)
            qw = np.clip(gap / 0.15, 0.25, 2.0).astype(np.float32)
            order = np.argsort(z["d_fight"], kind="stable")
            starts = json.loads(str(z["starts"])) if "starts" in z.files else None
            death = np.array([sc["encounter"] in DEATH_ENCOUNTERS for sc in scen], bool)
            self.parts.append(dict(scen=scen, starts=starts, death=death, f_scen=z["f_scen"], f_seed=z["f_seed"], f_cls=z["f_cls"], f_off=z["f_off"], acts=z["acts"].astype(np.int32),
                                   d_fight=z["d_fight"][order], d_step=z["d_step"][order], d_opts=z["d_opts"][order], qn=qn[order], qw=qw[order]))
            self.parts[-1]["d_lo"] = np.searchsorted(self.parts[-1]["d_fight"], np.arange(len(z["f_cls"]) + 1))
        m = max(p["d_opts"].shape[1] for p in self.parts)
        for p in self.parts:
            k = m - p["d_opts"].shape[1]
            if k:
                p["d_opts"] = np.pad(p["d_opts"], ((0, 0), (0, k)), constant_values=-1)
                p["qn"] = np.pad(p["qn"], ((0, 0), (0, k)))
        cat = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "catalog.json")))
        mp = {c["id"] for pool in cat["cards"].values() for c in pool if c.get("multiplayer_only")}
        has_mp = lambda sc: any((c if isinstance(c, str) else c["id"]) in mp for c in sc["deck"])  # noqa: E731
        self.index = [(pi, f) for pi, p in enumerate(self.parts) for bad in [[has_mp(sc) for sc in p["scen"]]]
                      for f in range(len(p["f_cls"])) if not bad[p["f_scen"][f]]]

    def __len__(self):
        return len(self.index)

    def _replay(self, p, fs):
        uniq, inv = np.unique(p["f_scen"][fs], return_inverse=True)
        acts, off, steps, soff, sel = [], [0], [], [0], []
        for f in fs:
            acts.append(p["acts"][p["f_off"][f]:p["f_off"][f + 1]]); off.append(off[-1] + len(acts[-1]))
            lo, hi = p["d_lo"][f], p["d_lo"][f + 1]
            steps.append(p["d_step"][lo:hi]); soff.append(soff[-1] + hi - lo); sel.append(np.arange(lo, hi))
        st = None
        if p["starts"] is not None:
            # one fight per scenario in a part with roots (collect: one scenario entry per job)
            seed = dict(zip(p["f_scen"][fs].tolist(), p["f_seed"][fs].tolist()))
            st = [None if p["starts"][u] is None else self.root(p, int(u), seed[int(u)]) for u in uniq]
        o, m = sts2.replay_rows([p["scen"][u] for u in uniq], inv, p["f_seed"][fs], np.concatenate(acts), off, np.concatenate(steps), soff, st)
        return o, m, np.concatenate(sel), soff

    def root(self, p, u, seed):
        k = (id(p), u)
        if k not in self.roots:
            self.roots[k] = root(p["scen"][u], seed, p["starts"][u])
        return self.roots[k]

    def _replayable(self, pi, p, fs):
        good, stack = [], [list(fs)]
        while stack:
            g = stack.pop()
            try:
                self._replay(p, g)
                good += g
            except ValueError:
                if len(g) == 1:
                    self.bad.add((pi, g[0]))
                    print(f"  WARNING: dropped a fight that no longer replays: part {pi} fight {g[0]} ({len(self.bad)} so far); regenerate the data", flush=True)
                else:
                    stack += [g[:len(g) // 2], g[len(g) // 2:]]
        return sorted(good)

    def rows(self, fights):
        """[obs, mask, options, end class, normalised q, last row of its fight, death-effect fight, q-gap weight]"""
        out = [[], [], [], [], [], [], [], []]
        by = {}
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
                fs = self._replayable(pi, p, fs)
                if not fs:
                    continue
                o, m, sel, soff = self._replay(p, fs)
            out[0].append(o); out[1].append(m); out[2].append(p["d_opts"][sel])
            out[3].append(np.repeat(p["f_cls"][fs], np.diff(soff)))
            out[4].append(p["qn"][sel])
            last = np.zeros(len(sel), bool)
            last[np.asarray(soff[1:]) - 1] = True
            out[5].append(last)
            out[6].append(np.repeat(p["death"][p["f_scen"][fs]], np.diff(soff)))
            out[7].append(p["qw"][sel])
        return [np.concatenate(x) for x in out] if out[0] else []


def hl_gauss(cls, sigma):
    t = torch.zeros(len(cls), H.NC, device=cls.device)
    win = cls > 0
    t[~win, 0] = 1.0
    if win.any():
        b = torch.arange(1, H.NC, device=cls.device, dtype=torch.float32)
        g = torch.exp(-0.5 * ((b.unsqueeze(0) - cls[win].float().unsqueeze(1)) / sigma) ** 2)
        t[win, 1:] = g / g.sum(1, keepdim=True)
    return t


def td_backup(T, P, last, lam):
    """T[i] = (1 - lam) P[i+1] + lam T[i+1] backwards within each fight (rows contiguous, `last` closes a fight), one row-distance at a time;
    lam a scalar or one per row."""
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


def train(a):
    from model import DEV, load
    torch.manual_seed(a.seed)
    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    rng = np.random.default_rng(a.seed)
    net = load(a.init).train()
    assert net.heads, "an outcome-head network is needed"
    C, SEC = net.C, net.SEC
    e_off, e_stride, e_max, dec_col = SEC["enemies"][0], C["ENEMY_F"], C["OBS_MAX_ENEMIES"], SEC["decision"][0]
    pile_offs = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))

    def _row_meta(obs_np):
        occ = obs_np[:, e_off:e_off + e_max * e_stride:e_stride] > 0.5
        e_r = np.where(occ.any(1), e_max - np.argmax(occ[:, ::-1], axis=1), 1).astype(np.int32)
        l_r = np.ones(len(obs_np), np.int32)
        for po in pile_offs:
            l_r = np.maximum(l_r, (obs_np[:, po:po + 128:2] > 0).sum(1).astype(np.int32))
        dec_r = obs_np[:, dec_col] > 0.5
        return e_r, l_r, dec_r

    def _shp_from_meta(e_r, l_r, dec_r):
        E = int(e_r.max())
        L = min(64, max(1, int(l_r.max())))
        d_rows = np.flatnonzero(dec_r)
        if len(d_rows) == 0:
            return dict(E=E, L=L, has_dec=False)
        return dict(E=E, L=L, rows=torch.from_numpy(d_rows).to(DEV, non_blocking=True))

    t_cache0 = time.time()
    data = Data(a.data)
    idx = np.array(data.index, dtype=object)
    perm = rng.permutation(len(idx))
    n_hold = max(1, int(len(idx) * a.holdout))
    hold, tr = [tuple(x) for x in idx[perm[:n_hold]]], [tuple(x) for x in idx[perm[n_hold:]]]
    prior = load(a.init).eval()
    amp = getattr(a, "amp", False) and DEV.type == "cuda"

    @torch.no_grad()
    def _build_cached(fights, use_td: bool):
        """Replay Rust fights ONCE and precompute anchored policy + TD(lambda) targets in 1 fused `prior` pass."""
        obs_l, mask_l, tp_l, tv_l, qw_l, e_l, l_l, dec_l = [], [], [], [], [], [], [], []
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
                with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
                    if use_td:
                        pl0, _, ol0 = prior(ob, mk, outcome=True, **shp)[:3]
                    else:
                        pl0 = prior(ob, mk, value=False, **shp)[0]
                        ol0 = None
                pl0 = pl0.float()
                shift = torch.zeros_like(pl0).scatter_add_(1, op.clamp(min=0), torch.where(op >= 0, sh, 0.0))
                tp_c[b0:b1] = torch.softmax(pl0 + shift, 1).cpu().numpy().astype(np.float16)
                if use_td and ol0 is not None:
                    p_out_c[b0:b1] = torch.softmax(ol0.float(), 1).cpu().numpy()
            tv_raw = hl_gauss(torch.from_numpy(cl_c.astype(np.int64)), a.sigma).numpy()
            if use_td:
                tv_c = td_backup(tv_raw, p_out_c, last_c, np.where(death_c, a.lam_death, a.lam)).astype(np.float16)
            else:
                tv_c = tv_raw.astype(np.float16)
            obs_l.append(o_c); mask_l.append(m_c); tp_l.append(tp_c); tv_l.append(tv_c); qw_l.append(qw_c)
            e_l.append(e_r); l_l.append(l_r); dec_l.append(dec_r)
        o_all = np.concatenate(obs_l, axis=0)
        m_all = np.concatenate(mask_l, axis=0)
        tp_all = np.concatenate(tp_l, axis=0)
        tv_all = np.concatenate(tv_l, axis=0)
        qw_all = np.concatenate(qw_l, axis=0)
        on_gpu = (DEV.type == "cuda" and o_all.nbytes <= 6 * (1 << 30))
        return dict(
            on_gpu=on_gpu,
            obs=torch.from_numpy(o_all).to(DEV) if on_gpu else o_all,
            mask=torch.from_numpy(m_all).to(DEV) if on_gpu else m_all,
            tp=torch.from_numpy(tp_all).to(DEV) if on_gpu else tp_all,
            tv=torch.from_numpy(tv_all).to(DEV) if on_gpu else tv_all,
            qw=torch.from_numpy(qw_all).to(DEV) if on_gpu else qw_all,
            e=np.concatenate(e_l, axis=0), l=np.concatenate(l_l, axis=0), dec=np.concatenate(dec_l, axis=0),
        )

    tr_c = _build_cached(tr, use_td=(a.value_target == "td"))
    ho_c = _build_cached(hold, use_td=False)
    del prior
    if DEV.type == "cuda":
        torch.cuda.empty_cache()

    ps = [q for q in net.parameters() if q.requires_grad]
    zero = [q for q in ps if not q.detach().any()]
    groups = [dict(params=[q for q in ps if all(q is not z for z in zero)], mult=1.0)] + ([dict(params=zero, mult=a.lr_new)] if zero else [])
    opt = torch.optim.AdamW(groups, lr=a.lr, weight_decay=1e-4, fused=(DEV.type == "cuda"))
    print(f"{len(data)} fights ({len(tr)} train={len(tr_c['obs']):,} rows, {len(hold)} holdout={len(ho_c['obs']):,} rows) cached in {time.time() - t_cache0:.1f}s, init {a.init}, policy anchored (c={a.c:g}, q-gap weighted)", flush=True)

    init_args = torch.load(a.init, map_location="cpu", weights_only=False).get("args", {})

    def _mb_loss(c_dict, ib, use_qw: bool):
        shp = _shp_from_meta(c_dict["e"][ib], c_dict["l"][ib], c_dict["dec"][ib])
        if c_dict["on_gpu"]:
            ibt = ib if isinstance(ib, slice) else torch.from_numpy(ib).to(DEV, non_blocking=True)
            ob = c_dict["obs"][ibt]
            mk = c_dict["mask"][ibt]
            tp = c_dict["tp"][ibt].float()
            tv = c_dict["tv"][ibt].float()
            qw = c_dict["qw"][ibt] if (use_qw and a.qgap_weight) else None
        else:
            ob = torch.from_numpy(c_dict["obs"][ib]).to(DEV, non_blocking=True)
            mk = torch.from_numpy(c_dict["mask"][ib]).to(DEV, non_blocking=True)
            tp = torch.from_numpy(c_dict["tp"][ib]).to(DEV, non_blocking=True).float()
            tv = torch.from_numpy(c_dict["tv"][ib]).to(DEV, non_blocking=True).float()
            qw = torch.from_numpy(c_dict["qw"][ib]).to(DEV, non_blocking=True) if (use_qw and a.qgap_weight) else None
        with torch.autocast(DEV.type, dtype=torch.bfloat16, enabled=amp):
            lg, _, ol = net(ob, mk, outcome=True, **shp)[:3]
        pl_row = -(tp * F.log_softmax(lg.float(), 1).clamp(min=-30)).sum(1)
        if qw is not None:
            pl = (pl_row * qw).sum() / qw.sum().clamp(min=1e-6)
        else:
            pl = pl_row.mean()
        vl = -(tv * F.log_softmax(ol.float(), 1)).sum(1).mean()
        return pl, vl

    @torch.no_grad()
    def evaluate():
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

    print("holdout before: policy %.4f outcome %.4f" % evaluate(), flush=True)
    n_tr = len(tr_c["obs"])
    n_steps_tot = a.epochs * ((n_tr + a.mb - 1) // a.mb)
    step_i = 0
    for ep in range(a.epochs):
        t0 = time.time()
        sh = rng.permutation(n_tr)
        st_gpu = torch.zeros(2, device=DEV, dtype=torch.float64)
        nb = 0
        for b0 in range(0, n_tr, a.mb):
            lr = a.lr * max(a.lr_floor, 1.0 - step_i / max(n_steps_tot, 1))
            for g in opt.param_groups:
                g["lr"] = lr * g["mult"]
            ib = sh[b0:b0 + a.mb]
            pl, vl = _mb_loss(tr_c, ib, use_qw=True)
            loss = a.pol * pl + vl
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
            opt.step()
            st_gpu[0] += pl.detach()
            st_gpu[1] += vl.detach()
            nb += 1
            step_i += 1
        st = (st_gpu / max(nb, 1)).cpu().numpy()
        ho_p, ho_v = evaluate()
        print(f"ep {ep + 1}/{a.epochs} rows {n_tr:,} policy {st[0]:.4f} outcome {st[1]:.4f} | holdout {ho_p:.4f} / {ho_v:.4f} lr {lr:.2e} ({time.time() - t0:.1f}s)", flush=True)
        torch.save({"net": {k: v.detach().cpu() for k, v in net.state_dict().items()}, "args": init_args, "exit": vars(a) | {"epoch": ep}}, a.out)
    print(f"-> {a.out}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--ckpt", required=True); c.add_argument("--fights", nargs="+", required=True); c.add_argument("--out", required=True)
    c.add_argument("--M", type=int, default=3); c.add_argument("--K", type=int, default=8); c.add_argument("--attempts", type=int, default=2)
    c.add_argument("--cover", action="store_true", help="every distinct legal action is a candidate (the live player's search); records 16 options per decision")
    c.add_argument("--exact-turn", action="store_true", help="enable exact end-of-turn lethal/survival search during collection")
    c.add_argument("--futures", type=int, default=0, help="--cover: futures per decision in total (0 = K per candidate)")
    c.add_argument("--roots", type=int, default=2048); c.add_argument("--seed", type=int, default=101)
    c.add_argument("--chunk", type=int, default=2048, help="fights per saved part")
    c.add_argument("--chunks-per-process", type=int, default=3, help="chunks before exiting with code 3 for a fresh process: a long-lived search process "
                   "slows down chunk after chunk")
    c.add_argument("--max-minutes", type=float, default=120, help="no new chunk starts after this")
    c.add_argument("--chunk-timeout", type=float, default=5.0, help="watchdog: a chunk longer than this x the median chunk ends the process")
    c.add_argument("--skip-stuck", action="store_true", help="skip chunks the watchdog has already ended once (their _stuck_ file exists)")
    c.add_argument("--first-timeout", type=float, default=30.0, help="watchdog limit in minutes for the first two chunks")
    c.add_argument("--starts", help="JSON list, one entry per scenario of --fights (concatenated): null, or the recorded start the fight begins at "
                   "(`root`: a bench recipe or a sync state); the part stores them and training rebuilds each root from its fight's seed")
    c.add_argument("--save-cal-meta", action="store_true", help="also emit <stem>_NNN_cal.json + _cal_meta.npz for zero-cost Stage 5 predictor calibration")
    c.add_argument("--roll-ckpt", default=None, help="optional lightweight rollout policy checkpoint for FastSearch roll_net")
    c.add_argument("--conf-skip", type=float, default=1.0, help="skip root search when top-1 policy prob >= conf_skip (1.0 = disabled)")
    c.add_argument("--sh", action="store_true", help="enable 2-stage Sequential Halving (CRN paired-world racing + Round-1 leaf_turns=1)")
    c.add_argument("--pred-ckpt", default=None, help="optional pred_fs checkpoint for --win-band difficulty pre-filtering")
    c.add_argument("--win-band", type=float, nargs=2, default=None, metavar=("LO", "HI"), help="keep scenarios with pred_win in [LO, HI]")
    t = sub.add_parser("train")
    t.add_argument("--init", required=True); t.add_argument("--data", nargs="+", required=True); t.add_argument("--out", required=True)
    t.add_argument("--epochs", type=int, default=4); t.add_argument("--chunk", type=int, default=2048); t.add_argument("--mb", type=int, default=2048)
    t.add_argument("--lr", type=float, default=1e-4); t.add_argument("--lr-floor", type=float, default=0.1)
    t.add_argument("--lr-new", type=float, default=1.0, help="lr multiplier for parameters that are all zero at init (new observation inputs)")
    t.add_argument("--sigma", type=float, default=0.75, help="HL-Gauss width of the win classes, in bins")
    t.add_argument("--pol", type=float, default=1.0, help="weight of the policy loss")
    t.add_argument("--c", type=float, default=2.0, help="policy target: weight of the min-max normalised search estimate (logits)")
    t.add_argument("--value-target", choices=["realized", "td"], default="td", help="outcome target: the fight's realized ending, or "
                   "TD(lambda) over the fight's searched decisions with the init network's predictions (lower variance; holdout still scores realized)")
    t.add_argument("--lam", type=float, default=0.8, help="--value-target td: lambda (1 = realized ending)")
    t.add_argument("--lam-death", type=float, default=None, help="--value-target td: lambda in DEATH_ENCOUNTERS fights (default --lam)")
    t.add_argument("--holdout", type=float, default=0.05); t.add_argument("--seed", type=int, default=0)
    t.add_argument("--amp", action="store_true", help="bf16 autocast during ExIt training")
    t.add_argument("--qgap-weight", action=argparse.BooleanOptionalAction, default=True, help="weight policy loss by clip((hi-lo)/0.15, 0.25, 2.0)")
    a = ap.parse_args()
    if a.cmd == "train" and a.lam_death is None:
        a.lam_death = a.lam
    collect(a) if a.cmd == "collect" else train(a)


if __name__ == "__main__":
    main()
