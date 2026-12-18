#!/usr/bin/env python3
"""transfer_check.py - order-free per-octave phase check for a stereo transfer.

    transfer_check.py FILE [--start S] [--end S] [--block N] [--hop N]
                           [--bands 250-500,80-160] [--stability]
    transfer_check.py --control

What it measures, per band, on the decoded file:

    L, R    channel levels in dBFS
    M       level of the mono sum 0.5*(L+R) in dBFS
    S       level of the side 0.5*(L-R) in dBFS
    r       correlation between L and R in that band
    d       10*log10( E_M / ((E_L+E_R)/4) ), in dB

The convention, stated so a number can be repeated:

  * d compares the mono sum against the level two *independent* channels
    would give. Two identical channels sum to +3.01 dB over that reference
    (0.5*(L+L) = L, and the power reference sits 3.01 dB below one channel).
    So a coherent pair reads d = +3.01 and r = +1.0000, and a cancelling
    pair reads d well below zero with r near -1.
  * r is the band cross-spectrum over the geometric mean of the two
    channel energies: r = sum_k Re(X_L conj(X_R)) / sqrt(sum|X_L|^2 *
    sum|X_R|^2). It is computed from the cross term directly, never from
    the four levels: E_S = (E_L+E_R)/4 - C/2 subtracts two nearly equal
    numbers when the side is quiet, and that cancellation turns a 0.1 dB
    error in the mid into several dB of error in the side.
  * Tilt = 10*log10(E_R/E_L). d is quoted at matched level by
    construction, so tilt and phase are separable readings.
  * Bands are rectangular in the frequency domain (FFT bin masks on Hann
    windowed blocks), so there is no filter-order term and no skirt from a
    neighbouring octave. The cost is leakage, identical for L, R, M and S
    because they share the window and the block grid.
  * Levels are calibrated: the windowed-block energy is compared with the
    true mean square of the same samples, per signal, and the scalar is
    applied to every band. A script that skips this prints every band about
    3 dB quiet. Run --control and look at the two lines it must produce.
  * Hop defaults to block//2. Hann at half-block hop sums to a constant
    1, so time is weighted flat; at hop = block the weight is Hann shaped
    with a zero at every block edge. That moved one of my bands from
    r 0.7910 to 0.7365 with everything else identical. But half-block is
    not magic: on the same file the same band read 0.7355 to 0.7385 once
    the hop was block/4 or finer, across three block sizes and with the
    file's silent gaps left in or cut out, and 0.6531 to 0.8114 at coarser
    hops. A coarse hop re-weights the parts of the file that disagree with
    each other. So the hop is not a setting to choose, it is a parameter
    to converge: run --stability and quote the value only if the hops
    agree inside 0.002.
  * What --stability does not tell you: the rows share the same samples,
    so they are not independent looks. The spread bounds how far the
    taper and the block edges move this estimator on this file. It is a
    settling test, not a confidence interval: a different window, band
    edge or stretch can still move the number, and only a second
    implementation on the same file tests that.
  * Resolution: default block 2**19 samples = 11.89 s and 0.084 Hz at
    44.1 kHz. A band quieter than about -55 dBFS needs a longer file or a
    wider band before 0.1 dB means anything.

Control (run first, and after any change to the script):

    transfer_check.py --control

Expected, every band:
    identical channels   r +1.0000   d +3.01   S -inf
    inverted channel     r -1.0000   d -inf     M -inf

Requires: python3, numpy, ffmpeg on PATH.
"""
import argparse
import subprocess

import numpy as np

BANDS = [
    (20, 40),
    (40, 80),
    (80, 160),
    (160, 320),
    (320, 640),
    (640, 1280),
    (1280, 2560),
    (2560, 5120),
    (5120, 10240),
    (10240, 20000),
]
FULL = (20, 20000)


