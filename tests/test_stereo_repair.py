"""Stereo-linked cross-channel linear prediction (Wiener FIR + residual LSAR) tests.

Covers:
- Independent NumPy reference verification of the batched PyTorch solver across widths/buckets
- SNR/RMSE improvement on synthetic one-wall clicks (mono-in-stereo, correlated, panned,
  delayed, and percussive transient under the click)
- Clean fallback to single-channel LSAR for anti-phase, uncorrelated, silent-reference,
  DC-offset uncorrelated, and simultaneous/overlapping dual-wall clicks
- Context-click bridging on the companion channel in dense crackle
- Channel symmetry (swapping L and R)
- Mono pass-through (100% unchanged)
- End-to-end pipeline, CLI flags, lossless `cleaned + removed == original` identity, and
  report/review/timeline interoperability with `stereo_lsar`
"""

from __future__ import annotations

import json

import numpy as np
import pytest
import torch
from click.testing import CliRunner

from conftest import one_click, read_exact, write
from grooveclean import cli, io, repair, report, review, timeline
from test_lsar import DEVICES, ar_signal, lsar_reference


def stereo_lsar_reference(
    x: np.ndarray,
    z: np.ndarray,
    start: int,
    end: int,
    *,
    order: int = repair.ORDER,
    coherence_threshold: float = repair.STEREO_COHERENCE_MIN,
) -> tuple[np.ndarray | None, float, float]:
    """Independent NumPy textbook reference for one stereo cross-channel span."""
    c = 4 * order
    h = repair.STEREO_HALF_WIDTH
    taps = 2 * h + 1

    bx, ax = x[start - c : start], x[end : end + c]
    bz, az = z[start - c : start], z[end : end + c]
    cx, cz = np.concatenate([bx, ax]), np.concatenate([bz, az])
    mux, muz = float(cx.mean()), float(cz.mean())
    xc, zc = cx - mux, cz - muz
    ex, ez = float(xc @ xc), float(zc @ zc)
    rho0 = float(xc @ zc) / np.sqrt(max(ex * ez, 1e-60))
    if ex <= 1e-30 or ez < repair.STEREO_MIN_REF_RATIO * ex or rho0 < coherence_threshold:
        return None, rho0, 0.0

    rows_z = []
    rows_d = []
    for n in range(start - c + h, start):
        rows_z.append(z[n - h : n + h + 1] - muz)
        rows_d.append(x[n] - mux)
    for n in range(end, end + c - h):
        rows_z.append(z[n - h : n + h + 1] - muz)
        rows_d.append(x[n] - mux)
    design = np.asarray(rows_z, dtype=np.float64)
    target = np.asarray(rows_d, dtype=np.float64)
    gram = design.T @ design
    reg = repair.STEREO_RIDGE * (np.trace(gram) / taps) + 1e-30
    weights = np.linalg.solve(gram + reg * np.eye(taps), design.T @ target)
    r2 = 1.0 - float(np.sum((target - design @ weights) ** 2)) / max(
        float(np.sum(target**2)), 1e-60
    )
    if np.linalg.norm(weights) > repair.STEREO_MAX_FILTER_NORM or r2 < coherence_threshold**2:
        return None, rho0, r2

    seg_x = x[start - c : end + c].astype(np.float64)
    idx_z = np.clip(np.arange(start - c - h, end + c + h), 0, z.size - 1)
    seg_z_pad = z[idx_z].astype(np.float64) - muz
    x_cross = np.array(
        [mux + float(weights @ seg_z_pad[i : i + taps]) for i in range(seg_x.size)],
        dtype=np.float64,
    )
    res = seg_x - x_cross
    res_fill = lsar_reference(res, c, c + (end - start), order=order)
    return x_cross[c : c + (end - start)] + res_fill, rho0, r2


