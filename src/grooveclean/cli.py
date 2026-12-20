"""Command line entry point, and the block pipeline that ties detection to repair.

The file is streamed as overlapping blocks so a two-hour 192 kHz transfer costs the same
memory as a three-minute one. Each block is detected and repaired with a second of context on
both sides, and the boundary between what one block writes and what the next writes is pushed
clear of any click, so no repaired span is ever written twice or cut in half.
"""

from __future__ import annotations

import csv
import io as text_io
import json
import shutil
import sys
import textwrap
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import NoReturn

import click
import numpy as np
import torch

from . import __version__, detect, io, report, review, timeline
from .io import sidecars
from .repair import CONTEXT, METHOD_NAMES, STEREO_HALF_WIDTH, UNREPAIRED, repair

# A CUDA allocation failure is a RuntimeError, not a MemoryError, and reads the same to a user.
OUT_OF_MEMORY = (MemoryError, torch.cuda.OutOfMemoryError)

CORE_SECONDS = 61.0
OVERLAP_SECONDS = 1.0
DEFAULT_MAX_WIDTH_MS = 20.0


def _process_block(
    block: io.Block,
    info: io.Info,
    detector: detect.Detector,
    hi: float,
    lo: float,
    gate: float,
    max_width: int,
    *,
    stereo_link: bool = True,
) -> tuple[np.ndarray, list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]]:
    signal = np.ascontiguousarray(block.data.T) / info.scale
    prob = detector.probabilities(torch.from_numpy(signal), info.samplerate).cpu().numpy()
    offset = block.core_start - block.pre

    detected = [
        detect.click_spans(prob[ch], signal[ch], info.samplerate, hi, lo, gate)
        for ch in range(info.channels)
    ]

    y = block.data.copy()
    found = []
    for ch in range(info.channels):
        starts, ends, conf = detected[ch]
        methods = np.full(starts.size, UNREPAIRED, dtype=np.int8)
        if starts.size:
            fits = (ends - starts) <= max_width
            # The brief's edge rule is about the file, not the block: only a click in the
            # real first or last CONTEXT samples lacks the audio an AR fit needs.
            at_edge = (starts + offset < CONTEXT) | (ends + offset > info.frames - CONTEXT)
            stereo_kwargs: dict[str, np.ndarray] = {}
            if stereo_link and info.channels == 2:
                other = 1 - ch
                other_starts, other_ends, _ = detected[other]
                stereo_kwargs = {
                    "reference": block.data[:, other],
                    "reference_starts": other_starts,
                    "reference_ends": other_ends,
                }
            column, done = repair(
                block.data[:, ch],
                starts[fits],
                ends[fits],
                device=detector.device,
                force_cubic=at_edge[fits],
                **stereo_kwargs,
            )
            y[:, ch] = column
            methods[fits] = done
        found.append((starts + offset, ends + offset, conf, methods))
    return y, found


def _boundary(edge: int, found: list, limit: int) -> int:
    """Push a write boundary out of any repaired click that straddles it."""
    moved = True
    while moved:
        moved = False
        for starts, ends, _, methods in found:
            hit = (methods != UNREPAIRED) & (starts < edge) & (ends > edge)
            if hit.any():
                edge = int(ends[hit].max())
                moved = True
    return min(edge, limit)


