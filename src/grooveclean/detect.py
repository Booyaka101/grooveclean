"""Click detection: a dilated 1-D CNN over a rate-normalised copy of the signal.

Every window in here is defined in milliseconds. The network has a fixed receptive field in
samples, so the signal is resampled to ANALYSIS_RATE before inference and the spans are
mapped back afterwards; that is what makes 44.1k and 192k behave the same.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

ANALYSIS_RATE = 44100
NORM_MS = 100.0  # local level/DC window
FLOOR_MS = 50.0  # window for the native-rate impulse noise floor
GUARD_MS = 0.2  # slack when mapping an analysis-rate span back to native rate
INFER_CHUNK = 5 * ANALYSIS_RATE

WEIGHTS_PATH = Path(__file__).resolve().parent / "weights" / "detector.pt"


class DetectorError(Exception):
    pass


# --------------------------------------------------------------------------- signal helpers


def resample(x: torch.Tensor, n_out: int) -> torch.Tensor:
    """Band-limited resample along the last axis (the FFT method, as scipy.signal.resample)."""
    n_in = x.shape[-1]
    if n_out == n_in:
        return x
    spec = torch.fft.rfft(x.to(torch.float32), dim=-1)
    nb_out = n_out // 2 + 1
    if nb_out <= spec.shape[-1]:
        # An even output length leaves the Nyquist bin unpaired; it has to absorb both
        # halves of the pair it came from, or the top octave loses 6 dB.
        out = spec[..., :nb_out].clone()
        if n_out % 2 == 0:
            out[..., -1] = out[..., -1] * 2.0
    else:
        out = torch.zeros(*spec.shape[:-1], nb_out, dtype=spec.dtype, device=x.device)
        out[..., : spec.shape[-1]] = spec
        if n_in % 2 == 0:
            out[..., n_in // 2] *= 0.5
    return torch.fft.irfft(out, n=n_out, dim=-1) * (n_out / n_in)


def box_mean(x: torch.Tensor, width: int) -> torch.Tensor:
    """Centred moving average along the last axis, O(n) via cumsum in float64."""
    width = max(1, width | 1)
    pad = width // 2
    flat = x.reshape(-1, x.shape[-1]).to(torch.float64)
    if flat.shape[-1] == 1:
        xp = flat.expand(-1, width)
    elif pad >= flat.shape[-1]:
        # torch's reflection pad stops at one reflection; short API inputs need several.
        period = 2 * (flat.shape[-1] - 1)
        index = torch.arange(-pad, flat.shape[-1] + pad, device=x.device) % period
        xp = flat[:, torch.minimum(index, period - index)]
    else:
        xp = F.pad(flat[:, None, :], (pad, pad), mode="reflect")[:, 0, :]
    c = F.pad(torch.cumsum(xp, dim=-1), (1, 0))
    return ((c[..., width:] - c[..., :-width]) / width).reshape(x.shape).to(x.dtype)


def normalize(x: torch.Tensor, rate: int) -> torch.Tensor:
    """Remove DC and local level, then compress. ``x`` is [..., n] at ``rate``.

    asinh rather than a hard clip: a 60 dB pop and a 6 dB tick stay on the same input scale
    without either saturating, so the network sees shape rather than amplitude.
    """
    width = max(3, int(round(NORM_MS * 1e-3 * rate)) | 1)
    centred = x - box_mean(x, width)
    level = torch.sqrt(box_mean(centred * centred, width).clamp_min(0.0))
    floor = torch.clamp(centred.abs().amax(dim=-1, keepdim=True) * 1e-4, min=1e-9)
    return torch.asinh(centred / torch.clamp(level, min=floor))


CLIP_K = 2.5  # impulses above this many local means stop counting towards the local mean
CLIP_BIAS = 0.9783  # E[min(|N|, CLIP_K E|N|)] / E[|N|], so Gaussian noise still scores 1.0
# At 44.1 kHz and the default gate of 3, one sample scoring 5 suffices.
MIN_IMPULSE_SUPPORT = (2.0 / 3.0) ** 2


def impulsiveness(x: torch.Tensor, rate: int) -> torch.Tensor:
    """Second-difference magnitude over a robust local scale: 1.0 means "typical for here".

    The scale is a clipped local mean, not an RMS. Under dense crackle the plain moving RMS is
    set by the crackle itself, so every tick scores about 1 and none of them stand out.
    """
    d = torch.zeros_like(x)
    d[..., 1:-1] = (x[..., 2:] - 2.0 * x[..., 1:-1] + x[..., :-2]).abs()
    width = max(3, int(round(FLOOR_MS * 1e-3 * rate)) | 1)
    scale = box_mean(d, width)
    for _ in range(2):
        scale = box_mean(torch.minimum(d, CLIP_K * scale), width) / CLIP_BIAS
    floor = torch.clamp(d.amax(dim=-1, keepdim=True) * 1e-6, min=1e-12)
    return d / scale.clamp_min(floor)


CLIP_MIN_RUN_MS = 3.0 / ANALYSIS_RATE * 1000.0  # ~0.068 ms (3 samples at 44.1 kHz)
CLIP_DILATE_MS = 2.0 / ANALYSIS_RATE * 1000.0   # ~0.045 ms (2 samples at 44.1 kHz)
CLIP_CEILING_FRAC = 0.98
CLIP_FLAT_TOL = 1e-9


def clipped(
    x: np.ndarray,
    rate: int = ANALYSIS_RATE,
    min_run: int | None = None,
    dilate: int | None = None,
    *,
    ceiling: float | None = None,
) -> np.ndarray:
    """Flat-topped runs near the signal's peak or ceiling.

    A square edge is impulsive but is not a click. ``min_run`` and ``dilate`` scale from
    milliseconds at ``rate`` (matching 3 and 2 samples at 44.1 kHz) so high-rate transfers
    guard the same plateau duration, and the 99.9th-percentile reference prevents an isolated
    pop from masking lower-level clipping.
    """
    n = x.shape[-1]
    if min_run is None:
        min_run = max(3, int(round(CLIP_MIN_RUN_MS * 1e-3 * rate)))
    if dilate is None:
        dilate = max(2, int(round(CLIP_DILATE_MS * 1e-3 * rate)))
    if n < min_run:
        return np.zeros(n, dtype=bool)
    abs_x = np.abs(x)
    peak = float(np.max(abs_x))
    if peak <= 0.0:
        return np.zeros(n, dtype=bool)
    if ceiling is not None and ceiling > 0.0:
        ref = min(peak, float(ceiling))
    elif n >= 1000:
        k = max(0, min(n - 1, int(round(0.999 * (n - 1)))))
        pct = float(np.partition(abs_x, k)[k])
        ref = max(pct, 0.5 * peak)
    else:
        ref = peak
    at_level = abs_x >= ref * CLIP_CEILING_FRAC
    flat_step = np.abs(np.diff(x)) <= peak * CLIP_FLAT_TOL
    run = at_level[: n - min_run + 1].copy()
    for k in range(1, min_run):
        run &= at_level[k : n - min_run + 1 + k]
        run &= flat_step[k - 1 : n - min_run + k]
    if not run.any():
        return np.zeros(n, dtype=bool)
    mask = np.zeros(n, dtype=bool)
    for k in range(min_run):
        mask[k : n - min_run + 1 + k] |= run
    grown = mask.copy()
    for k in range(1, dilate + 1):
        grown[k:] |= mask[:-k]
        grown[:-k] |= mask[k:]
    return grown


# --------------------------------------------------------------------------- model


class ResBlock(nn.Module):
    def __init__(self, channels: int, kernel: int, dilation: int):
        super().__init__()
        self.conv = nn.Conv1d(
            channels, channels, kernel, dilation=dilation, padding=dilation * (kernel // 2)
        )
        self.norm = nn.BatchNorm1d(channels)
        self.mix = nn.Conv1d(channels, channels, 1)
        self.norm2 = nn.BatchNorm1d(channels)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = F.relu(self.norm(self.conv(x)))
        return F.relu(x + self.norm2(self.mix(h)))


class ClickCNN(nn.Module):
    """Fully convolutional: one click probability per input sample, any input length."""

    def __init__(self, channels: int = 32, blocks: int = 8, kernel: int = 9):
        super().__init__()
        self.config = {"channels": channels, "blocks": blocks, "kernel": kernel}
        self.stem = nn.Conv1d(1, channels, kernel, padding=kernel // 2)
        self.blocks = nn.ModuleList([ResBlock(channels, kernel, 2**i) for i in range(blocks)])
        self.head = nn.Sequential(
            nn.Conv1d(channels, channels, 1), nn.ReLU(), nn.Conv1d(channels, 1, 1)
        )
        self.receptive_field = 1 + (kernel - 1) * (2**blocks - 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.stem(x)
        for block in self.blocks:
            h = block(h)
        return self.head(h).squeeze(1)


# --------------------------------------------------------------------------- thresholds

SENSITIVITY_SPREAD = 8.0  # logit units across the full 0..1 knob


def _logit(p: float) -> float:
    p = min(max(p, 1e-6), 1.0 - 1e-6)
    return math.log(p / (1.0 - p))


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-z))


def thresholds(sensitivity: float, cal_hi: float, cal_lo: float) -> tuple[float, float, float]:
    """Map the 0..1 knob onto (enter, leave, native impulse gate). 0.5 is the trained point."""
    if not math.isfinite(sensitivity):
        raise DetectorError("sensitivity must be finite")
    s = min(max(float(sensitivity), 0.0), 1.0)
    shift = SENSITIVITY_SPREAD * (0.5 - s)
    gate = 3.0 * math.exp(1.4 * (0.5 - s))
    return _sigmoid(_logit(cal_hi) + shift), _sigmoid(_logit(cal_lo) + shift), gate


# --------------------------------------------------------------------------- spans


def hysteresis(prob: np.ndarray, hi: float, lo: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Runs above ``lo`` that peak above ``hi``. Returns (starts, ends, peak probability)."""
    above = np.concatenate(([False], prob >= lo, [False]))
    edges = np.diff(above.astype(np.int8))
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    if starts.size == 0:
        empty = np.zeros(0, dtype=np.int64)
        return empty, empty, np.zeros(0, dtype=np.float32)
    bounds = np.empty(starts.size * 2, dtype=np.int64)
    bounds[0::2] = starts
    bounds[1::2] = ends
    peak = np.maximum.reduceat(np.concatenate((prob, [0.0])), bounds)[0::2]
    keep = peak >= hi
    return starts[keep], ends[keep], peak[keep].astype(np.float32)