def correlated_music(rate: int, seconds: float, rng: np.random.Generator) -> np.ndarray:
    """Correlated stereo music (dominant Mid with distinct Side harmonics + gentle hiss)."""
    n = int(rate * seconds)
    t = np.arange(n) / rate
    mid = sum(
        np.sin(2 * np.pi * f * t + rng.uniform(0.0, 2 * np.pi)) / k
        for k, f in enumerate((196.0, 294.0, 440.0, 587.0, 880.0), start=1)
    )
    mid *= 0.4 + 0.25 * np.sin(2 * np.pi * 0.7 * t)
    side = 0.12 * np.sin(2 * np.pi * 330.0 * t + 0.5)
    left = mid + side + rng.normal(0.0, 0.002, n)
    right = mid - side + rng.normal(0.0, 0.002, n)
    stereo = np.column_stack([left, right])
    return stereo * (0.45 / np.abs(stereo).max())


@pytest.mark.parametrize("device", DEVICES)
@pytest.mark.parametrize("width", [1, 3, 12, 40])
def test_batched_stereo_lsar_matches_reference(device, width):
    rng = np.random.default_rng(101 + width)
    mid = ar_signal(6000, rng)
    s1 = ar_signal(6000, rng)
    s2 = ar_signal(6000, rng)
    left = 0.85 * mid + 0.15 * s1
    right = 0.85 * mid + 0.15 * s2
    starts = np.array([1000, 2500, 4200], dtype=np.int64)
    ends = starts + width

    damaged = left.copy()
    for s, e in zip(starts, ends, strict=True):
        damaged[s:e] += 6.0

    y, methods = repair.repair(
        damaged,
        starts,
        ends,
        device=torch.device(device),
        reference=right,
        reference_starts=np.zeros(0, dtype=np.int64),
        reference_ends=np.zeros(0, dtype=np.int64),
    )
    assert (methods == repair.STEREO_LSAR).all()
    scale = float(np.sqrt(np.mean(left**2)))
    for s, e in zip(starts, ends, strict=True):
        ref_fill, _, _ = stereo_lsar_reference(damaged, right, int(s), int(e))
        assert ref_fill is not None
        assert np.abs(y[s:e] - ref_fill).max() < 1e-3 * scale


@pytest.mark.parametrize("device", DEVICES)
def test_stereo_lsar_beats_single_channel_lsar_on_one_wall_clicks(device):
    """On correlated stereo audio (including a transient during the click), stereo beats mono."""
    rng = np.random.default_rng(202)
    mid = ar_signal(10_000, rng)
    # Inject musical transients right inside the click spans so single-channel AR cannot guess them.
    starts = np.array([1500, 4000, 7000], dtype=np.int64)
    ends = starts + np.array([15, 35, 60], dtype=np.int64)
    for s, e in zip(starts, ends, strict=True):
        mid[s + 3 : e - 3] += 0.7 * np.sin(np.linspace(0.0, 3.0 * np.pi, int(e - s - 6)))

    s1 = ar_signal(10_000, rng)
    s2 = ar_signal(10_000, rng)

    scenarios = [
        ("mono_in_stereo", mid, mid, 25.0),
        ("correlated_90_10", 0.9 * mid + 0.1 * s1, 0.9 * mid + 0.1 * s2, 10.0),
        ("panned_stereo", 0.8 * mid + 0.1 * s1, 0.4 * mid + 0.1 * s2, 8.0),
        ("delayed_2samp", np.roll(0.85 * mid, 2) + 0.15 * s1, 0.85 * mid + 0.15 * s2, 8.0),
    ]

    dev = torch.device(device)
    for name, left, right, min_gain_db in scenarios:
        damaged = left.copy()
        for s, e in zip(starts, ends, strict=True):
            damaged[s:e] += 5.0

        y_mono, m_mono = repair.repair(damaged, starts, ends, device=dev)
        y_stereo, m_stereo = repair.repair(
            damaged,
            starts,
            ends,
            device=dev,
            reference=right,
            reference_starts=np.zeros(0, dtype=np.int64),
            reference_ends=np.zeros(0, dtype=np.int64),
        )
        assert (m_mono == repair.LSAR).all()
        assert (m_stereo == repair.STEREO_LSAR).all(), name

        mask = np.zeros(left.size, dtype=bool)
        for s, e in zip(starts, ends, strict=True):
            mask[s:e] = True
        rmse_mono = float(np.sqrt(np.mean((y_mono[mask] - left[mask]) ** 2)))
        rmse_stereo = float(np.sqrt(np.mean((y_stereo[mask] - left[mask]) ** 2)))
        gain_db = 20.0 * np.log10(rmse_mono / max(rmse_stereo, 1e-12))
        assert gain_db >= min_gain_db, (
            f"{name}: expected >= {min_gain_db} dB gain, got {gain_db:.2f} dB "
            f"(mono={rmse_mono:.5f}, stereo={rmse_stereo:.5f})"
        )


