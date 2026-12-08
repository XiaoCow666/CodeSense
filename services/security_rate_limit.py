"""Small, bounded rate limits for unauthenticated security-sensitive routes.

Redis is used when the configured session Redis is available so limits are
shared by all web workers.  Development and tests fall back to a bounded,
process-local fixed-window counter.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from dataclasses import dataclass

from flask import current_app


@dataclass
class _Window:
    started_at: float
    count: int


class _LocalFixedWindowLimiter:
    def __init__(self, *, max_keys: int = 10000, clock=time.monotonic):
        self.max_keys = max(100, int(max_keys))
        self._clock = clock
        self._windows: dict[str, _Window] = {}
        self._lock = threading.Lock()

    def consume(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = self._clock()
        with self._lock:
            window = self._windows.get(key)
            if window is None or now - window.started_at >= window_seconds:
                if len(self._windows) >= self.max_keys:
                    oldest = min(self._windows, key=lambda item: self._windows[item].started_at)
                    del self._windows[oldest]
                self._windows[key] = _Window(started_at=now, count=1)
                return True, 0

            retry_after = max(1, math.ceil(window_seconds - (now - window.started_at)))
            if window.count >= limit:
                return False, retry_after
            window.count += 1
            return True, 0


def _limiter_key(scope: str, identity: object) -> str:
    raw = f'{scope}:{identity or "anonymous"}'.encode('utf-8', errors='replace')
    return f'codesense:security-limit:{hashlib.sha256(raw).hexdigest()}'


def _local_limiter() -> _LocalFixedWindowLimiter:
    limiter = current_app.extensions.get('codesense_security_rate_limiter')
    if limiter is None:
        limiter = _LocalFixedWindowLimiter()
        current_app.extensions['codesense_security_rate_limiter'] = limiter
    return limiter


def consume_security_limit(
    scope: str,
    identity: object,
    *,
    limit: int,
    window_seconds: int,
) -> tuple[bool, int]:
    """Consume one request allowance and return ``(allowed, retry_after)``."""

    limit = max(1, min(int(limit), 10000))
    window_seconds = max(1, min(int(window_seconds), 86400))
    key = _limiter_key(scope, identity)
    redis_client = current_app.extensions.get('codesense_session_redis')

    if redis_client is not None:
        try:
            count = int(redis_client.incr(key))
            if count == 1:
                redis_client.expire(key, window_seconds)
            ttl = int(redis_client.ttl(key))
            if ttl < 0:
                redis_client.expire(key, window_seconds)
                ttl = window_seconds
            return count <= limit, max(1, ttl) if count > limit else 0
        except Exception:
            current_app.logger.warning(
                'Redis 安全限流不可用，已降级为进程内限流',
                exc_info=True,
            )

    return _local_limiter().consume(key, limit, window_seconds)