def merge_spans(starts: np.ndarray, ends: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Collapse overlapping or touching spans.

    Returns (starts, ends, at) where ``at`` indexes the input span that opened each output
    span, so per-span values like confidence can be reduced over the same groups.
    """
    if starts.size == 0:
        return starts, ends, np.zeros(0, dtype=np.int64)
    first = np.concatenate(([True], starts[1:] > np.maximum.accumulate(ends)[:-1]))
    at = np.flatnonzero(first)
    return starts[first], np.maximum.reduceat(ends, at), at


def to_native(
    starts: np.ndarray, ends: np.ndarray, rate: int, frames: int
) -> tuple[np.ndarray, np.ndarray]:
    ratio = rate / ANALYSIS_RATE
    guard = max(1, int(round(GUARD_MS * 1e-3 * rate)))
    s = np.maximum(0, np.floor(starts * ratio).astype(np.int64) - guard)
    e = np.minimum(frames, np.ceil(ends * ratio).astype(np.int64) + guard)
    return s, e


def trim_to_active(
    starts: np.ndarray, ends: np.ndarray, active: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Shrink each span to the impulsive samples inside it; drop spans containing none.

    The CNN localises to about 23 us; this pins the edges at the native rate so the
    difference file holds the tick and not the music either side of it.
    """
    keep = np.zeros(starts.size, dtype=bool)
    idx = np.flatnonzero(active)
    if idx.size == 0 or starts.size == 0:
        return starts[:0], ends[:0], keep
    first = np.searchsorted(idx, starts, side="left")
    last = np.searchsorted(idx, ends, side="left") - 1
    keep = first <= last
    return idx[first[keep]], idx[last[keep]] + 1, keep


@dataclass(slots=True)
class Activity:
    mask: np.ndarray
    support: np.ndarray  # cumulative excess energy, with a leading zero


def activity(x: np.ndarray, rate: int, gate: float) -> Activity:
    """Native impulse mask and evidence above its floor, excluding clipped runs.

    A barely-above-floor sample can be an ordinary noise excursion. Confirmation needs
    either a stronger impulse or support distributed over several samples, not a wider repair.
    Scaling by the gate keeps this check monotonic with the sensitivity control.
    """
    impulsive = impulsiveness(torch.from_numpy(x.astype(np.float32)), rate).numpy()
    allowed = ~clipped(x, rate)
    excess = np.where(allowed, np.maximum(impulsive.astype(np.float64) / gate - 1.0, 0.0), 0.0)
    support = np.concatenate(([0.0], np.cumsum(excess**2, dtype=np.float64)))
    support *= ANALYSIS_RATE / rate
    return Activity((impulsive >= gate) & allowed, support)


def active_mask(x: np.ndarray, rate: int, gate: float) -> np.ndarray:
    """Samples impulsive enough to belong to a click, minus any clipped run."""
    return activity(x, rate, gate).mask


def spans(
    prob: np.ndarray, active: np.ndarray, rate: int, hi: float, lo: float,
    *, support: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Click spans for one channel at the native rate, with their peak probabilities.

    ``prob`` is at ANALYSIS_RATE and ``active`` is at ``rate``; the mapping between them is
    the whole reason both live here rather than in the caller.
    """
    starts, ends, peak = hysteresis(prob, hi, lo)
    if starts.size == 0:
        return starts, ends, peak
    starts, ends = to_native(starts, ends, rate, active.size)
    starts, ends, at = merge_spans(starts, ends)
    peak = np.maximum.reduceat(peak, at)

    starts, ends, keep = trim_to_active(starts, ends, active)
    peak = peak[keep]
    if support is not None:
        confirmed = support[ends] - support[starts] >= MIN_IMPULSE_SUPPORT
        starts, ends, peak = starts[confirmed], ends[confirmed], peak[confirmed]
    if starts.size == 0:
        return starts, ends, peak
    starts, ends, at = merge_spans(starts, ends)
    return starts, ends, np.maximum.reduceat(peak, at)


def click_spans(
    prob: np.ndarray, x: np.ndarray, rate: int, hi: float, lo: float, gate: float
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Complete per-channel decision, not a threshold on the raw network alone."""
    evidence = activity(x, rate, gate)
    return spans(prob, evidence.mask, rate, hi, lo, support=evidence.support)


# --------------------------------------------------------------------------- detector


@dataclass(slots=True)
class Calibration:
    hi: float
    lo: float


def resolve_device(device: str | torch.device | None) -> torch.device:
    """cuda when asked for and available, else cpu. Never fail because a GPU is missing."""
    if device is None or str(device) == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dev = torch.device(device)
    if dev.type == "cuda" and not torch.cuda.is_available():
        return torch.device("cpu")
    return dev


class Detector:
    def __init__(self, model: ClickCNN, calibration: Calibration, device: torch.device):
        self.model = model.to(device).eval()
        self.calibration = calibration
        self.device = device

    @classmethod
    def load(
        cls, path: str | Path | None = None, device: str | torch.device | None = None
    ) -> Detector:
        path = Path(path or WEIGHTS_PATH)
        if not path.exists():
            raise DetectorError(
                f"detector weights not found at {path}. A source checkout needs "
                "python train/train.py first; an installed wheel ships them."
            )
        try:
            blob = torch.load(str(path), map_location="cpu", weights_only=True)
        except Exception as exc:
            raise DetectorError(f"{path}: cannot be read as a PyTorch checkpoint") from exc
        try:
            model = ClickCNN(**blob["config"])
            model.load_state_dict(blob["state_dict"])
            calibration = Calibration(**blob["calibration"])
        except (KeyError, TypeError, RuntimeError) as exc:
            raise DetectorError(f"{path}: not a grooveclean detector checkpoint ({exc})") from exc
        return cls(model, calibration, resolve_device(device))

    @torch.no_grad()
    def events(
        self, x: torch.Tensor, rate: int, sensitivity: float = 0.5
    ) -> list[tuple[np.ndarray, np.ndarray, np.ndarray]]:
        """Detect native-rate events in [channels, frames] audio using all safety checks.

        Returns one (starts, exclusive ends, peak confidence) tuple per channel. Raw
        probabilities are model scores, not calibrated standalone click decisions.
        """
        hi, lo, gate = thresholds(sensitivity, self.calibration.hi, self.calibration.lo)
        probs = self.probabilities(x, rate).cpu().numpy()
        # Native clipping must retain PCM32/float64 distinctions, just as the CLI does.
        signal = x.detach().to(device="cpu", dtype=torch.float64).numpy()
        return [click_spans(p, a, rate, hi, lo, gate) for p, a in zip(probs, signal, strict=True)]

    @torch.no_grad()
    def probabilities(self, x: torch.Tensor, rate: int) -> torch.Tensor:
        """``x`` is [channels, frames] in [-1, 1] at ``rate``; returns [channels, n] at 44.1 kHz."""
        if x.ndim != 2 or not x.shape[0] or not x.shape[1] or not math.isfinite(rate) or rate <= 0:
            raise DetectorError("expected non-empty [channels, frames] audio and a positive rate")
        x = x.to(self.device, torch.float32)
        if not torch.isfinite(x).all():
            raise DetectorError("audio must contain only finite samples")
        n_out = max(1, int(round(x.shape[-1] * ANALYSIS_RATE / rate)))
        xn = normalize(resample(x, n_out), ANALYSIS_RATE)
        pad = self.model.receptive_field
        out = torch.empty_like(xn)
        for start in range(0, n_out, INFER_CHUNK):
            stop = min(n_out, start + INFER_CHUNK)
            lo, hi = max(0, start - pad), min(n_out, stop + pad)
            logits = self.model(xn[:, None, lo:hi])
            out[:, start:stop] = logits[:, start - lo : start - lo + (stop - start)]
        return torch.sigmoid(out)