def clean_file(
    src: str | Path,
    dst: str | Path,
    *,
    detector: detect.Detector,
    sensitivity: float = 0.5,
    max_width_ms: float = DEFAULT_MAX_WIDTH_MS,
    stereo_link: bool = True,
    progress: Callable[[int, int], None] | None = None,
    report_only: bool = False,
) -> dict:
    """Write dst, dst.removed.<ext> and dst.report.json. Returns the report.

    ``report_only`` still runs the full repair, because the report's residual levels are
    measured on what the repair actually removed; it just writes no audio.
    """
    dst = Path(dst)
    info = io.probe(src)
    removed_path, report_path = sidecars(dst)
    io.check_outputs((src,), (dst, removed_path, report_path))
    dst.parent.mkdir(parents=True, exist_ok=True)
    io.format_for(dst, info)  # up front, so a dry run refuses what the real run would refuse

    hi, lo, gate = detect.thresholds(sensitivity, detector.calibration.hi, detector.calibration.lo)
    max_width = max(1, int(round(max_width_ms * 1e-3 * info.samplerate)))
    core = max(1, int(CORE_SECONDS * info.samplerate))
    overlap = max(
        CONTEXT + STEREO_HALF_WIDTH + max_width + 1, int(OVERLAP_SECONDS * info.samplerate)
    )

    clicks: list[report.Click] = []
    emitted = 0
    # A dry run opened neither output, and they may be a previous real run's.
    with io.unlink_on_failure(() if report_only else (dst, removed_path, report_path)):
        with ExitStack() as stack:
            out_fh = None if report_only else stack.enter_context(io.Writer(dst, info))
            rem_fh = None if report_only else stack.enter_context(io.Writer(removed_path, info))
            for block in io.read_blocks(info, core, overlap):
                y, found = _process_block(
                    block, info, detector, hi, lo, gate, max_width, stereo_link=stereo_link
                )
                block_end = block.core_start - block.pre + block.data.shape[0]
                edge = block.core_start + block.core_len
                stop = _boundary(edge, found, min(info.frames, block_end))
                lo_i = emitted - block.core_start + block.pre
                hi_i = stop - block.core_start + block.pre
                original = block.data[lo_i:hi_i]
                cleaned, removed = io.split(original, y[lo_i:hi_i], info)
                if out_fh is not None and rem_fh is not None:
                    out_fh.write(cleaned)
                    rem_fh.write(removed)

                for ch, (starts, ends, conf, methods) in enumerate(found):
                    # By start, so every span belongs to exactly one block. A span can only
                    # cross `stop` if it was left unrepaired, and then it contributes no residual.
                    own = (starts >= emitted) & (starts < stop)
                    for i in np.flatnonzero(own):
                        span = removed[starts[i] - emitted : min(ends[i], stop) - emitted, ch]
                        clicks.append(
                            report.Click(
                                channel=ch,
                                start_sample=int(starts[i]),
                                end_sample=int(ends[i]),
                                width_samples=int(ends[i] - starts[i]),
                                confidence=float(conf[i]),
                                residual_rms=(
                                    float(np.sqrt(np.mean((span / info.scale) ** 2)))
                                    if span.size
                                    else 0.0
                                ),
                                repair=METHOD_NAMES[int(methods[i])],
                            )
                        )
                emitted = stop
                if progress is not None:
                    progress(emitted, info.frames)

        if emitted != info.frames:
            raise io.AudioError(
                f"{src}: wrote {emitted} of {info.frames} frames; the block seams did not line up"
            )

        built = report.build(
            input_path=str(src),
            sample_rate=info.samplerate,
            channels=info.channels,
            frames=info.frames,
            clicks=clicks,
        )
        report.write(built, report_path)
    return built


# --------------------------------------------------------------------------- presentation


def _clock(seconds: float) -> str:
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _elapsed(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    return f"{minutes}m{secs:02d}s" if minutes else f"{secs}s"


def _describe(path: Path, info: io.Info) -> str:
    return f"{path.name}  {_clock(info.duration_s)}  {info.samplerate} Hz  {info.channels}ch"


def _summarise(built: dict, seconds: float, device: str, verb: str = "repaired") -> str:
    totals = built["totals"]
    return (
        f"detected {totals['count']:,} clicks ({totals['pct_of_duration']:.2f}% of duration)\n"
        f"{verb} in {_elapsed(seconds)} on {device}"
    )


def _progress(started: float) -> Callable[[int, int], None] | None:
    """One overwritten line on a terminal. Nothing at all when stderr is a pipe."""
    if not sys.stderr.isatty():
        return None

    def tick(done: int, total: int) -> None:
        click.echo(
            f"\r  {100.0 * done / total:5.1f}%  {_elapsed(time.perf_counter() - started)}   ",
            nl=False,
            err=True,
        )

    return tick


def _detector(device: str, weights: str | None) -> detect.Detector:
    resolved = detect.resolve_device(device)
    if device == "cuda" and resolved.type != "cuda":
        click.echo("cuda was requested but is not available here, using cpu", err=True)
    return detect.Detector.load(weights, resolved)


def _wrap(message: str, indent: str) -> str:
    """A paragraph on a terminal, one unbroken line down a pipe so grep still works."""
    if not sys.stderr.isatty():
        return message
    width = max(40, min(shutil.get_terminal_size((88, 24)).columns, 96) - 8)
    return textwrap.fill(message, width, subsequent_indent=indent)


def _fail(message: str) -> NoReturn:
    raise click.ClickException(_wrap(message, "       "))


# --------------------------------------------------------------------------- commands

DEVICE_CHOICE = click.Choice(["auto", "cuda", "cpu"], case_sensitive=False)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="grooveclean")
def main() -> None:
    """Offline declicker for vinyl and 78rpm transfers.

    Finds the ticks and pops, interpolates over them, and writes what it took out to a
    second file so you can listen to it and check nothing musical went with them.
    """


