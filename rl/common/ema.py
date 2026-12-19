from __future__ import annotations

import copy

import torch
import torch.nn as nn


class EMA:
    """Fast GPU `torch._foreach` exponential moving average wrapper."""

    def __init__(self, model: nn.Module, decay: float = 0.992):
        self.decay = float(decay)
        self.step = 0
        self.model = copy.deepcopy(model).eval()
        self.module = self.model
        for p in self.model.parameters():
            p.requires_grad_(False)
        self._src = list(model.parameters())
        self._dst = list(self.model.parameters())

    @torch.no_grad()
    def update(self, _model: nn.Module | None = None) -> None:
        self.step += 1
        d = min(self.decay, (1.0 + self.step) / (10.0 + self.step))
        torch._foreach_mul_(self._dst, d)
        torch._foreach_add_(self._dst, self._src, alpha=1.0 - d)
