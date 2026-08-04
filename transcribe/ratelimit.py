"""Per-client sliding-window rate limiting.

Turnstile keeps bots out, but a logged-in human can still queue transcription
after transcription, and each one occupies a CPU core for a while. This caps
how often any single client can start work.

A sliding window is used rather than a fixed one so the limit can't be doubled
by straddling a window boundary - ten requests at 09:59 followed by ten more
at 10:00 would sail through a fixed hourly bucket.

State is per-process, which is fine here: the app runs a single worker by
design, because job state is in memory too.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass

# Stop a flood of distinct source addresses from growing the table without
# bound. Well above any plausible number of simultaneous real visitors.
MAX_TRACKED_CLIENTS = 20_000
SWEEP_INTERVAL_SECONDS = 60.0


@dataclass
class Decision:
    allowed: bool
    remaining: int
    retry_after: int  # whole seconds until the next request would be allowed


def describe_wait(seconds: int) -> str:
    if seconds < 60:
        return "less than a minute"
    minutes = round(seconds / 60)
    return "about a minute" if minutes == 1 else f"about {minutes} minutes"


class SlidingWindowLimiter:
    def __init__(self, limit: int, window_seconds: float):
        self.limit = int(limit)
        self.window = float(window_seconds)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        # Not seeded from the clock: `now` may be supplied by the caller, and
        # mixing the two clock domains makes the interval comparison
        # meaningless. Negative infinity just means "never swept yet".
        self._last_sweep = float("-inf")

    def check(self, key: str, *, now: float | None = None) -> Decision:
        """Record an attempt by `key` and say whether it may proceed."""
        now = now if now is not None else time.monotonic()
        cutoff = now - self.window

        with self._lock:
            self._maybe_sweep(now)

            hits = self._hits.get(key)
            if hits is None:
                hits = self._hits[key] = deque()

            while hits and hits[0] <= cutoff:
                hits.popleft()

            if len(hits) >= self.limit:
                # The oldest hit is the one that has to age out of the window.
                retry_after = max(1, int(hits[0] + self.window - now) + 1)
                return Decision(False, 0, retry_after)

            hits.append(now)
            return Decision(True, self.limit - len(hits), 0)

    def peek(self, key: str, *, now: float | None = None) -> int:
        """Requests remaining for `key`, without recording one."""
        now = now if now is not None else time.monotonic()
        cutoff = now - self.window
        with self._lock:
            hits = self._hits.get(key)
            if not hits:
                return self.limit
            live = sum(1 for stamp in hits if stamp > cutoff)
            return max(0, self.limit - live)

    def _maybe_sweep(self, now: float) -> None:
        """Drop clients with nothing left in the window. Caller holds the lock."""
        over_capacity = len(self._hits) > MAX_TRACKED_CLIENTS
        if not over_capacity and now - self._last_sweep < SWEEP_INTERVAL_SECONDS:
            return

        cutoff = now - self.window
        for key in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
            del self._hits[key]
        self._last_sweep = now

        # Still oversized means a genuine flood of distinct addresses. Drop the
        # least recently seen; the worst case is that an attacker's own entries
        # are forgotten, and they get re-limited from scratch.
        if len(self._hits) > MAX_TRACKED_CLIENTS:
            ordered = sorted(self._hits.items(), key=lambda kv: kv[1][-1])
            for key, _ in ordered[: len(self._hits) - MAX_TRACKED_CLIENTS]:
                del self._hits[key]

    @property
    def tracked_clients(self) -> int:
        with self._lock:
            return len(self._hits)