@main.command(short_help="Declick one file.")
@click.argument("source", type=click.Path(path_type=Path))
@click.option("-o", "--output", required=True, type=click.Path(path_type=Path), help="Output file.")
@click.option(
    "--sensitivity",
    default=0.5,
    show_default=True,
    type=click.FloatRange(0.0, 1.0),
    help="0 finds only the obvious damage, 1 is aggressive. 0.5 is the trained point.",
)
@click.option(
    "--max-width-ms",
    default=DEFAULT_MAX_WIDTH_MS,
    show_default=True,
    type=click.FloatRange(0.01, 1000.0),
    help="Longest span to interpolate. Anything wider is reported unrepaired.",
)
@click.option(
    "--device",
    default="auto",
    show_default=True,
    type=DEVICE_CHOICE,
    help="Where to run the detector. Auto takes the GPU when there is one.",
)
@click.option("--weights", type=click.Path(path_type=Path), help="Override the bundled detector.")
@click.option(
    "--stereo-link/--no-stereo-link",
    default=True,
    show_default=True,
    help="For stereo files, reconstruct one-wall clicks from the clean companion channel.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Write only the report. No audio is written, and the run costs no disk.",
)
def clean(
    source: Path,
    output: Path,
    sensitivity: float,
    max_width_ms: float,
    device: str,
    weights: Path | None,
    stereo_link: bool,
    dry_run: bool,
) -> None:
    """Declick one file into OUTPUT, OUTPUT.removed.<ext> and OUTPUT.report.json."""
    try:
        info = io.probe(source)
    except io.AudioError as exc:
        _fail(str(exc))
    click.echo(_describe(source, info), err=True)
    try:
        detector = _detector(device, str(weights) if weights else None)
        started = time.perf_counter()
        built = clean_file(
            source,
            output,
            detector=detector,
            sensitivity=sensitivity,
            max_width_ms=max_width_ms,
            stereo_link=stereo_link,
            progress=_progress(started),
            report_only=dry_run,
        )
    except (io.AudioError, detect.DetectorError) as exc:
        _fail(str(exc))
    except OUT_OF_MEMORY:
        _fail("ran out of memory; try --device cpu, or split the file into shorter sides")
    except OSError as exc:
        _fail(f"{output}: could not be written ({exc})")
    if sys.stderr.isatty():
        click.echo("\r" + " " * 24 + "\r", nl=False, err=True)
    verb = "surveyed" if dry_run else "repaired"
    click.echo(
        _summarise(built, time.perf_counter() - started, detector.device.type, verb), err=True
    )
    if not dry_run and built["totals"]["count"]:
        click.echo(f"hear what came out:  grooveclean audit {output}", err=True)


def _batch_complete(source: Path, target: Path, *, report_only: bool) -> bool:
    """Resume only readable output sets whose report and audio match the source metadata."""
    removed_path, report_path = sidecars(target)
    try:
        built = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(built, dict):
            return False
        info = io.probe(source)
        if (
            Path(built["input"]).resolve() != source.resolve()
            or built["sample_rate"] != info.samplerate
            or built["channels"] != info.channels
            or built["duration_s"] != round(info.duration_s, 3)
            or not isinstance(built["clicks"], list)
        ):
            return False
        for position, entry in enumerate(built["clicks"], start=1):
            report.check_click(entry, position, channels=info.channels, frames=info.frames)
        if built["totals"] != report.totals(built["clicks"], info.frames):
            return False
        if not report_only:
            expected = (info.samplerate, info.channels, info.frames, info.subtype)
            for path in (target, removed_path):
                audio = io.probe(path)
                if (audio.samplerate, audio.channels, audio.frames, audio.subtype) != expected:
                    return False
        return True
    except (io.AudioError, OSError, ValueError, KeyError, TypeError):
        return False


