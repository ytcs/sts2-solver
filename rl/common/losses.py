from __future__ import annotations

import math

import torch
import torch.nn.functional as F


def cosine_lr(step: int, total_steps: int, base_lr: float, min_frac: float = 0.05) -> float:
    frac = min(1.0, max(0.0, step / max(1, total_steps)))
    return base_lr * max(min_frac, 0.5 * (1.0 + math.cos(math.pi * frac)))


def hl_gauss(y: torch.Tensor, centers: torch.Tensor, lo: float = -1.0, hi: float = 1.5, sigma: float = 0.04) -> torch.Tensor:
    """Histogram-Loss Gaussian soft target over bin centers (matches Imany/Farebrother HL-Gauss)."""
    step = (hi - lo) / centers.numel()
    edges = torch.linspace(lo, hi, centers.numel() + 1, device=y.device, dtype=torch.float32)
    yc = y.float().clamp(lo, hi).unsqueeze(-1)
    cdf = 0.5 * (1.0 + torch.erf((edges - yc) / (sigma * math.sqrt(2.0))))
    probs = (cdf[..., 1:] - cdf[..., :-1]).clamp(min=1e-8)
    return probs / probs.sum(dim=-1, keepdim=True)


def masked_logp(logits: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    return F.log_softmax(logits.float().masked_fill(~mask.bool(), -1e9), dim=-1)


def ppo_clip_loss(adv: torch.Tensor, new_lp: torch.Tensor, old_lp: torch.Tensor, clip: float, weight: torch.Tensor | None = None) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    ratio = (new_lp - old_lp).exp()
    surr = torch.maximum(-adv * ratio, -adv * ratio.clamp(1.0 - clip, 1.0 + clip))
    kl = old_lp - new_lp
    clipfrac = ((ratio - 1.0).abs() > clip).float()
    if weight is not None:
        w = weight.float()
        denom = w.sum().clamp(min=1.0)
        return (surr * w).sum() / denom, (kl * w).sum() / denom, (clipfrac * w).sum() / denom
    return surr.mean(), kl.mean(), clipfrac.mean()


def branchless_group_norm(values: torch.Tensor, group_ids: torch.Tensor, mask: torch.Tensor, n_groups: int = 6, min_count: int = 16, std_floor: float = 0.05) -> torch.Tensor:
    """Zero-sync GPU per-group normalization (eliminates 13 blocking `.item()` CUDA syncs/minibatch!)."""
    m_f = mask.float()
    g_cnt = m_f.sum().clamp(min=1.0)
    g_mean = (values * m_f).sum() / g_cnt
    g_var = (((values - g_mean) ** 2) * m_f).sum() / g_cnt
    g_std = g_var.sqrt().clamp(min=std_floor)

    gid = group_ids.long().clamp(0, n_groups - 1)
    cnt = torch.zeros(n_groups, device=values.device, dtype=torch.float32)
    s1 = torch.zeros(n_groups, device=values.device, dtype=torch.float32)
    s2 = torch.zeros(n_groups, device=values.device, dtype=torch.float32)
    cnt.scatter_add_(0, gid, m_f)
    s1.scatter_add_(0, gid, values * m_f)
    s2.scatter_add_(0, gid, (values * values) * m_f)

    safe_c = cnt.clamp(min=1.0)
    mean_g = s1 / safe_c
    std_g = (s2 / safe_c - mean_g * mean_g).clamp(min=0.0).sqrt().clamp(min=std_floor)
    use_g = cnt >= float(min_count)
    eff_mean = torch.where(use_g, mean_g, g_mean)[gid]
    eff_std = torch.where(use_g, std_g, g_std)[gid]
    return torch.where(mask.bool(), (values - eff_mean) / eff_std, torch.zeros_like(values))


def kl_anchor_loss(lp: torch.Tensor, ref_lp: torch.Tensor, mask: torch.Tensor, mode: str = "forward", weight: torch.Tensor | None = None) -> torch.Tensor:
    om = mask.float()
    if mode == "forward":
        kl = ((ref_lp.exp() * om) * (ref_lp - lp).clamp(-20.0, 20.0)).sum(dim=-1)
    elif mode == "sym":
        k_fwd = ((ref_lp.exp() * om) * (ref_lp - lp).clamp(-20.0, 20.0)).sum(dim=-1)
        k_rev = ((lp.exp() * om) * (lp - ref_lp).clamp(-20.0, 20.0)).sum(dim=-1)
        kl = 0.5 * (k_fwd + k_rev)
    else:
        kl = ((lp.exp() * om) * (lp - ref_lp).clamp(-20.0, 20.0)).sum(dim=-1)
    if weight is not None:
        w = weight.float()
        return (kl * w).sum() / w.sum().clamp(min=1.0)
    return kl.mean()


def z_loss(logits: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    om = mask.float()
    lg_m = logits.float().masked_fill(~mask.bool(), 0.0)
    return (lg_m * lg_m).sum() / om.sum().clamp(min=1.0)
