"""Batched GPU-accelerated Rust+CUDA-graph combat search (`FastSearch`).

Supports both JSON scenario lists (`run`) and zero-JSON `BatchMacroEnv` handoff (`run_from_macro`),
with `force_potions=True` by default, fixed `entity_goals` warmup, and automatic `goals -> worth` wiring.
"""

from __future__ import annotations

import collections
import json
import os

import numpy as np
import torch

import sts2
from rl.common.device import DEV, amp_ctx
from . import heads as H
from .models import C, SEC

OBS, ACT = sts2.OBS_SIZE, sts2.ACTIONS
NC = sts2.names()["head_nc"]
assert NC == H.NC and sts2.names()["head_bin"] == H.BIN, "rl.combat.heads disagrees with Rust search"

BUCKETS = (32, 64, 128, 192, 256, 384, 512, 768, 1024, 1536, 2048)
GRAPH_E = 8
DEC = SEC["decision"][0]
LEAF_TURNS = 2
EXACT_TURN = dict(loss=-0.9, tie=0.0, dets=8, cap=5000)


def available_cpus() -> int:
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 8)
    try:
        if os.path.exists("/sys/fs/cgroup/cpu.max"):
            q, per = open("/sys/fs/cgroup/cpu.max").read().split()
            if q != "max":
                n = min(n, max(1, int(int(q) / int(per) + 0.5)))
        elif os.path.exists("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"):
            q = int(open("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read())
            per = int(open("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read())
            if q > 0:
                n = min(n, max(1, int(q / per + 0.5)))
    except (OSError, ValueError):
        pass
    return n


def host_shapes(obs: np.ndarray) -> tuple[int, int, np.ndarray]:
    e0, es = SEC["enemies"][0], C["ENEMY_F"]
    occ = (obs[:, e0:e0 + C["OBS_MAX_ENEMIES"] * es:es] > 0.5).any(0)
    E = int(np.nonzero(occ)[0].max()) + 1 if occ.any() else 1
    L = 1
    for o in (SEC[n][0] for n in ("draw", "discard", "exhaust")):
        L = max(L, int((obs[:, o:o + 128:2] > 0).sum(1).max()))
    return E, L, obs[:, DEC] > 0.5


def _sample(pr: torch.Tensor, u: torch.Tensor) -> torch.Tensor:
    c = pr.cumsum(1)
    drawn = (c < u.unsqueeze(1) * c[:, -1:]).sum(1).clamp_max(pr.shape[1] - 1)
    return torch.where(u < 0, pr.argmax(1), drawn)


def goals_flat_dim(n_sr: int | None = None) -> int:
    r = len(sts2.SETUP_RELICS) if n_sr is None else n_sr
    return H.HP_KNOTS + H.N_GLOBAL_W + C["MAX_POTIONS"] + 2 * r


def _pack_goals(goals_t: dict[str, torch.Tensor]) -> torch.Tensor:
    B = goals_t["hp_knots"].shape[0]
    return torch.cat([
        goals_t["hp_knots"], goals_t["global_w"], goals_t["pot_keep"],
        goals_t["relic_goals"].reshape(B, -1),
    ], dim=1).contiguous()


def _unpack_goals(g_flat: torch.Tensor, n_sr: int) -> dict[str, torch.Tensor]:
    k0 = H.HP_KNOTS
    k1 = k0 + H.N_GLOBAL_W
    k2 = k1 + C["MAX_POTIONS"]
    return {
        "hp_knots": g_flat[:, :k0],
        "global_w": g_flat[:, k0:k1],
        "pot_keep": g_flat[:, k1:k2],
        "relic_goals": g_flat[:, k2:k2 + 2 * n_sr].view(-1, n_sr, 2),
    }


class _SearchGraphFn:
    """Bucketed CUDA graph wrapper with zero_dec / sparse_dec / full_dec fast paths for FastSearch."""

    def __init__(self, fn, with_mask: bool, pool, with_u: bool = False, full=None, zero_dec=None, g_dim: int = 0, compile_min_b: int = 0):
        self.fn = fn
        self.buckets = BUCKETS
        self.with_mask = with_mask
        self.pool = pool
        self.with_u = with_u
        self.g_dim = g_dim
        self.full = full
        self.zero_dec = zero_dec
        self.compile_min_b = int(compile_min_b)
        self._compiled_fn = torch.compile(fn, dynamic=True) if self.compile_min_b > 0 else None
        self.graphs: dict[int, tuple] = {}

    @staticmethod
    def cap(B: int) -> int:
        return max(1, B // 4)

    def _capture(self, B: int) -> None:
        sobs = torch.zeros(B, OBS, device=DEV)
        smask = torch.zeros(B, ACT, dtype=torch.uint8, device=DEV) if self.with_mask else None
        if smask is not None:
            smask[:, 0] = 1
        su = torch.full((B,), 0.5, device=DEV) if self.with_u else None
        sg = torch.zeros(B, self.g_dim, device=DEV) if self.g_dim > 0 else None
        srows = torch.full((self.cap(B),), -1, dtype=torch.long, device=DEV) if self.full is not None else None
        args = (sobs, smask) + ((su,) if self.with_u else ()) + ((sg,) if sg is not None else ()) + ((srows,) if srows is not None else ())
        fn_b = self._compiled_fn if (self._compiled_fn is not None and B >= self.compile_min_b) else self.fn
        if fn_b is self._compiled_fn:
            for t in (sobs, smask, su, sg):
                if t is not None:
                    torch._dynamo.mark_dynamic(t, 0)
        st = torch.cuda.Stream()
        st.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(st), torch.no_grad():
            for _ in range(2):
                fn_b(*args)
        torch.cuda.current_stream().wait_stream(st)
        g = torch.cuda.CUDAGraph()
        with torch.no_grad(), torch.cuda.graph(g, pool=self.pool):
            out = fn_b(*args)
        self.graphs[B] = (g, sobs, smask, su, sg, srows, out)

    def plan(self, n: int) -> list[tuple[int, int]]:
        bs, out = self.buckets, []
        while n > 0:
            if n >= bs[-1]:
                out.append((bs[-1], bs[-1]))
                n -= bs[-1]
                continue
            b = next(x for x in bs if x >= n)
            out.append((n, b))
            break
        return out

    def rows_plan(self, dec: np.ndarray) -> list:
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
    def call_host_direct(self, host_obs, host_mask, host_u, host_out, g_flat_t=None, scen_idx=None, rk=None, flip_out: bool = False) -> bool:
        """Zero-copy single-bucket H2D -> graph sobs -> replay -> D2H (no intermediate GPU obs alloc or D2D copy)."""
        n = len(host_obs)
        if n == 0 or n > self.buckets[-1]:
            return False
        target = self
        if self.zero_dec is not None and isinstance(rk, str) and rk == "zero":
            target = self.zero_dec
        elif self.full is not None and rk is None:
            target = self.full
        elif rk is not None and not isinstance(rk, str):
            return False  # sparse-dec rows path uses standard __call__
        B = next(x for x in target.buckets if x >= n)
        if B not in target.graphs:
            target._capture(B)
        g, sobs, smask, su, sg, srows, out = target.graphs[B]
        if srows is not None:
            return False
        sobs[:n].copy_(host_obs, non_blocking=True)
        if smask is not None and host_mask is not None:
            smask[:n].copy_(host_mask, non_blocking=True)
        if su is not None and host_u is not None:
            su[:n].copy_(host_u, non_blocking=True)
        if sg is not None:
            if g_flat_t is None or scen_idx is None:
                return False
            torch.index_select(g_flat_t, 0, scen_idx, out=sg[:n])
        g.replay()
        res = out[:n].flip(0) if flip_out else out[:n]
        host_out[:n].copy_(res, non_blocking=True)
        return True

    @torch.no_grad()
    def __call__(self, obs, mask, idx=None, u=None, rows=None, g_in=None):
        n = len(obs) if idx is None else len(idx)
        outs = []
        a = 0
        for k, (m, B) in enumerate(self.plan(n)):
            rk = None if rows is None else rows[k]
            if self.zero_dec is not None and isinstance(rk, str) and rk == "zero":
                if idx is None:
                    outs.append(self.zero_dec(obs[a:a + m], None if mask is None else mask[a:a + m], u=None if u is None else u[a:a + m], g_in=None if g_in is None else g_in[a:a + m]))
                else:
                    outs.append(self.zero_dec(obs, mask, idx[a:a + m], u=u, g_in=g_in))
                a += m
                continue
            if self.full is not None and rk is None:
                if idx is None:
                    outs.append(self.full(obs[a:a + m], None if mask is None else mask[a:a + m], u=None if u is None else u[a:a + m], g_in=None if g_in is None else g_in[a:a + m]))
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


class _HostBuffers:
    PINNED = ("obs", "pol_mask", "pol_u", "pol_scen", "val_scen", "pol_out", "val_out", "ix")

    def __init__(self, pin: bool):
        self.pin = pin
        self.a: dict[str, np.ndarray] = {}
        self.t: dict[str, torch.Tensor] = {}
        self._reg: list[tuple[str, int]] = []

    def ensure(self, rows: int, pol_w: int, val_w: int) -> None:
        if self.pin:
            rows = max(rows, 2048)
        want = {
            "obs": (rows, OBS), "pol_mask": (rows, ACT), "pol_kind": (rows,), "pol_u": (rows,),
            "val_kind": (rows,), "pol_scen": (rows,), "val_scen": (rows,),
            "pol_out": (rows, pol_w), "val_out": (rows, val_w), "ix": (2 * rows + 2048,),
        }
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
                    raise RuntimeError(f"cudaHostRegister failed for {name}: {err}")
                self._reg.append((name, arr.ctypes.data))
            self.a[name], self.t[name] = arr, torch.from_numpy(arr)

    def _free(self, name: str) -> None:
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
    def __init__(
        self,
        net,
        M: int = 3,
        K: int = 8,
        max_steps: int = 600,
        roots: int = 512,
        groups: int = 2,
        threads: int | None = None,
        roll_net=None,
        amp: bool = True,
        record: bool = False,
        leaf_turns: int | None = None,
        clairvoyant: bool = False,
        cover: bool = False,
        futures: int = 0,
        exact_turn=None,
        hp_cap: bool = False,
        pot_cost: float = 0.0,
        greedy_from: int | None = None,
        stolen_cost: float = 0.0,
        gold_cost: float = 0.0,
        maxhp_cost: float = 0.0,
        conf_skip: float = 1.0,
        sh: bool = False,
        force_potions: bool = True,
        compile_net: bool = False,
    ):
        self.net = net
        self.roll_net = roll_net if roll_net is not None else net
        self.cover, self.futures, self.hp_cap, self.pot_cost = bool(cover), int(futures), bool(hp_cap), float(pot_cost)
        self.stolen_cost, self.gold_cost, self.maxhp_cost = float(stolen_cost), float(gold_cost), float(maxhp_cost)
        self.greedy_from = 1 << 30 if greedy_from is None else int(greedy_from)
        self.conf_skip = float(conf_skip)
        self.sh = bool(sh)
        self.force_potions = bool(force_potions)
        self.compile_net = bool(compile_net and DEV.type == "cuda")
        self.exact = None if not exact_turn else {**EXACT_TURN, **(exact_turn if isinstance(exact_turn, dict) else {})}
        self.M, self.K = (sts2.names()["max_m"] if self.cover else M), K
        self.leaf_turns = LEAF_TURNS if leaf_turns is None else leaf_turns
        self.roll_cap = 60 * self.leaf_turns if self.leaf_turns < 100 else 400
        self.max_steps = max_steps
        self.roots, self.groups = roots, groups
        self.threads = threads or max(2, available_cpus() - 1)
        self.stats: dict = {}
        self.details: np.ndarray | None = None
        self.cuda = DEV.type == "cuda"
        self.record = record
        self.dist = bool(getattr(net, "heads", False))
        self.val_w = NC if self.dist else 1
        self._runs: list = []
        self._bufs: list[_HostBuffers] = []
        self._stream_groups: list[dict] | None = None
        self.amp = bool(amp and self.cuda)
        self.clairvoyant = bool(clairvoyant)
        self._graphs: dict = {}
        self._pool = torch.cuda.graph_pool_handle() if self.cuda else None
        self._copy = torch.cuda.Stream() if self.cuda else None
        self.use_graphs = self.cuda

    def warm(self, with_goals: bool | None = None, leaf_extra: bool = False) -> None:
        """Pre-capture CUDA graphs for BOTH default and entity-goals modes (fixing old g_dim=0 miss!)."""
        if not self.use_graphs:
            return
        if with_goals is None:
            with_goals = bool(getattr(self.net, "entity_goals", False))
        g_dim = goals_flat_dim(getattr(self.net, "n_sr", len(sts2.SETUP_RELICS))) if with_goals else 0
        fns = []
        for E_c, L_c in ((4, 32), (GRAPH_E, 64)):
            for net in {id(self.net): self.net, id(self.roll_net): self.roll_net}.values():
                fns.append(self._pol_graph(net, g_dim=g_dim, E_cap=E_c, L_cap=L_c))
            fns.append(self._val_graph(g_dim=g_dim, leaf_extra=leaf_extra, E_cap=E_c, L_cap=L_c))
        rows = self.roots * (16 if self.cover else self.M) * max(self.K, self.futures, 1)
        top = next((B for B in BUCKETS if B >= rows), BUCKETS[-1])
        # Warm zero_dec, sparse-dec, AND full-dec graphs so 0 mid-run 150ms captures occur!
        targets = []
        for f in fns:
            targets.append(f)
            if f.zero_dec is not None:
                targets.append(f.zero_dec)
            if f.full is not None:
                targets.append(f.full)
        for fn in targets:
            for B in fn.buckets:
                if B <= top:
                    fn._capture(B)
        torch.cuda.synchronize()

    def _pol_graph(self, net, g_dim: int = 0, E_cap: int = GRAPH_E, L_cap: int = 64) -> _SearchGraphFn:
        use_g = g_dim > 0 and getattr(net, "entity_goals", False)
        key = ("pol", id(net), g_dim if use_g else 0, E_cap, L_cap)
        if key not in self._graphs:
            M, amp = self.M, self.amp
            n_sr = getattr(net, "n_sr", len(sts2.SETUP_RELICS))
            if use_g:
                def fn_dec(o, m, u, g_in, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    with amp_ctx(amp, DEV):
                        lg = net(o, m, value=False, goals=_unpack_goals(g_in, n_sr), E=E_cap, L=L_cap, **shp)[0]
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)

                def fn_nodec(o, m, u, g_in):
                    with amp_ctx(amp, DEV):
                        lg = net(o, m, value=False, goals=_unpack_goals(g_in, n_sr), E=E_cap, L=L_cap, has_dec=False)[0]
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)

                c_min = 32 if self.compile_net else 0
                self._graphs[key] = _SearchGraphFn(
                    fn_dec, True, self._pool, with_u=True, g_dim=g_dim,
                    full=_SearchGraphFn(fn_dec, True, self._pool, with_u=True, g_dim=g_dim),
                    zero_dec=_SearchGraphFn(fn_nodec, True, self._pool, with_u=True, g_dim=g_dim, compile_min_b=c_min),
                )
            else:
                def fn_dec(o, m, u, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    with amp_ctx(amp, DEV):
                        lg = net(o, m, value=False, E=E_cap, L=L_cap, **shp)[0]
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)

                def fn_nodec(o, m, u):
                    with amp_ctx(amp, DEV):
                        lg = net(o, m, value=False, E=E_cap, L=L_cap, has_dec=False)[0]
                    pr = torch.softmax(lg.float(), 1)
                    act = _sample(pr, u)
                    tp, ti = pr.topk(M, 1)
                    return torch.cat([ti.float(), tp, act.float().unsqueeze(1)], 1)

                c_min = 32 if self.compile_net else 0
                self._graphs[key] = _SearchGraphFn(
                    fn_dec, True, self._pool, with_u=True,
                    full=_SearchGraphFn(fn_dec, True, self._pool, with_u=True),
                    zero_dec=_SearchGraphFn(fn_nodec, True, self._pool, with_u=True, compile_min_b=c_min),
                )
        return self._graphs[key]

    def _val_graph(self, g_dim: int = 0, leaf_extra: bool = False, E_cap: int = GRAPH_E, L_cap: int = 64) -> _SearchGraphFn:
        use_g = g_dim > 0 and getattr(self.net, "entity_goals", False)
        le = bool(leaf_extra and use_g and self.dist)
        key = ("val", g_dim if use_g else 0, le, E_cap, L_cap)
        if key not in self._graphs:
            net, amp = self.net, self.amp
            n_sr = getattr(net, "n_sr", len(sts2.SETUP_RELICS))
            if use_g:
                def fn_dec(o, m, g_in, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    gs = _unpack_goals(g_in, n_sr)
                    with amp_ctx(amp, DEV):
                        if le:
                            v = net.leaf_out(o, goals=gs, E=E_cap, L=L_cap, **shp)
                        elif self.dist:
                            v = torch.softmax(net.heads_out(o, goals=gs, E=E_cap, L=L_cap, **shp), 1)
                        else:
                            v = net(o, None, policy=False, goals=gs, E=E_cap, L=L_cap, **shp)[1].float()
                    return v.float() if (self.dist or le) else v.unsqueeze(1)

                def fn_nodec(o, m, g_in):
                    gs = _unpack_goals(g_in, n_sr)
                    with amp_ctx(amp, DEV):
                        if le:
                            v = net.leaf_out(o, goals=gs, E=E_cap, L=L_cap, has_dec=False)
                        elif self.dist:
                            v = torch.softmax(net.heads_out(o, goals=gs, E=E_cap, L=L_cap, has_dec=False), 1)
                        else:
                            v = net(o, None, policy=False, goals=gs, E=E_cap, L=L_cap, has_dec=False)[1].float()
                    return v.float() if (self.dist or le) else v.unsqueeze(1)

                c_min = 32 if self.compile_net else 0
                self._graphs[key] = _SearchGraphFn(
                    fn_dec, False, self._pool, g_dim=g_dim,
                    full=_SearchGraphFn(fn_dec, False, self._pool, g_dim=g_dim),
                    zero_dec=_SearchGraphFn(fn_nodec, False, self._pool, g_dim=g_dim, compile_min_b=c_min),
                )
            else:
                def fn_dec(o, m, rows=None):
                    shp = dict(has_dec=True) if rows is None else dict(rows=rows.clamp(min=0), rows_w=(rows >= 0).float())
                    with amp_ctx(amp, DEV):
                        v = torch.softmax(net.heads_out(o, E=E_cap, L=L_cap, **shp), 1) if self.dist else net(o, None, policy=False, E=E_cap, L=L_cap, **shp)[1].float()
                    return v.float() if self.dist else v.unsqueeze(1)

                def fn_nodec(o, m):
                    with amp_ctx(amp, DEV):
                        v = torch.softmax(net.heads_out(o, E=E_cap, L=L_cap, has_dec=False), 1) if self.dist else net(o, None, policy=False, E=E_cap, L=L_cap, has_dec=False)[1].float()
                    return v.float() if self.dist else v.unsqueeze(1)

                c_min = 32 if self.compile_net else 0
                self._graphs[key] = _SearchGraphFn(
                    fn_dec, False, self._pool,
                    full=_SearchGraphFn(fn_dec, False, self._pool),
                    zero_dec=_SearchGraphFn(fn_nodec, False, self._pool, compile_min_b=c_min),
                )
        return self._graphs[key]

    def _run_eager(self, fn, obs_np, obs_t, mask_t=None, u_t=None, g_t=None):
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

    def _upload(self, G, n_pol: int, n_val: int, plans: list, track_scen: bool = False):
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
    def _evaluate(self, G, n_pol: int, n_val: int, goals_t=None, g_flat_t=None, leaf_extra: bool = False) -> None:
        M = self.M
        vw = (NC + 1) if leaf_extra else self.val_w
        if self.use_graphs:
            g_dim = int(g_flat_t.shape[1]) if g_flat_t is not None else 0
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
                vplan = vfn.rows_plan((vk_arr[::-1] & 2) != 0)
            # Zero-copy fast path when single-bucket & non-split (skips 29 MB GPU obs alloc + D2D copy, incl. entity_goals!)
            p_rk = calls[0][2][0] if (n_pol > 0 and len(calls) == 1 and len(calls[0][2]) == 1) else False
            pol_fast = (
                n_pol > 0 and len(calls) == 1 and calls[0][1].all()
                and len(calls[0][2]) == 1
                and ((isinstance(p_rk, str) and p_rk == "zero") or p_rk is None)
            )
            v_rk = vplan[0] if (n_val > 0 and len(vplan) == 1) else False
            val_fast = (
                n_val > 0 and len(vplan) == 1
                and ((isinstance(v_rk, str) and v_rk == "zero") or v_rk is None)
            )
            if (n_pol == 0 or pol_fast) and (n_val == 0 or val_fast):
                ok = True
                if n_pol:
                    p_sc = G["pol_scen_t"][:n_pol].to(DEV, non_blocking=True).long() if (calls[0][0].g_dim > 0 and g_flat_t is not None) else None
                    ok = calls[0][0].call_host_direct(
                        G["obs_t"][:n_pol], G["pol_mask_t"][:n_pol], G["pol_u_t"][:n_pol],
                        G["pol_out_t"], g_flat_t=g_flat_t, scen_idx=p_sc, rk=p_rk,
                    )
                if ok and n_val:
                    s = G["shared"]
                    v_sc = G["val_scen_t"][:n_val].to(DEV, non_blocking=True).long().flip(0) if (vfn.g_dim > 0 and g_flat_t is not None) else None
                    ok = vfn.call_host_direct(
                        G["obs_t"][s - n_val:s], None, None,
                        G["val_out_t"], g_flat_t=g_flat_t, scen_idx=v_sc, rk=v_rk, flip_out=True,
                    )
                if ok:
                    G["event"].record()
                    return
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
            return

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
                    with amp_ctx(self.amp, DEV):
                        lg = net(o, m, value=False, **({"goals": goals} if use_g and goals is not None else {}), **shape)[0]
                    p = torch.softmax(lg.float(), 1)
                    tp, ti = p.topk(M, 1)
                    return torch.cat([ti.float(), tp, _sample(p, u).float().unsqueeze(1)], 1)
                return pol

            res = self._run_eager(pol_fn(self.roll_net), G["obs"][:n_pol], obs, mask, u, pg)
            if self.roll_net is not self.net:
                ir = np.flatnonzero((G["pol_kind"][:n_pol] & 1) == 0)
                if len(ir):
                    ir_t = torch.from_numpy(ir).to(DEV)
                    pg_r = None if pg is None else {k: v[ir_t] for k, v in pg.items()}
                    res[ir_t] = self._run_eager(pol_fn(self.net), G["obs"][ir], obs[ir_t], mask[ir_t], u[ir_t], pg_r)
            G["pol_out_t"][:n_pol].copy_(res, non_blocking=True)

        if n_val:
            s = G["shared"]
            vo_np = G["obs"][s - n_val:s][::-1]
            vo = G["obs_t"][s - n_val:s].to(DEV, non_blocking=True).flip(0)
            vg = None
            if goals_t is not None:
                vs = torch.from_numpy(G["val_scen"][:n_val].astype(np.int64)).to(DEV, non_blocking=True)
                vg = {k: v[vs] for k, v in goals_t.items()}
            use_g = getattr(self.net, "entity_goals", False)

            def val(o, m, goals=None, **shape):
                with amp_ctx(self.amp, DEV):
                    if leaf_extra:
                        return self.net.leaf_out(o, goals=goals if use_g else None, **shape).float()
                    if self.dist:
                        return torch.softmax(self.net.heads_out(o, **({"goals": goals} if use_g and goals is not None else {}), **shape).float(), 1)
                    return self.net(o, None, policy=False, **({"goals": goals} if use_g and goals is not None else {}), **shape)[1].float().unsqueeze(1)

            G["val_out_t"][:n_val].copy_(self._run_eager(val, vo_np, vo, g_t=vg).view(n_val, vw), non_blocking=True)
        if self.cuda:
            G["event"].record()

    @staticmethod
    def _advance(G, pol=None, val=None, track_scen: bool = False):
        if track_scen:
            return G["eng"].advance_shared(G["obs"], G["pol_mask"], G["pol_kind"], G["pol_u"], G["val_kind"], pol, val, G["pol_scen"], G["val_scen"])
        return G["eng"].advance_shared(G["obs"], G["pol_mask"], G["pol_kind"], G["pol_u"], G["val_kind"], pol, val)

    def _prep_worth_goals(self, n_scen: int, worth, goals, max_hps=None):
        if worth is None and goals is not None and max_hps is not None and self.dist:
            worth = H.goals_to_worth(goals, max_hps)
        wt = None
        has_extra = False
        if worth is not None and any(w is not None for w in worth):
            if not self.dist:
                raise ValueError("a worth table needs an outcome-head network")
            assert len(worth) == n_scen, (len(worth), n_scen)
            has_extra = bool(H.WORTH_EXTRA) and any(w is not None and (w.get("global_w") is not None or w.get("relic_goals") is not None) for w in worth)
            wt = np.stack([H.worth_row(w, with_extra=has_extra) for w in worth])
        goals_t = g_flat_t = None
        if goals is not None and (getattr(self.net, "entity_goals", False) or getattr(self.roll_net, "entity_goals", False)):
            goals_t = {k: torch.as_tensor(v, dtype=torch.float32, device=DEV) for k, v in goals.items()}
            g_flat_t = _pack_goals(goals_t)
        leaf_extra = bool(has_extra and goals_t is not None and self.dist and getattr(self.net, "entity_goals", False))
        run_val_w = (NC + 1) if leaf_extra else self.val_w
        return wt, goals_t, g_flat_t, leaf_extra, run_val_w

    def _drive_groups(self, groups: list[dict], nj: int, goals_t, g_flat_t, leaf_extra: bool) -> np.ndarray:
        track_scen = goals_t is not None or any(G.get("goals_t") is not None for G in groups)
        for G in groups:
            gt_g = G.get("goals_t", goals_t)
            gf_g = G.get("g_flat_t", g_flat_t)
            G["n_pol"], G["n_val"] = self._advance(G, track_scen=track_scen)
            self._evaluate(G, G["n_pol"], G["n_val"], goals_t=gt_g, g_flat_t=gf_g, leaf_extra=leaf_extra)
        active = list(groups)
        while active:
            for G in list(active):
                if self.cuda:
                    G["event"].synchronize()
                npol, nval = G["n_pol"], G["n_val"]
                G["n_pol"], G["n_val"] = self._advance(G, G["pol_out"][:npol], G["val_out"][:nval].reshape(-1), track_scen=track_scen)
                if G["n_pol"] == 0 and G["n_val"] == 0:
                    assert G["eng"].finished()
                    active.remove(G)
                    continue
                gt_g = G.get("goals_t", goals_t)
                gf_g = G.get("g_flat_t", g_flat_t)
                self._evaluate(G, G["n_pol"], G["n_val"], goals_t=gt_g, g_flat_t=gf_g, leaf_extra=leaf_extra)
        self._runs = [(G["idx"], G["eng"]) for G in groups]
        out = np.zeros((nj, 9), np.float32)
        det = np.zeros((nj, sts2.DETAILS_COLS), np.float32)
        tot = collections.Counter()
        for G in groups:
            r = np.zeros((len(G["idx"]), 9), np.float32)
            G["eng"].results(r)
            out[G["idx"]] = r
            d = np.zeros((len(G["idx"]), sts2.DETAILS_COLS), np.float32)
            G["eng"].job_details(d)
            det[G["idx"]] = d
            tot.update(G["eng"].stats())
        self.details = det
        self.stats = dict(tot)
        return out

    def _engine_kwargs(self, run_val_w: int, wt) -> dict:
        kw = dict(
            m=self.M, k=self.K, roll_cap=self.roll_cap, max_steps=self.max_steps,
            win=H.WIN, loss=H.LOSS, hp_bonus=H.HP_BONUS, record=self.record,
            leaf_turns=self.leaf_turns, turn_cap=H.TURN_CAP, val_w=run_val_w, worth=wt,
            cover=self.cover, futures=self.futures, hp_cap=self.hp_cap, pot_cost=self.pot_cost,
            greedy_from=self.greedy_from, stolen_cost=self.stolen_cost, gold_cost=self.gold_cost,
            maxhp_cost=self.maxhp_cost, conf_skip=self.conf_skip, sh=self.sh,
            force_potions=self.force_potions,
        )
        if self.exact is not None:
            kw["exact"] = True
            for k, v in self.exact.items():
                kw["ex_" + k] = v
        return kw

    def run(self, scenarios, job_scen, job_seed, starts=None, worth=None, goals=None) -> np.ndarray:
        if isinstance(scenarios, dict):
            scenarios = [scenarios]
        max_hps = [float(s.get("max_hp", 80)) if isinstance(s, dict) else 80.0 for s in scenarios]
        wt, goals_t, g_flat_t, leaf_extra, run_val_w = self._prep_worth_goals(len(scenarios), worth, goals, max_hps=max_hps)
        job_scen = np.ascontiguousarray(job_scen, np.uint32)
        job_seed = np.ascontiguousarray(job_seed, np.uint64)
        nj = len(job_scen)
        sj = [s if isinstance(s, str) else json.dumps(s) for s in scenarios]
        if nj > self.roots and len(scenarios) > 1 and isinstance(scenarios[0], dict):
            sc_prio = [(2 if "BOSS" in s.get("encounter", "") else (1 if "ELITE" in s.get("encounter", "") else 0)) * 10 + int(s.get("act", 0)) for s in scenarios]
            order = np.argsort([-sc_prio[int(s)] for s in job_scen], kind="stable")
        else:
            order = np.arange(nj)

        kw = self._engine_kwargs(run_val_w, wt)
        n_grp = self.groups if nj >= 4 else 1
        groups = []
        for gi in range(n_grp):
            idx = order[gi::n_grp]
            if len(idx) == 0:
                continue
            n_roots = max(1, self.roots // n_grp)
            eng = sts2._SearchEngine(
                sj, job_scen[idx], job_seed[idx], n_roots=n_roots,
                threads=self.threads,
                starts=starts, clairvoyant=self.clairvoyant, **kw,
            )
            groups.append(self._wrap_group(gi, eng, idx, run_val_w))
        return self._drive_groups(groups, nj, goals_t, g_flat_t, leaf_extra)

    def run_from_macro(self, macro_env, idxs, worth=None, goals=None) -> np.ndarray:
        """Zero-JSON FastSearch directly from Rust `BatchMacroEnv` combat indices."""
        idxs_l = [int(i) for i in idxs]
        nj = len(idxs_l)
        if nj == 0:
            self.details = np.zeros((0, sts2.DETAILS_COLS), np.float32)
            return np.zeros((0, 9), np.float32)
        max_hps = np.asarray(macro_env.summary()["max_hp"], np.float32)[idxs_l]
        wt, goals_t, g_flat_t, leaf_extra, run_val_w = self._prep_worth_goals(nj, worth, goals, max_hps=max_hps)
        kw = self._engine_kwargs(run_val_w, wt)
        if nj > self.roots:
            meta = {ei: (k, act) for ei, k, act, _ in macro_env.pending_combat_meta(idxs_l)}
            order = np.argsort([-(meta.get(ei, (0, 0))[0] * 10 + meta.get(ei, (0, 0))[1]) for ei in idxs_l], kind="stable")
        else:
            order = np.arange(nj, dtype=np.int64)
        n_grp = self.groups if nj >= 4 else 1
        groups = []
        for gi in range(n_grp):
            local_idx = order[gi::n_grp]
            sub_idxs = [idxs_l[int(i)] for i in local_idx]
            sub_wt = wt[local_idx] if wt is not None else None
            kw_g = {**kw, "worth": sub_wt}
            n_roots = max(1, self.roots // n_grp)
            eng = sts2._SearchEngine.from_macro(
                macro_env, sub_idxs, n_roots=n_roots,
                threads=self.threads,
                **kw_g,
            )
            G = self._wrap_group(gi, eng, local_idx, run_val_w)
            if goals_t is not None:
                li_t = torch.from_numpy(local_idx).to(DEV)
                G["goals_t"] = {k: v[li_t] for k, v in goals_t.items()}
                G["g_flat_t"] = g_flat_t[li_t] if g_flat_t is not None else None
            groups.append(G)
        return self._drive_groups(groups, nj, goals_t, g_flat_t, leaf_extra)

    def stream_open(self, n_groups: int | None = None, leaf_extra: bool | None = None) -> None:
        """Open (or reset) persistent streaming Rust SearchEngines for zero-wave-barrier macro runs."""
        ng = max(1, int(self.groups if n_groups is None else n_groups))
        is_eg = bool(getattr(self.net, "entity_goals", False) or getattr(self.roll_net, "entity_goals", False))
        if leaf_extra is None:
            leaf_extra = bool(self.dist and getattr(self.net, "entity_goals", False) and H.WORTH_EXTRA)
        stream_val_w = (NC + 1) if leaf_extra else self.val_w
        if (
            self._stream_groups is not None
            and len(self._stream_groups) == ng
            and getattr(self, "_stream_val_w", None) == stream_val_w
        ):
            self.stream_clear()
            return
        self._stream_val_w = stream_val_w
        self._stream_leaf_extra = bool(leaf_extra)
        self._stream_is_eg = is_eg
        kw = self._engine_kwargs(stream_val_w, None)
        kw.pop("record", None)
        kw.pop("worth", None)
        n_roots = max(1, self.roots // ng)
        g_dim = goals_flat_dim(getattr(self.net, "n_sr", len(sts2.SETUP_RELICS))) if is_eg else 0
        groups = []
        for gi in range(ng):
            eng = sts2._SearchEngine.streaming(n_roots=n_roots, threads=self.threads, **kw)
            G = self._wrap_group(gi, eng, np.zeros(0, np.int64), stream_val_w)
            G["in_gpu"] = False
            G["need_kick"] = False
            G["g_dim"] = g_dim
            G["g_flat_buf"] = torch.zeros((256, g_dim), dtype=torch.float32, device=DEV) if is_eg else None
            G["goals_buf"] = None
            groups.append(G)
        self._stream_groups = groups

    def stream_clear(self) -> None:
        if not self._stream_groups:
            return
        for G in self._stream_groups:
            if G.get("in_gpu") and self.cuda:
                G["event"].synchronize()
            G["eng"].clear_streaming()
            G["n_pol"] = 0
            G["n_val"] = 0
            G["in_gpu"] = False
            G["need_kick"] = False

    def stream_active(self) -> int:
        if not self._stream_groups:
            return 0
        return sum(int(G["eng"].active_count()) for G in self._stream_groups)

    def stream_enqueue(self, macro_env, idxs, worth=None, goals=None) -> int:
        """Enqueue macro combats across persistent streaming groups, load-balanced by active count."""
        idxs_l = [int(i) for i in idxs]
        nj = len(idxs_l)
        if nj == 0:
            return 0
        if self._stream_groups is None:
            self.stream_open()
        assert self._stream_groups is not None
        max_hps = np.asarray(macro_env.summary()["max_hp"], np.float32)[idxs_l]
        if goals is None and self._stream_is_eg:
            goals = H.sample_goals(np.random.default_rng(0), nj, sts2.SETUP_RELICS, mode="macro")
        wt, goals_t, g_flat_t, _, _ = self._prep_worth_goals(nj, worth, goals, max_hps=max_hps)
        ng = len(self._stream_groups)
        counts = [int(G["eng"].active_count()) for G in self._stream_groups]
        buckets: list[list[int]] = [[] for _ in range(ng)]
        for pos in range(nj):
            gi = int(np.argmin(counts))
            buckets[gi].append(pos)
            counts[gi] += 1
        total = 0
        for gi, pos_list in enumerate(buckets):
            if not pos_list:
                continue
            G = self._stream_groups[gi]
            si0 = int(G["eng"].scen_len())
            sub_idxs = [idxs_l[p] for p in pos_list]
            sub_wt = np.ascontiguousarray(wt[pos_list]) if wt is not None else None
            added = int(G["eng"].enqueue_from_macro(macro_env, sub_idxs, worth=sub_wt))
            total += added
            if self._stream_is_eg and g_flat_t is not None and goals_t is not None:
                need = si0 + added
                buf = G["g_flat_buf"]
                if buf is None or buf.shape[0] < need:
                    new_cap = max(256, 1 << (need - 1).bit_length())
                    nb = torch.zeros((new_cap, G["g_dim"]), dtype=torch.float32, device=DEV)
                    if buf is not None and si0 > 0:
                        nb[:si0].copy_(buf[:si0])
                    G["g_flat_buf"] = buf = nb
                li_t = torch.as_tensor(pos_list, dtype=torch.long, device=DEV)
                buf[si0:need].copy_(g_flat_t[li_t])
                if not self.use_graphs:
                    gb = G["goals_buf"]
                    if gb is None or next(iter(gb.values())).shape[0] < need:
                        new_cap = max(256, 1 << (need - 1).bit_length())
                        ngb = {k: torch.zeros((new_cap,) + v.shape[1:], dtype=v.dtype, device=DEV) for k, v in goals_t.items()}
                        if gb is not None and si0 > 0:
                            for k in ngb:
                                ngb[k][:si0].copy_(gb[k][:si0])
                        G["goals_buf"] = gb = ngb
                    for k, v in goals_t.items():
                        gb[k][si0:need].copy_(v[li_t])
            if not G["in_gpu"] and G["n_pol"] == 0 and G["n_val"] == 0:
                G["need_kick"] = True
        return total

    def stream_step_until_done(self, min_done: int = 1) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray]:
        """Advance persistent streaming groups until >=min_done combats finish (or queue empties), keeping GPU overlapped."""
        assert self._stream_groups is not None
        done_eis: list[int] = []
        done_ocs: list[np.ndarray] = []
        done_hps: list[np.ndarray] = []
        done_det: list[np.ndarray] = []
        track = bool(self._stream_is_eg)
        le = bool(self._stream_leaf_extra)
        target = max(1, int(min_done))

        def _collect(G) -> None:
            eis, ocs, hps, det = G["eng"].drain_done()
            if eis:
                done_eis.extend(eis)
                done_ocs.append(np.asarray(ocs, np.int8))
                done_hps.append(np.asarray(hps, np.int32))
                done_det.append(np.asarray(det, np.float32))

        def _eval_g(G) -> None:
            gf = G["g_flat_buf"] if track else None
            gt = G["goals_buf"] if (track and not self.use_graphs) else None
            self._evaluate(G, G["n_pol"], G["n_val"], goals_t=gt, g_flat_t=gf, leaf_extra=le)

        for G in self._stream_groups:
            if G["need_kick"]:
                G["need_kick"] = False
                if G["eng"].active_count() > 0:
                    G["n_pol"], G["n_val"] = self._advance(G, None, None, track_scen=track)
                    _collect(G)
                    if G["n_pol"] > 0 or G["n_val"] > 0:
                        _eval_g(G)
                        G["in_gpu"] = True

        while len(done_eis) < target:
            any_work = False
            for G in self._stream_groups:
                if G["in_gpu"]:
                    any_work = True
                    if self.cuda:
                        G["event"].synchronize()
                    G["in_gpu"] = False
                    npol, nval = G["n_pol"], G["n_val"]
                    G["n_pol"], G["n_val"] = self._advance(G, G["pol_out"][:npol], G["val_out"][:nval].reshape(-1), track_scen=track)
                    _collect(G)
                    if G["n_pol"] > 0 or G["n_val"] > 0:
                        _eval_g(G)
                        G["in_gpu"] = True
                elif G["eng"].active_count() > 0:
                    any_work = True
                    G["n_pol"], G["n_val"] = self._advance(G, None, None, track_scen=track)
                    _collect(G)
                    if G["n_pol"] > 0 or G["n_val"] > 0:
                        _eval_g(G)
                        G["in_gpu"] = True
            if not any_work or self.stream_active() == 0:
                break

        if not done_eis:
            return [], np.zeros(0, np.int8), np.zeros(0, np.int32), np.zeros((0, sts2.DETAILS_COLS), np.float32)
        return done_eis, np.concatenate(done_ocs), np.concatenate(done_hps), np.concatenate(done_det, axis=0)

    def _wrap_group(self, gi: int, eng, idx: np.ndarray, run_val_w: int) -> dict:
        shared = eng.shared_rows()
        while len(self._bufs) <= gi:
            self._bufs.append(_HostBuffers(self.cuda))
        B = self._bufs[gi]
        B.ensure(shared, 2 * self.M + 1, run_val_w)
        G = dict(eng=eng, idx=idx, n_pol=0, n_val=0, shared=shared)
        for name, arr in B.a.items():
            G[name], G[name + "_t"] = arr, B.t[name]
        if self.cuda:
            G["event"] = torch.cuda.Event()
        return G

    def decide(self, scenario, sim, seed: int = 0, worth=None, goals=None) -> dict:
        if self.clairvoyant:
            raise RuntimeError("FastSearch(clairvoyant=True) is diagnostic only")
        old = (self.max_steps, self.record)
        self.max_steps, self.record = 1, True
        try:
            self.run([scenario], np.zeros(1, np.uint32), np.array([seed], np.uint64), starts=[sim], worth=None if worth is None else [worth], goals=goals)
            acts, searched, opts, p, q, legal, exact = self._runs[0][1].moves(0)
        finally:
            self.max_steps, self.record = old
        W = self.M
        return dict(
            action=int(acts[0]), searched=bool(searched[0]), opts=opts[0, :W].tolist(),
            p=p[0, :W].tolist(), q=q[0, :W].tolist(), legal=legal[0, :W].astype(bool).tolist(), exact=bool(exact[0]),
        )