@pytest.mark.parametrize("device", DEVICES)
def test_antiphase_and_uncorrelated_stereo_fall_back_to_single_channel_lsar(device):
    rng = np.random.default_rng(303)
    left = ar_signal(6000, rng)
    uncorrelated = ar_signal(6000, rng)
    starts = np.array([1200, 3200], dtype=np.int64)
    ends = starts + np.array([10, 24], dtype=np.int64)
    damaged = left.copy()
    for s, e in zip(starts, ends, strict=True):
        damaged[s:e] += 4.0

    dev = torch.device(device)
    y_single, m_single = repair.repair(damaged, starts, ends, device=dev)

    for label, ref in [
        ("anti_phase", -left),
        ("uncorrelated", uncorrelated),
        ("silent_ref", np.zeros_like(left)),
        ("hard_panned_quiet_ref", left * 0.05),
        ("dc_plus_uncorrelated", 0.5 + 0.05 * uncorrelated),
    ]:
        target = (0.5 + 0.05 * left) if label == "dc_plus_uncorrelated" else damaged
        if label == "dc_plus_uncorrelated":
            target = target.copy()
            for s, e in zip(starts, ends, strict=True):
                target[s:e] += 2.0
            expected_y, _ = repair.repair(target, starts, ends, device=dev)
        else:
            expected_y = y_single

        y_out, methods = repair.repair(
            target,
            starts,
            ends,
            device=dev,
            reference=ref,
            reference_starts=np.zeros(0, dtype=np.int64),
            reference_ends=np.zeros(0, dtype=np.int64),
        )
        assert (methods == repair.LSAR).all(), f"{label} should fall back to LSAR, got {methods}"
        assert np.array_equal(y_out, expected_y), f"{label} fallback differed from single-channel"
        assert (m_single == repair.LSAR).all()


@pytest.mark.parametrize("device", DEVICES)
def test_simultaneous_and_margin_overlapping_dual_wall_clicks_fall_back_cleanly(device):
    """Exact and near-overlapping clicks in the companion channel must not bleed into the fill."""
    rng = np.random.default_rng(404)
    mid = ar_signal(10_000, rng)
    left = mid.copy()
    right = mid.copy()

    # Span 0: one-wall (right is clean) -> STEREO_LSAR
    # Span 1: simultaneous exact overlap -> LSAR fallback
    # Span 2: right clicks within STEREO_HALF_WIDTH margin after left's span -> LSAR fallback
    # Span 3: one-wall (right clicks 20 samples away, outside margin, bridged in context) -> STEREO
    l_starts = np.array([1500, 3500, 5500, 7500], dtype=np.int64)
    l_ends = l_starts + np.array([12, 12, 12, 12], dtype=np.int64)
    r_starts = np.array([3500, 5512 + repair.STEREO_HALF_WIDTH - 1, 7540], dtype=np.int64)
    r_ends = r_starts + np.array([12, 10, 8], dtype=np.int64)

    for s, e in zip(l_starts, l_ends, strict=True):
        left[s:e] += 6.0
    for s, e in zip(r_starts, r_ends, strict=True):
        right[s:e] -= 12.0  # huge opposite-sign click in reference

    dev = torch.device(device)
    y_stereo, methods = repair.repair(
        left,
        l_starts,
        l_ends,
        device=dev,
        reference=right,
        reference_starts=r_starts,
        reference_ends=r_ends,
    )
    y_mono, _ = repair.repair(left, l_starts, l_ends, device=dev)

    assert list(methods) == [
        repair.STEREO_LSAR,
        repair.LSAR,
        repair.LSAR,
        repair.STEREO_LSAR,
    ]
    # Dual-wall fallback spans match single-channel LSAR (within 1-ULP CUDA float64 batch order).
    for idx in (1, 2):
        s, e = int(l_starts[idx]), int(l_ends[idx])
        np.testing.assert_allclose(y_stereo[s:e], y_mono[s:e], rtol=1e-12, atol=1e-12)
    # One-wall spans recover true mid accurately even when right had a nearby click at 7540.
    for idx in (0, 3):
        s, e = int(l_starts[idx]), int(l_ends[idx])
        assert np.abs(y_stereo[s:e] - mid[s:e]).max() < 0.05


