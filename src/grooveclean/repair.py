"""Least-squares AR interpolation of click spans, batched across a whole channel.

For each gap an order-64 AR model is fitted to the surrounding audio and the missing samples
are chosen to minimise the model's prediction error over every window that touches the gap.
This is the interpolator GTK Wave Cleaner calls LSAR; the difference here is that the normal
equations for every span in the channel are assembled and solved as one batched tensor, so a
side with forty thousand clicks costs one kernel launch per size bucket instead of forty
thousand solves.

For stereo transfers, when a click strikes one groove wall while the companion channel is
intact across the span and locally in-phase correlated (Mid-dominant), a short symmetric
cross-channel Wiener FIR filter predicts the correlated component from the clean companion
channel and batched LSAR interpolates only the remaining Side/innovation residual. Low
coherence, anti-phase material, or simultaneous dual-wall clicks fall back to single-channel
LSAR.

The same code runs on CUDA and on CPU tensors; ``device`` only selects where.
"""

from __future__ import annotations

import math

import numpy as np
import torch

ORDER = 64
CONTEXT = 4 * ORDER  # samples of clean audio needed either side to fit the model
RIDGE = 1e-9
LAG_WINDOW = 1.0001  # white-noise correction on r[0], keeps the Toeplitz system conditioned

STEREO_HALF_WIDTH = 4  # 2*H + 1 = 9-tap non-causal cross-channel Wiener FIR
STEREO_RIDGE = 1e-3  # relative diagonal loading for the cross-channel normal equations
STEREO_COHERENCE_MIN = 0.5  # minimum zero-lag signed Pearson correlation (M-dominant)
STEREO_MIN_REF_RATIO = 0.0625  # reference AC energy >= -12 dB of target AC energy
STEREO_MAX_FILTER_NORM = 4.0  # cap ||w||_2 so a quiet companion channel cannot amplify noise

LSAR, CUBIC, UNREPAIRED, STEREO_LSAR = 0, 1, 2, 3
METHOD_NAMES = ("lsar", "cubic", "unrepaired", "stereo_lsar")

_GPU_SOLVE_ELEMS = 32_000_000
_CPU_SOLVE_ELEMS = 4_000_000


def repair(
    x: np.ndarray,
    starts: np.ndarray,
    ends: np.ndarray,
    *,
    device: torch.device,
    order: int = ORDER,
    force_cubic: np.ndarray | None = None,
    reference: np.ndarray | None = None,
    reference_starts: np.ndarray | None = None,
    reference_ends: np.ndarray | None = None,
    coherence_threshold: float = STEREO_COHERENCE_MIN,
) -> tuple[np.ndarray, np.ndarray]:
    """Return (repaired copy of ``x``, per-span method code).

    ``starts``/``ends`` must be sorted and non-overlapping. Spans without ``CONTEXT`` samples
    of room either side, or flagged in ``force_cubic``, are filled by cubic interpolation
    instead and reported as such.

    When ``reference`` is given (the companion stereo channel), spans where ``reference`` has
    no click overlapping ``[start - STEREO_HALF_WIDTH, end + STEREO_HALF_WIDTH)`` and local
    in-phase coherence meets ``coherence_threshold`` are repaired via cross-channel Wiener
    prediction plus residual LSAR and reported as ``STEREO_LSAR``. All other non-cubic spans
    fall back to single-channel ``LSAR``.
    """
    if reference is not None:
        if reference.shape != x.shape:
            raise ValueError("reference channel must have the same shape as x")
        if (reference_starts is None) != (reference_ends is None):
            raise ValueError("reference_starts and reference_ends must be given together")
        if not math.isfinite(coherence_threshold) or not 0.0 <= coherence_threshold <= 1.0:
            raise ValueError("coherence_threshold must be finite and in [0, 1]")

    y = np.array(x, dtype=np.float64, copy=True)
    methods = np.full(starts.size, LSAR, dtype=np.int8)
    if starts.size == 0:
        return y, methods

    context = 4 * order
    short = (starts < context) | (ends > x.size - context)
    if force_cubic is not None:
        short = short | force_cubic
    methods[short] = CUBIC

    filled = _bridge_gaps(x, starts, ends)
    for idx in np.flatnonzero(short):
        y[starts[idx] : ends[idx]] = _cubic_gap(filled, int(starts[idx]), int(ends[idx]))

    keep = np.flatnonzero(~short)
    if keep.size:
        if reference is None:
            _lsar_batched(filled, starts[keep], ends[keep], y, device=device, order=order)
        else:
            if reference_starts is not None and reference_starts.size:
                overlap = _has_overlap(
                    starts[keep], ends[keep], reference_starts, reference_ends, STEREO_HALF_WIDTH
                )
                ref_filled = _bridge_gaps(reference, reference_starts, reference_ends)
            else:
                overlap = np.zeros(keep.size, dtype=bool)
                ref_filled = np.array(reference, dtype=np.float64, copy=True)

            cand = keep[~overlap]
            fallback = keep[overlap]
            if cand.size:
                used = _stereo_lsar_batched(
                    filled,
                    ref_filled,
                    starts[cand],
                    ends[cand],
                    y,
                    device=device,
                    order=order,
                    coherence_threshold=coherence_threshold,
                )
                methods[cand[used]] = STEREO_LSAR
                if not used.all():
                    fallback = np.concatenate([fallback, cand[~used]])
            if fallback.size:
                _lsar_batched(
                    filled, starts[fallback], ends[fallback], y, device=device, order=order
                )
    return y, methods


