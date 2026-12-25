"""Remember how far each video was watched."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import threading
from pathlib import Path

log = logging.getLogger(__name__)

REWIND = 5.0  # seconds to go back when resuming
BARELY_STARTED = 10.0  # seconds
FINISHED = 0.95  # of the duration


class Positions:
    """Seconds per video, kept in a small JSON file; only in memory without one."""

    def __init__(self, file: Path | None = None):
        self._file = file
        self._lock = threading.Lock()
        self._seconds: dict[str, float] = {}
        if file is None:
            return
        try:
            self._seconds = {str(k): float(v) for k, v in json.loads(file.read_text(encoding="utf-8")).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.warning("%s can't be read, starting without positions: %s", file, e)
            with contextlib.suppress(OSError):
                file.replace(file.with_suffix(".damaged"))
        with self._lock:
            self._save()  # shows right away in the log if it isn't possible

    def resume_at(self, ident: str) -> float:
        """Where to continue, 0 for the beginning."""
        return max(0.0, self._seconds.get(ident, 0.0) - REWIND)

    def update(self, ident: str, seconds: float, duration: float) -> None:
        if not (math.isfinite(seconds) and math.isfinite(duration) and 0 <= seconds <= duration + 1):
            raise ValueError("not a position")
        with self._lock:
            if BARELY_STARTED <= seconds < duration * FINISHED:
                self._seconds[ident] = round(seconds, 1)
            elif self._seconds.pop(ident, None) is None:
                return
            self._save()

    def _save(self) -> None:
        if self._file is None:
            return
        # Write a new file and swap it in, so a power cut can't leave half a file.
        new = self._file.with_suffix(".new")
        try:
            new.write_text(json.dumps(self._seconds, indent=0), encoding="utf-8")
            new.replace(self._file)
        except OSError as e:
            log.warning("positions can't be saved, they will be lost at the next restart: %s", e)
