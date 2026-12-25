"""Cut a movie into segments at its keyframes and describe them as HLS playlists."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass

from .mkv import Index

SEGMENT_SECONDS = 6.0
# Keyframe times in an MKV are rounded to milliseconds, so compare them loosely.
TOLERANCE = 0.02
# Everything is shifted by this much, because decoding starts slightly before
# time zero and MP4 can't hold negative times. Players hide the shift.
TIME_OFFSET = 10


@dataclass(frozen=True)
class Segments:
    starts: tuple[float, ...]
    durations: tuple[float, ...]
    peak_bitrate: int

    def __len__(self) -> int:
        return len(self.starts)

    def at(self, time: float) -> int:
        """The segment a keyframe at `time` belongs to (-1 if before the first)."""
        return bisect_right(self.starts, time + TOLERANCE) - 1


def plan(index: Index, file_size: int) -> Segments:
    chosen = [index.keyframes[0]]
    for k in index.keyframes[1:]:
        if k.time - chosen[-1].time >= SEGMENT_SECONDS and index.duration - k.time >= 1:
            chosen.append(k)
    starts = [k.time for k in chosen]
    ends = [*starts[1:], max(index.duration, starts[-1] + 0.1)]
    durations = [e - s for s, e in zip(starts, ends, strict=True)]
    offsets = [*(k.offset for k in chosen), file_size]
    peak = max((offsets[i + 1] - offsets[i]) * 8 / d for i, d in enumerate(durations))
    return Segments(tuple(starts), tuple(durations), max(int(peak), 1))


def master(
    segments: Segments,
    *,
    codecs: str,
    width: int,
    height: int,
    frame_rate: float,
    channels: str,
    video_range: str,
    subtitles: bool,
) -> str:
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        # No URI: the sound is in the same segments as the picture.
        f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Main",DEFAULT=YES,AUTOSELECT=YES,CHANNELS="{channels}"',
    ]
    stream = (
        f"#EXT-X-STREAM-INF:BANDWIDTH={segments.peak_bitrate},RESOLUTION={width}x{height},"
        f'CODECS="{codecs}",VIDEO-RANGE={video_range},AUDIO="audio",CLOSED-CAPTIONS=NONE'
    )
    if frame_rate:
        # Without it, Safari on the iPad never starts an HDR movie.
        stream += f",FRAME-RATE={frame_rate:.3f}"
    if subtitles:
        lines.append(
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",LANGUAGE="en",'
            'DEFAULT=YES,AUTOSELECT=YES,URI="subs.m3u8"'
        )
        stream += ',SUBTITLES="subs"'
    return "\n".join([*lines, stream, "video.m3u8", ""])


def media(segments: Segments, extension: str, *, init: str | None = None) -> str:
    """The complete list of segments, so the player knows the full length from the start."""
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{math.ceil(max(segments.durations))}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    if init:
        lines.append(f'#EXT-X-MAP:URI="{init}"')
    for n, duration in enumerate(segments.durations):
        lines += [f"#EXTINF:{duration:.3f},", f"{n}.{extension}"]
    return "\n".join([*lines, "#EXT-X-ENDLIST", ""])


@dataclass(frozen=True, order=True)
class Line:
    """One subtitle; times in seconds of the movie."""

    start: float
    end: float
    text: str


def parse_vtt_block(block: str) -> Line | None:
    head, _, text = block.strip().partition("\n")
    if "-->" not in head:
        # Possibly preceded by a cue number.
        head, _, text = text.partition("\n")
    start, arrow, rest = head.partition("-->")
    if not arrow or not text.strip():
        return None
    try:
        return Line(_seconds(start), _seconds(rest.split()[0]), text.strip())
    except (ValueError, IndexError):
        return None


def _seconds(stamp: str) -> float:
    total = 0.0
    for part in stamp.strip().split(":"):
        total = total * 60 + float(part)
    return total


def _stamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3_600_000:02}:{ms // 60_000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}"


def vtt(lines: Iterable[Line], start: float, end: float) -> str:
    """A WebVTT segment with the subtitles visible between `start` and `end`."""
    out = [f"WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{TIME_OFFSET * 90000}\n"]
    for line in sorted(lines):
        if line.start < end and line.end > start:
            out.append(f"{_stamp(line.start)} --> {_stamp(line.end)}\n{line.text}\n")
    return "\n".join(out)
