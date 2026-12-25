"""Read the parts of a Matroska file that ffmpeg can't give us cheaply.

An MKV contains an index, the "Cues": the time and file position of every
video keyframe. Reading it takes a handful of small reads, however large the
movie is, so the complete HLS playlist can be written before any video has been
copied.

Only what is needed is parsed; see https://www.matroska.org/technical/elements.html
"""

from __future__ import annotations

import random
import struct
import threading
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

EBML = 0x1A45DFA3
SEGMENT = 0x18538067
SEEK_HEAD, SEEK, SEEK_ID, SEEK_POSITION = 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
INFO, TIMESTAMP_SCALE, DURATION = 0x1549A966, 0x2AD7B1, 0x4489
TRACKS, TRACK_ENTRY, TRACK_NUMBER, TRACK_TYPE = 0x1654AE6B, 0xAE, 0xD7, 0x83
CUES, CUE_POINT, CUE_TIME, CUE_TRACK_POSITIONS = 0x1C53BB6B, 0xBB, 0xB3, 0xB7
CUE_TRACK, CUE_CLUSTER_POSITION = 0xF7, 0xF1
CLUSTER, BLOCK_GROUP, BLOCK = 0x1F43B675, 0xA0, 0xA1

VIDEO_TRACK, SUBTITLE_TRACK = 1, 17
_MAX_INDEX_BYTES = 64 << 20  # a sane upper limit for the metadata we load into memory
_MAX_LINE_BYTES = 64 << 10  # larger blocks aren't subtitles
_READERS = 8


class MkvError(Exception):
    """The file is not a Matroska file, or has no usable index."""


@dataclass(frozen=True)
class Keyframe:
    time: float  # seconds
    offset: int  # file position of the cluster it is in


@dataclass(frozen=True)
class Index:
    duration: float  # seconds
    keyframes: tuple[Keyframe, ...]  # of the first video track, ascending


def _vint(data: bytes, pos: int, *, keep_marker: bool) -> tuple[int, int]:
    """Variable-length integer at `pos`: (value, next position). An unknown size gives -1."""
    if pos >= len(data):
        raise MkvError("unexpected end of data")
    length = 9 - data[pos].bit_length()
    if length > 8 or pos + length > len(data):
        raise MkvError("damaged element")
    value = int.from_bytes(data[pos : pos + length], "big")
    if not keep_marker:
        mask = (1 << (7 * length)) - 1
        value &= mask
        if value == mask:
            value = -1
    return value, pos + length


def _children(data: bytes) -> Iterator[tuple[int, bytes]]:
    pos = 0
    while pos < len(data):
        ident, pos = _vint(data, pos, keep_marker=True)
        size, pos = _vint(data, pos, keep_marker=False)
        if size < 0 or pos + size > len(data):
            raise MkvError("damaged element")
        yield ident, data[pos : pos + size]
        pos += size


def _uint(data: bytes) -> int:
    return int.from_bytes(data, "big")


def _float(data: bytes) -> float:
    if len(data) == 4:
        return struct.unpack(">f", data)[0]
    return struct.unpack(">d", data)[0] if len(data) == 8 else 0.0


def _header(f: BinaryIO, pos: int) -> tuple[int, int, int]:
    """Element at file offset `pos`: (id, data size, data offset)."""
    f.seek(pos)
    data = f.read(12)
    ident, p = _vint(data, 0, keep_marker=True)
    size, p = _vint(data, p, keep_marker=False)
    return ident, size, pos + p


def _load(f: BinaryIO, pos: int, expected: int) -> bytes:
    ident, size, start = _header(f, pos)
    if ident != expected or not 0 <= size <= _MAX_INDEX_BYTES:
        raise MkvError("damaged index")
    f.seek(start)
    return f.read(size)


def read_index(path: Path) -> Index:
    with path.open("rb") as f:
        ident, size, start = _header(f, 0)
        if ident != EBML:
            raise MkvError("not a Matroska file")
        ident, _, segment = _header(f, start + size)
        if ident != SEGMENT:
            raise MkvError("not a Matroska file")

        where = _locate(f, segment)
        for needed, name in ((INFO, "info"), (TRACKS, "tracks"), (CUES, "index")):
            if needed not in where:
                raise MkvError(f"the file has no {name}")

        scale_ns, duration = 1_000_000, 0.0
        for ident, data in _children(_load(f, where[INFO], INFO)):
            if ident == TIMESTAMP_SCALE:
                scale_ns = _uint(data)
            elif ident == DURATION:
                duration = _float(data)
        scale = scale_ns / 1e9
        videos = _track_numbers(_load(f, where[TRACKS], TRACKS), VIDEO_TRACK)
        if not videos:
            raise MkvError("the file has no video track")
        found: dict[float, int] = {}
        for ident, data in _children(_load(f, where[CUES], CUES)):
            if ident == CUE_POINT:
                for when, track, cluster in _cue_point(data):
                    if track == videos[0]:
                        found.setdefault(when * scale, segment + cluster)
        if not found:
            raise MkvError("the file's index lists no video keyframes")
        return Index(duration * scale, tuple(Keyframe(t, found[t]) for t in sorted(found)))


