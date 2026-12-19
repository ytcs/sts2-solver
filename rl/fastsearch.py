#!/usr/bin/env python3
import json, os, sys, collections
import numpy as np
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sts2
import heads
from model import C, DEV, SEC

OBS, ACT = sts2.OBS_SIZE, sts2.ACTIONS
NC = sts2.names()["head_nc"]
assert NC == heads.NC and sts2.names()["head_bin"] == heads.BIN, "rl/heads.py and the Rust search disagree on the outcome classes"
WORTH_POT = sts2.names()["worth_pot"]
WORTH_EXTRA = sts2.names().get("worth_extra", 0)
WORTH_W = 1 + NC * (1 + WORTH_POT)
BUCKETS = (32, 64, 128, 256, 512, 1024, 2048)
GRAPH_E = 8
PILE_OFFS = tuple(SEC[n][0] for n in ("draw", "discard", "exhaust"))
ENEMY_E4_OFF = SEC["enemies"][0] + 4 * C["ENEMY_F"]
ENEMY_END_OFF = SEC["enemies"][0] + C["OBS_MAX_ENEMIES"] * C["ENEMY_F"]
ENEMY_STRIDE = C["ENEMY_F"]


def compact_caps(obs_np):
    """Fast (<0.05ms) CPU check for compact (E=4, L=32) vs full (E=8, L=64) CUDA graph bucket."""
    if len(obs_np) == 0:
        return 4, 32
    has_hi_e = bool((obs_np[:, ENEMY_E4_OFF:ENEMY_END_OFF:ENEMY_STRIDE] > 0.5).any())
    if has_hi_e:
        return GRAPH_E, 64
    for o in PILE_OFFS:
        if (obs_np[:, o + 64:o + 128:2] > 0.5).any():
            return GRAPH_E, 64
    return 4, 32


def worth_row(w, with_extra=False):
    r = np.zeros(WORTH_W + (WORTH_EXTRA if with_extra else 0), np.float32)
    if w is None:
        return r
    u = np.asarray(w["u"], np.float32)
    assert u.shape == (NC,), u.shape
    r[0] = 1.0
    r[1:1 + NC] = u
    for slot, row in (w.get("pot") or {}).items():
        r[1 + NC * (1 + int(slot)):1 + NC * (2 + int(slot))] = np.asarray(row, np.float32)
    if with_extra and WORTH_EXTRA:
        off = WORTH_W
        gw = w.get("global_w")
        if gw is not None:
            gw_a = np.asarray(gw, np.float32)
            r[off:off + len(gw_a)] = gw_a
        rg = w.get("relic_goals")
        if rg is not None:
            rg_a = np.asarray(rg, np.float32)
            nr = rg_a.shape[0]
            r[off + 6:off + 6 + nr] = rg_a[:, 0]
            r[off + 6 + nr:off + 6 + 2 * nr] = rg_a[:, 1]
    return r

LEAF_TURNS = 2
EXACT_TURN = dict(loss=-0.9, tie=0.0, dets=8, cap=5000)

DEC = SEC["decision"][0]

if DEV.type == "cuda":
    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True


def available_cpus():
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 8)
    try:
        if os.path.exists("/sys/fs/cgroup/cpu.max"):
            q, per = open("/sys/fs/cgroup/cpu.max").read().split()
            if q != "max":
                n = min(n, max(1, int(int(q) / int(per) + 0.5)))
        elif os.path.exists("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"):
            q, per = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read()), int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
            if q > 0:
                n = min(n, max(1, int(q / per + 0.5)))
    except (OSError, ValueError):
        pass
    return n


def host_shapes(obs):
    e0, es = SEC["enemies"][0], C["ENEMY_F"]
    occ = (obs[:, e0:e0 + C["OBS_MAX_ENEMIES"] * es:es] > 0.5).any(0)
    E = int(np.nonzero(occ)[0].max()) + 1 if occ.any() else 1
    L = 1
    for o in (SEC[n][0] for n in ("draw", "discard", "exhaust")):
        L = max(L, int((obs[:, o:o + 128:2] > 0).sum(1).max()))
    return E, L, obs[:, DEC] > 0.5


# play-out moves use the engine's uniform, never torch's RNG: the same job seeds give the same play-outs; u < 0 = the most likely move
def _sample(pr, u):
    c = pr.cumsum(1)
    drawn = (c < u.unsqueeze(1) * c[:, -1:]).sum(1).clamp_max(pr.shape[1] - 1)
    return torch.where(u < 0, pr.argmax(1), drawn)


def _pack_goals(goals_t):
    B = goals_t["hp_knots"].shape[0]
    return torch.cat([
        goals_t["hp_knots"], goals_t["global_w"], goals_t["pot_keep"],
        goals_t["relic_goals"].reshape(B, -1),
    ], dim=1).contiguous()


