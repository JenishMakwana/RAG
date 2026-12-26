from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitRule:
    limit: int
    window_seconds: int


class InMemoryRateLimiter:
    """Dependency-free fixed-window limiter for the current single API process.

    If the API is later scaled horizontally, move this state to Redis/Upstash
    so all replicas share the same quota.
    """

    def __init__(self) -> None:
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._last_cleanup = 0.0

    def check(self, key: str, rule: RateLimitRule) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - rule.window_seconds

        with self._lock:
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()

            if len(events) >= rule.limit:
                retry_after = max(1, int(events[0] + rule.window_seconds - now) + 1)
                return False, retry_after

            events.append(now)

            # Bound memory when many different clients hit the service.
            if now - self._last_cleanup > 300:
                self._cleanup(now)
                self._last_cleanup = now

        return True, 0

    def _cleanup(self, now: float) -> None:
        stale_keys = []
        for key, events in self._events.items():
            while events and events[0] <= now - 3600:
                events.popleft()
            if not events:
                stale_keys.append(key)
        for key in stale_keys:
            self._events.pop(key, None)


RATE_LIMIT_RULES = {
    "/register": RateLimitRule(limit=5, window_seconds=3600),
    "/token": RateLimitRule(limit=10, window_seconds=300),
    "/documents/upload": RateLimitRule(limit=5, window_seconds=600),
    "/chat/": RateLimitRule(limit=12, window_seconds=60),
    "/chat/speak": RateLimitRule(limit=10, window_seconds=600),
    "/voice/transcribe": RateLimitRule(limit=10, window_seconds=600),
}

GLOBAL_RATE_LIMIT = RateLimitRule(limit=120, window_seconds=60)

rate_limiter = InMemoryRateLimiter()
