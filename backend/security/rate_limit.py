"""Lightweight sliding-window in-memory rate limiter for public demo protection."""

from __future__ import annotations

import threading
import time
from collections import deque

from fastapi import HTTPException, Request

from backend.config import RATE_LIMIT_REQUESTS_PER_MIN


class SlidingWindowRateLimiter:
    def __init__(self, max_requests: int = RATE_LIMIT_REQUESTS_PER_MIN, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        if self.max_requests <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                raise HTTPException(
                    status_code=429,
                    detail=f"Rate limit exceeded ({self.max_requests} requests/min). Please retry shortly.",
                )
            dq.append(now)


_LIMITER = SlidingWindowRateLimiter()


def enforce_rate_limit(request: Request) -> None:
    client_ip = request.client.host if request.client else "unknown"
    _LIMITER.check(client_ip)