def _unpack_goals(g_flat, n_sr):
    k0 = heads.HP_KNOTS
    k1 = k0 + heads.N_GLOBAL_W
    k2 = k1 + C["MAX_POTIONS"]
    return {
        "hp_knots": g_flat[:, :k0],
        "global_w": g_flat[:, k0:k1],
        "pot_keep": g_flat[:, k1:k2],
        "relic_goals": g_flat[:, k2:k2 + 2 * n_sr].view(-1, n_sr, 2),
    }


class GraphFn:
    """CUDA graphs of fn per padded batch size. With `full` (all rows as decision) and `zero_dec` (has_dec=False,
    skipping dead B//4 candidate-decision CardEnc+CrossBlock compute on ~95% of FastSearch batches), fn itself
    only runs when 0 < nd <= B//4."""

    def __init__(self, fn, with_mask, pool, with_u=False, full=None, zero_dec=None, g_dim=0):
        self.fn, self.buckets, self.with_mask, self.pool, self.with_u, self.g_dim = fn, BUCKETS, with_mask, pool, with_u, g_dim
        self.full = full
        self.zero_dec = zero_dec
        self.graphs = {}

    @staticmethod
    def cap(B):
        return max(1, B // 4)

    def _capture(self, B):
        sobs = torch.zeros(B, OBS, device=DEV)
        smask = torch.zeros(B, ACT, dtype=torch.uint8, device=DEV) if self.with_mask else None
        if smask is not None:
            # padded rows need a legal action (no NaN softmax)
            smask[:, 0] = 1
        su = torch.full((B,), 0.5, device=DEV) if self.with_u else None
        sg = torch.zeros(B, self.g_dim, device=DEV) if self.g_dim > 0 else None
        srows = torch.full((self.cap(B),), -1, dtype=torch.long, device=DEV) if self.full is not None else None
        args = (sobs, smask) + ((su,) if self.with_u else ()) + ((sg,) if sg is not None else ()) + ((srows,) if srows is not None else ())
        st = torch.cuda.Stream()
        st.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(st), torch.no_grad():
            for _ in range(2):
                self.fn(*args)
        torch.cuda.current_stream().wait_stream(st)
        g = torch.cuda.CUDAGraph()
        with torch.no_grad(), torch.cuda.graph(g, pool=self.pool):
            out = self.fn(*args)
        self.graphs[B] = (g, sobs, smask, su, sg, srows, out)

    def rows_plan(self, dec):
        """Per planned batch: 'zero' (no decision rows -> zero_dec graph), padded array of decision rows (<= cap(B)),
        or None (> cap(B) -> full graph)."""
        out, a = [], 0
        if self.full is None:
            return out
        for m, B in self.plan(len(dec)):
            d = np.flatnonzero(dec[a:a + m])
            if len(d) == 0 and self.zero_dec is not None:
                r = "zero"
            elif len(d) <= self.cap(B):
                r = np.full(self.cap(B), -1, np.int64)
                r[:len(d)] = d
            else:
                r = None
            out.append(r)
            a += m
        return out

    @torch.no_grad()
    def __call__(self, obs, mask, idx=None, u=None, rows=None, g_in=None):
        n = len(obs) if idx is None else len(idx)
        outs = []
        a = 0
        for k, (m, B) in enumerate(self.plan(n)):
            rk = None if rows is None else rows[k]
            if self.zero_dec is not None and isinstance(rk, str) and rk == "zero":
                if idx is None:
                    outs.append(self.zero_dec(obs[a:a + m], None if mask is None else mask[a:a + m],
                                              u=None if u is None else u[a:a + m], g_in=None if g_in is None else g_in[a:a + m]))
                else:
                    outs.append(self.zero_dec(obs, mask, idx[a:a + m], u=u, g_in=g_in))
                a += m
                continue
            if self.full is not None and rk is None:
                if idx is None:
                    outs.append(self.full(obs[a:a + m], None if mask is None else mask[a:a + m],
                                          u=None if u is None else u[a:a + m], g_in=None if g_in is None else g_in[a:a + m]))
                else:
                    outs.append(self.full(obs, mask, idx[a:a + m], u=u, g_in=g_in))
                a += m
                continue
            if B not in self.graphs:
                self._capture(B)
            g, sobs, smask, su, sg, srows, out = self.graphs[B]
            sel = slice(a, a + m) if idx is None else idx[a:a + m]
            if idx is None:
                sobs[:m].copy_(obs[sel])
                if smask is not None:
                    smask[:m].copy_(mask[sel])
                if su is not None:
                    su[:m].copy_(u[sel])
                if sg is not None:
                    sg[:m].copy_(g_in[sel])
            else:
                torch.index_select(obs, 0, sel, out=sobs[:m])
                if smask is not None:
                    torch.index_select(mask, 0, sel, out=smask[:m])
                if su is not None:
                    torch.index_select(u, 0, sel, out=su[:m])
                if sg is not None:
                    torch.index_select(g_in, 0, sel, out=sg[:m])
            if srows is not None:
                srows.copy_(rows[k])
            g.replay()
            outs.append(out[:m].clone())
            a += m
        return outs[0] if len(outs) == 1 else torch.cat(outs)

    def plan(self, n):
        bs, out = self.buckets, []
        while n > 0:
            if n >= bs[-1]:
                out.append((bs[-1], bs[-1]))
                n -= bs[-1]
                continue
            b = next(x for x in bs if x >= n)
            if b == bs[0] or b - n <= bs[0]:
                out.append((n, b))
                break
            lo = max(x for x in bs if x <= n)
            out.append((lo, lo))
            n -= lo
        return out


class HostBuffers:
    PINNED = ("obs", "pol_mask", "pol_u", "pol_scen", "val_scen", "pol_out", "val_out", "ix")

    def __init__(self, pin):
        self.pin = pin
        self.a = {}
        self.t = {}
        self._reg = []

    def ensure(self, rows, pol_w, val_w):
        want = {"obs": (rows, OBS), "pol_mask": (rows, ACT), "pol_kind": (rows,), "pol_u": (rows,), "val_kind": (rows,),
                "pol_scen": (rows,), "val_scen": (rows,),
                "pol_out": (rows, pol_w), "val_out": (rows, val_w), "ix": (2 * rows + 2048,)}
        dts = {"pol_mask": np.uint8, "pol_kind": np.uint8, "val_kind": np.uint8, "pol_scen": np.uint32, "val_scen": np.uint32, "ix": np.int64}
        for name, shape in want.items():
            cur = self.a.get(name)
            if cur is not None and cur.shape[0] >= shape[0] and cur.shape[1:] == shape[1:]:
                continue
            self._free(name)
            arr = np.empty(shape, dts.get(name, np.float32))
            if self.pin and name in self.PINNED and arr.nbytes:
                err = torch.cuda.cudart().cudaHostRegister(arr.ctypes.data, arr.nbytes, 0)
                if int(err) != 0:
                    raise RuntimeError(f"cudaHostRegister failed for {name} ({arr.nbytes / 2**30:.2f} GB): {err}")
                self._reg.append((name, arr.ctypes.data))
            self.a[name], self.t[name] = arr, torch.from_numpy(arr)

    def _free(self, name):
        for i, (n, ptr) in enumerate(self._reg):
            if n == name:
                torch.cuda.cudart().cudaHostUnregister(ptr)
                del self._reg[i]
                break
        self.a.pop(name, None)
        self.t.pop(name, None)

    def __del__(self):
        try:
            for name in list(self.a):
                self._free(name)
        except Exception:
            pass


class FastSearch:
    def __init__(self, net, M=3, K=8, max_steps=600, roots=512, groups=2, threads=None, roll_net=None, amp=False, record=False,
                 leaf_turns=None, clairvoyant=False, cover=False, futures=0, exact_turn=None, hp_cap=False, pot_cost=0.0, greedy_from=None, stolen_cost=0.0, gold_cost=0.0, maxhp_cost=0.0, conf_skip=1.0, sh=False):
        self.net = net
        self.roll_net = roll_net if roll_net is not None else net
        self.cover, self.futures, self.hp_cap, self.pot_cost = bool(cover), int(futures), bool(hp_cap), float(pot_cost)
        self.stolen_cost, self.gold_cost, self.maxhp_cost = float(stolen_cost), float(gold_cost), float(maxhp_cost)
        self.greedy_from = 1 << 30 if greedy_from is None else int(greedy_from)
        self.conf_skip = float(conf_skip)
        self.sh = bool(sh)
        self.exact = None if not exact_turn else {**EXACT_TURN, **(exact_turn if isinstance(exact_turn, dict) else {})}
        self.M, self.K = (sts2.names()["max_m"] if self.cover else M), K
        self.leaf_turns = LEAF_TURNS if leaf_turns is None else leaf_turns
        self.roll_cap = 60 * self.leaf_turns if self.leaf_turns < 100 else 400
        self.max_steps = max_steps
        self.roots, self.groups = roots, groups
        self.threads = threads or max(2, available_cpus() - 1)
        self.stats = {}
        self.cuda = DEV.type == "cuda"
        # Pure CUDA graphs already eliminate Python launch overhead with ~2.8s warmup (vs ~5-12min Inductor
        # dynamic=True SymPy stall on Blackwell); allow explicit opt-in via STS2_FS_COMPILE=1.
        self.compile = self.cuda and os.environ.get("STS2_FS_COMPILE", "0") == "1"
        self.record = record
        self.dist = bool(getattr(net, "heads", False))
        self.val_w = NC if self.dist else 1
        self._runs = []
        self._bufs = []
        self.amp = amp
        # DIAGNOSTIC ONLY: clairvoyant futures see hidden information; decide() refuses it
        self.clairvoyant = bool(clairvoyant)
        self._graphs = {}
        self._pool = torch.cuda.graph_pool_handle() if self.cuda else None
        self._copy = torch.cuda.Stream() if self.cuda else None
        self.use_graphs = self.cuda

    def _run(self, fn, obs_np, obs_t, mask_t=None, u_t=None, g_t=None):
        E, L, dec = host_shapes(obs_np)
        nd = int(dec.sum())
        uk = lambda i: {} if u_t is None else {"u": u_t if i is None else u_t[i]}
        gk = lambda i: {} if g_t is None else {"goals": g_t if i is None else {k: v[i] for k, v in g_t.items()}}
        if nd == 0:
            return fn(obs_t, mask_t, E=E, L=L, has_dec=False, **uk(None), **gk(None))
        if nd == len(dec):
            return fn(obs_t, mask_t, E=E, L=L, has_dec=True, **uk(None), **gk(None))
        i1 = torch.from_numpy(np.flatnonzero(dec)).to(DEV)
        i0 = torch.from_numpy(np.flatnonzero(~dec)).to(DEV)
        r0 = fn(obs_t[i0], None if mask_t is None else mask_t[i0], E=E, L=L, has_dec=False, **uk(i0), **gk(i0))
        r1 = fn(obs_t[i1], None if mask_t is None else mask_t[i1], E=E, L=L, has_dec=True, **uk(i1), **gk(i1))
        out = r0.new_empty((len(dec),) + r0.shape[1:])
        out[i0] = r0
        out[i1] = r1
        return out

    def warm(self):
        if not self.use_graphs:
            return
        fns = [self._pol_graph(net, E_cap=4, L_cap=32) for net in {id(self.net): self.net, id(self.roll_net): self.roll_net}.values()] + [self._val_graph(E_cap=4, L_cap=32)]
        rows = self.roots * (16 if self.cover else self.M) * max(self.K, self.futures)
        top = next((B for B in BUCKETS if B >= rows), BUCKETS[-1])
        for fn in [f.zero_dec for f in fns if f.zero_dec is not None]:
            for B in fn.buckets:
                if B <= top:
                    fn._capture(B)
        torch.cuda.synchronize()

    def _pol_graph(self, net, g_dim=0, E_cap=GRAPH_E, L_cap=64):
        use_g = g_dim > 0 and getattr(net, "entity_goals", False)
        key = ("pol", id(net), g_dim if use_g else 0, E_cap, L_cap)
        if key not in self._graphs:
            M, amp = self.M, self.amp
            n_sr = getattr(net, "n_sr", len(sts2.SETUP_RELICS))

            if use_g:
                def logits_dec(o, m, g_in, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    return net(o, m, value=False, goals=_unpack_goals(g_in, n_sr), E=E_cap, L=L_cap, **shp)[0]
                def logits_nodec(o, m, g_in):
                    return net(o, m, value=False, goals=_unpack_goals(g_in, n_sr), E=E_cap, L=L_cap, has_dec=False)[0]
                if self.compile:
                    # Static-shape compile (dynamic=False) for fixed GraphFn BUCKETS -> avoids Blackwell SymPy stall.
                    logits_nodec = torch.compile(logits_nodec, dynamic=False)

                def fn_dec(o, m, u, g_in, rows=None):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        lg = logits_dec(o, m, g_in, rows)
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)
                def fn_nodec(o, m, u, g_in):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        lg = logits_nodec(o, m, g_in)
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)
                self._graphs[key] = GraphFn(
                    fn_dec, True, self._pool, with_u=True, g_dim=g_dim,
                    full=GraphFn(fn_dec, True, self._pool, with_u=True, g_dim=g_dim),
                    zero_dec=GraphFn(fn_nodec, True, self._pool, with_u=True, g_dim=g_dim),
                )
            else:
                def logits_dec(o, m, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    return net(o, m, value=False, E=E_cap, L=L_cap, **shp)[0]
                def logits_nodec(o, m):
                    return net(o, m, value=False, E=E_cap, L=L_cap, has_dec=False)[0]
                if self.compile:
                    # Static-shape compile (dynamic=False) for fixed GraphFn BUCKETS -> avoids Blackwell SymPy stall.
                    logits_nodec = torch.compile(logits_nodec, dynamic=False)

                def fn_dec(o, m, u, rows=None):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        lg = logits_dec(o, m, rows)
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)
                def fn_nodec(o, m, u):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        lg = logits_nodec(o, m)
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)
                self._graphs[key] = GraphFn(
                    fn_dec, True, self._pool, with_u=True,
                    full=GraphFn(fn_dec, True, self._pool, with_u=True),
                    zero_dec=GraphFn(fn_nodec, True, self._pool, with_u=True),
                )
        return self._graphs[key]

    def _val_graph(self, g_dim=0, leaf_extra=False, E_cap=GRAPH_E, L_cap=64):
        use_g = g_dim > 0 and getattr(self.net, "entity_goals", False)
        le = bool(leaf_extra and use_g and self.dist)
        key = ("val", g_dim if use_g else 0, le, E_cap, L_cap)
        if key not in self._graphs:
            net, amp = self.net, self.amp
            n_sr = getattr(net, "n_sr", len(sts2.SETUP_RELICS))

            if use_g:
                def val_dec(o, g_in, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    gs = _unpack_goals(g_in, n_sr)
                    if le:
                        return net.leaf_out(o, goals=gs, E=E_cap, L=L_cap, **shp)
                    if self.dist:
                        return torch.softmax(net.heads_out(o, goals=gs, E=E_cap, L=L_cap, **shp), 1)
                    return net(o, None, policy=False, goals=gs, E=E_cap, L=L_cap, **shp)[1].float()
                def val_nodec(o, g_in):
                    gs = _unpack_goals(g_in, n_sr)
                    if le:
                        return net.leaf_out(o, goals=gs, E=E_cap, L=L_cap, has_dec=False)
                    if self.dist:
                        return torch.softmax(net.heads_out(o, goals=gs, E=E_cap, L=L_cap, has_dec=False), 1)
                    return net(o, None, policy=False, goals=gs, E=E_cap, L=L_cap, has_dec=False)[1].float()
                if self.compile:
                    # Static-shape compile (dynamic=False) for fixed GraphFn BUCKETS -> avoids Blackwell SymPy stall.
                    val_nodec = torch.compile(val_nodec, dynamic=False)

                def fn_dec(o, m, g_in, rows=None):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        v = val_dec(o, g_in, rows)
                    return v.float() if (self.dist or le) else v.unsqueeze(1)
                def fn_nodec(o, m, g_in):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        v = val_nodec(o, g_in)
                    return v.float() if (self.dist or le) else v.unsqueeze(1)
                self._graphs[key] = GraphFn(
                    fn_dec, False, self._pool, g_dim=g_dim,
                    full=GraphFn(fn_dec, False, self._pool, g_dim=g_dim),
                    zero_dec=GraphFn(fn_nodec, False, self._pool, g_dim=g_dim),
                )
            else:
                def val_dec(o, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    if self.dist:
                        return torch.softmax(net.heads_out(o, E=E_cap, L=L_cap, **shp), 1)
                    return net(o, None, policy=False, E=E_cap, L=L_cap, **shp)[1].float()
                def val_nodec(o):
                    if self.dist:
                        return torch.softmax(net.heads_out(o, E=E_cap, L=L_cap, has_dec=False), 1)
                    return net(o, None, policy=False, E=E_cap, L=L_cap, has_dec=False)[1].float()
                if self.compile:
                    # Static-shape compile (dynamic=False) for fixed GraphFn BUCKETS -> avoids Blackwell SymPy stall.
                    val_nodec = torch.compile(val_nodec, dynamic=False)

                def fn_dec(o, m, rows=None):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        v = val_dec(o, rows)
                    return v.float() if self.dist else v.unsqueeze(1)
                def fn_nodec(o, m):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=amp):
                        v = val_nodec(o)
                    return v.float() if self.dist else v.unsqueeze(1)
                self._graphs[key] = GraphFn(
                    fn_dec, False, self._pool,
                    full=GraphFn(fn_dec, False, self._pool),
                    zero_dec=GraphFn(fn_nodec, False, self._pool),
                )
        return self._graphs[key]

    def _upload(self, G, n_pol, n_val, plans, track_scen=False):
        main = torch.cuda.current_stream()
        k = 0
        for p in plans:
            for r in p:
                if r is not None and not isinstance(r, str):
                    G["ix"][k:k + len(r)] = r
                    k += len(r)
        with torch.cuda.stream(self._copy):
            up = [G[k_][:n_pol].to(DEV, non_blocking=True) for k_ in ("obs_t", "pol_mask_t", "pol_u_t")] if n_pol else [None] * 3
            s = G["shared"]
            up.append(G["obs_t"][s - n_val:s].to(DEV, non_blocking=True) if n_val else None)
            up.append(G["ix_t"][:k].to(DEV, non_blocking=True) if k else None)
            up.append(G["pol_scen_t"][:n_pol].to(DEV, non_blocking=True).long() if (track_scen and n_pol) else None)
            up.append(G["val_scen_t"][:n_val].to(DEV, non_blocking=True).long() if (track_scen and n_val) else None)
        main.wait_stream(self._copy)
        for t in up:
            if t is not None:
                t.record_stream(main)
        rows, k = [], 0
        for p in plans:
            rows.append([])
            for r in p:
                if r is None or isinstance(r, str):
                    rows[-1].append(r)
                else:
                    rows[-1].append(up[4][k:k + len(r)])
                    k += len(r)
        return up[:4], rows, k, up[5], up[6]

    @torch.no_grad()
    def _evaluate_graphs(self, G, n_pol, n_val, g_flat_t=None, leaf_extra=False):
        M = self.M
        g_dim = int(g_flat_t.shape[1]) if g_flat_t is not None else 0
        vw = (NC + 1) if leaf_extra else self.val_w
        calls = []
        if n_pol:
            pk_arr = G["pol_kind"][:n_pol]
            sim = (pk_arr & 1) != 0
            dec = (pk_arr & 2) != 0
            split = self.roll_net is not self.net
            for use_main in ((False, True) if split else (None,)):
                sel = np.ones(n_pol, bool) if use_main is None else (sim != use_main)
                if sel.any():
                    Ep, Lp = (GRAPH_E, 64) if ((pk_arr[sel] & 4) != 0).any() else (4, 32)
                    fn = self._pol_graph(self.net if (use_main or not split) else self.roll_net, g_dim=g_dim, E_cap=Ep, L_cap=Lp)
                    calls.append((fn, sel, fn.rows_plan(dec[sel])))
        if n_val:
            vk_arr = G["val_kind"][:n_val]
            Ev, Lv = (GRAPH_E, 64) if ((vk_arr & 4) != 0).any() else (4, 32)
            vfn = self._val_graph(g_dim=g_dim, leaf_extra=leaf_extra, E_cap=Ev, L_cap=Lv)
            # Evaluate vrows directly (no 14MB GPU .flip(0) copy on obs!); flip the tiny (n_val, vw) output at the end!
            v_dec = (vk_arr[::-1] & 2) != 0
            vplan = vfn.rows_plan(v_dec)
        (obs, mask, u, vrows), rows, ix_used, p_sc, v_sc = self._upload(G, n_pol, n_val, [c[2] for c in calls] + ([vplan] if n_val else []), track_scen=(g_flat_t is not None))
        pg_flat = g_flat_t[p_sc] if (p_sc is not None and g_flat_t is not None) else None
        vg_flat = g_flat_t[v_sc.flip(0)] if (v_sc is not None and g_flat_t is not None) else None
        if n_pol:
            res = torch.empty(n_pol, 2 * M + 1, device=DEV)
            sel_off = ix_used
            for (fn, sel, _), r in zip(calls, rows):
                gi = pg_flat if fn.g_dim > 0 else None
                if sel.all():
                    res.copy_(fn(obs, mask, u=u, rows=r, g_in=gi))
                else:
                    s_np = np.flatnonzero(sel)
                    m_s = len(s_np)
                    # Start after `ix_used` so we NEVER overwrite G["ix"][0:ix_used] while _copy DMA is in flight!
                    if sel_off + m_s <= len(G["ix"]):
                        G["ix"][sel_off:sel_off + m_s] = s_np
                        idx = G["ix_t"][sel_off:sel_off + m_s].to(DEV, non_blocking=True)
                        sel_off += m_s
                    else:
                        idx = torch.from_numpy(s_np).to(DEV, non_blocking=True)
                    res[idx] = fn(obs, mask, idx, u=u, rows=r, g_in=gi)
            G["pol_out_t"][:n_pol].copy_(res, non_blocking=True)
        if n_val:
            gi_v = vg_flat if vfn.g_dim > 0 else None
            G["val_out_t"][:n_val].copy_(vfn(vrows, None, rows=rows[-1], g_in=gi_v).view(n_val, vw).flip(0), non_blocking=True)
        G["event"].record()

    @torch.no_grad()
    def _evaluate(self, G, n_pol, n_val, goals_t=None, g_flat_t=None, leaf_extra=False):
        if self.use_graphs:
            return self._evaluate_graphs(G, n_pol, n_val, g_flat_t=g_flat_t, leaf_extra=leaf_extra)
        M = self.M
        vw = (NC + 1) if leaf_extra else self.val_w
        if n_pol:
            obs = G["obs_t"][:n_pol].to(DEV, non_blocking=True)
            mask = G["pol_mask_t"][:n_pol].to(DEV, non_blocking=True)
            u = G["pol_u_t"][:n_pol].to(DEV, non_blocking=True)
            pg = None
            if goals_t is not None:
                ps = torch.from_numpy(G["pol_scen"][:n_pol].astype(np.int64)).to(DEV, non_blocking=True)
                pg = {k: v[ps] for k, v in goals_t.items()}

            def pol_fn(net):
                use_g = getattr(net, "entity_goals", False)

                def pol(o, m, u, goals=None, **shape):
                    with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.amp and self.cuda):
                        lg, _ = net(o, m, value=False, **({"goals": goals} if use_g and goals is not None else {}), **shape)
                    p = torch.softmax(lg.float(), 1)
                    tp, ti = p.topk(M, 1)
                    act = _sample(p, u)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)
                return pol
            res = self._run(pol_fn(self.roll_net), G["obs"][:n_pol], obs, mask, u, pg)
            if self.roll_net is not self.net:
                ir = np.flatnonzero((G["pol_kind"][:n_pol] & 1) == 0)
                if len(ir):
                    ir_t = torch.from_numpy(ir).to(DEV)
                    pg_r = None if pg is None else {k: v[ir_t] for k, v in pg.items()}
                    res[ir_t] = self._run(pol_fn(self.net), G["obs"][ir], obs[ir_t], mask[ir_t], u[ir_t], pg_r)
            G["pol_out_t"][:n_pol].copy_(res, non_blocking=True)
        if n_val:
            vo_np, vo = self._val_obs(G, n_val)
            vg = None
            if goals_t is not None:
                vs = torch.from_numpy(G["val_scen"][:n_val].astype(np.int64)).to(DEV, non_blocking=True)
                vg = {k: v[vs] for k, v in goals_t.items()}
            use_g = getattr(self.net, "entity_goals", False)

            def val(o, m, goals=None, **shape):
                with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.amp and self.cuda):
                    if leaf_extra:
                        return self.net.leaf_out(o, goals=goals if use_g else None, **shape).float()
                    if self.dist:
                        return torch.softmax(self.net.heads_out(o, **({"goals": goals} if use_g and goals is not None else {}), **shape).float(), 1)
                    return self.net(o, None, policy=False, **({"goals": goals} if use_g and goals is not None else {}), **shape)[1].float().unsqueeze(1)
            G["val_out_t"][:n_val].copy_(self._run(val, vo_np, vo, g_t=vg).view(n_val, vw), non_blocking=True)
        if self.cuda:
            G["event"].record()

    @staticmethod
    def _val_obs(G, n):
        s = G["shared"]
        # value row r sits at shared - 1 - r
        return G["obs"][s - n:s][::-1], G["obs_t"][s - n:s].to(DEV, non_blocking=True).flip(0)

    @staticmethod
    def _advance(G, pol=None, val=None, track_scen=False):
        if track_scen:
            return G["eng"].advance_shared(G["obs"], G["pol_mask"], G["pol_kind"], G["pol_u"], G["val_kind"], pol, val, G["pol_scen"], G["val_scen"])
        return G["eng"].advance_shared(G["obs"], G["pol_mask"], G["pol_kind"], G["pol_u"], G["val_kind"], pol, val)

    def _collect(self, g):
        if self.cuda:
            g["event"].synchronize()

    def run(self, scenarios, job_scen, job_seed, starts=None, worth=None, goals=None):
        if isinstance(scenarios, dict):
            scenarios = [scenarios]
        wt = None
        has_extra = False
        if worth is not None and any(w is not None for w in worth):
            if not self.dist:
                raise ValueError("a worth table needs dist value rows (an outcome-head network)")
            assert len(worth) == len(scenarios)
            has_extra = bool(WORTH_EXTRA) and any(
                w is not None and (w.get("global_w") is not None or w.get("relic_goals") is not None)
                for w in worth
            )
            wt = np.stack([worth_row(w, with_extra=has_extra) for w in worth])
        goals_t = None
        g_flat_t = None
        if goals is not None and (getattr(self.net, "entity_goals", False) or getattr(self.roll_net, "entity_goals", False)):
            goals_t = {k: torch.as_tensor(v, dtype=torch.float32, device=DEV) for k, v in goals.items()}
            g_flat_t = _pack_goals(goals_t)
        leaf_extra = bool(has_extra and goals_t is not None and self.dist and getattr(self.net, "entity_goals", False))
        run_val_w = (NC + 1) if leaf_extra else self.val_w
        track_scen = goals_t is not None
        job_scen = np.ascontiguousarray(job_scen, np.uint32)
        job_seed = np.ascontiguousarray(job_seed, np.uint64)
        nj = len(job_scen)
        sj = [s if isinstance(s, str) else json.dumps(s) for s in scenarios]
        # Longest-first job scheduling (Act 2 Boss -> Act 1 Boss -> Act 0 Boss -> Elite -> Hallway) eliminates tail-drain stragglers!
        if nj > self.roots and len(scenarios) > 1 and isinstance(scenarios[0], dict):
            sc_prio = [
                (2 if "BOSS" in s.get("encounter", "") else (1 if "ELITE" in s.get("encounter", "") else 0)) * 10 + int(s.get("act", 0))
                for s in scenarios
            ]
            order = np.argsort([-sc_prio[int(s)] for s in job_scen], kind="stable")
        else:
            order = np.arange(nj)
        groups = []
        self._runs = []
        for gi in range(self.groups):
            idx = order[gi::self.groups]
            if len(idx) == 0:
                continue
            nb = min(max(1, self.roots // self.groups), len(idx))
            eng = sts2._SearchEngine(sj, job_scen[idx], job_seed[idx], n_roots=max(1, self.roots // self.groups), m=self.M, k=self.K,
                                     roll_cap=self.roll_cap, max_steps=self.max_steps, win=1.0, loss=-1.0, hp_bonus=0.5, threads=min(self.threads, nb),
                                     record=self.record, starts=starts, leaf_turns=self.leaf_turns,
                                     turn_cap=heads.TURN_CAP, val_w=run_val_w, worth=wt, clairvoyant=self.clairvoyant,
                                     cover=self.cover, futures=self.futures, hp_cap=self.hp_cap, pot_cost=self.pot_cost, greedy_from=self.greedy_from, stolen_cost=self.stolen_cost, gold_cost=self.gold_cost,
                                     maxhp_cost=self.maxhp_cost, conf_skip=self.conf_skip, sh=self.sh,
                                     **({} if self.exact is None else {"exact": True, **{"ex_" + k: v for k, v in self.exact.items()}}))
            shared = eng.shared_rows()
            while len(self._bufs) <= gi:
                self._bufs.append(HostBuffers(self.cuda))
            B = self._bufs[gi]
            B.ensure(shared, 2 * self.M + 1, run_val_w)
            G = dict(eng=eng, idx=idx, n_pol=0, n_val=0, shared=shared)
            for name, arr in B.a.items():
                G[name], G[name + "_t"] = arr, B.t[name]
            if self.cuda:
                G["event"] = torch.cuda.Event()
            groups.append(G)
        for G in groups:
            G["n_pol"], G["n_val"] = self._advance(G, track_scen=track_scen)
            self._evaluate(G, G["n_pol"], G["n_val"], goals_t=goals_t, g_flat_t=g_flat_t, leaf_extra=leaf_extra)
        active = list(groups)
        while active:
            for G in list(active):
                self._collect(G)
                npol, nval = G["n_pol"], G["n_val"]
                G["n_pol"], G["n_val"] = self._advance(G, G["pol_out"][:npol], G["val_out"][:nval].reshape(-1), track_scen=track_scen)
                if G["n_pol"] == 0 and G["n_val"] == 0:
                    assert G["eng"].finished()
                    active.remove(G)
                    continue
                self._evaluate(G, G["n_pol"], G["n_val"], goals_t=goals_t, g_flat_t=g_flat_t, leaf_extra=leaf_extra)
        self._runs = [(G["idx"], G["eng"]) for G in groups]
        out = np.zeros((nj, 9), np.float32)
        det = np.zeros((nj, sts2.DETAILS_COLS), np.float32)
        for G in groups:
            r = np.zeros((len(G["idx"]), 9), np.float32)
            G["eng"].results(r)
            out[G["idx"]] = r
            d = np.zeros((len(G["idx"]), sts2.DETAILS_COLS), np.float32)
            G["eng"].job_details(d)
            det[G["idx"]] = d
        self.details = det
        tot = collections.Counter()
        for G in groups:
            tot.update(G["eng"].stats())
        self.stats = dict(tot)
        return out

    def decide_many(self, scenario, sim, seeds, worth=None, goals=None):
        """one root decision searched once per seed, all in one batched run (the same results as len(seeds) decide() calls)"""
        if self.clairvoyant:
            raise RuntimeError("FastSearch(clairvoyant=True) sees hidden information: diagnostic only, never a live decision")
        old = (self.max_steps, self.record)
        self.max_steps, self.record = 1, True
        n = len(seeds)
        try:
            self.run([scenario], np.zeros(n, np.uint32), np.asarray(seeds, np.uint64), starts=[sim], worth=None if worth is None else [worth], goals=goals)
            out, W = [], self.M
            for gi, (_idx, eng) in enumerate(self._runs):
                for jj in range(len(_idx)):
                    acts, searched, opts, p, q, legal, exact = eng.moves(jj)
                    out.append((int(_idx[jj]), dict(action=int(acts[0]), searched=bool(searched[0]), opts=opts[0, :W].tolist(), p=p[0, :W].tolist(),
                                                    q=q[0, :W].tolist(), legal=legal[0, :W].astype(bool).tolist(), exact=bool(exact[0]))))
        finally:
            self.max_steps, self.record = old
        return [r for _, r in sorted(out, key=lambda x: x[0])]

    def decide(self, scenario, sim, seed=0, worth=None, goals=None):
        if self.clairvoyant:
            raise RuntimeError("FastSearch(clairvoyant=True) sees hidden information: diagnostic only, never a live decision")
        old = (self.max_steps, self.record)
        self.max_steps, self.record = 1, True
        try:
            self.run([scenario], np.zeros(1, np.uint32), np.array([seed], np.uint64), starts=[sim], worth=None if worth is None else [worth], goals=goals)
            acts, searched, opts, p, q, legal, exact = self._runs[0][1].moves(0)
        finally:
            self.max_steps, self.record = old
        W = self.M
        return dict(action=int(acts[0]), searched=bool(searched[0]), opts=opts[0, :W].tolist(), p=p[0, :W].tolist(), q=q[0, :W].tolist(),
                    legal=legal[0, :W].astype(bool).tolist(), exact=bool(exact[0]))

    def job_actions(self, j):
        for idx, eng in self._runs:
            k = int(np.searchsorted(idx, j))
            if k < len(idx) and idx[k] == j:
                return eng.moves(k)[0].tolist()
        raise IndexError(j)
