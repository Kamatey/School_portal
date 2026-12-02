import threading
import time
from collections import defaultdict, deque

from fastapi import Request

from app.core.config import get_settings
from app.core.deps import client_ip
from app.core.errors import AppError


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        with self._lock:
            hits = self._hits[key]
            while hits and now - hits[0] > window_seconds:
                hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = SlidingWindowLimiter()


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"


def login_rate_limit(request: Request) -> None:
    settings = get_settings()
    key = f"login:{client_ip(request)}"
    if not limiter.check(key, settings.login_rate_limit, settings.login_rate_window_seconds):
        raise RateLimited("Too many login attempts, try again later")


def public_rate_limit(request: Request) -> None:
    settings = get_settings()
    key = f"public:{request.url.path}:{client_ip(request)}"
    if not limiter.check(key, settings.public_rate_limit, settings.public_rate_window_seconds):
        raise RateLimited("Too many requests, try again later")
