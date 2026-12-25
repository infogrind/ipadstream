"""What is inside a movie, which tracks to play, and whether Safari can play it.

The rules follow ipadmp4: English audio with the most channels, preferring
formats that need no conversion; English text subtitles, but not those that only
translate foreign dialogue.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

from . import mkv

_ENGLISH = frozenset({"eng", "en"})
_UNTAGGED = frozenset({"", "und"})
_COMMENTARY = re.compile(r"comment|descriptive|audio description|\bAD\b", re.IGNORECASE)
_SDH = re.compile(r"\bSDH\b|\bCC\b|\bHI\b|hearing", re.IGNORECASE)
_FORCED = re.compile(r"forced|foreign parts", re.IGNORECASE)

TEXT_SUBTITLES = frozenset({"subrip", "ass", "ssa", "mov_text", "webvtt", "text"})
# A track with less than this share of another one's lines only translates foreign dialogue.
_SPARSE = 0.25
# To compare tracks, look at the movie until one has so many lines, or time is up ...
_ENOUGH_LINES, _SAMPLE_SECONDS = 20, 10.0
_MIN_LINES = 8  # ... and don't judge from fewer than this.
SURROUND_COPY = frozenset({"ac3", "eac3"})
STEREO_COPY = frozenset({"aac", "ac3", "eac3"})
VIDEO_COPY = {
    "h264": ("yuv420p", "yuvj420p"),
    "hevc": ("yuv420p", "yuvj420p", "yuv420p10le"),
}


class MediaError(Exception):
    """The movie can't be played; the message is shown to the user."""


@dataclass(frozen=True)
class Video:
    index: int
    codec: str
    pix_fmt: str
    width: int
    height: int
    transfer: str = ""  # colour transfer function; tells HDR from SDR
    frame_rate: float = 0.0  # 0 if unknown


@dataclass(frozen=True)
class Audio:
    index: int
    codec: str
    channels: int
    language: str
    default: bool = False
    commentary: bool = False
    atmos: bool = False

    @property
    def copied(self) -> bool:
        return self.codec in (SURROUND_COPY if self.channels > 2 else STEREO_COPY)


@dataclass(frozen=True)
class Subtitle:
    codec: str
    language: str
    forced: bool = False
    sdh: bool = False
    index: int | None = None  # stream inside the movie, or ...
    path: Path | None = None  # ... a separate file
    lines: float | None = None  # how many, if known; may be an estimate


@dataclass(frozen=True)
class Media:
    video: Video | None
    audio: tuple[Audio, ...]
    subtitles: tuple[Subtitle, ...]


def parse_ffprobe(text: str) -> Media:
    video: Video | None = None
    audio, subtitles = [], []
    for s in json.loads(text or "{}").get("streams", []):
        kind, codec = s.get("codec_type"), s.get("codec_name", "unknown")
        tags = {k.lower(): v for k, v in s.get("tags", {}).items()}
        flags = s.get("disposition", {})
        title, language = tags.get("title", ""), tags.get("language", "").lower().split("-")[0]
        if kind == "video" and video is None and not flags.get("attached_pic"):
            video = Video(
                index=s["index"],
                codec=codec,
                pix_fmt=s.get("pix_fmt", ""),
                width=int(s.get("width", 0)),
                height=int(s.get("height", 0)),
                transfer=s.get("color_transfer", ""),
                frame_rate=_frame_rate(s.get("avg_frame_rate", "")),
            )
        elif kind == "audio":
            audio.append(
                Audio(
                    index=s["index"],
                    codec=codec,
                    channels=int(s.get("channels", 2)),
                    language=language,
                    default=bool(flags.get("default")),
                    commentary=bool(flags.get("comment") or flags.get("visual_impaired") or _COMMENTARY.search(title)),
                    atmos=codec == "eac3" and "atmos" in s.get("profile", "").lower(),
                )
            )
        elif kind == "subtitle":
            subtitles.append(
                Subtitle(
                    codec=codec,
                    language=language,
                    forced=bool(flags.get("forced") or _FORCED.search(title)),
                    sdh=bool(flags.get("hearing_impaired") or _SDH.search(title)),
                    index=s["index"],
                    lines=_line_count(tags),
                )
            )
    return Media(video, tuple(audio), tuple(subtitles))


def _line_count(tags: dict[str, str]) -> int | None:
    """From the statistics mkvmerge adds, e.g. NUMBER_OF_FRAMES or NUMBER_OF_FRAMES-eng."""
    for name, value in tags.items():
        if name.split("-")[0] == "number_of_frames" and value.isdecimal():
            return int(value)
    return None


def _frame_rate(text: str) -> float:
    """ffprobe's "24000/1001" as a number; 0 if missing or implausible."""
    top, _, bottom = text.partition("/")
    try:
        rate = int(top) / int(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0
    return rate if 1 <= rate <= 120 else 0.0


def probe(path: Path) -> Media:
    cmd = ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]
    result = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
    if result.returncode != 0:
        raise MediaError("the file can't be read")
    media = parse_ffprobe(result.stdout)
    return Media(media.video, media.audio, (*media.subtitles, *external_subtitles(path)))