def _has_overlap(
    starts: np.ndarray,
    ends: np.ndarray,
    other_starts: np.ndarray,
    other_ends: np.ndarray,
    margin: int,
) -> np.ndarray:
    """True where ``[start - margin, end + margin)`` overlaps any span in ``other``."""
    if starts.size == 0 or other_starts.size == 0:
        return np.zeros(starts.size, dtype=bool)
    if other_starts.size > 1 and np.any(other_starts[1:] < other_starts[:-1]):
        perm = np.argsort(other_starts, kind="stable")
        other_starts = other_starts[perm]
        other_ends = other_ends[perm]
    prefix_max_end = np.maximum.accumulate(other_ends)
    lo = starts - margin
    hi = ends + margin
    idx = np.searchsorted(other_starts, hi, side="left") - 1
    valid = idx >= 0
    overlaps = np.zeros(starts.size, dtype=bool)
    overlaps[valid] = prefix_max_end[idx[valid]] > lo[valid]
    return overlaps


def _bridge_gaps(x: np.ndarray, starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """Linearly bridge every span, giving each fit a context free of its neighbours' clicks.

    In dense crackle the 256-sample context around one click routinely contains several more.
    Leaving them in biases the autocorrelation towards the clicks themselves.
    """
    filled = np.array(x, dtype=np.float64, copy=True)
    gap = np.zeros(x.size + 1, dtype=np.int8)
    np.add.at(gap, starts, 1)
    np.add.at(gap, ends, -1)
    inside = np.cumsum(gap[:-1]) > 0
    if not inside.any():
        return filled
    known = np.flatnonzero(~inside)
    if known.size < 2:
        return filled
    todo = np.flatnonzero(inside)
    filled[todo] = np.interp(todo, known, x[known])
    return filled


def _cubic_gap(x: np.ndarray, start: int, end: int) -> np.ndarray:
    """Catmull-Rom through the two samples either side, degrading gracefully at the array edge."""
    n = x.size
    left = [x[i] for i in (start - 2, start - 1) if 0 <= i < n]
    right = [x[i] for i in (end, end + 1) if 0 <= i < n]
    if not left and not right:
        return np.zeros(end - start, dtype=np.float64)
    if not left:
        left = [right[0], right[0]]
    if not right:
        right = [left[-1], left[-1]]
    if len(left) == 1:
        left = [left[0], left[0]]
    if len(right) == 1:
        right = [right[0], right[0]]
    p0, p1, p2, p3 = left[0], left[1], right[0], right[1]
    t = (np.arange(end - start, dtype=np.float64) + 1.0) / (end - start + 1)
    t2, t3 = t * t, t * t * t
    return 0.5 * (
        (2 * p1)
        + (-p0 + p2) * t
        + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2
        + (-p0 + 3 * p1 - 3 * p2 + p3) * t3
    )


def _levinson(r: torch.Tensor) -> torch.Tensor:
    """Batched Levinson-Durbin. ``r`` is [B, order+1]; returns [B, order] predictor coefficients."""
    batch, order = r.shape[0], r.shape[1] - 1
    a = torch.zeros(batch, order, dtype=r.dtype, device=r.device)
    err = r[:, 0].clone()
    for i in range(order):
        acc = r[:, i + 1]
        if i:
            acc = acc - (a[:, :i] * r[:, 1 : i + 1].flip(-1)).sum(-1)
        # Clamping the reflection coefficient keeps the fitted model minimum-phase even when
        # the context is degenerate (digital silence, a DC block, a fade to nothing).
        k = (acc / err.clamp_min(1e-30)).clamp(-0.999, 0.999)
        nxt = torch.zeros_like(a)
        if i:
            nxt[:, :i] = a[:, :i] - k[:, None] * a[:, :i].flip(-1)
        nxt[:, i] = k
        a = nxt
        err = err * (1.0 - k * k)
    return a


def _autocorr(seg: torch.Tensor, order: int) -> torch.Tensor:
    n_fft = 1 << int(np.ceil(np.log2(2 * seg.shape[-1])))
    spec = torch.fft.rfft(seg, n=n_fft, dim=-1)
    return torch.fft.irfft(spec.real**2 + spec.imag**2, n=n_fft, dim=-1)[..., : order + 1]


def _solve_lsar_block(
    block: torch.Tensor,
    width: torch.Tensor,
    gmax: int,
    order: int,
    context: int,
) -> torch.Tensor:
    """Solve batched LSAR normal equations for ``block`` [B, gmax + 2*context]; returns float64."""
    device = block.device
    pos = torch.arange(block.shape[1], device=device)[None, :]
    in_gap = (pos >= context) & (pos < context + width[:, None])

    before = block[:, :context]
    after = torch.gather(
        block, 1, context + width[:, None] + torch.arange(context, device=device)[None, :]
    )
    r = _autocorr(before, order) + _autocorr(after, order)
    r[:, 0] = r[:, 0] * LAG_WINDOW + torch.clamp(r[:, 0] * RIDGE, min=1e-12)
    coeffs = torch.cat([torch.ones_like(r[:, :1]), -_levinson(r)], dim=1)

    # Flipped kernel because this is the forward filter e[n] = sum_m b_m z[n-m]; the
    # normal-equation right-hand side below correlates the other way and wants it unflipped.
    zeroed = torch.where(in_gap, torch.zeros_like(block), block)
    residual = _grouped(zeroed, coeffs.flip(-1))
    residual = residual[:, context - order : context + gmax]
    rhs = -_grouped(residual, coeffs)

    auto = torch.stack(
        [(coeffs[:, : order + 1 - m] * coeffs[:, m:]).sum(-1) for m in range(order + 1)], dim=1
    )
    lag = (pos[:, :gmax, None] - pos[:, None, :gmax]).abs()
    normal = torch.cat([auto, torch.zeros_like(auto[:, :1])], dim=1)[
        :, lag.clamp(max=order + 1)[0]
    ]
    normal = _pad_identity(normal, width, gmax)
    rhs = torch.where(pos[:, :gmax] < width[:, None], rhs, torch.zeros_like(rhs))

    try:
        return torch.linalg.solve(normal.double(), rhs.double()[..., None])[..., 0]
    except RuntimeError:
        return torch.linalg.lstsq(normal.double(), rhs.double()[..., None]).solution[..., 0]


def _lsar_batched(
    source: np.ndarray,
    starts: np.ndarray,
    ends: np.ndarray,
    out: np.ndarray,
    *,
    device: torch.device,
    order: int,
) -> None:
    context = 4 * order
    by_width = np.argsort(ends - starts, kind="stable")
    starts, ends = starts[by_width], ends[by_width]
    widths = (ends - starts).astype(np.int64)
    budget = _GPU_SOLVE_ELEMS if device.type == "cuda" else _CPU_SOLVE_ELEMS
    signal = torch.from_numpy(source).to(device, torch.float64)

    for lo, hi in _buckets(widths, budget):
        sel = slice(lo, hi)
        gmax = int(widths[sel].max())
        heads = torch.from_numpy(starts[sel]).to(device)
        block = _gather(signal, heads, gmax + 2 * context, context)
        width = torch.from_numpy(widths[sel]).to(device)
        fill = _solve_lsar_block(block, width, gmax, order, context).cpu().numpy()
        for i, span in enumerate(range(lo, hi)):
            out[starts[span] : ends[span]] = fill[i, : widths[span]]


def _stereo_lsar_batched(
    source: np.ndarray,
    reference: np.ndarray,
    starts: np.ndarray,
    ends: np.ndarray,
    out: np.ndarray,
    *,
    device: torch.device,
    order: int,
    coherence_threshold: float,
) -> np.ndarray:
    """Stereo-linked cross-channel Wiener FIR + residual LSAR for candidate one-wall spans.

    Returns a boolean mask aligned with ``starts`` indicating which spans passed the coherence
    and variance-reduction gates and were written into ``out``. Spans returning ``False`` are
    left untouched for single-channel LSAR fallback.
    """
    used = np.zeros(starts.size, dtype=bool)
    half = STEREO_HALF_WIDTH
    taps = 2 * half + 1
    context = 4 * order
    if starts.size == 0 or context - half < taps:
        return used

    by_width = np.argsort(ends - starts, kind="stable")
    starts_s, ends_s = starts[by_width], ends[by_width]
    widths = (ends_s - starts_s).astype(np.int64)
    budget = _GPU_SOLVE_ELEMS if device.type == "cuda" else _CPU_SOLVE_ELEMS
    sig_x = torch.from_numpy(source).to(device, torch.float64)
    sig_z = torch.from_numpy(reference).to(device, torch.float64)
    eye = torch.eye(taps, device=device, dtype=torch.float64)[None]
    ctx_range = torch.arange(context, device=device)[None, :]
    after_z_range = torch.arange(context + half, device=device)[None, :]
    r2_min = coherence_threshold * coherence_threshold

    for lo, hi in _buckets(widths, budget):
        sel = slice(lo, hi)
        gmax = int(widths[sel].max())
        heads = torch.from_numpy(starts_s[sel]).to(device)
        width = torch.from_numpy(widths[sel]).to(device)
        length = gmax + 2 * context
        block_x = _gather(sig_x, heads, length, context)
        block_z_pad = _gather(sig_z, heads, length + 2 * half, context + half)

        before_x = block_x[:, :context]
        after_idx = context + width[:, None] + ctx_range
        after_x = torch.gather(block_x, 1, after_idx)
        before_z = block_z_pad[:, half : half + context]
        after_z = torch.gather(block_z_pad, 1, after_idx + half)

        ctx_x = torch.cat([before_x, after_x], dim=1)
        ctx_z = torch.cat([before_z, after_z], dim=1)
        mu_x = ctx_x.mean(dim=1, keepdim=True)
        mu_z = ctx_z.mean(dim=1, keepdim=True)
        xc = ctx_x - mu_x
        zc = ctx_z - mu_z
        ex = (xc * xc).sum(dim=1)
        ez = (zc * zc).sum(dim=1)
        rho0 = (xc * zc).sum(dim=1) / (ex * ez).clamp_min(1e-60).sqrt()

        pre_ok = (
            torch.isfinite(rho0)
            & torch.isfinite(block_z_pad).all(dim=1)
            & (ex > 1e-30)
            & (ez >= STEREO_MIN_REF_RATIO * ex)
            & (rho0 >= coherence_threshold)
        )
        if not pre_ok.any():
            continue

        sub = torch.nonzero(pre_ok, as_tuple=False)[:, 0]
        bx = block_x[sub]
        bz_centered = block_z_pad[sub] - mu_z[sub]
        mx = mu_x[sub]
        w_sub = width[sub]

        z_before = bz_centered[:, half : context + 2 * half].unfold(1, taps, 1)
        after_z_idx = context + w_sub[:, None] + after_z_range
        z_after = torch.gather(bz_centered, 1, after_z_idx).unfold(1, taps, 1)
        design = torch.cat([z_before, z_after], dim=1)
        target = torch.cat([before_x[sub, half:] - mx, after_x[sub, : context - half] - mx], dim=1)

        gram = torch.matmul(design.transpose(1, 2), design)
        rhs_w = torch.matmul(design.transpose(1, 2), target[..., None])[..., 0]
        trace_mean = gram.diagonal(dim1=1, dim2=2).sum(dim=1) / taps
        reg = STEREO_RIDGE * trace_mean + 1e-30
        gram_reg = gram + reg[:, None, None] * eye
        try:
            weights = torch.linalg.solve(gram_reg, rhs_w[..., None])[..., 0]
        except RuntimeError:
            weights = torch.linalg.lstsq(gram_reg, rhs_w[..., None]).solution[..., 0]

        pred_target = torch.matmul(design, weights[..., None])[..., 0]
        err_energy = ((target - pred_target) ** 2).sum(dim=1)
        target_energy = (target**2).sum(dim=1)
        r2 = 1.0 - err_energy / target_energy.clamp_min(1e-60)
        w_norm = torch.linalg.vector_norm(weights, dim=1)

        ok = (
            torch.isfinite(weights).all(dim=1)
            & (w_norm <= STEREO_MAX_FILTER_NORM)
            & (r2 >= r2_min)
        )
        if not ok.any():
            continue

        keep_local = sub[ok]
        w_ok = weights[ok]
        x_cross = mx[ok] + _grouped(bz_centered[ok], w_ok)
        res_block = bx[ok] - x_cross
        res_fill = _solve_lsar_block(res_block, w_sub[ok], gmax, order, context)
        fill = (x_cross[:, context : context + gmax] + res_fill).cpu().numpy()

        for i, local_idx in enumerate(keep_local.cpu().tolist()):
            span = lo + local_idx
            out[starts_s[span] : ends_s[span]] = fill[i, : widths[span]]
            used[by_width[span]] = True

    return used


def _buckets(widths: np.ndarray, budget: int) -> list[tuple[int, int]]:
    """Contiguous runs of the width-sorted spans whose padded solve fits the memory budget.

    ``widths`` arrives sorted, so each run wastes at most (max-min) padding per span.
    """
    out, lo = [], 0
    for i in range(widths.size):
        gmax = int(widths[i])
        if (i + 1 - lo) * gmax * gmax > budget and i > lo:
            out.append((lo, i))
            lo = i
    out.append((lo, widths.size))
    return out


def _gather(signal: torch.Tensor, starts: torch.Tensor, length: int, context: int) -> torch.Tensor:
    idx = starts[:, None] - context + torch.arange(length, device=signal.device)[None, :]
    return signal[idx.clamp(0, signal.numel() - 1)]


def _grouped(x: torch.Tensor, kernel: torch.Tensor) -> torch.Tensor:
    """Per-row FIR: out[b, i] = sum_m kernel[b, m] * x[b, i + m]."""
    batch = x.shape[0]
    return torch.nn.functional.conv1d(x[None], kernel[:, None, :], groups=batch)[0]


def _pad_identity(normal: torch.Tensor, width: torch.Tensor, gmax: int) -> torch.Tensor:
    """Neutralise the padded rows/columns of short spans so the batched solve returns zeros."""
    pos = torch.arange(gmax, device=normal.device)
    live = pos[None, :] < width[:, None]
    normal = normal * (live[:, :, None] & live[:, None, :])
    eye = torch.eye(gmax, device=normal.device, dtype=normal.dtype)
    return normal + eye[None] * (~live)[:, :, None]
