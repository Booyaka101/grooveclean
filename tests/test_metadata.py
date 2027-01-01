"""Lossless container metadata round-trip tests (FLAC, WAV, RF64, AIFF) and PCM exactness."""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from click.testing import CliRunner

from conftest import music, one_click, read_exact, write
from grooveclean import cli, io, metadata, review


def _make_flac_block(block_type: int, payload: bytes, *, is_last: bool = False) -> bytes:
    flag = 0x80 if is_last else 0
    return bytes((flag | block_type,)) + len(payload).to_bytes(3, "big") + payload


def _inject_flac_blocks(path: Path, extra_blocks: list[tuple[int, bytes]]) -> None:
    data = path.read_bytes()
    assert data[:4] == b"fLaC"
    pos = 4
    kept: list[tuple[int, bytes]] = []
    while True:
        hdr = data[pos : pos + 4]
        is_last = bool(hdr[0] & 0x80)
        btype = hdr[0] & 0x7F
        length = int.from_bytes(hdr[1:4], "big")
        kept.append((btype, data[pos + 4 : pos + 4 + length]))
        pos += 4 + length
        if is_last:
            break
    audio = data[pos:]
    singletons = (metadata.FLAC_VORBIS_COMMENT, metadata.FLAC_CUESHEET)
    extra_types = {bt for bt, _ in extra_blocks if bt in singletons}
    kept = [(bt, pl) for bt, pl in kept if bt not in extra_types]
    all_blocks = kept + extra_blocks
    out = bytearray(b"fLaC")
    for idx, (btype, payload) in enumerate(all_blocks):
        out.extend(_make_flac_block(btype, payload, is_last=(idx == len(all_blocks) - 1)))
    out.extend(audio)
    path.write_bytes(bytes(out))


def _read_flac_blocks(path: Path) -> tuple[list[tuple[int, bytes, bool]], bytes]:
    data = path.read_bytes()
    assert data[:4] == b"fLaC"
    pos = 4
    blocks: list[tuple[int, bytes, bool]] = []
    while True:
        hdr = data[pos : pos + 4]
        is_last = bool(hdr[0] & 0x80)
        btype = hdr[0] & 0x7F
        length = int.from_bytes(hdr[1:4], "big")
        blocks.append((btype, data[pos + 4 : pos + 4 + length], is_last))
        pos += 4 + length
        if is_last:
            return blocks, data[pos:]


def _build_vorbis_comment(vendor: str, tags: list[str]) -> bytes:
    vb = vendor.encode("utf-8")
    out = bytearray(struct.pack("<I", len(vb)) + vb + struct.pack("<I", len(tags)))
    for tag in tags:
        tb = tag.encode("utf-8")
        out.extend(struct.pack("<I", len(tb)) + tb)
    return bytes(out)


def _pack_iff_chunk(cid: bytes, payload: bytes, endian: str) -> bytes:
    pad = b"\x00" if len(payload) & 1 else b""
    return cid + struct.pack(f"{endian}I", len(payload)) + payload + pad


def _build_flac_picture(picture_type: int, data: bytes, mime: bytes = b"image/png") -> bytes:
    desc = b""
    return (
        struct.pack(">II", picture_type, len(mime))
        + mime
        + struct.pack(">I", len(desc))
        + desc
        + struct.pack(">IIIII", 1, 1, 24, 0, len(data))
        + data
    )


def _build_flac_cuesheet(lead_in: int = 88200) -> bytes:
    mcn = b"MCN12345".ljust(128, b"\x00")
    leadout = struct.pack(">QB12sB", 96000, 170, bytes(12), 0) + bytes(13) + b"\x00"
    return mcn + struct.pack(">QB", lead_in, 0) + bytes(258) + bytes((1,)) + leadout