def sample_subtitles(path: Path, index: Index, *, enough: int, seconds: float) -> tuple[list[int], float]:
    """Count the lines of each subtitle track (in file order) in random parts of the movie.

    Also returns the share of the file looked at. Stops when a track has `enough`
    lines, or after `seconds`. Only the block headers are read, not the picture.
    """
    clusters = sorted({k.offset for k in index.keyframes})
    with path.open("rb") as f:
        _, size, start = _header(f, 0)
        _, _, segment = _header(f, start + size)
        tracks = _track_numbers(_load(f, _locate(f, segment)[TRACKS], TRACKS), SUBTITLE_TRACK)
    todo = iter(random.Random(0).sample(clusters, len(clusters)))
    found: Counter[int] = Counter()
    looked_at = 0
    deadline = time.monotonic() + seconds
    lock = threading.Lock()

    def work() -> None:
        nonlocal looked_at
        with path.open("rb") as f:
            while True:
                with lock:
                    done = time.monotonic() > deadline or max(found.values(), default=0) >= enough
                    cluster = None if done else next(todo, None)
                if cluster is None:
                    return
                size, lines = _count_blocks(f, cluster)
                with lock:
                    looked_at += size
                    found.update(track for track in lines if track in tracks)

    # Nearly all the time is spent waiting for the disk, so ask for several parts at once.
    with ThreadPoolExecutor(_READERS) as pool:
        for job in [pool.submit(work) for _ in range(_READERS)]:
            job.result()
    return [found[t] for t in tracks], looked_at / path.stat().st_size


def _count_blocks(f: BinaryIO, cluster: int) -> tuple[int, list[int]]:
    """Size of the cluster, and the track number of each small block that has a duration, as subtitles do."""
    ident, size, pos = _header(f, cluster)
    if ident != CLUSTER or size < 0:
        raise MkvError("damaged index")
    end, tracks = pos + size, []
    while pos < end:
        ident, size, start = _header(f, pos)
        if size < 0:
            raise MkvError("damaged element")
        if ident == BLOCK_GROUP and size <= _MAX_LINE_BYTES:
            f.seek(start)
            block = dict(_children(f.read(size))).get(BLOCK, b"")
            tracks.append(_vint(block, 0, keep_marker=False)[0])
        pos = start + size
    return end - cluster, tracks


def _locate(f: BinaryIO, segment: int) -> dict[int, int]:
    """File offsets of the top-level elements: from walking up to the first cluster, and from the seek heads."""
    where: dict[int, int] = {}
    heads: list[int] = []
    pos = segment
    while True:
        try:
            ident, size, start = _header(f, pos)
        except MkvError:
            break
        if ident == CLUSTER or size < 0:
            break
        where.setdefault(ident, pos)
        if ident == SEEK_HEAD:
            heads.append(pos)
        pos = start + size
    seen: set[int] = set()
    while heads:
        head = heads.pop()
        if head in seen:
            continue
        seen.add(head)
        for ident, seek in _children(_load(f, head, SEEK_HEAD)):
            if ident != SEEK:
                continue
            entry = dict(_children(seek))
            target, offset = _uint(entry.get(SEEK_ID, b"")), segment + _uint(entry.get(SEEK_POSITION, b""))
            if target == SEEK_HEAD:
                heads.append(offset)
            else:
                where.setdefault(target, offset)
    return where


def _track_numbers(data: bytes, kind: int) -> list[int]:
    numbers = []
    for ident, value in _children(data):
        if ident == TRACK_ENTRY:
            entry = dict(_children(value))
            if _uint(entry.get(TRACK_TYPE, b"")) == kind:
                numbers.append(_uint(entry.get(TRACK_NUMBER, b"")))
    return numbers


def _cue_point(data: bytes) -> Iterator[tuple[int, int, int]]:
    """(time in timestamp units, track number, cluster position) for each track in a cue point."""
    time = 0
    for ident, value in _children(data):
        if ident == CUE_TIME:
            time = _uint(value)
        elif ident == CUE_TRACK_POSITIONS:
            position = dict(_children(value))
            yield time, _uint(position.get(CUE_TRACK, b"")), _uint(position.get(CUE_CLUSTER_POSITION, b""))
