import os
import sys

import numpy as np
import torch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sts2  # noqa: E402
import heads as H  # noqa: E402
from model import DEV, load  # noqa: E402


class Predictor:
    def __init__(self, ckpt, batch=4096):
        self.net = load(ckpt) if isinstance(ckpt, str) else ckpt
        assert getattr(self.net, "heads", False), "the predictor needs an outcome-head network"
        self.batch = batch

    @torch.no_grad()
    def fight_start(self, scenarios, shuffles=8, seed=1000):
        if not scenarios:
            return np.zeros((0, H.NC))
        starts = sts2.FightStarts(scenarios)
        # all shuffles in one forward pass: one host sync per batch instead of one per shuffle
        o = np.concatenate([starts.observe(seed + s)[0].copy() for s in range(shuffles)])
        n = len(scenarios)
        out = np.empty((len(o), H.NC))
        for b in range(0, len(o), self.batch):
            ol = self.net.heads_out(torch.from_numpy(o[b:b + self.batch]).to(DEV))
            out[b:b + self.batch] = torch.softmax(ol.float(), 1).cpu().numpy()
        P = out.reshape(shuffles, n, H.NC).mean(0)
        return P