def _read_iff_chunks(
    path: Path, endian: str
) -> tuple[bytes, int, bytes, list[tuple[bytes, bytes]]]:
    raw = path.read_bytes()
    magic = raw[:4]
    header_size = struct.unpack(f"{endian}I", raw[4:8])[0]
    form = raw[8:12]
    chunks: list[tuple[bytes, bytes]] = []
    pos = 12
    data_size64 = None
    while pos < len(raw):
        cid = raw[pos : pos + 4]
        sz = struct.unpack(f"{endian}I", raw[pos + 4 : pos + 8])[0]
        actual = data_size64 if (magic == b"RF64" and cid == b"data" and sz == 0xFFFFFFFF) else sz
        assert actual is not None
        payload = raw[pos + 8 : pos + 8 + actual]
        if magic == b"RF64" and cid == b"ds64":
            _, data_size64 = struct.unpack("<QQ", payload[:16])
        chunks.append((cid, payload))
        pos += 8 + actual + (actual & 1)
    assert pos == len(raw)
    return magic, header_size, form, chunks


def _append_iff_chunks(path: Path, extras: list[tuple[bytes, bytes]], endian: str) -> None:
    raw = path.read_bytes()
    magic = raw[:4]
    out = bytearray(raw)
    for cid, payload in extras:
        out.extend(_pack_iff_chunk(cid, payload, endian))
    new_container_size = len(out) - 8
    if magic == b"RF64":
        assert out[12:16] == b"ds64"
        out[20:28] = struct.pack("<Q", new_container_size)
    else:
        out[4:8] = struct.pack(f"{endian}I", new_container_size)
    path.write_bytes(bytes(out))


def _clicked_audio(rate: int = 44100, seconds: float = 1.5) -> np.ndarray:
    rng = np.random.default_rng(2027)
    data = music(rate, seconds, 2, rng)
    click = one_click(rate, rng) * 0.5
    at = rate // 2
    data[at : at + click.size, 0] += click
    return np.clip(data, -0.97, 0.97)


def test_flac_metadata_roundtrip_multiple_pictures_and_exact_pcm(detector, tmp_path):
    source = tmp_path / "tagged_96k.flac"
    write(source, _clicked_audio(96000, 1.0), 96000, "PCM_24")
    vorbis = _build_vorbis_comment("grooveclean-test", ["ARTIST=Test Band", "ALBUM=Vinyl Side A"])
    pic_front = _build_flac_picture(3, b"front-cover-bytes")
    pic_back = _build_flac_picture(4, b"back-cover-bytes-123")
    cuesheet = _build_flac_cuesheet()
    app_block = b"TEST" + b"app-meta"
    _inject_flac_blocks(
        source,
        [
            (metadata.FLAC_VORBIS_COMMENT, vorbis),
            (metadata.FLAC_PICTURE, pic_front),
            (metadata.FLAC_PICTURE, pic_back),
            (metadata.FLAC_CUESHEET, cuesheet),
            (metadata.FLAC_APPLICATION, app_block),
        ],
    )

    out = tmp_path / "clean_96k.flac"
    built = cli.clean_file(source, out, detector=detector)
    assert built["totals"]["count"] > 0

    blocks, _ = _read_flac_blocks(out)
    assert sum(1 for _, _, last in blocks if last) == 1
    assert blocks[-1][2] is True
    assert blocks[0][0] == 0  # STREAMINFO stays first
    by_type: dict[int, list[bytes]] = {}
    for btype, payload, _ in blocks:
        by_type.setdefault(btype, []).append(payload)
    assert by_type[metadata.FLAC_VORBIS_COMMENT] == [vorbis]
    assert by_type[metadata.FLAC_PICTURE] == [pic_front, pic_back]
    assert by_type[metadata.FLAC_CUESHEET] == [cuesheet]
    assert by_type[metadata.FLAC_APPLICATION] == [app_block]

    # Exact lossless PCM invariant after metadata rewrite.
    original = read_exact(source)
    cleaned = read_exact(out)
    removed = read_exact(io.sidecars(out)[0])
    assert np.array_equal(cleaned + removed, original)

    # Revert also carries metadata and keeps PCM exact.
    pair = review.open_pair(out)
    chosen = review.select(pair.clicks, rate=96000)
    reverted = tmp_path / "reverted_96k.flac"
    review.revert(pair, chosen, reverted)
    rev_blocks, _ = _read_flac_blocks(reverted)
    rev_pics = [p for bt, p, _ in rev_blocks if bt == metadata.FLAC_PICTURE]
    assert rev_pics == [pic_front, pic_back]
    assert np.array_equal(read_exact(reverted), original)

    # Opt-out via --no-metadata skips copying tags/pictures.
    bare = tmp_path / "bare.flac"
    cli.clean_file(source, bare, detector=detector, preserve_metadata=False)
    bare_blocks, _ = _read_flac_blocks(bare)
    assert not any(bt == metadata.FLAC_PICTURE for bt, _, _ in bare_blocks)


