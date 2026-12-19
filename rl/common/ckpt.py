from __future__ import annotations

import os
from typing import Any

import torch
import torch.nn as nn


def save_ckpt(path: str, net: nn.Module, args: dict[str, Any], extra: dict[str, Any] | None = None) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    payload: dict[str, Any] = {
        "net": {k: v.detach().cpu() for k, v in net.state_dict().items()},
        "args": dict(args),
    }
    if extra:
        payload.update(extra)
    tmp = path + ".tmp"
    torch.save(payload, tmp)
    os.replace(tmp, path)


def load_ckpt(path: str) -> dict[str, Any]:
    return torch.load(path, map_location="cpu", weights_only=False)
