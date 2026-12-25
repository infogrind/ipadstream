"""Produce a movie's segments on demand, with one ffmpeg process per viewer.

ffmpeg copies the movie into a pipe, starting at the segment the player asked
for. We cut its output into segments, a little ahead of the player, and then
stop reading; the full pipe makes ffmpeg wait. If the player jumps somewhere
else, ffmpeg is restarted there. Segments already watched are deleted, so
only a small part of the movie is ever on disk.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import BinaryIO

from . import fmp4, mkv, playlist
from .media import (
    Audio,
    MediaError,
    Subtitle,
    check_video,
    count_lines,
    notes,
    pick_audio,
    pick_subtitle,
    probe,
)

log = logging.getLogger(__name__)

AHEAD = 10  # segments prepared beyond the one last requested
BEHIND = 3  # segments kept before it
NEAR = 3  # a request this close to ffmpeg's position waits instead of restarting it
WAIT_SECONDS = 30.0
# ffmpeg writes subtitles separately; allow them this long to follow the picture.
SUBTITLE_GRACE = 0.5
VIDEO_TIMESCALE = 90000


class Unavailable(Exception):
    """The segment can't be delivered (now)."""


class Movie:
    """Everything known about a movie before copying starts."""

    def __init__(self, path: Path):
        self.path = path
        media = probe(path)
        self.video = check_video(media)
        self.audio: Audio = pick_audio(media)
        try:
            index = mkv.read_index(path)
        except mkv.MkvError as e:
            raise MediaError(f"{e}; use ipadmp4") from None
        self.segments = playlist.plan(index, path.stat().st_size)
        self.subtitle: Subtitle | None = pick_subtitle(count_lines(media, path, index))
        self.notes = notes(media, self.audio, self.subtitle)

    @property
    def channels(self) -> str:
        return "16/JOC" if self.audio.atmos else str(min(self.audio.channels, 6))

    @property
    def audio_codec(self) -> str:
        if self.audio.copied:
            return {"ac3": "ac-3", "eac3": "ec-3", "aac": "mp4a.40.2"}[self.audio.codec]
        return "ac-3" if self.audio.channels > 2 else "mp4a.40.2"

    @property
    def video_range(self) -> str:
        return {"smpte2084": "PQ", "arib-std-b67": "HLG"}.get(self.video.transfer, "SDR")


def command(movie: Movie, first: int, subtitle_fd: int | None) -> list[str]:
    audio = movie.audio
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    # Keep the movie's own timestamps, and let sound start with the picture.
    # ffmpeg may land on an earlier keyframe; the surplus is discarded later.
    cmd += ["-copyts", "-noaccurate_seek", "-seek_timestamp", "1", "-ss", f"{movie.segments.starts[first]:.3f}"]
    cmd += ["-i", str(movie.path), "-map", f"0:{movie.video.index}", "-map", f"0:{audio.index}"]
    cmd += ["-map_metadata", "-1", "-map_chapters", "-1", "-c:v", "copy"]
    if movie.video.codec == "hevc":
        cmd += ["-tag:v", "hvc1"]
    if audio.copied:
        cmd += ["-c:a", "copy"]
    elif audio.channels > 2:
        cmd += ["-c:a", "ac3", "-b:a", "640k", "-ac", str(min(audio.channels, 6))]
    else:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-video_track_timescale", str(VIDEO_TIMESCALE), "-avoid_negative_ts", "disabled"]
    cmd += ["-output_ts_offset", str(playlist.TIME_OFFSET), "-use_editlist", "0"]
    # One fragment per keyframe, each stamped with its absolute time.
    cmd += ["-movflags", "+frag_keyframe+empty_moov+delay_moov+default_base_moof+frag_discont"]
    cmd += ["-f", "mp4", "pipe:1"]
    if subtitle_fd is not None and movie.subtitle is not None:
        cmd += ["-map", f"0:{movie.subtitle.index}", "-c:s", "webvtt", "-flush_packets", "1"]
        cmd += ["-f", "webvtt", f"pipe:{subtitle_fd}"]
    return cmd


class _Run:
    """One ffmpeg process, from segment `first` onwards."""

    def __init__(self, process: subprocess.Popen[bytes], first: int):
        self.process = process
        self.next = first  # the segment being written
        self.stopped = False
        self.finished = False

    def stop(self) -> None:
        self.stopped = True
        with contextlib.suppress(OSError):
            self.process.kill()


