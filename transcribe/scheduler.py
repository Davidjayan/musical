"""A once-a-night timer, with no dependency on cron or an external scheduler.

Kept deliberately small: the app runs as a single process (job state lives in
memory), so an in-process daemon thread is the whole requirement. Running it
under cron instead would mean a second process that cannot see which jobs are
still live, and it would happily delete their files mid-transcription.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

log = logging.getLogger(__name__)


def seconds_until(hour: int, minute: int = 0, now: datetime | None = None) -> float:
    """Seconds from now until the next local occurrence of hour:minute."""
    now = now or datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


class NightlyTask:
    """Runs `job` once a day at a fixed local time until told to stop."""

    def __init__(self, job, hour: int, minute: int = 0, name: str = "nightly"):
        self.job = job
        self.hour = max(0, min(23, int(hour)))
        self.minute = max(0, min(59, int(minute)))
        self.name = name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> "NightlyTask":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
        self._thread.start()
        log.info(
            "%s scheduled for %02d:%02d local time (first run in %.1f h)",
            self.name, self.hour, self.minute,
            seconds_until(self.hour, self.minute) / 3600,
        )
        return self

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            delay = seconds_until(self.hour, self.minute)
            # Waking hourly rather than sleeping the whole way keeps the timer
            # honest across suspend/resume and daylight-saving shifts.
            if self._stop.wait(min(delay, 3600)):
                return
            if seconds_until(self.hour, self.minute) > 3600:
                continue  # not our slot yet; go back to waiting
            try:
                self.job()
            except Exception:
                log.exception("%s task failed; will try again tomorrow", self.name)
            # Step past the slot so one run doesn't fire repeatedly.
            self._stop.wait(3600)
