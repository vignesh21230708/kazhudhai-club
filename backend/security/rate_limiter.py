"""
KAZHUDHAI CLUB — security/rate_limiter.py
In-memory, thread-safe sliding-window rate limiter for chat messages.
Requires no external services (no Redis) and survives socket reconnects
when keyed by authenticated player_id / spectator_id.
"""
from __future__ import annotations
import math
import os
import threading
import time
from collections import deque


DEFAULT_MAX_MESSAGES = 6
MIN_MAX_MESSAGES = 1
MAX_MAX_MESSAGES = 100

DEFAULT_WINDOW_SECONDS = 10.0
MIN_WINDOW_SECONDS = 0.5
MAX_WINDOW_SECONDS = 3600.0


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter."""

    def __init__(
        self,
        max_events: int = DEFAULT_MAX_MESSAGES,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
        max_keys: int = 2000,
    ):
        try:
            parsed_max = int(max_events)
        except (TypeError, ValueError):
            parsed_max = DEFAULT_MAX_MESSAGES
        if isinstance(max_events, bool) or parsed_max < MIN_MAX_MESSAGES:
            parsed_max = DEFAULT_MAX_MESSAGES
        self.max_events = min(MAX_MAX_MESSAGES, parsed_max)

        try:
            parsed_window = float(window_seconds)
        except (TypeError, ValueError):
            parsed_window = DEFAULT_WINDOW_SECONDS
        if isinstance(window_seconds, bool) or not math.isfinite(parsed_window) or parsed_window <= 0:
            parsed_window = DEFAULT_WINDOW_SECONDS
        self.window_seconds = max(MIN_WINDOW_SECONDS, min(MAX_WINDOW_SECONDS, parsed_window))

        self.max_keys = max(100, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """
        Attempt to consume one slot for `key`.
        Returns (allowed, retry_after_seconds).
        """
        if not key:
            return False, self.window_seconds

        ts = time.monotonic() if now is None else float(now)
        cutoff = ts - self.window_seconds

        with self._lock:
            # Periodic opportunistic cleanup if bucket table grows large
            if len(self._buckets) >= self.max_keys:
                self._prune_locked(cutoff)

            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_events:
                retry_after = max(0.1, (bucket[0] + self.window_seconds) - ts)
                return False, retry_after

            bucket.append(ts)
            return True, 0.0

    def _prune_locked(self, cutoff: float) -> None:
        stale_keys = [
            k for k, dq in self._buckets.items()
            if not dq or dq[-1] <= cutoff
        ]
        for k in stale_keys:
            self._buckets.pop(k, None)

    def clear_prefix(self, prefix: str) -> None:
        """Remove all buckets starting with `prefix` (e.g. when a room is cleaned up)."""
        with self._lock:
            for k in [k for k in self._buckets if k.startswith(prefix)]:
                self._buckets.pop(k, None)

    def reset(self) -> None:
        """Clear all recorded rate-limit buckets (useful for tests)."""
        with self._lock:
            self._buckets.clear()

    def format_retry_message(self, retry_after: float) -> str:
        secs = max(1, int(math.ceil(retry_after)))
        unit = 'second' if secs == 1 else 'seconds'
        return f"You are sending messages too quickly. Please wait {secs} {unit}."


def build_chat_rate_limiter() -> SlidingWindowRateLimiter:
    """
    Create the default chat rate limiter configured via environment variables:
    - CHAT_RATE_LIMIT_MAX_MESSAGES: integer in [1, 100] (default: 6)
    - CHAT_RATE_LIMIT_WINDOW_SECONDS: finite float in [0.5, 3600.0] (default: 10.0)
    Invalid, non-finite, or non-positive values safely fall back to defaults;
    excessively large finite values are clamped into the documented range.
    """
    raw_max = os.environ.get('CHAT_RATE_LIMIT_MAX_MESSAGES', str(DEFAULT_MAX_MESSAGES))
    try:
        max_msgs = int(str(raw_max).strip())
        if max_msgs < MIN_MAX_MESSAGES:
            max_msgs = DEFAULT_MAX_MESSAGES
        else:
            max_msgs = min(MAX_MAX_MESSAGES, max_msgs)
    except (TypeError, ValueError):
        max_msgs = DEFAULT_MAX_MESSAGES

    raw_window = os.environ.get('CHAT_RATE_LIMIT_WINDOW_SECONDS', str(DEFAULT_WINDOW_SECONDS))
    try:
        window_secs = float(str(raw_window).strip())
        if not math.isfinite(window_secs) or window_secs <= 0:
            window_secs = DEFAULT_WINDOW_SECONDS
        else:
            window_secs = max(MIN_WINDOW_SECONDS, min(MAX_WINDOW_SECONDS, window_secs))
    except (TypeError, ValueError):
        window_secs = DEFAULT_WINDOW_SECONDS

    return SlidingWindowRateLimiter(max_events=max_msgs, window_seconds=window_secs)


chat_rate_limiter = build_chat_rate_limiter()