def test_wav_metadata_roundtrip_odd_length_and_bext_ordering(detector, tmp_path):
    source = tmp_path / "tagged.wav"
    write(source, _clicked_audio(44100, 1.0), 44100, "PCM_24")
    # Odd-length LIST/INFO (17 bytes), bext, cue, smpl, id3, ID3, plus non-metadata LIST/wavl.
    info_odd = b"INFO" + b"INAM" + struct.pack("<I", 5) + b"Song\x00"  # 17 bytes (odd!)
    bext = b"BWF test description".ljust(602, b"\x00")
    cue = struct.pack("<I", 1) + struct.pack("<II4sIII", 1, 0, b"data", 0, 0, 0)
    smpl = struct.pack("<9I", 0, 0, 0, 60, 0, 0, 0, 0, 0)
    id3_lower = b"ID3\x03\x00\x00\x00\x00\x00\x05hello"  # 15 bytes (odd!)
    id3_upper = b"ID3\x04\x00\x00\x00\x00\x00\x03abc"
    list_skip = b"wavl" + b"skip"
    _append_iff_chunks(
        source,
        [
            (b"LIST", info_odd),
            (b"LIST", list_skip),
            (b"bext", bext),
            (b"cue ", cue),
            (b"smpl", smpl),
            (b"id3 ", id3_lower),
            (b"ID3 ", id3_upper),
        ],
        "<",
    )

    out = tmp_path / "clean.wav"
    cli.clean_file(source, out, detector=detector)
    magic, header_size, form, chunks = _read_iff_chunks(out, "<")
    assert magic == b"RIFF" and form == b"WAVE"
    assert header_size == out.stat().st_size - 8
    cids = [c for c, _ in chunks]
    assert cids.index(b"bext") < cids.index(b"data")
    by_id: dict[bytes, list[bytes]] = {}
    for cid, payload in chunks:
        by_id.setdefault(cid, []).append(payload)
    assert by_id[b"LIST"] == [info_odd]
    assert by_id[b"bext"] == [bext]
    assert by_id[b"cue "] == [cue]
    assert by_id[b"smpl"] == [smpl]
    assert by_id[b"id3 "] == [id3_lower]
    assert by_id[b"ID3 "] == [id3_upper]

    original = read_exact(source)
    cleaned = read_exact(out)
    removed = read_exact(io.sidecars(out)[0])
    assert np.array_equal(cleaned + removed, original)


def test_rf64_metadata_roundtrip_updates_ds64_and_preserves_pcm(detector, tmp_path):
    source = tmp_path / "archival.rf64"
    sf.write(str(source), _clicked_audio(44100, 1.0), 44100, subtype="PCM_24", format="RF64")
    info_odd = b"INFO" + b"IART" + struct.pack("<I", 5) + b"Band\x00"
    bext = b"RF64 BWF".ljust(602, b"\x00")
    _append_iff_chunks(source, [(b"LIST", info_odd), (b"bext", bext)], "<")

    out = tmp_path / "archival.clean.rf64"
    cli.clean_file(source, out, detector=detector)
    magic, header_size, form, chunks = _read_iff_chunks(out, "<")
    assert magic == b"RF64" and header_size == 0xFFFFFFFF and form == b"WAVE"
    ds64 = dict(chunks)[b"ds64"]
    riff_size64, data_size64 = struct.unpack("<QQ", ds64[:16])
    assert riff_size64 == out.stat().st_size - 8
    src_ds64 = dict(_read_iff_chunks(source, "<")[3])[b"ds64"]
    assert data_size64 == struct.unpack("<Q", src_ds64[8:16])[0]
    assert dict(chunks)[b"LIST"] == info_odd
    assert dict(chunks)[b"bext"] == bext
    assert np.array_equal(read_exact(out) + read_exact(io.sidecars(out)[0]), read_exact(source))


