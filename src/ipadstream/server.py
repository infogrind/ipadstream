"""The web server: movie list, player page, and the HLS files."""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from . import fmp4, media, playlist
from .library import Folder, Library, Video
from .positions import Positions
from .session import Movie, Session, Unavailable

log = logging.getLogger(__name__)

IDLE_SECONDS = 15 * 60  # a session unused for this long is cleaned up; it comes back when needed
SEARCH_ABOVE = 20  # shorter lists have no search box
_HLS = "application/vnd.apple.mpegurl"
_PLAY = re.compile(
    r"/play/([0-9a-f]{16})/([\w-]{8,32})/(master\.m3u8|video\.m3u8|subs\.m3u8|init\.mp4|(\d+)\.(m4s|vtt))"
)


class App:
    def __init__(self, library: Library, cache: Path, positions: Positions | None = None):
        self.library = library
        self.positions = positions or Positions()
        self.cache = cache
        self._lock = threading.Lock()
        self._movies: dict[Path, tuple[tuple[int, int], Movie]] = {}
        self._sessions: dict[tuple[str, str], Session] = {}
        threading.Thread(target=self._clean_up, daemon=True).start()

    def movie(self, entry: Video) -> Movie:
        stat = entry.path.stat()
        version = (stat.st_size, stat.st_mtime_ns)
        known = self._movies.get(entry.path)
        if known is None or known[0] != version:  # new, or the file was replaced
            known = self._movies[entry.path] = (version, Movie(entry.path))
        return known[1]

    def session(self, entry: Video, token: str) -> Session:
        movie = self.movie(entry)
        with self._lock:
            key = (entry.ident, token)
            if key not in self._sessions:
                self._sessions[key] = Session(movie, self.cache)
            return self._sessions[key]

    def close(self) -> None:
        with self._lock:
            sessions, self._sessions = list(self._sessions.values()), {}
        for s in sessions:
            s.close()

    def _clean_up(self) -> None:
        while True:
            time.sleep(60)
            with self._lock:
                old = [k for k, s in self._sessions.items() if time.monotonic() - s.last_used > IDLE_SECONDS]
                sessions = [self._sessions.pop(k) for k in old]
            for s in sessions:
                s.close()


def _page(name: str, /, **values: str) -> bytes:
    text = files("ipadstream").joinpath("pages", name).read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace(f"[[{key}]]", value)
    return text.encode()


def _address(folder: Folder) -> str:
    return "/" if folder.parent is None else f"/folder/{folder.ident}"


def _items(folder: Folder) -> str:
    def item(name: str, small: str, address: str = "", kind: str = "") -> str:
        text = html.escape(name) + (f"<small>{html.escape(small)}</small>" if small else "")
        return f'<li><a class="{kind}" href="{address}">{text}</a></li>' if address else f"<li><span>{text}</span></li>"

    lines = [item(f.name, "", _address(f), "folder") for f in folder.folders]
    for v in folder.videos:
        if v.playable:
            lines.append(item(v.title, v.detail, f"/watch/{v.ident}", "video"))
        else:
            lines.append(item(v.title, f"{v.path.suffix} files can't be played"))
    return "\n".join(lines)


