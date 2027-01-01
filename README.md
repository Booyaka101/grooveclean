<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/banner-light.svg" />
  <img alt="grooveclean: Offline declicker for vinyl and 78rpm transfers. CNN detection, stereo LSAR, and an exact difference file." src=".github/assets/banner-dark.svg" width="100%" />
</picture>

<p align="center">
  <a href="#quick-start"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-1-dark.svg" /><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-1-light.svg" /><img alt="Quick Start" src=".github/assets/btn-1-dark.svg" height="34" /></picture></a>&nbsp;&nbsp;
  <a href="https://github.com/Booyaka101/grooveclean/releases/tag/v1.6.0"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-2-dark.svg" /><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-2-light.svg" /><img alt="Release v1.6.0" src=".github/assets/btn-2-dark.svg" height="34" /></picture></a>&nbsp;&nbsp;
  <a href="#hear-it"><picture><source media="(prefers-color-scheme: dark)" srcset=".github/assets/btn-3-dark.svg" /><source media="(prefers-color-scheme: light)" srcset=".github/assets/btn-3-light.svg" /><img alt="Hear the Demo" src=".github/assets/btn-3-dark.svg" height="34" /></picture></a>
</p>

<p align="center">
  <a href="https://github.com/Booyaka101/grooveclean/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Booyaka101/grooveclean/ci.yml?branch=main&style=flat-square&label=CI&labelColor=181816&color=1f6f4a" /></a>
  <a href="https://github.com/Booyaka101/grooveclean/releases"><img alt="Release" src="https://img.shields.io/github/v/release/Booyaka101/grooveclean?style=flat-square&label=Release&labelColor=181816&color=c24d2c" /></a>
  <a href="https://pypi.org/project/grooveclean/"><img alt="PyPI" src="https://img.shields.io/pypi/v/grooveclean?style=flat-square&label=PyPI&labelColor=181816&color=c24d2c" /></a>
  <a href="https://pypi.org/project/grooveclean/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/grooveclean?style=flat-square&label=Python&labelColor=181816&color=5c5a54" /></a>
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/github/license/Booyaka101/grooveclean?style=flat-square&label=License&labelColor=181816&color=5c5a54" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a>&nbsp;&middot;&nbsp;<a href="#hear-it">Hear It</a>&nbsp;&middot;&nbsp;<a href="#pipeline">Pipeline</a>&nbsp;&middot;&nbsp;<a href="#check-the-work">Check the Work</a>&nbsp;&middot;&nbsp;<a href="#telemetry">Telemetry</a>&nbsp;&middot;&nbsp;<a href="#reference">Reference</a>
</p>

Offline declicker for vinyl and 78rpm transfers. It finds clicks with a small trained CNN, fills each one by least-squares autoregressive interpolation (plus cross-channel Wiener prediction on stereo one-wall clicks), and writes three files: the cleaned audio, the exact difference, and a JSON report of every click it touched. Then it lets you hear what it took in half a minute and put back anything you disagree with.

MIT licensed, no account, no upload, nothing phones home. Runs on a GPU if you have one and falls back to the CPU if you do not.

![One click repaired at sample resolution, before and after spectrograms of a 1917 78rpm transfer, and the waveform of everything that was removed](https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/before-after.png)

<table>
  <tr>
    <td width="50%" align="center">
      <img alt="grooveclean cleaning one 78 side and the three files it wrote" src="https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/shot-clean.png" width="100%" /><br />
      <sub><code>grooveclean clean</code> on one 78 side</sub>
    </td>
    <td width="50%" align="center">
      <img alt="grooveclean cleaning a folder of four 78 sides" src="https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/shot-batch.png" width="100%" /><br />
      <sub><code>grooveclean batch</code> on four 78 sides</sub>
    </td>
  </tr>
</table>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/demo-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/demo-light.svg" />
  <img alt="grooveclean terminal replay showing a 25 minute 96 kHz stereo side cleaned in 44s on cuda" src=".github/assets/demo-dark.svg" width="100%" />
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Quick Start

Install with `pipx` (or `pip install grooveclean`):

```bash
pipx install grooveclean
```