def test_only_gaps_move_and_edges_stay_cubic_in_stereo_mode():
    rng = np.random.default_rng(505)
    mid = ar_signal(3000, rng)
    starts = np.array([12, 1200, 2985], dtype=np.int64)
    ends = np.array([18, 1216, 2992], dtype=np.int64)
    damaged = mid.copy()
    for s, e in zip(starts, ends, strict=True):
        damaged[s:e] += 5.0

    y, methods = repair.repair(
        damaged,
        starts,
        ends,
        device=torch.device("cpu"),
        reference=mid,
        reference_starts=np.zeros(0, dtype=np.int64),
        reference_ends=np.zeros(0, dtype=np.int64),
    )
    assert list(methods) == [repair.CUBIC, repair.STEREO_LSAR, repair.CUBIC]
    keep = np.ones(mid.size, dtype=bool)
    for s, e in zip(starts, ends, strict=True):
        keep[s:e] = False
    assert np.array_equal(y[keep], damaged[keep])


def test_channel_symmetry_when_swapping_left_and_right():
    rng = np.random.default_rng(606)
    mid = ar_signal(6000, rng)
    ch_a = 0.9 * mid + 0.1 * ar_signal(6000, rng)
    ch_b = 0.9 * mid + 0.1 * ar_signal(6000, rng)
    s_a, e_a = np.array([1200, 3600], dtype=np.int64), np.array([1212, 3615], dtype=np.int64)
    s_b, e_b = np.array([2400, 3602], dtype=np.int64), np.array([2414, 3614], dtype=np.int64)
    ch_a[1200:1212] += 4.0
    ch_a[3600:3615] += 4.0
    ch_b[2400:2414] -= 4.0
    ch_b[3602:3614] -= 4.0

    dev = torch.device("cpu")
    ya1, ma1 = repair.repair(
        ch_a, s_a, e_a, device=dev, reference=ch_b, reference_starts=s_b, reference_ends=e_b
    )
    yb1, mb1 = repair.repair(
        ch_b, s_b, e_b, device=dev, reference=ch_a, reference_starts=s_a, reference_ends=e_a
    )
    # Swap roles: calling B first then A must produce identical arrays.
    yb2, mb2 = repair.repair(
        ch_b, s_b, e_b, device=dev, reference=ch_a, reference_starts=s_a, reference_ends=e_a
    )
    ya2, ma2 = repair.repair(
        ch_a, s_a, e_a, device=dev, reference=ch_b, reference_starts=s_b, reference_ends=e_b
    )
    assert np.array_equal(ya1, ya2) and np.array_equal(yb1, yb2)
    assert np.array_equal(ma1, ma2) and np.array_equal(mb1, mb2)
    assert list(ma1) == [repair.STEREO_LSAR, repair.LSAR]
    assert list(mb1) == [repair.STEREO_LSAR, repair.LSAR]


