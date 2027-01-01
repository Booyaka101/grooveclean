"""Zero-dependency lossless container metadata preservation for FLAC, WAV/RF64, and AIFF.

Copies non-audio archival metadata blocks/chunks after libsndfile finishes writing PCM frames,
streaming audio bodies in fixed-size buffers so multi-gigabyte transfers stay bounded in memory
and the decoded PCM stream remains bit-identical.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import io, report

COPY_BUF_SIZE = 1 << 20  # 1 MiB streaming buffer

# FLAC metadata block types (RFC 9639). STREAMINFO (0), PADDING (1), and SEEKTABLE (3) stay
# owned by the destination file; non-audio archival blocks are copied from the source.
FLAC_PADDING = 1
FLAC_APPLICATION = 2
FLAC_VORBIS_COMMENT = 4
FLAC_CUESHEET = 5
FLAC_PICTURE = 6
FLAC_COPY_TYPES = frozenset({FLAC_APPLICATION, FLAC_VORBIS_COMMENT, FLAC_CUESHEET, FLAC_PICTURE})

# RIFF/WAVE and RF64 non-audio chunks to carry across. `bext` goes ahead of `data` for BWF tools.
WAV_BEFORE_DATA = frozenset({b"bext"})
WAV_COPY_CHUNKS = frozenset({b"LIST", b"bext", b"cue ", b"smpl", b"id3 ", b"ID3 "})
WAV_LIST_TYPES = frozenset({b"INFO", b"adtl"})

# AIFF/AIFC archival text, cue marker, and ID3 chunks.
AIFF_COPY_CHUNKS = frozenset({b"NAME", b"AUTH", b"(c) ", b"ANNO", b"MARK", b"ID3 "})


@dataclass(slots=True)
class _Chunk:
    chunk_id: bytes
    payload_offset: int
    size: int
    raw_size: int


def _detect_container(path: Path) -> str | None:
    with path.open("rb") as fh:
        head = fh.read(12)
    if head[:4] == b"fLaC":
        return "flac"
    if len(head) == 12 and head[:4] in (b"RIFF", b"RF64") and head[8:12] == b"WAVE":
        return "wave"
    if len(head) == 12 and head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    return None


def _read_exact(fh: BinaryIO, count: int, path: Path) -> bytes:
    data = fh.read(count)
    if len(data) != count:
        raise io.AudioError(f"{path}: truncated container metadata")
    return data


def _stream_copy(src: BinaryIO, dst: BinaryIO, count: int, path: Path) -> None:
    remaining = count
    while remaining > 0:
        chunk = src.read(min(COPY_BUF_SIZE, remaining))
        if not chunk:
            raise io.AudioError(f"{path}: truncated audio container")
        dst.write(chunk)
        remaining -= len(chunk)


def _stream_until_eof(src: BinaryIO, dst: BinaryIO) -> None:
    while True:
        chunk = src.read(COPY_BUF_SIZE)
        if not chunk:
            break
        dst.write(chunk)


def _iter_flac_blocks(
    fh: BinaryIO, file_size: int, path: Path
) -> tuple[list[tuple[int, int, int]], int]:
    """Return ([(block_type, payload_offset, length), ...], audio_offset) for an open FLAC."""
    fh.seek(4)
    blocks: list[tuple[int, int, int]] = []
    pos = 4
    while True:
        hdr = _read_exact(fh, 4, path)
        is_last = bool(hdr[0] & 0x80)
        block_type = hdr[0] & 0x7F
        length = int.from_bytes(hdr[1:4], "big")
        if block_type == 127:
            raise io.AudioError(f"{path}: invalid FLAC metadata block type 127")
        payload_offset = pos + 4
        if payload_offset + length > file_size:
            raise io.AudioError(f"{path}: truncated FLAC metadata block")
        blocks.append((block_type, payload_offset, length))
        pos = payload_offset + length
        fh.seek(pos)
        if is_last:
            return blocks, pos


def _copy_flac_metadata(src: Path, dst: Path) -> bool:
    src_size = src.stat().st_size
    copied: list[tuple[int, bytes]] = []
    with src.open("rb") as src_fh:
        src_blocks, _ = _iter_flac_blocks(src_fh, src_size, src)
        for block_type, offset, length in src_blocks:
            if block_type in FLAC_COPY_TYPES:
                src_fh.seek(offset)
                copied.append((block_type, _read_exact(src_fh, length, src)))
    if not copied:
        return False

    replaced = {block_type for block_type, _ in copied}

    def rewrite(out_fh: BinaryIO) -> None:
        dst_size = dst.stat().st_size
        with dst.open("rb") as dst_fh:
            dst_blocks, audio_offset = _iter_flac_blocks(dst_fh, dst_size, dst)
            head_blocks = [b for b in dst_blocks if b[0] not in replaced and b[0] != FLAC_PADDING]
            tail_blocks = [b for b in dst_blocks if b[0] == FLAC_PADDING]

            plan: list[tuple[int, bytes | None, int, int]] = [
                (bt, None, off, length) for bt, off, length in head_blocks
            ]
            plan.extend((bt, payload, 0, len(payload)) for bt, payload in copied)
            plan.extend((bt, None, off, length) for bt, off, length in tail_blocks)

            out_fh.write(b"fLaC")
            last_index = len(plan) - 1
            for idx, (block_type, payload, off, length) in enumerate(plan):
                flag = 0x80 if idx == last_index else 0
                out_fh.write(bytes((flag | block_type,)) + length.to_bytes(3, "big"))
                if payload is not None:
                    out_fh.write(payload)
                else:
                    dst_fh.seek(off)
                    _stream_copy(dst_fh, out_fh, length, dst)
            dst_fh.seek(audio_offset)
            _stream_until_eof(dst_fh, out_fh)

    report.atomic_write(dst, rewrite, mode="wb", encoding=None)
    return True


# --------------------------------------------------------------------------- RIFF / RF64 / AIFF


def _parse_ds64(fh: BinaryIO, offset: int, size: int, path: Path) -> tuple[int, dict[bytes, int]]:
    if size < 28:
        raise io.AudioError(f"{path}: invalid RF64 ds64 chunk")
    fh.seek(offset)
    data = _read_exact(fh, size, path)
    _riff_size, data_size, _samples, table_len = struct.unpack("<QQQI", data[:28])
    table: dict[bytes, int] = {}
    if 28 + 12 * table_len > size:
        raise io.AudioError(f"{path}: truncated RF64 ds64 size table")
    for idx in range(table_len):
        base = 28 + 12 * idx
        cid = data[base : base + 4]
        sz64 = struct.unpack("<Q", data[base + 4 : base + 12])[0]
        table[cid] = sz64
    return data_size, table


def _iter_iff_chunks(
    fh: BinaryIO, file_size: int, *, endian: str, is_rf64: bool, path: Path
) -> list[_Chunk]:
    chunks: list[_Chunk] = []
    pos = 12
    data_size64: int | None = None
    size_table: dict[bytes, int] = {}
    while pos < file_size:
        if pos + 8 > file_size:
            raise io.AudioError(f"{path}: truncated chunk header")
        fh.seek(pos)
        header = _read_exact(fh, 8, path)
        cid = header[:4]
        raw_size = struct.unpack(f"{endian}I", header[4:8])[0]
        payload_offset = pos + 8
        if is_rf64 and raw_size == 0xFFFFFFFF:
            if cid == b"data" and data_size64 is not None:
                size = data_size64
            elif cid in size_table:
                size = size_table[cid]
            else:
                raise io.AudioError(f"{path}: RF64 chunk {cid!r} missing 64-bit size in ds64")
        else:
            size = raw_size
        if payload_offset + size > file_size:
            raise io.AudioError(f"{path}: truncated chunk {cid!r}")
        if is_rf64 and cid == b"ds64" and data_size64 is None:
            data_size64, size_table = _parse_ds64(fh, payload_offset, size, path)
        chunks.append(
            _Chunk(chunk_id=cid, payload_offset=payload_offset, size=size, raw_size=raw_size)
        )
        padded_end = payload_offset + size + (size & 1)
        pos = min(file_size, padded_end) if payload_offset + size == file_size else padded_end
    return chunks


def _write_iff_chunk(out_fh: BinaryIO, cid: bytes, payload: bytes, endian: str) -> None:
    size = len(payload)
    out_fh.write(cid + struct.pack(f"{endian}I", size))
    out_fh.write(payload)
    if size & 1:
        out_fh.write(b"\x00")


def _copy_iff_chunk(
    src_fh: BinaryIO, out_fh: BinaryIO, chunk: _Chunk, endian: str, path: Path
) -> None:
    out_fh.write(chunk.chunk_id + struct.pack(f"{endian}I", chunk.raw_size))
    src_fh.seek(chunk.payload_offset)
    _stream_copy(src_fh, out_fh, chunk.size, path)
    if chunk.size & 1:
        out_fh.write(b"\x00")


def _chunk_key(cid: bytes, payload: bytes, *, is_wave: bool) -> tuple[bytes, bytes | None]:
    if is_wave and cid == b"LIST":
        return (cid, payload[:4])
    return (cid, None)


def _copy_iff_metadata(
    src: Path, dst: Path, *, endian: str, copy_ids: frozenset[bytes]
) -> bool:
    is_wave = endian == "<"
    with src.open("rb") as src_fh:
        src_head = _read_exact(src_fh, 12, src)
        src_rf64 = is_wave and src_head[:4] == b"RF64"
        src_size = src.stat().st_size
        src_chunks = _iter_iff_chunks(src_fh, src_size, endian=endian, is_rf64=src_rf64, path=src)
        copied: list[tuple[bytes, bytes]] = []
        for chunk in src_chunks:
            if chunk.chunk_id not in copy_ids:
                continue
            src_fh.seek(chunk.payload_offset)
            payload = _read_exact(src_fh, chunk.size, src)
            if is_wave and chunk.chunk_id == b"LIST" and payload[:4] not in WAV_LIST_TYPES:
                continue
            copied.append((chunk.chunk_id, payload))
    if not copied:
        return False

    replaced_keys = {_chunk_key(cid, payload, is_wave=is_wave) for cid, payload in copied}
    before_data = [item for item in copied if is_wave and item[0] in WAV_BEFORE_DATA]
    after_data = [item for item in copied if not (is_wave and item[0] in WAV_BEFORE_DATA)]

    def rewrite(out_fh: BinaryIO) -> None:
        dst_size = dst.stat().st_size
        with dst.open("rb") as dst_fh:
            dst_head = _read_exact(dst_fh, 12, dst)
            dst_magic = dst_head[:4]
            dst_form = dst_head[8:12]
            dst_rf64 = is_wave and dst_magic == b"RF64"
            dst_chunks = _iter_iff_chunks(
                dst_fh, dst_size, endian=endian, is_rf64=dst_rf64, path=dst
            )

            kept_dst: list[_Chunk] = []
            for chunk in dst_chunks:
                if chunk.chunk_id in copy_ids:
                    if is_wave and chunk.chunk_id == b"LIST":
                        dst_fh.seek(chunk.payload_offset)
                        list_type = dst_fh.read(min(4, chunk.size))
                        if (b"LIST", list_type) in replaced_keys:
                            continue
                    elif (chunk.chunk_id, None) in replaced_keys:
                        continue
                kept_dst.append(chunk)

            total_bytes = (
                12
                + sum(8 + c.size + (c.size & 1) for c in kept_dst)
                + sum(8 + len(p) + (len(p) & 1) for _, p in copied)
            )
            container_size = total_bytes - 8
            if not dst_rf64 and container_size > 0xFFFFFFFF:
                raise io.AudioError(
                    f"{dst}: adding metadata exceeds the 4 GiB {dst_magic.decode('ascii')} "
                    "limit; write RF64 or pass --no-metadata"
                )

            header_size = 0xFFFFFFFF if dst_rf64 else container_size
            out_fh.write(dst_magic + struct.pack(f"{endian}I", header_size) + dst_form)

            wrote_before = False
            for chunk in kept_dst:
                if dst_rf64 and chunk.chunk_id == b"ds64":
                    dst_fh.seek(chunk.payload_offset)
                    ds64 = bytearray(_read_exact(dst_fh, chunk.size, dst))
                    ds64[:8] = struct.pack("<Q", container_size)
                    _write_iff_chunk(out_fh, b"ds64", bytes(ds64), endian)
                    continue
                if before_data and not wrote_before and chunk.chunk_id == b"data":
                    for cid, payload in before_data:
                        _write_iff_chunk(out_fh, cid, payload, endian)
                    wrote_before = True
                _copy_iff_chunk(dst_fh, out_fh, chunk, endian, dst)

            if before_data and not wrote_before:
                for cid, payload in before_data:
                    _write_iff_chunk(out_fh, cid, payload, endian)
            for cid, payload in after_data:
                _write_iff_chunk(out_fh, cid, payload, endian)

    report.atomic_write(dst, rewrite, mode="wb", encoding=None)
    return True


def copy_metadata(src: str | Path, dst: str | Path) -> bool:
    """Copy archival metadata from ``src`` into ``dst`` when both share a supported container.

    Returns ``True`` when metadata was copied, ``False`` when formats differ, containers are
    unsupported, or the source carries no copyable metadata.
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if src_path.resolve() == dst_path.resolve():
        return False
    src_kind = _detect_container(src_path)
    dst_kind = _detect_container(dst_path)
    if src_kind is None or src_kind != dst_kind:
        return False
    if src_kind == "flac":
        return _copy_flac_metadata(src_path, dst_path)
    if src_kind == "wave":
        return _copy_iff_metadata(src_path, dst_path, endian="<", copy_ids=WAV_COPY_CHUNKS)
    if src_kind == "aiff":
        return _copy_iff_metadata(src_path, dst_path, endian=">", copy_ids=AIFF_COPY_CHUNKS)
    return False
