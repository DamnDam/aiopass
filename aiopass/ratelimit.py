"""In-memory sliding-window rate limiter for a single asyncio loop."""

from __future__ import annotations

import time
from collections import OrderedDict, deque


class SlidingWindowLimiter:
    """At most `max_events` per `window_seconds` per key.

    Single-loop only, so there is no lock. Attempts are counted even when
    refused, so a burst cannot slip through by hammering. Tables are pruned
    lazily, plus a full sweep once the key count passes `sweep_at`.
    """

    def __init__(self, max_events: int, window_seconds: float, sweep_at: int = 4096):
        self.max_events = max_events
        self.window = window_seconds
        self.sweep_at = sweep_at
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window
        hits = self._hits.get(key)
        if hits is None:
            hits = deque()
            self._hits[key] = hits
        while hits and hits[0] <= cutoff:
            hits.popleft()
        hits.append(now)
        self._hits.move_to_end(key)
        if len(self._hits) > self.sweep_at:
            self._sweep(cutoff)
        return len(hits) <= self.max_events

    def _sweep(self, cutoff: float) -> None:
        for key, hits in list(self._hits.items()):
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if not hits:
                del self._hits[key]