class Session:
    """One viewer of one movie."""

    def __init__(self, movie: Movie, cache: Path):
        self.movie = movie
        self.last_used = time.monotonic()
        self._folder = Path(tempfile.mkdtemp(prefix="session-", dir=cache))
        self._changed = threading.Condition()
        self._init: bytes | None = None
        self._ready: set[int] = set()
        self._copied_at: dict[int, float] = {}  # segments whose subtitles are (almost) known
        self._lines: set[playlist.Line] = set()
        self._wanted = 0
        self._subtitles_wanted = 0
        self._run: _Run | None = None
        self._closed = False
        self._external = movie.subtitle is not None and movie.subtitle.path is not None
        if self._external:
            self._lines = _read_subtitle_file(movie.subtitle)

    # -- What the player asks for ------------------------------------------

    def init(self) -> bytes:
        with self._changed:
            self._touch()
            if self._init is None and self._run is None:
                self._start(0)
            self._wait(lambda: self._init is not None, self._run)
            assert self._init is not None
            return self._init

    def segment(self, n: int) -> Path:
        with self._changed:
            self._touch()
            if not 0 <= n < len(self.movie.segments):
                raise Unavailable("no such segment")
            self._wanted = n
            self._changed.notify_all()  # ffmpeg may continue
            if n not in self._ready:
                run = self._run
                if run is None or run.finished or not run.next <= n <= run.next + NEAR:
                    self._start(n)
                self._wait(lambda: n in self._ready, self._run)
            self._forget_distant()
            return self._path(n)

    def subtitles(self, n: int) -> str:
        with self._changed:
            self._touch()
            if not 0 <= n < len(self.movie.segments):
                raise Unavailable("no such segment")
            if not self._external:
                if n not in self._copied_at:
                    # With subtitles on, the player looks for the next line before it
                    # starts. In a quiet scene that can be minutes ahead, so read on,
                    # in growing steps, as each one costs the delay below.
                    self._subtitles_wanted = n + max(AHEAD, n - self._wanted)
                    self._changed.notify_all()
                # Never restarts ffmpeg: the request for the picture does that.
                deadline = time.monotonic() + WAIT_SECONDS
                while (left := self._subtitle_delay(n)) > 0:
                    if self._closed or time.monotonic() > deadline:
                        raise Unavailable("no subtitles yet")
                    self._changed.wait(min(left, 1.0))
            start = self.movie.segments.starts[n]
            return playlist.vtt(self._lines, start, start + self.movie.segments.durations[n])

    def close(self) -> None:
        with self._changed:
            self._closed = True
            if self._run:
                self._run.stop()
            self._changed.notify_all()
        shutil.rmtree(self._folder, ignore_errors=True)

    # -- Internals; the lock is held -----------------------------------------

    def _touch(self) -> None:
        self.last_used = time.monotonic()
        if self._closed:
            raise Unavailable("session closed")

    def _subtitle_delay(self, n: int) -> float:
        copied = self._copied_at.get(n)
        return 1.0 if copied is None else copied + SUBTITLE_GRACE - time.monotonic()

    def _wait(self, done, run: _Run | None) -> None:
        deadline = time.monotonic() + WAIT_SECONDS
        while not done():
            if self._closed or run is not self._run:
                raise Unavailable("the player jumped elsewhere")
            if run is None or run.finished:
                raise Unavailable("ffmpeg stopped")
            if not self._changed.wait(max(0.0, deadline - time.monotonic())) and time.monotonic() >= deadline:
                raise Unavailable("timed out")

    def _path(self, n: int) -> Path:
        return self._folder / f"{n}.m4s"

    def _forget_distant(self) -> None:
        for n in [n for n in self._ready if not self._wanted - BEHIND <= n <= self._wanted + AHEAD]:
            self._ready.discard(n)
            self._path(n).unlink(missing_ok=True)

    def _start(self, first: int) -> None:
        if self._run:
            self._run.stop()
        log.info("%s: copying from segment %d (%.0f s)", self.movie.path.name, first, self.movie.segments.starts[first])
        read_fd = write_fd = None
        if self.movie.subtitle is not None and not self._external:
            read_fd, write_fd = os.pipe()
        try:
            process = subprocess.Popen(
                command(self.movie, first, write_fd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=() if write_fd is None else (write_fd,),
            )
        except OSError:
            if read_fd is not None:
                os.close(read_fd)
            raise
        finally:
            if write_fd is not None:
                os.close(write_fd)
        self._run = run = _Run(process, first)
        self._subtitles_wanted = 0
        assert process.stdout is not None and process.stderr is not None
        threading.Thread(target=self._read_video, args=(run, process.stdout, first), daemon=True).start()
        threading.Thread(target=_log_errors, args=(process.stderr,), daemon=True).start()
        if read_fd is not None:
            threading.Thread(target=self._read_subtitles, args=(read_fd,), daemon=True).start()

    # -- Reader threads ----------------------------------------------------

    def _read_video(self, run: _Run, stream: BinaryIO, first: int) -> None:
        # Unique per run, so a run that is being stopped can't touch its successor's file.
        partial = self._folder / f"partial-{id(run)}"
        out: BinaryIO | None = None
        current = -1
        init = b""
        try:
            while box := fmp4.read_box(stream):
                kind, header, size = box
                if kind in ("ftyp", "moov"):
                    init += header + fmp4.read_payload(stream, size)
                    if kind == "moov":
                        with self._changed:
                            if self._init is None:
                                self._init = init
                            self._changed.notify_all()
                elif kind == "moof":
                    moof = fmp4.read_payload(stream, size)
                    shown = fmp4.first_time(moof, 1, VIDEO_TIMESCALE)
                    n = current if shown is None else self.movie.segments.at(shown - playlist.TIME_OFFSET)
                    if n > current and n >= first:
                        if out is not None:
                            out.close()
                            self._finish_segment(run, current, partial)
                        if not self._may_continue(run, n):
                            return
                        out, current = partial.open("wb"), n
                    if out is not None:
                        out.write(header + moof)
                elif kind == "mdat":
                    if out is not None:
                        out.write(header)
                    fmp4.copy_payload(stream, size, out)
                else:
                    fmp4.copy_payload(stream, size, None)
            if out is not None and run.process.wait() == 0:
                out.close()
                self._finish_segment(run, current, partial)
        except (fmp4.Fmp4Error, OSError) as e:
            if not run.stopped:
                log.warning("%s: %s", self.movie.path.name, e)
        finally:
            if out is not None:
                out.close()
            partial.unlink(missing_ok=True)
            stream.close()
            run.process.kill()
            run.process.wait()
            with self._changed:
                run.finished = True
                self._changed.notify_all()

    def _finish_segment(self, run: _Run, n: int, partial: Path) -> None:
        with self._changed:
            if run is not self._run or self._closed:
                return
            if n <= self._wanted + AHEAD:
                partial.replace(self._path(n))
                self._ready.add(n)
            # Else it was only read for its subtitles. Keeping the video could fill
            # the disk; ffmpeg is restarted when the player gets there.
            self._copied_at[n] = time.monotonic()
            run.next = n + 1
            self._changed.notify_all()

    def _may_continue(self, run: _Run, n: int) -> bool:
        """Pause while far enough ahead of the player; False if this run is no longer needed."""
        with self._changed:
            while run is self._run and not self._closed and n > max(self._wanted + AHEAD, self._subtitles_wanted):
                self._changed.wait()
            return run is self._run and not self._closed

    def _read_subtitles(self, fd: int) -> None:
        # ffmpeg writes the empty line that ends a subtitle only together with the
        # next one, which can be minutes away. So take each one as soon as it has
        # text, and replace it if more text follows.
        block = ""
        line: playlist.Line | None = None
        with open(fd, encoding="utf-8", errors="replace") as stream:
            for text in stream:
                if not text.strip():
                    block, line = "", None
                    continue
                block += text
                longer = playlist.parse_vtt_block(block)
                if longer:
                    with self._changed:
                        if line:
                            self._lines.discard(line)
                        self._lines.add(longer)
                    line = longer


def _log_errors(stream: BinaryIO) -> None:
    with stream:
        for text in stream:
            log.debug("ffmpeg: %s", text.decode("utf-8", "replace").rstrip())


def _read_subtitle_file(subtitle: Subtitle | None) -> set[playlist.Line]:
    assert subtitle is not None and subtitle.path is not None
    try:
        subtitle.path.read_bytes().decode("utf-8")
        charset = []
    except UnicodeDecodeError:
        charset = ["-sub_charenc", "CP1252"]  # the usual alternative
    cmd = ["ffmpeg", "-nostdin", "-v", "error", *charset, "-i", str(subtitle.path), "-f", "webvtt", "pipe:1"]
    out = subprocess.run(cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=60).stdout
    blocks = out.decode("utf-8", "replace").split("\n\n")
    return {line for b in blocks if (line := playlist.parse_vtt_block(b))}
