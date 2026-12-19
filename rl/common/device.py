from __future__ import annotations

import os
from contextlib import nullcontext

import numpy as np
import torch

_DEV_NAME = os.environ.get("STS2_DEVICE", "cuda" if torch.cuda.is_available() else "cpu")
DEV = torch.device(_DEV_NAME)


def configure_cuda() -> None:
    if DEV.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        torch.set_float32_matmul_precision("high")
        torch._dynamo.config.cache_size_limit = 32


def amp_ctx(enabled: bool = True, dev: torch.device = DEV):
    if enabled and dev.type == "cuda":
        return torch.autocast("cuda", dtype=torch.bfloat16)
    return nullcontext()


def to_device(batch: dict[str, np.ndarray], dev: torch.device = DEV, non_blocking: bool = True) -> dict[str, torch.Tensor]:
    return {k: torch.from_numpy(v).to(dev, non_blocking=non_blocking) for k, v in batch.items()}