@pytest.mark.parametrize("device", DEVICES)
def test_many_mixed_width_stereo_spans_across_buckets(device):
    rng = np.random.default_rng(707)
    mid = ar_signal(120_000, rng)
    left = 0.9 * mid + 0.1 * ar_signal(120_000, rng)
    right = 0.9 * mid + 0.1 * ar_signal(120_000, rng)
    starts = np.arange(400, 119_000, 600, dtype=np.int64)
    ends = starts + rng.integers(1, 45, starts.size)
    damaged = left.copy()
    for s, e in zip(starts, ends, strict=True):
        damaged[s:e] += 3.0

    y, methods = repair.repair(
        damaged,
        starts,
        ends,
        device=torch.device(device),
        reference=right,
        reference_starts=np.zeros(0, dtype=np.int64),
        reference_ends=np.zeros(0, dtype=np.int64),
    )
    assert np.isfinite(y).all()
    assert (methods == repair.STEREO_LSAR).all()
    scale = float(np.sqrt(np.mean(left**2)))
    for pick in (0, 80, starts.size - 1):
        s, e = int(starts[pick]), int(ends[pick])
        ref_fill, _, _ = stereo_lsar_reference(damaged, right, s, e)
        assert ref_fill is not None
        assert np.abs(y[s:e] - ref_fill).max() < 1e-3 * scale


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda n: (np.zeros(n), np.zeros(n)), id="digital_silence"),
        pytest.param(lambda n: (np.full(n, 0.4), np.full(n, 0.4)), id="dc_block"),
        pytest.param(
            lambda n: (
                np.sign(np.sin(np.arange(n) * 0.01)) * 0.9,
                np.sign(np.sin(np.arange(n) * 0.01)) * 0.9,
            ),
            id="hard_square",
        ),
        pytest.param(lambda n: (np.linspace(-1.0, 1.0, n), np.linspace(-1.0, 1.0, n)), id="ramp"),
    ],
)
def test_degenerate_stereo_inputs_stay_finite(make):
    left, right = make(4000)
    starts = np.array([1000, 2000, 3000], dtype=np.int64)
    y, _ = repair.repair(
        left,
        starts,
        starts + 5,
        device=torch.device("cpu"),
        reference=right,
        reference_starts=np.zeros(0, dtype=np.int64),
        reference_ends=np.zeros(0, dtype=np.int64),
    )
    assert np.isfinite(y).all()
    assert np.abs(y).max() <= np.abs(left).max() + 1.0


def test_tiny_order_falls_back_gracefully_and_invalid_args_raise():
    rng = np.random.default_rng(808)
    x = ar_signal(2000, rng)
    y, methods = repair.repair(
        x,
        np.array([500], dtype=np.int64),
        np.array([504], dtype=np.int64),
        device=torch.device("cpu"),
        order=2,
        reference=x,
    )
    assert np.isfinite(y).all()
    assert list(methods) == [repair.LSAR]

    with pytest.raises(ValueError, match="same shape"):
        repair.repair(
            x,
            np.array([500], dtype=np.int64),
            np.array([504], dtype=np.int64),
            device=torch.device("cpu"),
            reference=x[:-1],
        )
    with pytest.raises(ValueError, match="given together"):
        repair.repair(
            x,
            np.array([500], dtype=np.int64),
            np.array([504], dtype=np.int64),
            device=torch.device("cpu"),
            reference=x,
            reference_starts=np.zeros(0, dtype=np.int64),
        )
    with pytest.raises(ValueError, match="coherence_threshold"):
        repair.repair(
            x,
            np.array([500], dtype=np.int64),
            np.array([504], dtype=np.int64),
            device=torch.device("cpu"),
            reference=x,
            coherence_threshold=1.5,
        )


def test_mono_passthrough_is_bit_exact_unchanged(transfers, detector, tmp_path):
    source = transfers["mono_44k_16"].path
    out_on = tmp_path / "mono_on.wav"
    out_off = tmp_path / "mono_off.wav"

    rep_on = cli.clean_file(source, out_on, detector=detector, stereo_link=True)
    rep_off = cli.clean_file(source, out_off, detector=detector, stereo_link=False)

    assert rep_on["clicks"] == rep_off["clicks"]
    assert all(c["repair"] != "stereo_lsar" for c in rep_on["clicks"])
    assert np.array_equal(read_exact(out_on), read_exact(out_off))
    assert np.array_equal(
        read_exact(io.sidecars(out_on)[0]),
        read_exact(io.sidecars(out_off)[0]),
    )