def test_aiff_metadata_roundtrip_and_exact_pcm(detector, tmp_path):
    source = tmp_path / "side.aiff"
    write(source, _clicked_audio(44100, 1.0), 44100, "PCM_24")
    extras = [
        (b"NAME", b"Track One"),  # odd length (9)
        (b"AUTH", b"Artist"),
        (b"(c) ", b"1968 Label"),
        (b"ANNO", b"Transfer note!"),
        (b"MARK", struct.pack(">H", 0)),
        (b"ID3 ", b"ID3\x03\x00\x00\x00\x00\x00\x03xyz"),
    ]
    _append_iff_chunks(source, extras, ">")

    out = tmp_path / "side.clean.aiff"
    cli.clean_file(source, out, detector=detector)
    magic, header_size, form, chunks = _read_iff_chunks(out, ">")
    assert magic == b"FORM" and form == b"AIFF"
    assert header_size == out.stat().st_size - 8
    chunk_map = dict(chunks)
    for cid, payload in extras:
        assert chunk_map[cid] == payload
    assert np.array_equal(read_exact(out) + read_exact(io.sidecars(out)[0]), read_exact(source))


def test_metadata_noop_on_cross_container_and_untagged(tmp_path):
    wav = tmp_path / "plain.wav"
    flac = tmp_path / "plain.flac"
    write(wav, np.zeros((1000, 1)), 44100, "PCM_16")
    write(flac, np.zeros((1000, 1)), 44100, "PCM_16")
    assert metadata.copy_metadata(wav, flac) is False
    assert metadata.copy_metadata(wav, wav) is False
    dst = tmp_path / "plain_out.wav"
    write(dst, np.zeros((1000, 1)), 44100, "PCM_16")
    assert metadata.copy_metadata(wav, dst) is False


def test_cli_no_metadata_flag_on_clean_batch_and_revert(tmp_path):
    source = tmp_path / "src.flac"
    write(source, _clicked_audio(44100, 1.0), 44100, "PCM_24")
    pic = _build_flac_picture(3, b"cover")
    _inject_flac_blocks(source, [(metadata.FLAC_PICTURE, pic)])

    runner = CliRunner()
    out = tmp_path / "cleaned.flac"
    res = runner.invoke(cli.main, ["clean", str(source), "-o", str(out), "--device", "cpu"])
    assert res.exit_code == 0, res.output
    assert any(bt == metadata.FLAC_PICTURE for bt, _, _ in _read_flac_blocks(out)[0])

    rev_bare = tmp_path / "rev_bare.flac"
    res = runner.invoke(
        cli.main,
        ["revert", str(out), "-o", str(rev_bare), "--clicks", "1", "--no-metadata"],
    )
    assert res.exit_code == 0, res.output
    assert not any(bt == metadata.FLAC_PICTURE for bt, _, _ in _read_flac_blocks(rev_bare)[0])

    batch_out = tmp_path / "batch_bare"
    batch_in = tmp_path / "batch_in"
    batch_in.mkdir()
    (batch_in / "src.flac").write_bytes(source.read_bytes())
    res = runner.invoke(
        cli.main,
        [
            "batch", str(batch_in), "-o", str(batch_out), "--format", "flac",
            "--no-metadata", "--device", "cpu",
        ],
    )
    assert res.exit_code == 0, res.output
    assert not any(
        bt == metadata.FLAC_PICTURE
        for bt, _, _ in _read_flac_blocks(batch_out / "src.flac")[0]
    )


def test_truncated_metadata_raises_without_corrupting_destination(tmp_path):
    bad = tmp_path / "bad.flac"
    bad.write_bytes(b"fLaC" + bytes((0x84,)) + (500).to_bytes(3, "big") + b"short")
    dst = tmp_path / "dst.flac"
    write(dst, np.zeros((200, 1)), 44100, "PCM_16")
    original = dst.read_bytes()
    with pytest.raises(io.AudioError, match="truncated FLAC"):
        metadata.copy_metadata(bad, dst)
    assert dst.read_bytes() == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bad.flac", "dst.flac"]
