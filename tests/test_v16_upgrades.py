"""Tests for v1.6.0 DSP precision, clipping scaling, recursive batch, settings resume & startup."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import numpy as np
import pytest
import soundfile as sf
import torch
from click.testing import CliRunner

from conftest import music, one_click, write
from grooveclean import cli, detect, io, repair, report, review
from test_lsar import ar_signal, lsar_reference


def test_float64_lsar_and_scale_relative_ridge_preserve_24bit_and_quiet_precision():
    rng = np.random.default_rng(1601)
    base = ar_signal(4000, rng)
    starts = np.array([1200], dtype=np.int64)
    ends = np.array([1210], dtype=np.int64)

    y_unit, _ = repair.repair(base, starts, ends, device=torch.device("cpu"))
    y_int32, _ = repair.repair(base * float(1 << 31), starts, ends, device=torch.device("cpu"))
    y_quiet, _ = repair.repair(base * 1e-4, starts, ends, device=torch.device("cpu"))  # -80 dBFS

    gap = slice(1200, 1210)
    # 24-bit / int32 scale matches unit float64 far tighter than float32 (23-bit ~1e-7) allows.
    np.testing.assert_allclose(y_int32[gap] / float(1 << 31), y_unit[gap], rtol=1e-10, atol=1e-10)
    # Quiet -80 dBFS float matches its float64 reference exactly and stays close to unit scale
    # (the min=1e-12 ridge floor becomes ~2e-6 * r[0] when r[0] ~ 5e-7).
    ref_quiet = lsar_reference(base * 1e-4, 1200, 1210)
    np.testing.assert_allclose(y_quiet[gap], ref_quiet, rtol=1e-6, atol=1e-10)
    np.testing.assert_allclose(y_quiet[gap] / 1e-4, y_unit[gap], rtol=1e-3, atol=1e-5)
    # Independent float64 reference agrees to float64 precision.
    ref = lsar_reference(base, 1200, 1210)
    np.testing.assert_allclose(y_unit[gap], ref, rtol=1e-6, atol=1e-6)


def test_stereo_lsar_residual_stays_float64_on_int32_scale():
    rng = np.random.default_rng(1602)
    mid = ar_signal(4000, rng)
    s1 = ar_signal(4000, rng)
    s2 = ar_signal(4000, rng)
    left = 0.85 * mid + 0.15 * s1
    right = 0.85 * mid + 0.15 * s2
    starts = np.array([1500], dtype=np.int64)
    ends = np.array([1512], dtype=np.int64)
    damaged = left.copy()
    damaged[1500:1512] += 4.0

    y_unit, m_unit = repair.repair(
        damaged, starts, ends, device=torch.device("cpu"), reference=right
    )
    scale = float(1 << 31)
    y_scaled, m_scaled = repair.repair(
        damaged * scale, starts, ends, device=torch.device("cpu"), reference=right * scale
    )
    assert m_unit[0] == m_scaled[0] == repair.STEREO_LSAR
    np.testing.assert_allclose(
        y_scaled[1500:1512] / scale, y_unit[1500:1512], rtol=1e-10, atol=1e-10
    )


def test_clipped_scales_with_sample_rate_and_survives_isolated_pop():
    # At 192 kHz, ~0.068 ms is 13 samples and ~0.045 ms is 9 samples.
    rng = np.random.default_rng(1603)
    x_192 = music(192000, 0.2, 1, rng)[:, 0] * 0.4
    x_192[5000:5005] = 0.85  # 5 samples (0.026 ms): too short at 192 kHz
    assert not detect.clipped(x_192, rate=192000).any()

    x_192[10000:10013] = 0.85  # 13 samples (~0.068 ms): genuine plateau
    x_192[25000] = 1.0  # isolated pop must not mask the 0.85 plateau
    mask = detect.clipped(x_192, rate=192000)
    assert mask[10000:10013].all()
    assert mask[10000 - 9] and mask[10012 + 9]
    assert not mask[10000 - 10] and not mask[10012 + 10]
    assert not mask[5000:5005].any()

    # Non-flat slope near peak must not be flagged as clipped.
    slope = np.zeros(1000, dtype=np.float64)
    slope[490:493] = [0.5, 0.5 - 1e-9, 0.5 - 2e-9]
    assert not detect.clipped(slope, rate=44100).any()


def test_recursive_batch_preserves_structure_and_settings_aware_skip(tmp_path):
    rip = tmp_path / "rip"
    (rip / "SideA").mkdir(parents=True)
    (rip / "SideB").mkdir(parents=True)
    rng = np.random.default_rng(1604)
    sample = music(44100, 0.6, 1, rng)
    click = one_click(44100, rng) * 0.5
    sample[10000 : 10000 + click.size, 0] += click
    sample = np.clip(sample, -0.97, 0.97)
    write(rip / "SideA" / "01.flac", sample, 44100, "PCM_24")
    write(rip / "SideB" / "01.flac", sample, 44100, "PCM_24")

    clean_dir = tmp_path / "clean"
    runner = CliRunner()
    res = runner.invoke(
        cli.main,
        ["batch", str(rip), "-o", str(clean_dir), "-r", "--format", "flac", "--device", "cpu"],
    )
    assert res.exit_code == 0, res.output
    assert (clean_dir / "SideA" / "01.flac").is_file()
    assert (clean_dir / "SideB" / "01.flac").is_file()
    assert "SideA/01.flac" in res.output and "SideB/01.flac" in res.output

    rep_path = io.sidecars(clean_dir / "SideA" / "01.flac")[1]
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    assert rep["settings"] == {
        "sensitivity": 0.5,
        "max_width_ms": 20.0,
        "stereo_link": True,
        "weights": None,
        "preserve_metadata": True,
    }

    # Same settings skip cleanly without rebuilding.
    res_skip = runner.invoke(
        cli.main,
        [
            "batch", str(rip), "-o", str(clean_dir), "-r", "--format", "flac",
            "--skip-existing", "--device", "cpu",
        ],
    )
    assert res_skip.exit_code == 0, res_skip.output
    assert "2 already done" in res_skip.output

    # Changing a flag (--sensitivity or --no-stereo-link) triggers rebuild.
    res_changed = runner.invoke(
        cli.main,
        [
            "batch", str(rip), "-o", str(clean_dir), "-r", "--format", "flac",
            "--skip-existing", "--sensitivity", "0.7", "--device", "cpu",
        ],
    )
    assert res_changed.exit_code == 0, res_changed.output
    assert "already done" not in res_changed.output
    assert "2 of 2 cleaned" in res_changed.output
    assert json.loads(rep_path.read_text(encoding="utf-8"))["settings"]["sensitivity"] == 0.7

    # Default output dir (rip/cleaned) does not ingest itself on recursive rerun.
    res_default = runner.invoke(cli.main, ["batch", str(rip), "-r", "--device", "cpu"])
    assert res_default.exit_code == 0, res_default.output
    res_default2 = runner.invoke(
        cli.main, ["batch", str(rip), "-r", "--skip-existing", "--device", "cpu"]
    )
    assert res_default2.exit_code == 0, res_default2.output
    assert "0 of 2 cleaned into" in res_default2.output
    assert "2 already done" in res_default2.output


def test_recursive_batch_rejects_duplicate_symlink_output_path(tmp_path):
    rip = tmp_path / "rip"
    (rip / "SideA").mkdir(parents=True)
    write(rip / "SideA" / "01.wav", np.zeros((1000, 1)), 44100, "PCM_16")
    # Different extension in the same subdir collides after --format wav.
    write(rip / "SideA" / "01.flac", np.zeros((1000, 1)), 44100, "PCM_16")
    out = tmp_path / "out"
    res = CliRunner().invoke(cli.main, ["batch", str(rip), "-o", str(out), "-r"])
    assert res.exit_code == 1
    assert "batch output conflict" in res.output

    # Also test symlinked output directory collision if OS allows symlinks.
    clean_rip = tmp_path / "clean_rip"
    (clean_rip / "A").mkdir(parents=True)
    (clean_rip / "B").mkdir(parents=True)
    write(clean_rip / "A" / "01.wav", np.zeros((1000, 1)), 44100, "PCM_16")
    write(clean_rip / "B" / "01.wav", np.zeros((1000, 1)), 44100, "PCM_16")
    sym_out = tmp_path / "sym_out"
    (sym_out / "A").mkdir(parents=True)
    try:
        os.symlink(sym_out / "A", sym_out / "B", target_is_directory=True)
    except OSError:
        return
    res_sym = CliRunner().invoke(cli.main, ["batch", str(clean_rip), "-o", str(sym_out), "-r"])
    assert res_sym.exit_code == 1
    assert "batch output conflict" in res_sym.output


def test_cli_help_timeline_audit_and_revert_do_not_import_torch(tmp_path):
    rep = tmp_path / "side.report.json"
    rep.write_text(
        json.dumps(
            report.build(
                input_path="missing.wav",
                sample_rate=44100,
                channels=1,
                frames=44100,
                clicks=[report.Click(0, 100, 110, 10, 0.9, 0.05, "lsar")],
            )
        ),
        encoding="utf-8",
    )
    cleaned = tmp_path / "side.wav"
    removed, side_rep = io.sidecars(cleaned)
    sf.write(cleaned, np.zeros(44100), 44100, subtype="PCM_16")
    sf.write(removed, np.zeros(44100), 44100, subtype="PCM_16")
    side_rep.write_text(rep.read_text(encoding="utf-8"), encoding="utf-8")

    commands = [
        ["--help"],
        ["--version"],
        ["timeline", str(rep)],
        ["audit", str(cleaned), "-o", str(tmp_path / "aud.wav")],
        ["revert", str(cleaned), "-o", str(tmp_path / "rev.wav"), "--clicks", "1"],
    ]
    for args in commands:
        code = (
            "import sys; from click.testing import CliRunner; from grooveclean import cli; "
            f"r = CliRunner().invoke(cli.main, {args!r}, catch_exceptions=False); "
            "assert r.exit_code == 0, r.output; "
            "assert 'torch' not in sys.modules, 'torch was imported unexpectedly'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"{args}: {proc.stdout}\n{proc.stderr}"


def test_report_write_rejects_nan_and_preserves_existing(tmp_path):
    target = tmp_path / "r.report.json"
    report.write({"ok": True}, target)
    original = target.read_bytes()
    with pytest.raises(ValueError):
        report.write({"bad": float("nan")}, target)
    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]


def test_revert_rejects_overlapping_spans_on_same_channel(tmp_path):
    cleaned = tmp_path / "c.wav"
    removed, rep_path = io.sidecars(cleaned)
    sf.write(cleaned, np.zeros((1000, 2)), 44100, subtype="PCM_16")
    sf.write(removed, np.zeros((1000, 2)), 44100, subtype="PCM_16")
    rep_path.write_text(
        json.dumps(
            {
                "sample_rate": 44100,
                "channels": 2,
                "clicks": [
                    {
                        "channel": 0, "start_sample": 100, "end_sample": 120,
                        "width_samples": 20, "confidence": 0.9, "residual_rms": 0.1,
                        "repair": "lsar",
                    },
                    {
                        "channel": 0, "start_sample": 110, "end_sample": 130,
                        "width_samples": 20, "confidence": 0.9, "residual_rms": 0.1,
                        "repair": "lsar",
                    },
                    {
                        "channel": 1, "start_sample": 100, "end_sample": 120,
                        "width_samples": 20, "confidence": 0.9, "residual_rms": 0.1,
                        "repair": "lsar",
                    },
                ],
                "totals": {"count": 3, "samples_repaired": 60, "pct_of_duration": 6.0},
            }
        ),
        encoding="utf-8",
    )
    pair = review.open_pair(cleaned)
    out = tmp_path / "out.wav"
    with pytest.raises(review.ReviewError, match="overlap on channel 0"):
        review.revert(pair, [0, 1], out)
    with pytest.raises(review.ReviewError, match="overlap on channel 0"):
        review.revert(pair, [0], out)
    assert not out.exists()
    # Non-overlapping channel 1 still reverts cleanly.
    review.revert(pair, [2], out)
    assert out.exists()


def test_probe_distinguishes_unsupported_lossless_and_mentions_8bit(tmp_path):
    alac = tmp_path / "track.caf"
    sf.write(str(alac), np.zeros((1000, 1)), 44100, subtype="ALAC_16", format="CAF")
    with pytest.raises(io.AudioError) as exc_info:
        io.probe(alac)
    assert not isinstance(exc_info.value, io.LossyInputError)
    msg = str(exc_info.value)
    assert "lossless codec" in msg and "8, 16, 24 or 32-bit" in msg

    mp3 = tmp_path / "track.mp3"
    sf.write(str(mp3), np.zeros((2000, 2)), 44100, subtype="MPEG_LAYER_III")
    with pytest.raises(io.LossyInputError) as lossy_info:
        io.probe(mp3)
    assert "lossy" in str(lossy_info.value) and "8, 16, 24 or 32-bit" in str(lossy_info.value)