@pytest.mark.parametrize("subtype", ["PCM_16", "PCM_24", "FLOAT"])
def test_end_to_end_one_wall_vinyl_clicks_preserve_exact_residual_and_interop(
    detector, tmp_path, subtype
):
    """Full clean_file + review + timeline round-trip on correlated stereo with one-wall clicks."""
    rate = 44100
    rng = np.random.default_rng(909)
    clean = correlated_music(rate, 2.5, rng)
    damaged = clean.copy()

    # Place distinct one-wall clicks alternating between L and R, well separated in time.
    positions = [int(rate * t) for t in (0.3, 0.7, 1.1, 1.5, 1.9, 2.2)]
    for i, at in enumerate(positions):
        click = one_click(rate, rng) * 0.45
        ch = i % 2
        damaged[at : at + click.size, ch] += click
    damaged = np.clip(damaged, -0.98, 0.98)

    source = tmp_path / f"one_wall_{subtype}.wav"
    write(source, damaged, rate, subtype)

    out_linked = tmp_path / f"linked_{subtype}.wav"
    out_unlinked = tmp_path / f"unlinked_{subtype}.wav"
    rep_linked = cli.clean_file(source, out_linked, detector=detector, stereo_link=True)
    rep_unlinked = cli.clean_file(source, out_unlinked, detector=detector, stereo_link=False)

    assert any(c["repair"] == "stereo_lsar" for c in rep_linked["clicks"])
    assert all(c["repair"] != "stereo_lsar" for c in rep_unlinked["clicks"])

    # Exact lossless difference-file invariant: cleaned + removed == original.
    original = read_exact(source)
    cleaned = read_exact(out_linked)
    removed = read_exact(io.sidecars(out_linked)[0])
    if subtype.startswith("PCM"):
        assert np.array_equal(cleaned + removed, original)
    else:
        assert np.abs(cleaned + removed - original).max() <= 1e-6

    # Report validation, audit, revert, and timeline all accept stereo_lsar seamlessly.
    for pos, entry in enumerate(rep_linked["clicks"], start=1):
        report.check_click(entry, pos, channels=2, frames=original.shape[0])
    tl = timeline.build(rep_linked, bucket_seconds=1.0)
    assert tl["summary"]["events"] == rep_linked["totals"]["count"]
    assert tl["summary"]["repaired_pct"] > 0.0

    pair = review.open_pair(out_linked)
    chosen = review.select(pair.clicks, rate=rate)
    assert chosen
    reverted = tmp_path / f"reverted_{subtype}.wav"
    review.revert(pair, chosen, reverted)
    if subtype.startswith("PCM"):
        assert np.array_equal(read_exact(reverted), original)
    else:
        assert np.abs(read_exact(reverted) - original).max() <= 1e-6


