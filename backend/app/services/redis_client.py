"""
AgentOS Phase 16 — Central Redis Client Management.
Provides connection pooling, health checks, and unified client access.

The ``redis`` Python package is an optional dependency.  When it is not
installed, importing this module is safe; only calls that actually attempt to
connect to Redis will raise ``RedisUnavailableError``.
"""


from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from backend.app.config.settings import settings

if TYPE_CHECKING:
    import redis as _redis_types  # noqa: F401 — type-checker only

logger = logging.getLogger("agentos.redis")

# Module-level singletons — typed as Any so the redis package is not required
# at import time.  When redis is installed these hold redis.ConnectionPool and
# redis.Redis instances respectively.
_redis_pool: Optional[Any] = None
_redis_client: Optional[Any] = None


class RedisUnavailableError(Exception):
    """Raised when Redis operations are requested but Redis is unreachable."""
    pass


def get_redis_pool() -> Any:
    """Obtain or initialize the shared thread-safe Redis connection pool.

    Raises RedisUnavailableError if the redis package is not installed.
    """
    global _redis_pool
    if _redis_pool is None:
        try:
            import redis  # noqa: PLC0415 — intentional lazy import
        except ImportError:
            raise RedisUnavailableError(
                "The 'redis' package is not installed. "
                "Install it with: pip install 'agentos[redis]' "
                "or: pip install -r requirements-redis.txt"
            )
        _redis_pool = redis.ConnectionPool.from_url(
            settings.REDIS_URL,
            max_connections=settings.REDIS_MAX_CONNECTIONS,
            socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
            socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT,
            decode_responses=True,
        )
    return _redis_pool


def get_redis_client() -> Any:
    """Return a thread-safe Redis client instance backed by connection pool.

    Raises RedisUnavailableError if the redis package is not installed.
    """
    global _redis_client
    if _redis_client is None:
        try:
            import redis  # noqa: PLC0415 — intentional lazy import
        except ImportError:
            raise RedisUnavailableError(
                "The 'redis' package is not installed. "
                "Install it with: pip install 'agentos[redis]' "
                "or: pip install -r requirements-redis.txt"
            )
        pool = get_redis_pool()
        _redis_client = redis.Redis(connection_pool=pool)
    return _redis_client


_last_redis_check: float = 0.0
_redis_available_cached: bool = False
_CHECK_INTERVAL: float = 5.0


def is_redis_available() -> bool:
    """Check if Redis is reachable via active ping with cached result.

    Returns False (never raises) when the redis package is not installed or
    when the Redis server is unreachable.
    """
    global _last_redis_check, _redis_available_cached
    import time
    now = time.time()
    if now - _last_redis_check < _CHECK_INTERVAL:
        return _redis_available_cached

    _last_redis_check = now
    try:
        client = get_redis_client()
        _redis_available_cached = bool(client.ping())
        return _redis_available_cached
    except Exception:
        _redis_available_cached = False
        return False


def reset_redis_client_for_test() -> None:
    """Reset the global client and pool (test/benchmark use only)."""
    global _redis_pool, _redis_client, _last_redis_check, _redis_available_cached
    _last_redis_check = 0.0
    _redis_available_cached = False
    if _redis_client:
        try:
            _redis_client.close()
        except Exception:
            pass
    _redis_pool = None
    _redis_client = None