def external_subtitles(movie: Path) -> list[Subtitle]:
    """English SRT files next to the movie: Movie.srt, Movie.en.srt, Movie.English.SDH.srt, ..."""
    prefix, found = movie.stem + ".", []
    for path in sorted(movie.parent.iterdir()):
        name = path.name
        if not (name.startswith(prefix) and name.lower().endswith(".srt")):
            continue
        words = {w.lower() for w in name[len(prefix) : -len(".srt")].split(".") if w}
        sdh, forced = bool(words & {"sdh", "cc", "hi"}), bool(words & {"forced", "foreign"})
        if words - {"sdh", "cc", "hi", "forced", "foreign", "en", "eng", "english"}:
            continue  # another language
        lines = path.read_bytes().count(b"-->") or None
        found.append(Subtitle("subrip", "eng", forced=forced, sdh=sdh, path=path, lines=lines))
    return found


def pick_audio(media: Media) -> Audio:
    if not media.audio:
        raise MediaError("the movie has no sound")
    tracks = [a for a in media.audio if not a.commentary] or list(media.audio)
    # English, else untagged, else whatever there is (foreign films).
    for wanted in (_ENGLISH, _UNTAGGED):
        if matching := [a for a in tracks if a.language in wanted]:
            tracks = matching
            break
    # 7.1 is played as 5.1, so it is no better than 5.1.
    return max(tracks, key=lambda a: (min(a.channels, 6), a.atmos, a.copied, a.default, -a.index))


def _usable_subtitles(media: Media) -> list[Subtitle]:
    tracks = [s for s in media.subtitles if s.codec in TEXT_SUBTITLES and not s.forced]
    for wanted in (_ENGLISH, _UNTAGGED):
        if matching := [s for s in tracks if s.language in wanted]:
            return matching
    return []


def pick_subtitle(media: Media) -> Subtitle | None:
    """English text subtitles, or None if there are none (or only images)."""
    tracks = _usable_subtitles(media)
    # Forced subtitles aren't always marked as such, but have far fewer lines.
    most = max((s.lines for s in tracks if s.lines is not None), default=0)
    tracks = [s for s in tracks if s.lines is None or s.lines >= most * _SPARSE]
    return min(tracks, key=lambda s: (s.sdh, s.path is not None), default=None)


def count_lines(media: Media, path: Path, index: mkv.Index) -> Media:
    """Estimate the length of the subtitles, if there is a choice and the MKV doesn't tell."""
    usable = _usable_subtitles(media)
    if len(usable) < 2 or all(s.lines is not None for s in usable):
        return media
    try:
        found, share = mkv.sample_subtitles(path, index, enough=_ENOUGH_LINES, seconds=_SAMPLE_SECONDS)
    except mkv.MkvError:
        return media
    inside = [s for s in media.subtitles if s.path is None]
    known = max((s.lines for s in usable if s.lines is not None), default=0)
    judged = [n for s, n in zip(inside, found, strict=False) if s in usable]
    if len(found) != len(inside) or max([known * share, *judged]) < _MIN_LINES:
        return media
    counted = [replace(s, lines=n / share) if s.lines is None else s for s, n in zip(inside, found, strict=True)]
    return replace(media, subtitles=(*counted, *(s for s in media.subtitles if s.path is not None)))


def check_video(media: Media) -> Video:
    if media.video is None:
        raise MediaError("the file has no video")
    if media.video.pix_fmt not in VIDEO_COPY.get(media.video.codec, ()):
        raise MediaError(
            f"the video format ({media.video.codec}, {media.video.pix_fmt}) would need re-encoding; use ipadmp4"
        )
    return media.video


def notes(media: Media, audio: Audio, subtitle: Subtitle | None) -> str:
    """One line for the player page, e.g. 'DTS 5.1 converted to AC-3 · English subtitles'."""
    names = {"ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS", "truehd": "TrueHD", "aac": "AAC", "flac": "FLAC"}
    channels = {1: "mono", 2: "stereo", 6: "5.1", 7: "6.1", 8: "7.1"}.get(audio.channels, f"{audio.channels} channels")
    sound = f"{names.get(audio.codec, audio.codec)} {channels}" + (" Atmos" if audio.atmos else "")
    if not audio.copied:
        sound += " (converted to AC-3 5.1)" if audio.channels > 2 else " (converted to AAC)"
    if subtitle is not None:
        subs = "English subtitles" + (" (SDH)" if subtitle.sdh else "")
    elif any(s.codec not in TEXT_SUBTITLES and s.language in _ENGLISH | _UNTAGGED for s in media.subtitles):
        subs = "no subtitles (this movie only has image subtitles)"
    else:
        subs = "no English subtitles"
    return f"{sound} · {subs}"
