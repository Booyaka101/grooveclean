# Changelog

## 1.6.0 - 2027-01-01

- Preserve archival container metadata losslessly on `clean`, `batch`, and `revert` with
  zero new dependencies (opt out with `--no-metadata`). Copies FLAC `VORBIS_COMMENT`,
  `PICTURE` (multiple preserved in order), `CUESHEET`, and `APPLICATION` blocks while keeping
  `STREAMINFO`, `SEEKTABLE`, `PADDING`, and audio frames intact; copies WAV/RF64 `LIST`
  (`INFO`/`adtl`), `bext` (placed before `data`), `cue `, `smpl`, `id3 `, and `ID3 ` chunks
  with odd-length padding and RF64 `ds64` size updates; copies AIFF/AIFC `NAME`, `AUTH`,
  `(c) `, `ANNO`, `MARK`, and `ID3 ` chunks. Audio bodies stream in 1 MiB buffers and the
  lossless `cleaned + removed == original` invariant stays bit-exact.
- Upgrade `_lsar_batched` and `_stereo_lsar_batched` residual solves to `torch.float64`
  (removing 23-bit float32 mantissa truncation on 24/32-bit PCM) and replace fixed `RIDGE`
  with scale-relative `max(r[:, 0] * RIDGE, 1e-12)`.
- Make `detect.clipped()` sample-rate-aware (scaling `min_run` and `dilate` from ms, matching
  3/2 samples at 44.1 kHz, 7/4 at 96 kHz, and 13/9 at 192 kHz), require flat-topped runs
  within `1e-9 * peak`, and use a 99.9th-percentile reference floored at `0.5 * peak` so
  isolated pops do not mask lower-level clipping.
- Add `-r` / `--recursive` to `grooveclean batch`, preserving relative album subdirectories
  under the output folder with full collision preflight and excluding default `cleaned/` on
  recursive reruns.
- Record run `settings` (`sensitivity`, `max_width_ms`, `stereo_link`, `weights`,
  `preserve_metadata`) in `.report.json` and check them in `batch --skip-existing` so changed
  flags trigger a rebuild.
- Defer `torch`, `detect`, and `repair` imports until inference runs so `--help`, `--version`,
  `timeline`, `audit`, and `revert` start without importing PyTorch.
- Pass `allow_nan=False` in `report.write`, share `report.atomic_write` with metadata
  rewrites, reject overlapping repaired spans on the same channel in `review.revert`, and
  distinguish unsupported lossless codecs (such as `CAF/ALAC_*`) from lossy formats in
  `io.probe` while listing 8-bit PCM.

## 1.5.0 - 2026-12-20

- Add stereo-linked cross-channel linear prediction (`stereo_lsar`) for one-wall vinyl and
  78rpm clicks. When a click hits one channel while the companion channel is clean across the
  span and locally in-phase correlated, a 9-tap symmetric cross-channel Wiener FIR filter
  reconstructs the correlated component and batched LSAR interpolates only the remaining
  Side/innovation residual.
- Fall back automatically to single-channel LSAR when both channels click simultaneously or
  within the filter margin, when local cross-channel correlation is low or anti-phase, or
  when the companion channel is silent or too weak. Keep mono files on the single-channel
  path unchanged.
- Add `--stereo-link` / `--no-stereo-link` (default on) to `clean`, `batch` and
  `clean_file()`, and accept `"stereo_lsar"` in report validation, `audit`, `revert` and
  `timeline`.
- Preserve the exact lossless difference-file invariant (`cleaned + removed == input`).

## 1.4.1 - 2026-11-10

- Check the full batch output set before processing. Refuse duplicate stems, collisions
  with difference files, and output aliases to any batch input before writing any files.
- Make `batch --skip-existing` require both audio files and the report for a real run.
  Report-only surveys still resume from reports, but no longer skip later audio cleaning.
- Report batch destination creation failures as command-line errors instead of tracebacks.
- Validate report fields, source metadata and both audio headers before resuming, rebuilding
  missing, unreadable or mismatched sets instead of silently skipping them.
- Load the batch detector only when processing is needed, handle startup memory failures,
  and distinguish newly processed, already-complete and failed files in the summary.
