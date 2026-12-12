"""Distributed rate limiting for Alpaca market-data requests.

A process-local interval is not enough when several workers share one Alpaca
account. The Redis token bucket caps requests per credential across processes;
when Redis is unavailable the limiter fails open because the adapter still
applies its local interval.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Optional

from app.config.redis_urls import cache_redis_url
from app.utils.logger import get_logger

logger = get_logger(__name__)


_TOKEN_BUCKET_LUA = """
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens'))
local ts = tonumber(redis.call('HGET', KEYS[1], 'ts'))
local now = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local burst = tonumber(ARGV[3])
if not tokens then
  tokens = burst
  ts = now
end
tokens = math.min(burst, tokens + math.max(0, now - ts) * rate)
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', KEYS[1], 120)
return allowed
"""


class RedisTokenBucket:
    """Token bucket backed by a Redis Lua script."""

    def __init__(
        self,
        client: Any = None,
        *,
        key_prefix: str = "quantdinger:rate:alpaca",
    ) -> None:
        self._client = client
        self._key_prefix = key_prefix

    def acquire(
        self,
        key: str,
        *,
        rate_per_sec: float,
        burst: float,
        timeout_sec: float = 5.0,
    ) -> bool:
        if self._client is None:
            return True
        rate = max(0.001, float(rate_per_sec))
        burst = max(1.0, float(burst))
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        redis_key = f"{self._key_prefix}:{key}"
        while True:
            try:
                allowed = int(
                    self._client.eval(
                        _TOKEN_BUCKET_LUA,
                        1,
                        redis_key,
                        time.time(),
                        rate,
                        burst,
                    )
                )
            except Exception as exc:
                logger.warning(
                    "Alpaca distributed rate limiter unavailable; "
                    "falling back to local throttle: %s",
                    type(exc).__name__,
                )
                return True
            if allowed == 1:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, max(0.01, remaining)))


_LIMITER: Optional[RedisTokenBucket] = None
_LIMITER_LOCK = threading.Lock()


def _cache_enabled() -> bool:
    return os.getenv("CACHE_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def get_alpaca_rate_limiter() -> RedisTokenBucket:
    global _LIMITER
    if _LIMITER is not None:
        return _LIMITER
    with _LIMITER_LOCK:
        if _LIMITER is not None:
            return _LIMITER
        client = None
        if _cache_enabled():
            try:
                import redis

                client = redis.Redis.from_url(
                    cache_redis_url(),
                    decode_responses=False,
                    socket_connect_timeout=1,
                    socket_timeout=2,
                )
                client.ping()
            except Exception as exc:
                logger.warning(
                    "Alpaca distributed rate limiter disabled: %s",
                    type(exc).__name__,
                )
                client = None
        _LIMITER = RedisTokenBucket(client)
        return _LIMITER


def reset_alpaca_rate_limiter() -> None:
    """Reset the singleton; used by tests and cache configuration changes."""
    global _LIMITER
    with _LIMITER_LOCK:
        _LIMITER = None