def folder_page(folder: Folder) -> bytes:
    parents = [f'<a href="{_address(f)}">{html.escape(f.name)}</a>' for f in folder.trail()[:-1]]
    trail = " › ".join([*parents, html.escape(folder.name)]) if parents else ""
    entries = len(folder.folders) + len(folder.videos)
    return _page(
        "folder.html",
        name=html.escape(folder.name),
        trail=trail,
        search="" if entries > SEARCH_ABOVE else "hidden",
        items=_items(folder),
    )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> App:
        assert isinstance(self.server, Server)
        return self.server.app

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        library = self.app.library
        try:
            if path == "/":
                library.refresh()
                library.scanned.wait(60)
                self._folder(library.top)
            elif m := re.fullmatch(r"/folder/([0-9a-f]{16}|top)", path):
                library.scanned.wait(60)
                self._folder(library.folders[m[1]])
            elif m := re.fullmatch(r"/watch/([0-9a-f]{16})", path):
                self._watch(self._entry(m[1]))
            elif m := re.fullmatch(r"/file/([0-9a-f]{16})\.mp4", path):
                self._send_file(self._entry(m[1]).path, "video/mp4")
            elif m := _PLAY.fullmatch(path):
                self._play(self._entry(m[1]), m[2], m[3], m[4], m[5])
            else:
                self._send(404, b"Not found")
        except KeyError:
            self._send(404, b"No such video")
        except (Unavailable, media.MediaError, fmp4.Fmp4Error) as e:
            log.info("%s: %s", path, e)
            self._send(503, str(e).encode())
        except FileNotFoundError:
            self._send(404, b"Not found")
        except ConnectionError:
            self.close_connection = True

    do_HEAD = do_GET

    def do_POST(self) -> None:
        """From the player page: the play position, and playback events for diagnosis."""
        size = int(self.headers.get("Content-Length") or 0)
        position = re.fullmatch(r"/position/([0-9a-f]{16})", self.path)
        if not (position or self.path == "/log") or not 0 < size < 4096:
            self.close_connection = True
            return self._send(404, b"")
        if position:
            return self._position(position[1], self.rfile.read(size))
        log.info("player: %s", json.dumps(self.rfile.read(size).decode("utf-8", "replace")))
        self._send(204, b"")

    def _position(self, ident: str, body: bytes) -> None:
        try:
            seconds, duration = map(float, body.split())
            self.app.positions.update(self._entry(ident).ident, seconds, duration)
        except (ValueError, KeyError):
            return self._send(400, b"")
        self._send(204, b"")

    def _entry(self, ident: str) -> Video:
        self.app.library.scanned.wait(60)
        return self.app.library.videos[ident]

    def _folder(self, folder: Folder) -> None:
        if not self.app.library.scanned.is_set():
            return self._send(503, b"Still reading the library. Please reload in a moment.")
        self._send(200, folder_page(folder), "text/html; charset=utf-8")

    def _watch(self, entry: Video) -> None:
        source, note, direct = "", "", ""
        try:
            if not entry.playable:
                raise media.MediaError(f"{entry.path.suffix} files can't be played; use ipadmp4")
            if entry.path.suffix.lower() == ".mkv":
                note = self.app.movie(entry).notes
                source = f"/play/{entry.ident}/{secrets.token_urlsafe(9)}/master.m3u8"
                if self.app.movie(entry).video_range != "SDR":
                    # Without an HDR screen, Apple's player refuses a stream declared as HDR,
                    # but plays the undeclared one (which has no subtitles).
                    direct = source.replace("master", "video")
            else:
                info = media.probe(entry.path)
                media.check_video(info)
                if not media.pick_audio(info).copied and media.pick_audio(info).codec != "aac":
                    raise media.MediaError("this MP4's sound can't be played by Safari")
                note, source = "Played directly from the MP4", f"/file/{entry.ident}.mp4"
        except media.MediaError as e:
            note = f"Not supported: {e}"
        page = _page(
            "watch.html",
            title=html.escape(entry.title),
            note=html.escape(note),
            ident=entry.ident,
            resume=f"{self.app.positions.resume_at(entry.ident):.1f}",
            source=source,
            direct=direct,
            back=_address(entry.parent),
            folder=html.escape(entry.parent.name),
        )
        self._send(200, page, "text/html; charset=utf-8")

    def _play(self, entry: Video, token: str, name: str, number: str | None, kind: str | None) -> None:
        session = self.app.session(entry, token)
        movie = session.movie
        if name == "master.m3u8":
            text = playlist.master(
                movie.segments,
                codecs=f"{fmp4.video_codec(session.init())},{movie.audio_codec}",
                width=movie.video.width,
                height=movie.video.height,
                frame_rate=movie.video.frame_rate or (24.0 if movie.video_range != "SDR" else 0.0),
                channels=movie.channels,
                video_range=movie.video_range,
                subtitles=movie.subtitle is not None,
            )
            self._send(200, text.encode(), _HLS)
        elif name == "video.m3u8":
            self._send(200, playlist.media(movie.segments, "m4s", init="init.mp4").encode(), _HLS)
        elif name == "subs.m3u8":
            self._send(200, playlist.media(movie.segments, "vtt").encode(), _HLS)
        elif name == "init.mp4":
            self._send(200, session.init(), "video/mp4")
        elif kind == "vtt":
            self._send(200, session.subtitles(int(number or 0)).encode(), "text/vtt")
        else:
            self._send_file(session.segment(int(number or 0)), "video/mp4")

    def _send(self, status: int, body: bytes, kind: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, path: Path, kind: str) -> None:
        # Open first: the file stays readable even if the session deletes it meanwhile.
        with path.open("rb") as f:
            size = f.seek(0, 2)
            first, last, status = 0, size - 1, 200
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m[1] or m[2]):
                if m[1]:
                    first, last = int(m[1]), min(int(m[2] or last), last)
                else:
                    first = max(0, size - int(m[2]))
                status = 206
                if first > last:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(first)
            left = last - first + 1
            while left and (chunk := f.read(min(1 << 18, left))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def log_message(self, format: str, *args: object) -> None:
        log.debug("%s %s", self.client_address[0], format % args)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: App):
        super().__init__(address, Handler)
        self.app = app

    def handle_error(self, request, client_address) -> None:
        """A player closing its connection is normal; log anything else."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            log.exception("error while serving %s", client_address[0])