- Use linear path/inode indexing for output preflight rather than pairwise filesystem checks.
- Replace reports atomically and include report emission in clean/revert failure cleanup, so
  failed writes cannot leave a truncated survey or an apparently complete new audio set.

## 1.4.0 - 2026-11-01

- Add `grooveclean timeline REPORT` to inspect existing reports without audio or inference.
  Show event rates, unrepaired events, channel coverage and ranked worst sections in
  configurable sample-aligned buckets, with text, JSON and CSV output.
- Union overlapping repaired spans per channel and normalize coverage across channels.
  Preserve duration-weighted whole-report totals when selecting the top buckets.
- Rank by time, repaired coverage, event rate or unrepaired-event rate. Include a versioned
  JSON summary and total/shown bucket counts.
- Validate editable report fields and oversized numeric values, bound timeline allocation,
  and document the final-bucket uncertainty inherited from millisecond-rounded reports.
- Keep detector weights, detection decisions, audio output and source report schema unchanged.
  Fix the detector consistency test to handle CUDA tensors as well as CPU tensors.

## 1.3.0 - 2026-10-30

- Require integrated impulse evidence for each candidate event. This rejects weak stochastic
  excursions without widening repaired spans, at the cost of some faint-click recall.
  The legacy development comparison changes F1 from 0.9944 to 0.9930 and recall from 0.9903
  to 0.9865. Existing model weights and sensitivity controls are unchanged.
- Add `Detector.events()` for complete per-channel native-rate decisions. Raw network
  probabilities alone do not include impulse confirmation or clipping exclusion.
- Handle short inputs with repeated reflection and reject empty or nonfinite detector input.
- Separate future training, calibration and final-test source identifiers. Validate cached
  artifact provenance, reject calibration/test path aliases and label legacy evaluation honestly.
- Add paired noise/click controls, event-support checks and Python API regression coverage.
- Preserve float64 clipping decisions in the Python API, reject nonfinite sensitivity, merge
  nested spans transitively and include the exact integrated-support threshold.
- Validate evaluation audio, bounds, labels, packed masks and source identifiers. Reject
  incomplete caches rather than overwriting them. Failed training gates leave checkpoint
  outputs unchanged; both evaluations require labeled events and at least 180 clean seconds.
- Reject hard-link output aliases and protect direct audit/revert calls from input collisions.
  Validate all review-record fields and reject nonfinite or negative review times.
- Add analytical resampling, interval-union and sensitivity-coverage regression checks.

## 1.2.1 - 2026-09-12

A hardening pass over the two review commands. No change to the detector, the repair, the
file formats or any output a 1.2.0 run produced.

- `audit` and `revert` now check every click record in the report before using it as an index.
  A report naming a channel the file does not have, a span past the end of it, a reversed
  span, a position that is not a whole number, or a record missing a field used to raise a
  raw traceback or, worse, to be silently accepted: `revert` would report putting a repair
  back while doing nothing. Each case now names the click number and what is wrong with it.
- Reviewing a run that found no clicks says so, rather than reporting that no repairs matched
  the selection.
- `clean` ends by showing the `audit` command for what it just wrote, so the way to check a
  run is visible from the run itself.

## 1.2.0 - 2026-09-10

Two new commands for checking a run and undoing parts of it. Nothing about `clean`, `batch`,
the detector or the file formats changed, so a 1.1.0 script still runs and produces the same
audio.

- `grooveclean audit CLEANED` cuts the repairs out into two short files, before and after,
  aligned sample for sample so playing one against the other is an A/B on the work. Twenty
  repairs off a long side come out as about thirty seconds of audio. It prints a table of
  what is in them: click number, position, channel, width, confidence and how much was
  removed. Repairs close enough together to share their context merge into one excerpt.
- `grooveclean revert CLEANED -o FIXED` puts chosen repairs back, taking the audio from the
  difference file rather than guessing at it, so a reverted span is the input again to the
  sample. It writes a new cleaned file, difference file and report, and `out + removed == in`
  holds on the new pair.
- Both take `--clicks 3,17,204` or `12-18`, `--between 1:32-1:40`, `--wider-than MS` and
  `--confidence-below P`, in any combination. `audit` also takes `--top`, `--sort` and
  `--context-ms`. `revert` refuses to run with no selector.
