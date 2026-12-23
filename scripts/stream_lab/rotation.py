"""Optional fused rotary embedding for the exact pinned 128-wide head.

Keep the angular table and intermediates in float64. Avoid the intermediate
full-sized complex casts and the extra round trip to GPU global memory.
Use the portable PyTorch path unless this option is explicitly selected.
"""

import torch
import triton
import triton.language as tl


@triton.jit
def _rotate_pair(
    q,
    k,
    table,
    out_q,
    out_k,
    q_scale,
    k_scale,
    q_weight,
    k_weight,
    NORM: tl.constexpr,
    HEADS: tl.constexpr,
    PAIRS: tl.constexpr,
    VECTORS: tl.constexpr,
):
    # Each tile is one complete patch of the video in all attention heads.
    token = tl.program_id(0)
    idx = tl.arange(0, VECTORS)
    mask = idx < HEADS * PAIRS
    x = 2 * (token * HEADS * PAIRS + idx)
    w = 2 * (token * PAIRS + idx % PAIRS)
    co = tl.load(table + w)
    si = tl.load(table + w + 1)
    qr = tl.load(q + x, mask, other=0).to(tl.float64)
    qi = tl.load(q + x + 1, mask, other=0).to(tl.float64)
    kr = tl.load(k + x, mask, other=0).to(tl.float64)
    ki = tl.load(k + x + 1, mask, other=0).to(tl.float64)
    if NORM:
        # Preserve both rounding points in WanRMSNorm.forward. The scalar
        # inverse RMS is still computed by the original torch reduction.
        uq = tl.load(q_scale + token)
        uk = tl.load(k_scale + token)
        offset = 2 * idx
        qr = (
            ((qr.to(tl.float32) * uq).to(tl.bfloat16) * tl.load(q_weight + offset, mask, other=0))
            .to(tl.bfloat16)
            .to(tl.float64)
        )
        qi = (
            (
                (qi.to(tl.float32) * uq).to(tl.bfloat16)
                * tl.load(q_weight + offset + 1, mask, other=0)
            )
            .to(tl.bfloat16)
            .to(tl.float64)
        )
        kr = (
            ((kr.to(tl.float32) * uk).to(tl.bfloat16) * tl.load(k_weight + offset, mask, other=0))
            .to(tl.bfloat16)
            .to(tl.float64)
        )
        ki = (
            (
                (ki.to(tl.float32) * uk).to(tl.bfloat16)
                * tl.load(k_weight + offset + 1, mask, other=0)
            )
            .to(tl.bfloat16)
            .to(tl.float64)
        )
    tl.store(out_q + x, (qr * co - qi * si).to(tl.float32), mask)
    tl.store(out_q + x + 1, (qr * si + qi * co).to(tl.float32), mask)
    tl.store(out_k + x, (kr * co - ki * si).to(tl.float32), mask)
    tl.store(out_k + x + 1, (kr * si + ki * co).to(tl.float32), mask)


def rotate(q, k, phase, norms=None):
    b, t, h, d = q.shape
    assert q.is_contiguous() and k.is_contiguous() and k.shape == q.shape
    assert phase.is_contiguous() and phase.shape == (b, t, 1, d // 2)
    assert q.dtype == k.dtype == torch.bfloat16 and phase.dtype == torch.complex128
    assert (h, d) == (12, 128)
    out_q = torch.empty_like(q)
    out_k = torch.empty_like(k)
    if norms:
        scales = [
            torch.rsqrt(z.flatten(2).float().pow(2).mean(dim=-1, keepdim=True) + m.eps)
            for z, m in zip((q, k), norms)
        ]
        weights = [m.weight for m in norms]
        assert all(w.dtype == q.dtype and w.numel() == h * d and w.is_contiguous() for w in weights)
    else:
        scales = [None, None]
        weights = [None, None]
    _rotate_pair[(b * t,)](
        q,
        k,
        torch.view_as_real(phase),
        out_q,
        out_k,
        *scales,
        *weights,
        norms is not None,
        h,
        d // 2,
        1024,
        num_warps=4,
        enable_fp_fusion=False,
    )
    return out_q, out_k