On Windows there is a single-file `grooveclean-win64.exe` on the [releases page](https://github.com/Booyaka101/grooveclean/releases). It needs no Python.

The PyPI package pulls in PyTorch, which is a large download. The CPU-only build is a lot smaller if you have no GPU:

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
pip install grooveclean
```

Clean one side:

```bash
grooveclean clean sideA.wav -o sideA.clean.wav
```

That writes `sideA.clean.wav`, `sideA.clean.removed.wav` and `sideA.clean.report.json`, and prints a summary to stderr so you can pipe the audio around without it getting in the way. The output format follows the extension you ask for (`-o sideA.flac` writes FLAC with the difference file and report beside it). Sample rate, channel count and bit depth always match the input, whatever the container. Matching container metadata (FLAC Vorbis comments, artwork, cuesheets, and application blocks; WAV/RF64 INFO/BWF/cue/smpl/ID3 chunks; AIFF text/marker/ID3 chunks) is copied to the cleaned output by default; pass `--no-metadata` to opt out.

Clean a folder:

```bash
grooveclean batch ./transfers -o ./cleaned
```

One file failing does not stop the run. The exit code is non-zero if any file was skipped. Pass `-r` / `--recursive` to walk album subdirectories and preserve the folder layout under the output directory. `--skip-existing` leaves complete sets of cleaned audio, difference audio and report alone when the recorded run settings match the current flags, which is how you carry on after stopping a long batch. With `--dry-run`, only the report and inference settings are checked. A survey alone never skips a later real cleaning run. Resume validates report fields, settings and audio headers against the source's sample rate, channel count, frame count and bit depth; missing, unreadable, outdated or mismatched sets are rebuilt. It does not hash input audio: omit `--skip-existing` to reprocess replaced source files. A fully completed batch does not load the detector or PyTorch. The summary separates files processed in this run, files already done and failures. `--format flac` writes FLAC instead of WAV, which is worth doing before you point it at a shelf of 96 kHz sides.

Batch checks all output names before writing anything. If two inputs share a stem, such as `side.wav` and `side.flac`, rename one first. The same applies to names such as `side.wav` and `side.removed.wav`, where one cleaned file would overwrite another's difference file.

Digging the cleaned sides for breaks? [breakdig](https://github.com/Booyaka101/breakdig) finds the bars where only the drums are playing. Point it at the output folder and leave the difference files out: `breakdig index ./cleaned --exclude "*.removed.*"`.

Sensitivity is the knob to reach for first (`--sensitivity 0.5` is default). If quiet passages come out with holes in them, drop it to `0.3` and compare the difference files. If dense crackle is surviving, push it to `0.7`. Everything else can stay where it is.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Hear It

Ten seconds of a 1925 Banner side, the Hollywood Dance Orchestra's *Do You Care*. The archive lists the disc as worn and it sounds like it. The detector never saw this transfer in training or in scoring.

- [before](https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/demo/1-before.mp3)
- [after](https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/demo/2-after.mp3)
- [what was removed](https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/demo/3-removed.mp3)

Listen for the ticks rather than the hiss. Ninety-five ticks jump more than 20 dB above the music in those ten seconds and none of them survive, which takes the peak from -0.7 to -11.9 dBFS. Broadband surface noise is deliberately left alone, so the bed still sounds like a 78, and before and after land within half a decibel of each other overall. Below 1 kHz the music measures 0.1 dB different. The third file is the difference, and it is the one worth your time: all ticks, no music.

All three share one gain, so before still equals after plus removed. A README cannot embed a player, so those links point straight at the raw files, which most browsers play in a tab. Cloning the repo and opening `docs/demo/` works too. They are MP3s because everything can play one; grooveclean itself refuses lossy input, and the encode happened after the cleaning, not before.

### The difference file

`OUT.removed.wav` is the input minus the output, sample for sample. Play it and you hear only what was taken away. If you hear a marimba note in there, the tool got it wrong, and you can hear that in seconds instead of listening to a whole side twice trying to spot a hole.

The invariant is exact for integer formats, not approximate:

```text
OUT.wav + OUT.removed.wav == IN.wav
```

That is what the first test group checks, on every bit depth and sample rate it supports. It is also what [Check the Work](#check-the-work) is built on: because the difference file holds the audio that was under every repair, any repair can be put back exactly.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Pipeline

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/pipeline-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/pipeline-light.svg" />
  <img alt="grooveclean 5-stage architecture pipeline" src=".github/assets/pipeline-dark.svg" width="100%" />
</picture>

The signal is resampled to 44.1 kHz and normalised for local level, then a dilated 1-D convolutional network emits one click probability per sample. Every window in the analysis is defined in milliseconds rather than samples, which is what makes a 44.1 kHz transfer and a 192 kHz transfer behave the same way.

Spans are taken by hysteresis on that probability, mapped back to the file's own sample rate, and trimmed to the samples that are genuinely impulsive there. Clipped runs are excluded: a square-topped peak is impulsive but it is not a click, and treating it as one puts holes in loud passages. Each candidate also needs enough integrated impulse evidence above the local floor. This rejects weak noise excursions without widening the repair, but can miss some faint clicks.

Each span is filled by least-squares AR interpolation of order 64, fitted to the 256 samples either side. Every span in a channel is assembled into one batched tensor and solved together, so a side with forty thousand clicks costs one solve per size bucket rather than forty thousand solves.

On stereo files (unless `--no-stereo-link` is passed), clicks that hit only one groove wall while the companion channel is clean across the span and locally in-phase correlated are reconstructed with a short 9-tap symmetric cross-channel Wiener FIR filter plus batched LSAR on the remaining Side/innovation residual. Simultaneous dual-wall clicks, anti-phase passages and uncorrelated stereo fall back automatically to single-channel LSAR. Mono files take the single-channel path unchanged.

Files are streamed as overlapping blocks with a second of context on each side, so a two-hour 192 kHz transfer costs the same memory as a three-minute one. The boundary between what one block writes and what the next writes is pushed clear of any repaired span, so no click is ever written twice or cut in half.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Check the Work

Trusting a declicker means knowing what it took out. `audit` and `revert` both work off the difference file rather than re-running anything.

```bash
grooveclean audit sideA.clean.wav
grooveclean revert sideA.clean.wav -o sideA.fixed.wav --clicks 511,512
```

![grooveclean auditing a cleaned 78 side, then putting two of the repairs back](https://raw.githubusercontent.com/Booyaka101/grooveclean/main/docs/shot-audit.png)

`audit` cuts the repairs out into two short files, before and after, the same length sample for sample so loading both into an editor is an instant A/B. Twenty repairs off a twenty-five minute side come out as about thirty seconds of audio. The default twenty are the ones that removed the most energy, because those are the likeliest to have been music. Repairs close enough together to share their context are merged into one excerpt, so the table can list several clicks against the same number.

`revert` puts chosen repairs back straight out of the difference file, so a reverted span is the input again to the sample rather than a second guess. You get a new cleaned file with its own difference file and report, and `out + removed == in` still holds on the new pair, so the result can be audited in turn.

Given no selector at all, `audit` considers every repair in the file and `revert` refuses, because putting all of them back just gives you the file you started with. If you hear a swallowed note at 2:14 in the cleaned side, `--between 2:13-2:15` on `audit` finds whatever happened there and the same flag on `revert` undoes it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Telemetry

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/metrics-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/metrics-light.svg" />
  <img alt="grooveclean legacy evaluation metrics and clean screen telemetry" src=".github/assets/metrics-dark.svg" width="100%" />
</picture>

### Accuracy

Detection is scored on held-out synthetic mixes built from source recordings the training run never saw. A click counts as found if the detected span overlaps it at all, because a tick two samples short at one edge is still a caught tick.

The released 1.2.1 pipeline scored F1 0.994 on that set, precision 0.999 and recall 0.990, with no false positives in the click-free half. The event-support filter added in 1.3.0 trades some faint-click recall for fewer stochastic detections: event F1 0.993 (precision 0.9995, recall 0.9865) with zero false detections in 200 seconds of clean evaluation audio. This legacy set has been used for development and threshold calibration, so it is a regression gate, not a fresh blind test. That click-free half is the same kind of material as the rest of the set, mostly music sitting on a synthesised surface-noise bed, since that is the condition the tool actually runs in. The test suite refuses to pass below F1 0.95 or above one false positive per minute, so those numbers are a floor rather than a claim.

The controls, measured recall tradeoff and evaluation limitations are recorded in [`bench/STANDALONE_QUALITY.md`](bench/STANDALONE_QUALITY.md). The training settings that produced the weights are in [`src/grooveclean/weights/detector.json`](src/grooveclean/weights/detector.json).

The other measurement worth having is what it does to music nobody asked it to touch. Pointed at forty arbitrary netlabels releases that a plain impulse screen calls click-free, the released 1.2.1 pipeline left eighteen of them bit-for-bit untouched, touched under 0.01% of the file on fourteen more, and took a measurable amount out of the last eight (worst case 0.15% of the duration). With the event-support filter (v1.3+), 19 of the 40 recordings produced zero detected events (456 events vs 476 across channels). Those tracks with detections are loud, distorted, high-frequency-dense electronic music where the waveform is jagged everywhere and a local impulse test has nothing to stand out against. Lowering `--sensitivity` cuts that back but does not separate the two cleanly, so if you are cleaning something that is not a groove transfer, listen to the difference file first.

### Speed

On a 25 minute 96 kHz 24-bit stereo side:

```text
$ grooveclean clean sideA.wav -o sideA.clean.wav
sideA.wav  25:00  96000 Hz  2ch
detected 67,647 clicks (1.70% of duration)
repaired in 44s on cuda
```

That is an RTX 4090. The same side takes 2m51s with `--device cpu` on an i9-14900K and finds 67,648 clicks rather than 67,647. Detection is float32 arithmetic and a GPU sums it in a different order, so a probability sitting exactly on a threshold can fall either side of it. Comparing the two devices' detected masks directly, they differ on 75 samples out of 288 million. The device decides where the arithmetic happens, and to that tolerance not what comes out of it.

### Head-to-head summary

Airwindows DeCrackle, GTK Wave Cleaner, Wave Corrector PE and Needledropper's Declicker are compared in detail below and in [`bench/README.md`](bench/README.md). On damage that can be repaired at all, grooveclean recovers 4 to 10 dB more of the clean signal than Wave Corrector PE or Needledropper's Declicker at every setting either exposes, and disturbs undamaged music 28x less often than Wave Corrector and 222x less often than Needledropper's at shipped settings. On groove damage that loses the music rather than burying it, all three are within 0.3 dB of doing nothing.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/assets/divider-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset=".github/assets/divider-light.svg" />
  <img alt="" src=".github/assets/divider-dark.svg" width="100%" />
</picture>

## Reference

<details>
<summary><strong>CLI Options: clean &amp; batch</strong></summary>

| Option | Default | What it does |
| --- | --- | --- |
| `--sensitivity` | `0.5` | 0 finds only the obvious damage, 1 is aggressive. 0.5 is the trained operating point. |
| `--max-width-ms` | `20` | Longest span to interpolate. Anything wider is reported as `unrepaired` and left alone. |
| `--device` | `auto` | `cuda`, `cpu`, or `auto`. Asking for `cuda` without a GPU warns and uses the CPU. |
| `--stereo-link` / `--no-stereo-link` | on | For stereo files, reconstruct one-wall clicks from the clean companion channel. |
| `--metadata` / `--no-metadata` | on | Copy matching container metadata (FLAC blocks, WAV/RF64/AIFF chunks) to cleaned files. |
| `-r`, `--recursive` | off | `batch` only. Scan subdirectories and preserve relative folder layout. |
| `--dry-run` | off | Write only the report. Survey a stack of transfers without spending the disk. |
| `--weights` | bundled | Point at your own trained detector. |
| `--skip-existing` | off | `batch` only. Leave complete output sets matching current settings alone; with `--dry-run`, a report is enough. |
| `--format` | `wav` | `batch` only. Container for the cleaned files: `wav`, `flac`, `aiff`, `w64`, `caf` or `rf64`. |

</details>

<details>
<summary><strong>CLI Options: audit &amp; revert</strong></summary>

| Option | Applies to | What it does |
| --- | --- | --- |
| `--clicks` | both | Click numbers from the audit table: `3,17,204` or `12-18`. |
| `--between` | both | Everything in a stretch of the side: `1:32-1:40`. |
| `--wider-than` | both | Every repair longer than this many milliseconds. |
| `--confidence-below` | both | Every repair the detector was less sure than this about. |
| `--top` | `audit` | How many to include. Default 20. `0` takes every one that matched. |
| `--sort` | `audit` | Which to take first: `removed`, `width`, `doubt` or `time`. |
| `--context-ms` | `audit` | Music kept either side of each repair. Default 250. |
| `--metadata` / `--no-metadata` | `revert` | Copy matching container metadata from the cleaned input to the reverted output. |

</details>

<details>
<summary><strong>Damage Timeline from a Report</strong></summary>

```bash
grooveclean timeline sideA.report.json
grooveclean timeline sideA.report.json --bucket-seconds 30 --sort coverage --top 10
grooveclean timeline sideA.report.json --sort unrepaired --top 10
grooveclean timeline sideA.report.json --sort events --format json > timeline.json
grooveclean timeline sideA.report.json --format csv > timeline.csv
```

This reads only the JSON report, including dry-run reports. It does not need the audio or difference file, load detector weights, or change the report. Buckets default to 10 seconds; `--sort coverage` ranks repaired coverage, `--sort events` ranks event rate, and `--sort unrepaired` ranks unrepaired-event rate, with earlier buckets breaking ties. `--top` limits buckets after sorting. Text and JSON retain whole-report totals even when showing only the worst buckets. Their overall coverage is duration-weighted, not an average of bucket percentages. Text and JSON include channel breakdowns; CSV has one row per bucket and channel. Channel numbers are zero-based.

Each detected event is counted once in the bucket containing its onset, including events marked `unrepaired`. Event rates use the bucket's actual duration, including a shorter final bucket. Repaired coverage splits spans at bucket boundaries and unions overlapping spans within each channel. The overall percentage is the mean of the channel percentages, so fully repaired stereo audio is 100%, not 200%. Unrepaired events contribute no repaired coverage. These are reported detector events, not a guarantee of audible damage or repair quality.

Existing reports round duration to milliseconds and do not store an exact frame count. The timeline uses the nearest nominal frame count and extends it to a reported event endpoint only within the rounding tolerance of 0.5 ms. Final-bucket timing and percentages inherit that uncertainty. Bucket sizes round to the nearest sample. More than 100,000 buckets or bucket/channel combinations are rejected; choose a larger bucket for very long reports. JSON includes `schema_version: 1`, whole-report `summary`, total/shown bucket counts, the effective bucket size, reported and inferred duration, and 1 ms duration precision. JSON and CSV go to stdout, so redirect them to a **new** file, not the source report.

</details>

<details>
<summary><strong>JSON Report Schema</strong></summary>

```json
{
  "input": "sideA.wav",
  "sample_rate": 96000,
  "channels": 2,
  "duration_s": 1504.31,
  "clicks": [
    {
      "channel": 0,
      "start_sample": 138204,
      "end_sample": 138219,
      "width_samples": 15,
      "confidence": 0.9931,
      "residual_rms": 0.00412617,
      "repair": "lsar"
    }
  ],
  "totals": { "count": 41882, "samples_repaired": 447120, "pct_of_duration": 0.31 },
  "settings": {
    "sensitivity": 0.5,
    "max_width_ms": 20.0,
    "stereo_link": true,
    "weights": null,
    "preserve_metadata": true
  }
}
```

`repair` is `lsar` for single-channel AR repair, `stereo_lsar` when a stereo one-wall click was reconstructed using cross-channel linear prediction from the clean companion channel plus residual LSAR, `cubic` for a click too close to the start or end of the file to fit a model around, and `unrepaired` for a span wider than `--max-width-ms`, which is reported but left in the audio. `residual_rms` is the level of what was removed at that click, so you can sort the report and go straight to the loudest thing the tool touched. `samples_repaired` counts every repaired sample across all channels, and `pct_of_duration` is that count against the file's length in frames, so on a stereo side a click that hits both channels is counted twice.

</details>

<details>
<summary><strong>Python Event API</strong></summary>

Use the complete event API rather than thresholding raw network probabilities:

```python
import soundfile as sf
import torch
from grooveclean.detect import Detector

audio, rate = sf.read("transfer.flac", dtype="float32", always_2d=True)
detector = Detector.load(device="cpu")
events = detector.events(torch.from_numpy(audio.T.copy()), rate, sensitivity=0.5)
for channel, (starts, ends, confidence) in enumerate(events):
    print(channel, starts / rate, ends / rate)
```

Input is `[channels, frames]`. Returned indices are at the input sample rate, with exclusive ends. `confidence` is the peak network score, not a calibrated probability that an event is a click. `Detector.probabilities()` returns raw 44.1 kHz scores and omits the native impulse, clipping and event-support checks; a raw score threshold is not an equivalent detector.

</details>

<details>
<summary><strong>What It Does Not Do</strong></summary>

Deliberately, so that what it does do can be checked:

- No hiss or broadband noise reduction. No spectral subtraction of any kind.
- No wow and flutter correction, no speed or pitch correction.
- No de-hum, no EQ, no filtering of any sort applied to the output.
- No GUI, no VST or AU plugin. It is a command line tool that processes files.
- No MP3, AAC, Vorbis or Opus input. Lossy encoding smears a click across the frame it sits in, and the codec's ringing is exactly the shape a declicker must not learn to chase.
- No cue sheets, no track splitting, no CD burning.

</details>

<details>
<summary><strong>Compared to Other Tools</strong></summary>

**[Airwindows DeCrackle](https://www.airwindows.com/decrackle/)** is free, MIT licensed, and runs in real time as an AU, VST, CLAP or LV2 plugin. Prefer it when you are working inside a DAW, when you want to hear the change while you move the controls, or when the crackle is light. Chris Johnson says plainly that it removes the loudest crackles rather than all of them, and for a lot of records that is the right trade.

Prefer grooveclean when the job is offline batch work on a stack of transfers, when the crackle is dense enough that a real-time algorithm has to stay conservative, or when you want a report and a difference file you can audit afterwards. It is slower than real time on a CPU and there is no plugin. The two tools are not really competing.

**[GTK Wave Cleaner](https://github.com/audioquality/gwc)** by Jeff Welty is the prior art for the repair method here. It is a GTK editor for exactly this job and it has been doing least-squares autoregressive interpolation of click spans for two decades. The name LSAR comes from that project. grooveclean's interpolator is an independent implementation of the same published method, written from the Janssen and Vaseghi formulation and batched for the GPU; no gwc code is used, and gwc is GPL-2.0-or-later while this is MIT. If you want a waveform editor with a click-by-click undo, and you are on Linux, use gwc.

**[Wave Corrector PE](https://www.wavecor.co.uk/)** is freeware, Windows only, closed source and still the default answer in most vinyl-transfer threads. It is a whole restoration suite rather than a declicker: batch processing, de-hiss, hum filters, track splitting, CD burning. Its declicker is quiet and cautious, and at its lowest thresholds it disturbs undamaged music less than anything else measured here. Use it if you want one program that does the whole transfer, or if you want a GUI at all.

**[Needledropper's Declicker](https://github.com/keithhanlon/NeedledroppersDeclick)** by Keith Hanlon is AGPL-3.0, cross-platform, and the closest thing here in spirit: a modern rewrite of the classical approach, autoregressive detection over a wavelet decomposition, with a click-by-click review GUI so you can audit every repair before you commit it. grooveclean answers the same need from a terminal rather than a waveform display: `audit` cuts the repairs down to a before/after pair you can A/B in half a minute and `revert` puts any of them back exactly. If you would rather see every click and decide on each one, use theirs. It has no releases yet, so you build it.

Full tables and scoring methodology are in [`bench/README.md`](bench/README.md).

</details>

<details>
<summary><strong>Training Your Own Detector &amp; Dataset Provenance</strong></summary>

Most click examples are harvested from FLAC transfers in the Internet Archive's 78rpm collection: a 78 has almost no musical energy above 10 kHz, so impulses are located in the band above that, and the click waveform itself is taken as the AR interpolation residual over the full band. What the interpolator removes is the tick, and what it leaves is the music. How large a residual counts is calibrated per transfer against the same interpolation run over randomly chosen click-free spans.

A quarter of the injected events are synthetic damped resonances. A fifth replace the music underneath the damage rather than adding to it, to include destructive damage in training.

Those real clicks are then added to click-free music from the Internet Archive's netlabels collection, at 0.1 to 200 events per second and 3 to 30 dB over the local level, which makes the training mask exact: it is the support of what was added. Candidate clean tracks are run through an impulse detector of their own and rejected if they are already clicky. Percussive material is deliberately kept, because the model has to see snare hits labelled as not a click. The music is rolled off at a random corner between 4 and 16 kHz for most segments, since a shellac transfer has no music in its top octave and a model trained only on full-band audio reads that empty band as one long anomaly.

Future training reserves separate calibration and test buckets, each about ten percent of source identifiers, with the rest used for training. Historical test identifiers keep their assignment. The shipped weights are unchanged and predate this three-way split. See `train/` for the whole pipeline.

```bash
python train/harvest_noise.py --items 600 --out corpus/noise
python train/harvest_clean.py --items 400 --out corpus/clean
python train/harvest_clean.py --items 400 --redistributable
python train/train.py --steps 12000
```

The harvesters talk to archive.org and take a while. Nothing else in the project needs the network. Training builds `corpus/calibration_eval` separately from `tests/data/detector_eval` and calibrates thresholds only on the former. It scores the final test artifact after choosing thresholds. Both sets must contain labeled events and at least 180 seconds of clean audio, reach event F1 of at least 0.95 and stay within one false detection per clean minute before training writes the checkpoint or metadata. Failed gates leave existing outputs unchanged. Override the paths with `--calibration` and `--eval`; they cannot name the same artifact. New artifacts record source identifiers and cached calibration artifacts must have valid calibration-only provenance. Malformed audio, bounds, labels, masks and partial caches are rejected. The historical test artifact remains usable, but is explicitly marked as legacy and must not be presented as a fresh blind evaluation.

The second clean harvest asks archive.org for public domain and CC-BY items only. Those are the ones the evaluation file can be built from, since that file is checked into the repo.

</details>

<details>
<summary><strong>Running the Tests</strong></summary>

```bash
pip install -e ".[dev]"
pytest
```

The offline suite covers the reconstruction invariant, the clean-audio guard, detector F1 and false positive rate, a golden click count on a bundled 1917 transfer, and the command line's behaviour on mono, stereo, 44.1 kHz, 96 kHz and lossy input. It also checks noise controls paired with injected clicks, short-input handling, the Python event API and calibration/test source separation. No GPU is needed.

CI checks `ruff check .`, `pytest` across Ubuntu (Python 3.11 and 3.13) and Windows (Python 3.12), and enforces that the built wheel stays under 25 MB (26,214,400 bytes).

</details>

<details>
<summary><strong>Credits &amp; Licence</strong></summary>

Click waveforms and clean music come from the Internet Archive's [78rpm](https://archive.org/details/78rpm) and [netlabels](https://archive.org/details/netlabels) collections. Per-item provenance for everything that went into the shipped model is in [`CREDITS.md`](CREDITS.md).

The bundled test excerpt is the Imperial Marimba Band's 1917 recording of Sousa's *The Stars and Stripes Forever*. The demo is the Hollywood Dance Orchestra's *Do You Care*, issued on Banner in 1925. Both are in the public domain in the United States.

MIT. See [LICENSE](LICENSE).

</details>

## Support

If grooveclean helps with your transfers, you can support development via [GitHub Sponsors](https://github.com/sponsors/Booyaka101).

<p align="center">
  <sub>MIT License &middot; Copyright (c) Christo Bosch &middot; <a href="CHANGELOG.md">Changelog</a> &middot; <a href="CREDITS.md">Credits</a> &middot; <a href="https://pypi.org/project/grooveclean/">PyPI</a> &middot; <a href="https://github.com/sponsors/Booyaka101">Sponsor</a></sub>
</p>