@main.command(short_help="Declick a folder of files.")
@click.argument("directory", type=click.Path(path_type=Path))
@click.option(
    "-o",
    "--output-dir",
    type=click.Path(path_type=Path),
    help="Where to write results. Defaults to a cleaned/ folder inside DIRECTORY.",
)
@click.option(
    "--sensitivity",
    default=0.5,
    show_default=True,
    type=click.FloatRange(0.0, 1.0),
    help="0 finds only the obvious damage, 1 is aggressive. 0.5 is the trained point.",
)
@click.option(
    "--max-width-ms",
    default=DEFAULT_MAX_WIDTH_MS,
    show_default=True,
    type=click.FloatRange(0.01, 1000.0),
    help="Longest span to interpolate. Anything wider is reported unrepaired.",
)
@click.option(
    "--device",
    default="auto",
    show_default=True,
    type=DEVICE_CHOICE,
    help="Where to run the detector. Auto takes the GPU when there is one.",
)
@click.option("--weights", type=click.Path(path_type=Path), help="Override the bundled detector.")
@click.option(
    "--stereo-link/--no-stereo-link",
    default=True,
    show_default=True,
    help="For stereo files, reconstruct one-wall clicks from the clean companion channel.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Write only the report. No audio is written, and the run costs no disk.",
)
@click.option(
    "--skip-existing",
    is_flag=True,
    help="Skip complete output sets (or reports with --dry-run). Resumes an interrupted run.",
)
@click.option(
    "--format",
    "extension",
    default="wav",
    show_default=True,
    type=click.Choice(io.OUTPUT_FORMATS, case_sensitive=False),
    help="Container for the cleaned files. FLAC roughly halves what a stack of sides costs.",
)
def batch(
    directory: Path,
    output_dir: Path | None,
    sensitivity: float,
    max_width_ms: float,
    device: str,
    weights: Path | None,
    stereo_link: bool,
    dry_run: bool,
    skip_existing: bool,
    extension: str,
) -> None:
    """Declick every audio file in DIRECTORY. Files that fail do not stop the run."""
    try:
        sources = io.audio_files(directory)
    except io.AudioError as exc:
        _fail(str(exc))
    if not sources:
        _fail(f"{directory}: no audio files to clean (WAV, FLAC, AIFF, W64, CAF or RF64)")

    destination = Path(output_dir) if output_dir else directory / "cleaned"
    if destination.resolve() in {s.parent.resolve() for s in sources}:
        _fail(f"{destination}: would overwrite the input files, choose another -o")
    targets = [destination / f"{source.stem}.{extension.lower()}" for source in sources]
    try:
        # Plan the entire set before writing: different source extensions can share a stem,
        # and one file's cleaned output can be another file's difference output.
        io.check_outputs(
            sources, (path for target in targets for path in (target, *sidecars(target)))
        )
    except (io.AudioError, OSError) as exc:
        _fail(f"batch output conflict: {exc}. Rename conflicting sources or choose another -o")
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _fail(f"{destination}: could not create the output directory ({exc})")

    detector = None
    failed = skipped = processed = 0
    for index, (source, target) in enumerate(zip(sources, targets, strict=True), start=1):
        prefix = f"[{index}/{len(sources)}] {source.name}"
        if skip_existing and _batch_complete(source, target, report_only=dry_run):
            skipped += 1
            click.echo(f"{prefix}: already done", err=True)
            continue
        if detector is None:
            try:
                detector = _detector(device, str(weights) if weights else None)
            except detect.DetectorError as exc:
                _fail(str(exc))
            except OUT_OF_MEMORY:
                _fail("ran out of memory loading the detector; try --device cpu or free memory")
        try:
            started = time.perf_counter()
            built = clean_file(
                source,
                target,
                detector=detector,
                sensitivity=sensitivity,
                max_width_ms=max_width_ms,
                stereo_link=stereo_link,
                report_only=dry_run,
            )
        except (io.AudioError, detect.DetectorError, OSError, *OUT_OF_MEMORY) as exc:
            failed += 1
            click.echo(_wrap(f"{prefix}: skipped, {exc}", "  "), err=True)
            continue
        totals = built["totals"]
        processed += 1
        click.echo(
            f"{prefix}: {totals['count']:,} clicks "
            f"({totals['pct_of_duration']:.2f}%) in {_elapsed(time.perf_counter() - started)}",
            err=True,
        )
    verb = "surveyed" if dry_run else "cleaned"
    summary = f"{processed} of {len(sources)} {verb} into {destination}"
    if skipped:
        summary += f"; {skipped} already done"
    if failed:
        summary += f"; {failed} failed"
    click.echo(summary, err=True)
    if failed:
        sys.exit(1)


# --------------------------------------------------------------------------- review


