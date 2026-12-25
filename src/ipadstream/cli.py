"""Command line: ipadstream FOLDER... [--host ...] [--port ...]"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import logging
import shutil
import signal
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

from .library import Library
from .positions import Positions
from .server import App, Server

_PREFIX = "ipadstream-"
_LOCK = "in-use"


@contextlib.contextmanager
def cache_folder(parent: Path) -> Generator[Path]:
    """A temporary folder for the pieces of movies.

    It is deleted on a normal exit. After a crash or power cut it stays
    behind, so leftovers are deleted at the next start. A running server holds
    a lock on its folder, which the system releases however the server ends.
    """
    for old in parent.glob(f"{_PREFIX}*"):
        with contextlib.suppress(OSError), (old / _LOCK).open() as lock:  # no lock file: not ours
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # fails if in use
            shutil.rmtree(old)
            logging.info("deleted leftovers in %s", old)
    with tempfile.TemporaryDirectory(prefix=_PREFIX, dir=parent) as name:
        folder = Path(name)
        with (folder / _LOCK).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield folder


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ipadstream", description="Stream MKV movies to Safari on the iPad.")
    parser.add_argument("folders", type=Path, nargs="+", metavar="folder", help="folders with videos (only ever read)")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on; 0.0.0.0 for the whole network")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--cache", type=Path, help="folder for temporary segments (default: the system's)")
    parser.add_argument("--data", type=Path, help="folder to remember play positions in (default: until it is stopped)")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s")

    roots = [folder.absolute() for folder in args.folders]
    for root in roots:
        if not root.is_dir():
            parser.error(f"{root} is not a folder")
    if len(set(roots)) < len(roots):
        parser.error("the same folder is given twice")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            parser.error(f"{tool} is not installed")

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # "docker stop"
    with cache_folder(args.cache or Path(tempfile.gettempdir())) as cache:
        app = App(Library(roots), cache, Positions(args.data / "positions.json" if args.data else None))
        server = Server((args.host, args.port), app)
        print(f"Serving {', '.join(map(str, roots))} on http://{args.host}:{args.port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            app.close()
    return 0