def decode(path, start=None, end=None, rate=44100):
    cmd = ["ffmpeg", "-v", "error"]
    if start is not None:
        cmd += ["-ss", str(start)]
    if end is not None:
        cmd += ["-to", str(end)]
    cmd += ["-i", path, "-f", "f32le", "-acodec", "pcm_f32le",
            "-ac", "2", "-ar", str(rate), "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    x = np.frombuffer(raw, dtype="<f4")
    if x.size % 2:
        x = x[:-1]
    return np.asarray(x.reshape(-1, 2), dtype=np.float64), rate


def band_measure(x, rate, block, hop=None, bands=None):
    """Return {band: dict} of levels and r, all calibrated.

    hop defaults to block//2: Hann at half-block hop sums to a constant 1,
    so every sample of the file carries the same weight. At hop = block the
    window weights time in a Hann shape with a zero at every block edge,
    which biases a non-stationary file (see trap 4).
    """
    if bands is None:
        bands = BANDS
    n = x.shape[0]
    if hop is None:
        hop = block // 2
    if n < block:
        raise SystemExit(f"file is {n/rate:.1f} s, shorter than one block; "
                         f"pass a smaller --block or a longer window")
    w = np.hanning(block)
    starts = list(range(0, n - block + 1, hop))
    freqs = np.fft.rfftfreq(block, 1.0 / rate)
    denom = len(starts) * block * np.sum(w ** 2)

    acc = {b: {} for b in bands + [FULL]}
    acc_ms = {k: 0.0 for k in ("L", "R", "M", "S")}
    acc_c = {b: 0.0 for b in bands + [FULL]}
    true_ms = {}
    for k, j in (("L", 0), ("R", 1)):
        true_ms[k] = float(np.mean(x[:, j] ** 2))
    true_ms["M"] = float(np.mean((0.5 * (x[:, 0] + x[:, 1])) ** 2))
    true_ms["S"] = float(np.mean((0.5 * (x[:, 0] - x[:, 1])) ** 2))
    for s in starts:
        blk = x[s:s + block]
        sig = {
            "L": blk[:, 0],
            "R": blk[:, 1],
            "M": 0.5 * (blk[:, 0] + blk[:, 1]),
            "S": 0.5 * (blk[:, 0] - blk[:, 1]),
        }
        X = {k: np.fft.rfft(v * w) for k, v in sig.items()}
        P = {k: np.abs(X[k]) ** 2 for k in X}
        C = np.real(X["L"] * np.conj(X["R"]))
        for b in bands + [FULL]:
            m = (freqs >= b[0]) & (freqs < b[1])
            if not m.any():
                continue
            for k in ("L", "R", "M", "S"):
                acc[b][k] = acc[b].get(k, 0.0) + float(P[k][m].sum())
            acc_c[b] += float(C[m].sum())
        full = (freqs >= FULL[0]) & (freqs < FULL[1])
        for k in ("L", "R", "M", "S"):
            acc_ms[k] += float(P[k][full].sum())

    cal = {k: (true_ms[k] / (acc_ms[k] / denom) if acc_ms[k] > 0 else 0.0)
           for k in acc_ms}

    out = {}
    for b in bands:
        v = {k: acc[b].get(k, 0.0) * cal[k] / denom for k in ("L", "R", "M", "S")}
        c = acc_c[b] * np.sqrt(cal["L"] * cal["R"]) / denom
        EL, ER = v["L"], v["R"]
        out[b] = dict(levels=v, r=(c / np.sqrt(EL * ER) if EL * ER > 0 else 0.0))
    return out


def db(v):
    return f"{10*np.log10(v):8.2f}" if v > 0 else "    -inf"


def report(x, rate, block, title, hop=None, bands=None):
    if hop is None:
        hop = block // 2
    res = band_measure(x, rate, block, hop, bands)
    print(f"# {title}")
    print(f"# {x.shape[0]/rate:.2f} s at {rate} Hz, block {block} "
          f"({block/rate:.2f} s, {rate/block:.3f} Hz bins), hop {hop}, Hann")
    print(f"{'band':>13} {'L':>8} {'R':>8} {'M':>8} {'S':>8} "
          f"{'r':>8} {'d dB':>7} {'tilt':>7}")
    for b, m in res.items():
        L, R = m["levels"]["L"], m["levels"]["R"]
        M, S = m["levels"]["M"], m["levels"]["S"]
        r = max(-1.0, min(1.0, float(m["r"])))
        if M > 0 and (L + R) > 0:
            d = f"{10*np.log10(M / ((L + R) / 4.0)):+7.2f}"
        else:
            d = "   -inf"
        tilt = f"{10*np.log10(R/L):+7.2f}" if L > 0 else "   -inf"
        print(f"{b[0]:>6}-{b[1]:<6} {db(L)} {db(R)} {db(M)} {db(S)} "
              f"{r:>+8.4f} {d} {tilt}")


def control(block, hop=None):
    rng = np.random.default_rng(7)
    n = block * 4
    mono = 0.1 * rng.standard_normal(n)
    report(np.stack([mono, mono], axis=1), 44100, block,
           "control A: identical channels (expect r +1.0000, d +3.01, S -inf)", hop)
    report(np.stack([mono, -mono], axis=1), 44100, block,
           "control B: inverted channel (expect r -1.0000, M -inf, d -inf)", hop)


def parse_bands(text):
    out = []
    for part in text.replace(",", " ").split():
        a, b = part.split("-")
        out.append((float(a), float(b)))
    return out


def stability(x, rate, bands, blocks=(2 ** 18, 2 ** 19, 2 ** 20)):
    """Same bands, several grids: the number is only quotable if they agree."""
    print(f"# stability: {x.shape[0]/rate:.2f} s at {rate} Hz, Hann, "
          f"blocks {blocks}, hops N, N/2, N/4")
    print("# these rows share the same samples: the spread bounds the taper "
          "and block-edge placement, not the estimator's error.")
    rows = {}
    for block in blocks:
        if x.shape[0] < block * 2:
            continue
        for div, tag in ((1, "N"), (2, "N/2"), (4, "N/4")):
            hop = block // div
            res = band_measure(x, rate, block, hop, bands)
            for b, m in res.items():
                L, R = m["levels"]["L"], m["levels"]["R"]
                M = m["levels"]["M"]
                r = max(-1.0, min(1.0, float(m["r"])))
                d = 10 * np.log10(M / ((L + R) / 4.0)) if M > 0 and (L + R) > 0 else float("nan")
                rows.setdefault(b, []).append((block, tag, r, d))
    for b, lst in rows.items():
        fine = [r for (blk, tag, r, d) in lst if tag == "N/4"]
        spread = (max(fine) - min(fine)) if fine else float("nan")
        verdict = "hop-stable" if spread <= 0.005 else "NOT hop-stable"
        print(f"\n{b[0]:.0f}-{b[1]:.0f} Hz  fine-hop spread {spread:.4f}  "
              f"({verdict})")
        for blk, tag, r, d in lst:
            print(f"  block {blk:>8} hop {tag:>3}  r {r:+.4f}  d {d:+.2f}"
                  + ("   <= fine" if tag == "N/4" else ""))
    if len(rows) == 1:
        b, lst = next(iter(rows.items()))
        fine = [r for (blk, tag, r, d) in lst if tag == "N/4"]
        if fine:
            sp = max(fine) - min(fine)
            mean = sum(fine) / len(fine)
            if sp <= 0.005:
                print(f"\nQuote r {mean:+.3f} for {b[0]:.0f}-{b[1]:.0f} Hz, "
                      f"spread {sp:.3f} across three block sizes at hop N/4. "
                      f"Every coarser row is a grid artefact. The spread is a "
                      f"settling test, not an uncertainty: the rows share "
                      f"samples and only the taper moves.")
            else:
                print(f"\nDo not quote a single r for {b[0]:.0f}-{b[1]:.0f} Hz: "
                      f"the fine-hop rows disagree by {sp:.3f} across block "
                      f"sizes. That is the file, not the hop. Use a longer "
                      f"stretch, a wider band, or report the range.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?")
    ap.add_argument("--start", type=float)
    ap.add_argument("--end", type=float)
    ap.add_argument("--block", type=int, default=2 ** 19)
    ap.add_argument("--hop", type=int, default=None)
    ap.add_argument("--bands", default=None,
                    help='custom bands, e.g. "250-500,80-160" (default: octaves)')
    ap.add_argument("--stability", action="store_true",
                    help="run three blocks x three hops and print the spread")
    ap.add_argument("--control", action="store_true")
    a = ap.parse_args()
    if a.control:
        control(a.block, a.hop)
        return
    if not a.file:
        ap.error("give a FILE or --control")
    bands = parse_bands(a.bands) if a.bands else None
    x, rate = decode(a.file, a.start, a.end)
    label = a.file
    if a.start is not None or a.end is not None:
        label += f" [{a.start} .. {a.end}]"
    if a.stability:
        stability(x, rate, bands if bands else BANDS)
        return
    report(x, rate, a.block, label, a.hop, bands)


if __name__ == "__main__":
    main()
