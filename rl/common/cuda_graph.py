from __future__ import annotations

from typing import Callable

import torch

from .device import DEV, amp_ctx


class BucketedGraphRunner:
    """Unified CUDA-graph inference runner with bucketed batch sizes and zero-clone output views.

    Replaces all 4 legacy CUDA-graph runners across FastSearch, Combat PPO, MacroNet, and RealCombatBackend.
    Supports arbitrary static-shape tensor/dict inputs (including `entity_goals=True` goal tensors!) and
    falls back transparently to eager execution on CPU or un-bucketed shapes.
    """

    def __init__(
        self,
        fn: Callable,
        buckets: tuple[int, ...] = (16, 64, 128, 256, 512, 1024, 2048),
        dev: torch.device = DEV,
        amp: bool = True,
        use_graphs: bool = True,
    ):
        self.fn = fn
        self.buckets = tuple(sorted(buckets))
        self.dev = dev
        self.amp = bool(amp and dev.type == "cuda")
        self.use_graphs = bool(use_graphs and dev.type == "cuda")
        self._graphs: dict[tuple, tuple[torch.cuda.CUDAGraph, list[torch.Tensor], tuple[torch.Tensor, ...]]] = {}
        self._pool = torch.cuda.graph_pool_handle() if self.use_graphs else None

    def _pick_bucket(self, n: int) -> int | None:
        for b in self.buckets:
            if n <= b:
                return b
        return None

    def warm(self, key: tuple, make_inputs: Callable[[int], list[torch.Tensor]], buckets: tuple[int, ...] | None = None) -> None:
        if not self.use_graphs:
            return
        for b in (buckets or self.buckets):
            gkey = (key, b)
            if gkey not in self._graphs:
                self._capture(gkey, make_inputs(b))

    def _capture(self, gkey: tuple, static_ins: list[torch.Tensor]):
        s = torch.cuda.Stream(device=self.dev)
        s.wait_stream(torch.cuda.current_stream(self.dev))
        with torch.cuda.stream(s), torch.no_grad(), amp_ctx(self.amp, self.dev):
            for _ in range(2):
                outs = self.fn(*static_ins)
        torch.cuda.current_stream(self.dev).wait_stream(s)

        g = torch.cuda.CUDAGraph()
        with torch.cuda.graph(g, pool=self._pool), torch.no_grad(), amp_ctx(self.amp, self.dev):
            outs = self.fn(*static_ins)
        outs_t = outs if isinstance(outs, tuple) else (outs,)
        self._graphs[gkey] = (g, static_ins, outs_t)
        return self._graphs[gkey]

    @torch.no_grad()
    def run(self, key: tuple, inputs: list[torch.Tensor], batch_size: int) -> tuple[torch.Tensor, ...]:
        """Execute `fn(*inputs)` inside a cached CUDA graph for `key` + padded bucket, returning sliced views."""
        b = self._pick_bucket(batch_size) if self.use_graphs else None
        if b is None:
            with amp_ctx(self.amp, self.dev):
                outs = self.fn(*inputs)
            return outs if isinstance(outs, tuple) else (outs,)

        gkey = (key, b)
        entry = self._graphs.get(gkey)
        if entry is None:
            static_ins = [torch.zeros((b,) + tuple(t.shape[1:]), dtype=t.dtype, device=self.dev) for t in inputs]
            for dst, src in zip(static_ins, inputs):
                dst[:batch_size].copy_(src, non_blocking=True)
            entry = self._capture(gkey, static_ins)
        else:
            _, static_ins, _ = entry
            for dst, src in zip(static_ins, inputs):
                dst[:batch_size].copy_(src, non_blocking=True)
                if batch_size < b:
                    dst[batch_size:].zero_()

        g, _, outs_t = entry
        g.replay()
        return tuple(o[:batch_size] for o in outs_t)
