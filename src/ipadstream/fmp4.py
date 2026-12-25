"""Take apart ffmpeg's fragmented MP4 output while it is being written."""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO

_CHUNK = 1 << 20
_MAX_HEADER_BOX = 32 << 20


class Fmp4Error(Exception):
    """ffmpeg's output isn't what we asked for."""


@dataclass(frozen=True)
class Box:
    kind: str
    start: int  # of the payload
    end: int


def boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterator[Box]:
    pos, end = start, len(data) if end is None else end
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1:
            size, header = struct.unpack_from(">Q", data, pos + 8)[0], 16
        if size < header or pos + size > end:
            raise Fmp4Error("damaged box")
        yield Box(kind.decode("latin-1"), pos + header, pos + size)
        pos += size


def find(data: bytes, *path: str) -> Box | None:
    """The first box at a path like "moov", "trak", "mdia"."""
    box = Box("", 0, len(data))
    for kind in path:
        inner = next((b for b in boxes(data, box.start, box.end) if b.kind == kind), None)
        if inner is None:
            return None
        box = inner
    return box


def read_box(stream: BinaryIO) -> tuple[str, bytes, int] | None:
    """The next box's (kind, header bytes, payload size); None at the end of the stream."""
    header = _exactly(stream, 8, allow_end=True)
    if not header:
        return None
    size, kind = struct.unpack(">I4s", header)
    if size == 1:
        header += _exactly(stream, 8)
        size = struct.unpack(">Q", header[8:])[0]
    if size < len(header):
        raise Fmp4Error("damaged box")
    return kind.decode("latin-1"), header, size - len(header)


def read_payload(stream: BinaryIO, size: int) -> bytes:
    if size > _MAX_HEADER_BOX:
        raise Fmp4Error("box too large")
    return _exactly(stream, size)


def copy_payload(stream: BinaryIO, size: int, out: BinaryIO | None) -> None:
    """Move a (large) payload to `out` in small pieces; None throws it away."""
    while size:
        chunk = stream.read(min(_CHUNK, size))
        if not chunk:
            raise Fmp4Error("ffmpeg stopped early")
        if out is not None:
            out.write(chunk)
        size -= len(chunk)


def _exactly(stream: BinaryIO, size: int, *, allow_end: bool = False) -> bytes:
    data = b""
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            if allow_end and not data:
                return b""
            raise Fmp4Error("ffmpeg stopped early")
        data += chunk
    return data


def first_time(moof: bytes, track: int, timescale: int) -> float | None:
    """When the first frame of `track` in a fragment (the payload of a "moof" box) is shown, in seconds."""
    for traf in boxes(moof):
        if traf.kind != "traf":
            continue
        parts = {b.kind: b for b in reversed(list(boxes(moof, traf.start, traf.end)))}  # first of each kind wins
        if struct.unpack_from(">I", moof, parts["tfhd"].start + 4)[0] != track:
            continue
        tfdt, trun = parts["tfdt"].start, parts["trun"].start
        decode = struct.unpack_from(">Q" if moof[tfdt] else ">I", moof, tfdt + 4)[0]
        flags = int.from_bytes(moof[trun + 1 : trun + 4], "big")
        offset = 0
        if flags & 0x800:  # composition offsets are present
            pos = trun + 8 + 4 * bool(flags & 0x1) + 4 * bool(flags & 0x4)
            pos += 4 * sum(bool(flags & bit) for bit in (0x100, 0x200, 0x400))
            offset = struct.unpack_from(">i" if moof[trun] else ">I", moof, pos)[0]
        return (decode + offset) / timescale
    return None


def video_codec(init: bytes) -> str:
    """The HLS name of the video format, e.g. "avc1.640029", from the initialization segment."""
    stsd = find(init, "moov", "trak", "mdia", "minf", "stbl", "stsd")
    if stsd is None:
        raise Fmp4Error("no video description")
    entry = next(boxes(init, stsd.start + 8, stsd.end))
    config = {b.kind: init[b.start : b.end] for b in boxes(init, entry.start + 78, entry.end)}
    if avcc := config.get("avcC"):
        return f"avc1.{avcc[1:4].hex().upper()}"
    if hvcc := config.get("hvcC"):
        space = ("", "A", "B", "C")[hvcc[1] >> 6]
        tier = "H" if hvcc[1] & 0x20 else "L"
        # The compatibility flags are written in reverse bit order.
        compatibility = int(f"{int.from_bytes(hvcc[2:6], 'big'):032b}"[::-1], 2)
        constraints = hvcc[6:12].rstrip(b"\0")
        extra = "".join(f".{byte:X}" for byte in constraints)
        return f"hvc1.{space}{hvcc[1] & 0x1F}.{compatibility:X}.{tier}{hvcc[12]}{extra}"
    raise Fmp4Error(f"unexpected video format {entry.kind}")