- The report is unchanged, and a report written by 1.0.0 still works with both commands.

## 1.1.0 - 2026-09-10

New detector weights and a much quieter default operating point. Nothing about the command
line, the file formats or the output layout changed, so a 1.0.1 script still runs.

- Retrained on a broader damage model. A quarter of the injected clicks are now synthesised
  damped resonances rather than ticks harvested from real transfers, and a fifth of all damage
  replaces the samples underneath it instead of adding to them. Against the head-to-head
  corpus that is worth 3.1 dB on resonant damage and 4.6 dB on destructive damage, taking
  detection F1 on those two families from 0.65 and 0.72 to 0.96.
- The threshold calibration now breaks ties on sample-level F1 rather than on how wide the
  hysteresis band is. Event F1 only asks whether a detected span touches a click, so it is
  flat across a quarter of the search grid and the tie-break is what actually picks the
  shipped thresholds. The old rule chose a very low leave threshold, which let spans run on
  through noisy 78 material; the worst real side in the bench went from 22.7% of its samples
  touched to 6.2%.
- Held out scores moved from F1 0.989 at 0.6 false positives per minute to F1 0.994 with none
  at all. On 120 seconds of undamaged music at the default sensitivity it now disturbs 76
  frames per minute where 1.0.1 disturbed 236.
- The cost is about 4 dB of headroom on the faintest ticks. At the default sensitivity 1.1
  finds harvested clicks down to roughly 7 dB over the local music level where 1.0.1 reached
  about 4 dB. Raise `--sensitivity` if you were relying on that.
- `bench/` gained two held-out damage families the mixer does not generate, twelve whole real
  78 sides, a speed profile of all three tools and a measurement of what each does to music
  that is already clean. The honest result is written up in `bench/README.md`: broadening the
  training damage model bought accuracy on the damage that was added and did not generalise
  past it.
- The golden click count on the bundled 1917 Sousa excerpt is now 1,184 rather than 2,181,
  and the figures and screenshots in `docs/` are regenerated from the new weights.

## 1.0.1 - 2026-09-10

Documentation only. The code is unchanged from 1.0.0.

- The before and after demo now uses a 1925 Banner side rather than the 1917 Sousa excerpt
  the golden test is pinned to. The Sousa side is dense continuous crackle, and grooveclean
  removes impulses while leaving broadband hiss, so before and after measured 2.4 dB apart
  in 4-16 kHz and sounded the same. On the new side 95 ticks stand more than 20 dB above the
  music and none survive, which drops the peak from -0.7 to -11.9 dBFS while the music below
  1 kHz moves 0.11 dB.
- `docs/make_demo.py` normalises the loudest of the three files to -1 dBFS and applies that
  one gain to all three, so `before == after + removed` still holds.
- `tests/data/demo78.flac` is the new excerpt, held out of training and scoring, cut and
  credited by `train/fetch_test_assets.py`. It is excluded from the sdist.

## 1.0.0 - 2026-09-10

First release.

- `grooveclean clean IN.wav -o OUT.wav` writes the cleaned audio, the exact difference file
  and a JSON report of every click.
- `grooveclean batch DIR -o OUTDIR` runs the same over a folder and keeps going past a file
  it cannot read.
- `--dry-run` on both commands writes the report only, for surveying a stack of transfers.
- `--skip-existing` on `batch` picks up where an interrupted run stopped.
- `--format` on `batch` chooses the output container. WAV, FLAC, AIFF, W64, CAF or RF64.
- On `clean` the container follows the `-o` extension. A name it cannot map to a format
  is refused rather than quietly written as a WAV.
- Detection by a dilated 1-D CNN trained on real clicks harvested from 78rpm transfers,
  mixed into click-free netlabels music.
- Repair by least-squares autoregressive interpolation of order 64, batched so a whole side
  costs one solve per span width, with cubic fallback at the file edges.
- WAV, FLAC, AIFF, W64, CAF and RF64 input at 8 to 32 bit and 44.1 to 192 kHz, mono or
  stereo. Lossy input is refused with an explanation rather than processed.
- Streams in overlapping blocks, so file length is not bounded by memory.
- CUDA when it is there, CPU when it is not, `--device` to force either.