def selection_options(fn: Callable) -> Callable:
    """The three ways of naming repairs, shared by audit and revert."""
    options = (
        click.option(
            "--clicks",
            metavar="LIST",
            help="Click numbers from the audit table, like 3,17,204 or 12-18.",
        ),
        click.option(
            "--between",
            metavar="START-END",
            help="Every repair in a stretch of the side, like 1:32-1:40.",
        ),
        click.option(
            "--wider-than",
            metavar="MS",
            type=click.FloatRange(0.0, 1000.0),
            help="Every repair longer than this many milliseconds.",
        ),
        click.option(
            "--confidence-below",
            metavar="P",
            type=click.FloatRange(0.0, 1.0),
            help="Every repair the detector was less sure than this about.",
        ),
    )
    for option in reversed(options):
        fn = option(fn)
    return fn


def _selected(cleaned: Path, **asked: str | float | None) -> tuple[review.Pair, list[int]]:
    try:
        pair = review.open_pair(cleaned)
        chosen = review.select(
            pair.clicks,
            rate=pair.cleaned.samplerate,
            indices=asked["clicks"],
            between=asked["between"],
            wider_than_ms=asked["wider_than"],
            confidence_below=asked["confidence_below"],
        )
    except (io.AudioError, review.ReviewError) as exc:
        _fail(str(exc))
    if not chosen:
        total = pair.report["totals"]["count"]
        _fail(
            f"{cleaned}: nothing to review, the run found no clicks in it"
            if not total
            else f"{cleaned}: no repairs here match (its report lists {total:,} clicks)"
        )
    return pair, chosen


@main.command(short_help="Hear what a run took out.")
@click.argument("cleaned", type=click.Path(path_type=Path))
@click.option(
    "-o",
    "--output",
    type=click.Path(path_type=Path),
    help="Base name for the pair. Defaults to CLEANED with .audit in the name.",
)
@click.option(
    "--top",
    default=20,
    show_default=True,
    type=click.IntRange(0),
    help="How many repairs to include. 0 takes every one that matched.",
)
@click.option(
    "--sort",
    "order",
    default="removed",
    show_default=True,
    type=click.Choice(list(review.SORT_KEYS)),
    help="Which to take first: the loudest thing removed, the widest span, the least "
    "confident, or simply the earliest.",
)
@click.option(
    "--context-ms",
    default=250.0,
    show_default=True,
    type=click.FloatRange(0.0, 10000.0),
    help="Music to keep either side of each repair.",
)
@selection_options
def audit(
    cleaned: Path,
    output: Path | None,
    top: int,
    order: str,
    context_ms: float,
    clicks: str | None,
    between: str | None,
    wider_than: float | None,
    confidence_below: float | None,
) -> None:
    """Cut the repairs in CLEANED out into two short files, before and after.

    The two are the same length sample for sample, so playing one against the other is an
    instant A/B on the work rather than a hunt through the whole side. The table names the
    click number behind every excerpt, which is what `grooveclean revert --clicks` takes.
    """
    asked = dict(
        clicks=clicks, between=between, wider_than=wider_than, confidence_below=confidence_below
    )
    pair, chosen = _selected(cleaned, **asked)
    base = Path(output) if output else io.sidecar(cleaned, ".audit")
    before_path, after_path = io.sidecar(base, ".before"), io.sidecar(base, ".after")
    try:
        rows = review.audit(
            pair, review.rank(pair.clicks, chosen, order, top), before_path, after_path, context_ms
        )
        length = io.probe(before_path).duration_s
    except (io.AudioError, review.ReviewError) as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"{before_path}: could not be written ({exc})")

    info = pair.cleaned
    click.echo("excerpt  click        time  ch     width  conf  removed dBFS")
    for number, index in rows:
        entry = pair.clicks[index]
        click.echo(
            f"{number:7d}  {index + 1:5d}"
            f"  {review.timestamp(entry['start_sample'], info.samplerate):>10}"
            f"  {review.channel_name(entry['channel'], info.channels):>2}"
            f"  {entry['width_samples'] / info.samplerate * 1e3:6.2f}ms"
            f"  {entry['confidence']:.2f}  {review.dbfs(entry['residual_rms']):>12}"
        )
    click.echo(
        f"{review.plural(len(rows), 'repair')} in {review.plural(rows[-1][0], 'excerpt')}, "
        f"{_clock(length)} each, written to {before_path.name} and {after_path.name}",
        err=True,
    )
    click.echo("Play them against each other, then put back anything you disagree with:", err=True)
    click.echo(
        f"  grooveclean revert {cleaned} -o fixed{cleaned.suffix} --clicks {rows[0][1] + 1}",
        err=True,
    )


