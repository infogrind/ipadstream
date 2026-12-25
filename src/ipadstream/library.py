"""The videos under the library folders, in the folder structure they are stored in."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

PLAYABLE = frozenset({".mkv", ".mp4", ".m4v"})
# Listed, so nobody wonders where they are, but can't be opened.
OTHER_VIDEOS = frozenset({".avi", ".divx", ".m2ts", ".mov", ".mpeg", ".mpg", ".ts", ".wmv"})
MIN_BYTES = 50_000_000  # leaves out samples and short extras
RESCAN_SECONDS = 600.0


@dataclass(frozen=True)
class Video:
    ident: str
    title: str
    path: Path
    parent: Folder

    @property
    def detail(self) -> str:
        """The file name, if the title is something else."""
        return "" if self.title == self.path.stem else self.path.name

    @property
    def playable(self) -> bool:
        return self.path.suffix.lower() in PLAYABLE


@dataclass(eq=False)
class Folder:
    ident: str
    name: str
    parent: Folder | None
    folders: list[Folder] = field(default_factory=list)
    videos: list[Video] = field(default_factory=list)

    def trail(self) -> list[Folder]:
        """From the top folder down to this one."""
        return [*(self.parent.trail() if self.parent else []), self]

    def walk(self) -> Iterator[Folder]:
        yield self
        for f in self.folders:
            yield from f.walk()


def _ident(path: Path) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:16]


def _natural(name: str) -> list[tuple[int, str]]:
    """Sort key that puts "Season 2" before "Season 10"."""
    return [(int(part), "") if part.isdecimal() else (0, part) for part in re.split(r"([0-9]+)", name.casefold())]


def scan(path: Path, parent: Folder | None = None, min_bytes: int = MIN_BYTES) -> Folder:
    """Read a folder and everything below it; folders without videos are left out."""
    folder = Folder(_ident(path), path.name, parent)
    try:
        with os.scandir(path) as listing:
            entries = [e for e in listing if not e.name.startswith((".", "@", "#"))]  # "@eaDir" etc. on a NAS
    except OSError as e:
        if parent is None:
            raise
        log.warning("%s: %s", path, e.strerror)
        return folder
    for entry in entries:
        child = Path(entry.path)
        try:
            if entry.is_dir(follow_symlinks=False):
                sub = scan(child, folder, min_bytes)
                if len(sub.videos) == 1 and not sub.folders:
                    # "Heat (1995)/heat.1080p.mkv" is best known by its folder.
                    only = sub.videos[0]
                    folder.videos.append(Video(only.ident, sub.name, only.path, folder))
                elif sub.videos or sub.folders:
                    folder.folders.append(sub)
            elif child.suffix.lower() in PLAYABLE | OTHER_VIDEOS and entry.stat().st_size >= min_bytes:
                folder.videos.append(Video(_ident(child), child.stem, child, folder))
        except OSError as e:
            log.warning("%s: %s", child, e.strerror)
    folder.folders.sort(key=lambda f: _natural(f.name))
    folder.videos.sort(key=lambda v: _natural(v.title))
    return folder


class Library:
    """Scans in the background, and only when somebody looks: a NAS should be able to put its disks to sleep."""

    def __init__(self, roots: Sequence[Path], min_bytes: int = MIN_BYTES):
        self.roots = list(roots)
        self._min_bytes = min_bytes
        self._scanning = threading.Lock()
        self._last_scan = 0.0
        self._found: dict[Path, Folder] = {}
        self.top = Folder("top", "Library", None)
        self.folders: dict[str, Folder] = {}
        self.videos: dict[str, Video] = {}
        self.scanned = threading.Event()
        self.refresh()

    def refresh(self) -> None:
        """Start a new scan if the last one is old; doesn't wait for it."""
        old = not self.scanned.is_set() or time.monotonic() - self._last_scan > RESCAN_SECONDS
        if old and self._scanning.acquire(blocking=False):
            threading.Thread(target=self._scan, daemon=True).start()

    def _scan(self) -> None:
        try:
            with ThreadPoolExecutor(len(self.roots)) as pool:
                for root, found in zip(self.roots, pool.map(self._scan_root, self.roots), strict=True):
                    # Keep what we knew if a disk is temporarily away.
                    if found is not None and (found.folders or found.videos or root not in self._found):
                        self._found[root] = found
            found = [self._found[r] for r in self.roots if r in self._found]
            if len(self.roots) == 1 and found:
                top = found[0]
            else:
                top = Folder("top", "Library", None, folders=found)
                for f in found:
                    f.parent = top
            self.folders = {f.ident: f for f in top.walk()}
            self.videos = {v.ident: v for f in top.walk() for v in f.videos}
            self.top = top
            self._last_scan = time.monotonic()
            log.info("found %d videos", len(self.videos))
            self.scanned.set()
        finally:
            self._scanning.release()

    def _scan_root(self, root: Path) -> Folder | None:
        try:
            return scan(root, min_bytes=self._min_bytes)
        except OSError as e:
            log.warning("%s: %s", root, e.strerror)
            return None
