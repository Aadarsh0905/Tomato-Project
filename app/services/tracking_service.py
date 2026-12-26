from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import Request

from app.config import settings
from app.logging_config import get_logger
from app.models.enums import OrderStatus
from app.redis_client import (
    get_async_redis_client,
    get_redis_client,
    order_track_meta_key,
    rider_active_orders_key,
    tracking_channel,
)

logger = get_logger(__name__)

TRACK_META_TTL_SECONDS = 86400  # 24 hours


def cache_order_track_meta(
    order_id: str,
    status: str,
    pickup_lat: float,
    pickup_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    rider_id: Optional[str] = None,
) -> None:
    """Cache lightweight order tracking metadata in Redis so location pings need no DB access."""
    try:
        r = get_redis_client()
        meta = {
            "order_id": order_id,
            "status": status,
            "pickup_lat": str(pickup_lat),
            "pickup_lng": str(pickup_lng),
            "delivery_lat": str(delivery_lat),
            "delivery_lng": str(delivery_lng),
            "rider_id": rider_id or "",
        }
        r.hset(order_track_meta_key(order_id), mapping=meta)
        r.expire(order_track_meta_key(order_id), TRACK_META_TTL_SECONDS)

        if rider_id:
            if status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
                r.srem(rider_active_orders_key(rider_id), order_id)
            else:
                r.sadd(rider_active_orders_key(rider_id), order_id)
                r.expire(rider_active_orders_key(rider_id), TRACK_META_TTL_SECONDS)
    except Exception as exc:
        logger.warning("Failed to cache order track metadata", extra={"order_id": order_id, "error": str(exc)})


def remove_rider_active_order(rider_id: Optional[str], order_id: str) -> None:
    if not rider_id:
        return
    try:
        r = get_redis_client()
        r.srem(rider_active_orders_key(rider_id), order_id)
    except Exception as exc:
        logger.warning("Failed to remove rider active order from Redis", extra={"rider_id": rider_id, "order_id": order_id, "error": str(exc)})


def build_tracking_payload(
    order_id: str,
    status: str,
    rider_id: Optional[str] = None,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    eta_minutes: Optional[float] = None,
    event_type: str = "tracking",
) -> dict[str, Any]:
    return {
        "order_id": order_id,
        "status": status,
        "rider_id": rider_id,
        "lat": round(lat, 6) if lat is not None else None,
        "lng": round(lng, 6) if lng is not None else None,
        "eta_minutes": eta_minutes,
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def publish_tracking_event(payload: dict[str, Any]) -> None:
    """Publish a tracking update event to Redis Pub/Sub for all connected SSE clients."""
    order_id = payload.get("order_id")
    if not order_id:
        return
    try:
        r = get_redis_client()
        r.publish(tracking_channel(order_id), json.dumps(payload))
    except Exception as exc:
        logger.warning("Failed to publish tracking event", extra={"order_id": order_id, "error": str(exc)})


def format_sse_event(event: str, data: dict[str, Any] | str) -> str:
    serialized = data if isinstance(data, str) else json.dumps(data)
    return f"event: {event}\ndata: {serialized}\n\n"


async def stream_order_tracking(
    order_id: str,
    initial_snapshot: dict[str, Any],
    request: Request,
) -> AsyncGenerator[str, None]:
    """
    Async SSE generator backed by Redis Pub/Sub.
    - Immediately sends an authoritative initial snapshot.
    - Uses a bounded asyncio.Queue to prevent unbounded memory growth for slow clients.
    - Sends periodic heartbeat events.
    - Cleans up Pub/Sub subscriptions cleanly on disconnect.
    """
    yield format_sse_event("tracking", initial_snapshot)

    redis_async = get_async_redis_client()
    pubsub = redis_async.pubsub()
    channel = tracking_channel(order_id)
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=max(10, settings.sse_queue_maxsize))
    stop_event = asyncio.Event()

    async def reader_loop() -> None:
        try:
            await pubsub.subscribe(channel)
            async for message in pubsub.listen():
                if stop_event.is_set():
                    break
                if message is None or message.get("type") != "message":
                    continue
                raw = message.get("data")
                if not isinstance(raw, str):
                    continue
                if queue.full():
                    # Drop oldest event to keep queue bounded and prefer freshest state
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(raw)
                except asyncio.QueueFull:
                    pass
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("SSE Pub/Sub reader error", extra={"order_id": order_id, "error": str(exc)})

    reader_task = asyncio.create_task(reader_loop())
    heartbeat_interval = max(1.0, settings.sse_heartbeat_seconds)

    try:
        # Stop streaming right away if order is already terminal?
        # Keep open or send snapshot then wait? Wait gently so tests subscribing to
        # live orders receive events, and clients can disconnect after terminal event.
        while not stop_event.is_set():
            if await request.is_disconnected():
                break
            try:
                raw_event = await asyncio.wait_for(queue.get(), timeout=heartbeat_interval)
                try:
                    parsed = json.loads(raw_event)
                    yield format_sse_event("tracking", parsed)
                except json.JSONDecodeError:
                    yield format_sse_event("tracking", raw_event)
            except asyncio.TimeoutError:
                heartbeat = {
                    "order_id": order_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                yield format_sse_event("heartbeat", heartbeat)
    finally:
        stop_event.set()
        reader_task.cancel()
        try:
            await reader_task
        except (asyncio.CancelledError, Exception):
            pass
        try:
            await pubsub.unsubscribe(channel)
        except Exception:
            pass
        try:
            await pubsub.aclose()
        except Exception:
            pass