@main.command(short_help="Put chosen repairs back.")
@click.argument("cleaned", type=click.Path(path_type=Path))
@click.option("-o", "--output", required=True, type=click.Path(path_type=Path), help="Output file.")
@selection_options
def revert(
    cleaned: Path,
    output: Path,
    clicks: str | None,
    between: str | None,
    wider_than: float | None,
    confidence_below: float | None,
) -> None:
    """Undo repairs in CLEANED, into OUTPUT with its own difference file and report.

    The audio that goes back is the audio that was there, taken from the difference file
    rather than guessed at, so a reverted span is the input again to the sample.
    """
    asked = dict(
        clicks=clicks, between=between, wider_than=wider_than, confidence_below=confidence_below
    )
    if all(value is None for value in asked.values()):
        _fail(
            "say which repairs to put back, with --clicks, --between, --wider-than or "
            "--confidence-below. Putting all of them back would just give you the file you "
            "started with."
        )
    pair, chosen = _selected(cleaned, **asked)
    try:
        built = review.revert(pair, chosen, Path(output))
    except (io.AudioError, review.ReviewError) as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"{output}: could not be written ({exc})")
    click.echo(
        f"put back {len(chosen):,} of {pair.report['totals']['count']:,} repairs, "
        f"{built['totals']['count']:,} still repaired in {output.name}",
        err=True,
    )


@main.command("timeline")
@click.argument("report_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--bucket-seconds", default=10.0, type=float, show_default=True,
              help="Time per bucket, rounded to the nearest sample.")
@click.option("--sort", "order", type=click.Choice(list(timeline.SORT_KEYS)), default="time",
              show_default=True, help="Rank by time, coverage, event rate, or unrepaired rate.")
@click.option("--top", type=click.IntRange(1), help="Show only the first N buckets after sorting.")
@click.option("--format", "output_format", type=click.Choice(["text", "json", "csv"]),
              default="text", show_default=True)
def timeline_command(report_path: Path, bucket_seconds: float, order: str,
                     top: int | None, output_format: str) -> None:
    """Summarize damage from REPORT_PATH without reading audio or running detection."""
    try:
        built = timeline.build(json.loads(report_path.read_text(encoding="utf-8")), bucket_seconds)
    except (OSError, ValueError, TypeError) as exc:
        raise click.ClickException(f"{report_path}: {exc}") from exc
    rows = sorted(built["buckets"], key=timeline.SORT_KEYS[order])
    built["buckets"] = rows[:top] if top else rows
    built["shown_buckets"] = len(built["buckets"])
    built["sort"] = order
    if output_format == "json":
        click.echo(json.dumps(built, indent=2, allow_nan=False))
    elif output_format == "csv":
        output = text_io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(["start_s", "end_s", "channel", "events", "unrepaired_events",
                         "events_per_second", "repaired_samples", "repaired_pct"])
        for row in built["buckets"]:
            for ch in row["channels"]:
                writer.writerow([row["start_s"], row["end_s"], ch["channel"], ch["events"],
                                 ch["unrepaired_events"], ch["events_per_second"],
                                 ch["repaired_samples"], ch["repaired_pct"]])
        click.echo(output.getvalue(), nl=False)
    else:
        summary = built["summary"]
        click.echo(
            f"Whole report: {summary['events']:,} events, "
            f"{summary['unrepaired_events']:,} unrepaired, "
            f"{summary['repaired_pct']:.2f}% repaired. "
            f"Showing {built['shown_buckets']:,}/{built['total_buckets']:,} buckets."
        )
        click.echo("Seconds              Events    /sec  Unrepaired  Repaired  "
                   "Channels (events / repaired)")
        for row in built["buckets"]:
            breakdown = ", ".join(
                f"ch{ch['channel']}: {ch['events']} / {ch['repaired_pct']:.2f}%"
                for ch in row["channels"]
            )
            click.echo(
                f"{row['start_s']:8.3f}-{row['end_s']:<8.3f} {row['events']:7d} "
                f"{row['events_per_second']:7.2f} {row['unrepaired_events']:11d} "
                f"{row['repaired_pct']:8.2f}%  {breakdown}"
            )
        if not built["buckets"]:
            click.echo("No timeline buckets (zero-duration report).")
        click.echo("Coverage is channel-normalized; report duration precision is 1 ms.")


if __name__ == "__main__":
    main()
