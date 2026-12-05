"""The owner pausing automatic (motion) recording for a while, or until they resume it.

While paused, motion opens no new events, so no event clips are recorded and no motion texts are
sent. An event that was already open when the pause began ends on its own, because further
activity no longer extends it. Manual recordings, live view and the time-lapse carry on.

The pause is stored in pause.json beside config.json as the wall-clock time it ends, so it
survives a restart or reboot. After a power cut the Pi's clock resumes from the last saved time
until NTP sets it, so a timed pause can run a little longer than asked, never shorter.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

MAX_MINUTES = 30 * 24 * 60  # longer than this, the owner wants "until I resume"


class PauseError(ValueError):
    pass


class RecordingPause:
    """Whether automatic recording is paused, and until when (None: until resumed)."""

    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.clock = clock
        self._lock = threading.Lock()
        self.active = False
        self.until: float | None = None
        self.since: float | None = None
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text())
            until = data.get("until_unix")
            since = data.get("since_unix")
            if data.get("paused") is True and (until is None or isinstance(until, (int, float))):
                self.active, self.until = True, until
                self.since = since if isinstance(since, (int, float)) else None
        except (OSError, ValueError, AttributeError):
            pass  # an unreadable file means not paused; recording is the safe default

    def _save(self) -> None:
        if not self.path:
            return
        if not self.active:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            return
        data = {"paused": True, "since_unix": self.since, "until_unix": self.until}
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(data))
        os.replace(temporary, self.path)

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused(self.clock())

    def _paused(self, now: float) -> bool:
        return self.active and (self.until is None or now < self.until)

    def pause(self, minutes: int | None) -> dict:
        """Pause for `minutes`, or until resume() when None. Replaces any pause in effect."""
        if minutes is not None and (
            isinstance(minutes, bool) or not isinstance(minutes, int)
            or not 1 <= minutes <= MAX_MINUTES
        ):  # fmt: skip
            raise PauseError(f"minutes must be a whole number from 1 to {MAX_MINUTES}")
        with self._lock:
            now = self.clock()
            self.active, self.since = True, now
            self.until = None if minutes is None else now + minutes * 60
            self._save()
            return self._status(now)

    def resume(self) -> bool:
        """Resume now. False if recording was not paused."""
        with self._lock:
            was = self._paused(self.clock())
            self.active, self.until, self.since = False, None, None
            self._save()
            return was

    def expired(self) -> bool:
        """True once, when a timed pause has run out; the stored pause is then cleared."""
        with self._lock:
            if not self.active or self._paused(self.clock()):
                return False
            self.active, self.until, self.since = False, None, None
            try:
                self._save()
            except OSError:
                pass
            return True

    def status(self) -> dict:
        with self._lock:
            return self._status(self.clock())

    def _status(self, now: float) -> dict:
        paused = self._paused(now)
        return {
            "paused": paused,
            "since_unix": int(self.since) if paused and self.since is not None else None,
            "until_unix": int(self.until) if paused and self.until is not None else None,
            "remaining_seconds": (
                max(int(self.until - now), 0) if paused and self.until is not None else None
            ),
        }


def parse(data: object) -> int | None:
    """The body of PUT /v1/pause: {"minutes": 30} or {"minutes": null} (until resumed)."""
    if not isinstance(data, dict) or "minutes" not in data:
        raise PauseError('Send {"minutes": N}, or {"minutes": null} to pause until resumed')
    return data["minutes"]
