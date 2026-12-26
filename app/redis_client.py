from __future__ import annotations

from typing import Optional

import redis
import redis.asyncio as aioredis

from app.config import settings

# Redis key constants
RIDER_GEO_KEY = "riders:geo"
RIDER_LAST_SEEN_KEY = "riders:last_seen"
RIDER_META_KEY_PREFIX = "riders:meta:"
RIDER_ACTIVE_ORDERS_PREFIX = "rider:active_orders:"
ORDER_TRACK_META_PREFIX = "order:track_meta:"
TRACKING_CHANNEL_PREFIX = "tracking:order:"
WORKER_HEARTBEAT_PREFIX = "worker:heartbeat:"

# Metrics keys
METRICS_DISPATCH_LATENCIES_KEY = "metrics:dispatch_latencies_ms"
METRICS_ASSIGNMENT_LATENCIES_KEY = "metrics:assignment_latencies_ms"
METRICS_AI_LLM_CALLS_KEY = "metrics:ai_llm_calls"
METRICS_AI_FALLBACK_CALLS_KEY = "metrics:ai_fallback_calls"
METRICS_QUEUE_FAILURES_KEY = "metrics:queue_failures"
METRICS_PAYMENT_FAILURES_KEY = "metrics:payment_failures"
METRICS_OFFERS_EXPIRED_KEY = "metrics:offers_expired_total"


def rider_meta_key(rider_id: str) -> str:
    return f"{RIDER_META_KEY_PREFIX}{rider_id}"


def rider_active_orders_key(rider_id: str) -> str:
    return f"{RIDER_ACTIVE_ORDERS_PREFIX}{rider_id}"


def order_track_meta_key(order_id: str) -> str:
    return f"{ORDER_TRACK_META_PREFIX}{order_id}"


def tracking_channel(order_id: str) -> str:
    return f"{TRACKING_CHANNEL_PREFIX}{order_id}"


def worker_heartbeat_key(name: str = "beat") -> str:
    return f"{WORKER_HEARTBEAT_PREFIX}{name}"


_sync_pool: Optional[redis.ConnectionPool] = None
_sync_client: Optional[redis.Redis] = None
_async_pool: Optional[aioredis.ConnectionPool] = None
_async_client: Optional[aioredis.Redis] = None


def get_redis_client() -> redis.Redis:
    """Return a shared synchronous Redis client backed by a connection pool."""
    global _sync_pool, _sync_client
    if _sync_client is None:
        _sync_pool = redis.ConnectionPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=100,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
        _sync_client = redis.Redis(connection_pool=_sync_pool)
    return _sync_client


_async_loop_id: Optional[int] = None


def get_async_redis_client() -> aioredis.Redis:
    """Return a shared asynchronous Redis client bound to the current event loop."""
    import asyncio

    global _async_pool, _async_client, _async_loop_id
    try:
        current_loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        current_loop_id = None

    if _async_client is None or (_async_loop_id is not None and _async_loop_id != current_loop_id):
        _async_pool = aioredis.ConnectionPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=100,
            socket_connect_timeout=5,
            socket_timeout=None,  # Needed for long-lived Pub/Sub subscriptions
        )
        _async_client = aioredis.Redis(connection_pool=_async_pool)
        _async_loop_id = current_loop_id
    return _async_client


def check_redis_health() -> bool:
    """Check synchronous Redis connectivity."""
    try:
        return bool(get_redis_client().ping())
    except Exception:
        return False


def close_sync_redis() -> None:
    global _sync_pool, _sync_client
    if _sync_client is not None:
        try:
            _sync_client.close()
        except Exception:
            pass
    if _sync_pool is not None:
        try:
            _sync_pool.disconnect()
        except Exception:
            pass
    _sync_client = None
    _sync_pool = None


async def close_async_redis() -> None:
    global _async_pool, _async_client
    if _async_client is not None:
        try:
            await _async_client.aclose()
        except Exception:
            pass
    if _async_pool is not None:
        try:
            await _async_pool.disconnect()
        except Exception:
            pass
    _async_client = None
    _async_pool = None