def test_cli_stereo_link_and_no_stereo_link_flags(tmp_path):
    rate = 44100
    rng = np.random.default_rng(1010)
    data = correlated_music(rate, 2.0, rng)
    click = one_click(rate, rng) * 0.45
    data[rate // 2 : rate // 2 + click.size, 0] += click
    source = tmp_path / "stereo.wav"
    write(source, np.clip(data, -0.98, 0.98), rate, "PCM_24")

    runner = CliRunner()
    out_on = tmp_path / "on.wav"
    out_off = tmp_path / "off.wav"

    res_on = runner.invoke(
        cli.main, ["clean", str(source), "-o", str(out_on), "--device", "cpu"],
        catch_exceptions=False,
    )
    res_off = runner.invoke(
        cli.main,
        ["clean", str(source), "-o", str(out_off), "--device", "cpu", "--no-stereo-link"],
        catch_exceptions=False,
    )
    assert res_on.exit_code == 0, res_on.output
    assert res_off.exit_code == 0, res_off.output

    rep_on = json.loads(io.sidecars(out_on)[1].read_text(encoding="utf-8"))
    rep_off = json.loads(io.sidecars(out_off)[1].read_text(encoding="utf-8"))
    assert any(c["repair"] == "stereo_lsar" for c in rep_on["clicks"])
    assert all(c["repair"] != "stereo_lsar" for c in rep_off["clicks"])

    batch_in = tmp_path / "batch_in"
    batch_in.mkdir()
    write(batch_in / "track.wav", np.clip(data, -0.98, 0.98), rate, "PCM_24")
    batch_out = tmp_path / "batch_out"
    res_batch = runner.invoke(
        cli.main,
        ["batch", str(batch_in), "-o", str(batch_out), "--device", "cpu", "--no-stereo-link"],
        catch_exceptions=False,
    )
    assert res_batch.exit_code == 0, res_batch.output
    rep_batch = json.loads(io.sidecars(batch_out / "track.wav")[1].read_text(encoding="utf-8"))
    assert all(c["repair"] != "stereo_lsar" for c in rep_batch["clicks"])


def test_has_overlap_exact_boundaries_and_unsorted_nested_spans():
    starts = np.array([100, 200, 300, 400], dtype=np.int64)
    ends = np.array([110, 210, 310, 410], dtype=np.int64)
    # Margin = 4: target windows are [96, 114), [196, 214), [296, 314), [396, 414).
    # Unsorted & nested companion spans:
    # - [50, 96): touches left edge of [96, 114) -> NO overlap
    # - [114, 150): touches right edge of [96, 114) -> NO overlap
    # - [190, 250) and nested [195, 196): [190, 250) covers [196, 214) -> OVERLAP
    # - [313, 320): overlaps right margin of [296, 314) by 1 sample -> OVERLAP
    # - [390, 397): overlaps left margin of [396, 414) by 1 sample -> OVERLAP
    other_starts = np.array([390, 114, 190, 195, 50, 313], dtype=np.int64)
    other_ends = np.array([397, 150, 250, 196, 96, 320], dtype=np.int64)
    overlaps = repair._has_overlap(starts, ends, other_starts, other_ends, margin=4)
    assert list(overlaps) == [False, True, True, True]


def test_end_to_end_stereo_link_reduces_rmse_on_broadband_one_wall_clicks(detector, tmp_path):
    """End-to-end clean_file RMSE on broadband correlated stereo beats single-channel LSAR."""
    rate = 44100
    rng = np.random.default_rng(1212)
    n = rate * 2
    mid = ar_signal(n, rng) * 0.25
    s1 = ar_signal(n, rng) * 0.03
    s2 = ar_signal(n, rng) * 0.03
    clean = np.column_stack([mid + s1, mid + s2])

    damaged = clean.copy()
    click_spans: list[tuple[int, int, int]] = []
    for i, frac in enumerate((0.25, 0.55, 0.85, 1.15, 1.45, 1.75)):
        at = int(rate * frac)
        click = one_click(rate, rng) * 0.55
        ch = i % 2
        damaged[at : at + click.size, ch] += click
        click_spans.append((at, at + click.size, ch))
    damaged = np.clip(damaged, -0.98, 0.98)

    source = tmp_path / "broadband.wav"
    write(source, damaged, rate, "PCM_24")
    out_linked = tmp_path / "linked.wav"
    out_unlinked = tmp_path / "unlinked.wav"

    rep_linked = cli.clean_file(source, out_linked, detector=detector, stereo_link=True)
    cli.clean_file(source, out_unlinked, detector=detector, stereo_link=False)
    assert any(c["repair"] == "stereo_lsar" for c in rep_linked["clicks"])

    cleaned_linked = read_exact(out_linked)
    cleaned_unlinked = read_exact(out_unlinked)
    original = read_exact(source)
    removed_linked = read_exact(io.sidecars(out_linked)[0])
    assert np.array_equal(cleaned_linked + removed_linked, original)

    mask = np.zeros_like(clean, dtype=bool)
    for start, end, ch in click_spans:
        mask[start:end, ch] = True
    rmse_linked = float(np.sqrt(np.mean((cleaned_linked[mask] - clean[mask]) ** 2)))
    rmse_unlinked = float(np.sqrt(np.mean((cleaned_unlinked[mask] - clean[mask]) ** 2)))
    assert rmse_linked < 0.5 * rmse_unlinked, (rmse_linked, rmse_unlinked)

