"""Redis-backed cache with automatic in-memory fallback.

- Uses Redis when a server is reachable (REDIS_URL, default redis://127.0.0.1:6379/0).
- Falls back to a thread-safe in-memory TTL cache when Redis is unavailable,
  so the app keeps working and gets faster the moment Redis is installed.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0").strip()
DEFAULT_TTL = int(os.environ.get("CACHE_TTL_SECONDS", "30"))

_version = 0
_version_lock = threading.Lock()


class _MemoryCache:
    """Thread-safe in-memory cache with per-entry expiry."""

    def __init__(self):
        self._data: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[str]:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            expires_at, value = item
            if expires_at < time.time():
                del self._data[key]
                return None
            return value

    def set(self, key: str, value: str, ttl: int) -> None:
        with self._lock:
            self._data[key] = (time.time() + ttl, value)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class Cache:
    """JSON-serializing cache over Redis, falling back to memory."""

    def __init__(self):
        self._memory = _MemoryCache()
        self._redis = None
        self._connect()

    def _connect(self) -> None:
        try:
            import redis  # type: ignore

            client = redis.Redis.from_url(
                REDIS_URL,
                socket_connect_timeout=0.5,
                socket_timeout=0.5,
                decode_responses=True,
            )
            client.ping()
            self._redis = client
            logger.info("Redis cache connected (%s)", REDIS_URL)
        except Exception as exc:  # redis not installed or server not running
            self._redis = None
            logger.info("Redis unavailable (%s) — using in-memory cache.", str(exc)[:120])

    # ── cache versioning: any write bumps it, invalidating all keys ──
    @property
    def version(self) -> int:
        with _version_lock:
            return _version

    @property
    def backend(self) -> str:
        return "redis" if self._redis else "memory"

    def _key(self, key: str) -> str:
        return f"asmportal:v{self.version}:{key}"

    def get(self, key: str, default: Any = None) -> Any:
        raw = None
        if self._redis:
            try:
                raw = self._redis.get(self._key(key))
            except Exception:
                self._redis = None  # lost connection — degrade to memory
        if raw is None:
            raw = self._memory.get(self._key(key))
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default

    def set(self, key: str, value: Any, ttl: int = DEFAULT_TTL) -> None:
        try:
            raw = json.dumps(value, default=str)
        except (TypeError, ValueError):
            return  # not serializable — skip caching
        self._memory.set(self._key(key), raw, ttl)
        if self._redis:
            try:
                self._redis.setex(self._key(key), ttl, raw)
            except Exception:
                self._redis = None

    def get_or_set(self, key: str, factory: Callable[[], Any], ttl: int = DEFAULT_TTL) -> Any:
        """Return the cached value, calling factory() on a miss."""
        sentinel = object()
        cached = self.get(key, sentinel)
        if cached is not sentinel:
            return cached
        value = factory()
        self.set(key, value, ttl)
        return value

    def bump(self) -> None:
        """Invalidate everything by advancing the key namespace version."""
        global _version
        with _version_lock:
            _version += 1

    # ── Ephemeral keys (OTP / reset codes) — NOT invalidated by bumps ──
    def set_ephemeral(self, key: str, value: Any, ttl: int = 600) -> None:
        """Stores short-lived secrets outside the versioned namespace,
        so unrelated POSTs (cache bumps) don't wipe pending codes."""
        try:
            raw = json.dumps(value, default=str)
        except (TypeError, ValueError):
            return
        self._memory.set(f"eph:{key}", raw, ttl)
        if self._redis:
            try:
                self._redis.setex(f"eph:{key}", ttl, raw)
            except Exception:
                self._redis = None

    def get_ephemeral(self, key: str, default: Any = None) -> Any:
        raw = None
        if self._redis:
            try:
                raw = self._redis.get(f"eph:{key}")
            except Exception:
                self._redis = None
        if raw is None:
            raw = self._memory.get(f"eph:{key}")
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default

    def delete_ephemeral(self, key: str) -> None:
        self._memory.set(f"eph:{key}", "null", 1)  # expire immediately
        if self._redis:
            try:
                self._redis.delete(f"eph:{key}")
            except Exception:
                self._redis = None


cache = Cache()
