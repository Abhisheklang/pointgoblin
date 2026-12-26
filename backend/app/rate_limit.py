"""Small fixed window rate limiter backed by Redis or process memory."""

import asyncio
import hashlib
import logging
import threading
import time

from app.config import get_settings
from app.errors import AppError
from app.events import redact_url

logger = logging.getLogger(__name__)
settings = get_settings()

# One Lua script increments and attaches the expiry atomically (M3). The
# old SET NX then INCR pair could recreate a key with no TTL if it expired
# between the two commands, limiting that caller forever.
_INCR_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
elseif redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""

MAX_MEMORY_KEYS = 10000


def _hashed(key: str) -> str:
    # Keys can contain unchecked room codes and addresses. Hashing bounds
    # their length and keeps raw identifiers out of Redis and memory dumps.
    return hashlib.sha256(key.encode()).hexdigest()[:32]


class RateLimiter:
    """Counts requests per key inside a rolling window."""

    def __init__(self) -> None:
        self._memory: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._last_prune = 0.0
        self.degraded = False
        self._redis = None
        if settings.event_bus == "redis":
            try:
                import redis as redis_lib

                self._redis = redis_lib.Redis.from_url(
                    settings.redis_url,
                    socket_timeout=settings.redis_timeout_seconds,
                    socket_connect_timeout=settings.redis_timeout_seconds,
                )
                self._redis.ping()
            except Exception as exc:
                # Visible degradation (M5): health reports it, and the log
                # names the target without credentials (M11).
                logger.error(
                    "Redis rate limiter at %s is not reachable (%s). Falling "
                    "back to the in memory rate limiter.",
                    redact_url(settings.redis_url),
                    type(exc).__name__,
                )
                self._redis = None
                self.degraded = True

    def _prune_memory(self, now: float, window: int) -> None:
        """Evict expired keys so rotating keys cannot grow memory (M3)."""
        if now - self._last_prune < 10 and len(self._memory) < MAX_MEMORY_KEYS:
            return
        self._last_prune = now
        for key in [
            key for key, hits in self._memory.items() if not hits or now - hits[-1] >= window
        ]:
            self._memory.pop(key, None)
        # Still full of live keys: evict the least recently active ones.
        while len(self._memory) >= MAX_MEMORY_KEYS:
            oldest = min(self._memory, key=lambda key: self._memory[key][-1])
            self._memory.pop(oldest, None)

    def _check_memory(self, key: str, limit: int, now: float, window: int) -> None:
        with self._lock:
            self._prune_memory(now, window)
            hits = [t for t in self._memory.get(key, []) if now - t < window]
            if len(hits) >= limit:
                self._memory[key] = hits
                raise AppError(429, "rate_limited", "Too many requests. Please wait a moment.")
            hits.append(now)
            self._memory[key] = hits

    def check(self, key: str, limit: int) -> None:
        """Raise a 429 AppError when the key has used up its allowance."""
        if not get_settings().rate_limit_enabled:
            return
        now = time.time()
        window = get_settings().rate_window_seconds
        hashed = _hashed(key)
        if self._redis is not None:
            try:
                count = int(self._redis.eval(_INCR_SCRIPT, 1, f"ratelimit:{hashed}", window))
            except Exception as exc:
                # Redis dropped after the import time probe: fail degraded
                # into the local memory limiter instead of raising a 500.
                # The fallback still limits, just per process.
                logger.warning(
                    "Redis rate limiter failed (%s). Falling back to the in "
                    "memory rate limiter for this check.",
                    type(exc).__name__,
                )
                self.degraded = True
                self._check_memory(hashed, limit, now, window)
                return
            if count > limit:
                raise AppError(429, "rate_limited", "Too many requests. Please wait a moment.")
            return
        self._check_memory(hashed, limit, now, window)

    async def check_async(self, key: str, limit: int) -> None:
        """check() without blocking the event loop on a sync Redis call."""
        await asyncio.to_thread(self.check, key, limit)


limiter = RateLimiter()
