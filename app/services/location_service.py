from __future__ import annotations

import json
import time
from typing import Optional

from app.config import settings
from app.logging_config import get_logger
from app.models.enums import OrderStatus
from app.redis_client import (
    RIDER_GEO_KEY,
    RIDER_LAST_SEEN_KEY,
    get_redis_client,
    order_track_meta_key,
    rider_active_orders_key,
    rider_meta_key,
    tracking_channel,
)
from app.services.eta_service import calculate_eta_minutes
from app.services.tracking_service import build_tracking_payload
from app.utils.geo import validate_coordinates

logger = get_logger(__name__)

# Atomic Lua script to guard against out-of-order/stale client timestamps.
# KEYS: [1] riders:geo, [2] riders:last_seen, [3] riders:meta:{rider_id}
# ARGV: [1] rider_id, [2] lng, [3] lat, [4] server_ts, [5] client_ts_or_empty, [6] meta_ttl_seconds
_UPDATE_LOCATION_LUA = """
local geo_key = KEYS[1]
local last_seen_key = KEYS[2]
local meta_key = KEYS[3]

local rider_id = ARGV[1]
local lng = tonumber(ARGV[2])
local lat = tonumber(ARGV[3])
local server_ts = tonumber(ARGV[4])
local client_ts_raw = ARGV[5]
local meta_ttl = tonumber(ARGV[6])

if client_ts_raw ~= "" then
    local client_ts = tonumber(client_ts_raw)
    local prev_client_ts = redis.call("HGET", meta_key, "client_ts")
    if prev_client_ts and client_ts < tonumber(prev_client_ts) then
        return 0
    end
    redis.call("HSET", meta_key, "client_ts", tostring(client_ts))
end

redis.call("GEOADD", geo_key, lng, lat, rider_id)
redis.call("ZADD", last_seen_key, server_ts, rider_id)
redis.call("HSET", meta_key, "lat", tostring(lat), "lng", tostring(lng), "ts", tostring(server_ts))
redis.call("EXPIRE", meta_key, meta_ttl)
return 1
"""


def update_rider_location(
    rider_id: str,
    lat: float,
    lng: float,
    client_ts: Optional[float] = None,
    server_ts: Optional[float] = None,
) -> dict[str, object]:
    """
    Store rider location in Redis GEO and last-seen timestamp in Redis ZSET atomically.
    Does NOT write to PostgreSQL on every location ping.
    Publishes live location + updated ETA to any active orders assigned to this rider.
    """
    if not validate_coordinates(lat, lng):
        raise ValueError("Invalid latitude/longitude coordinates")

    now_ts = server_ts if server_ts is not None else time.time()

    # Reject wildly stale client timestamps older than offline threshold
    if client_ts is not None and (now_ts - client_ts) >= settings.rider_offline_seconds:
        return {
            "rider_id": rider_id,
            "lat": lat,
            "lng": lng,
            "recorded_at": now_ts,
            "accepted": False,
            "stale_ignored": True,
            "published_orders": 0,
        }

    r = get_redis_client()
    meta_ttl = max(300, settings.rider_offline_seconds * 10)
    client_ts_arg = "" if client_ts is None else str(float(client_ts))

    updated = r.eval(
        _UPDATE_LOCATION_LUA,
        3,
        RIDER_GEO_KEY,
        RIDER_LAST_SEEN_KEY,
        rider_meta_key(rider_id),
        rider_id,
        str(lng),
        str(lat),
        str(now_ts),
        client_ts_arg,
        str(meta_ttl),
    )

    if int(updated) == 0:
        return {
            "rider_id": rider_id,
            "lat": lat,
            "lng": lng,
            "recorded_at": now_ts,
            "accepted": False,
            "stale_ignored": True,
            "published_orders": 0,
        }

    # Fan out location + ETA update to active orders cached in Redis (zero DB calls!)
    published_orders = 0
    try:
        active_order_ids = r.smembers(rider_active_orders_key(rider_id))
        if active_order_ids:
            pipe = r.pipeline()
            order_id_list = list(active_order_ids)
            for oid in order_id_list:
                pipe.hgetall(order_track_meta_key(oid))
            metas = pipe.execute()

            pub_pipe = r.pipeline()
            for oid, meta in zip(order_id_list, metas):
                if not meta:
                    pub_pipe.srem(rider_active_orders_key(rider_id), oid)
                    continue
                status = meta.get("status", "")
                if status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
                    pub_pipe.srem(rider_active_orders_key(rider_id), oid)
                    continue
                eta = calculate_eta_minutes(
                    status=status,
                    pickup_lat=float(meta["pickup_lat"]),
                    pickup_lng=float(meta["pickup_lng"]),
                    delivery_lat=float(meta["delivery_lat"]),
                    delivery_lng=float(meta["delivery_lng"]),
                    rider_lat=lat,
                    rider_lng=lng,
                )
                event_payload = build_tracking_payload(
                    order_id=oid,
                    status=status,
                    rider_id=rider_id,
                    lat=lat,
                    lng=lng,
                    eta_minutes=eta,
                    event_type="location_update",
                )
                pub_pipe.publish(tracking_channel(oid), json.dumps(event_payload))
                published_orders += 1
            pub_pipe.execute()
    except Exception as exc:
        logger.warning("Failed to publish rider location to active orders", extra={"rider_id": rider_id, "error": str(exc)})

    return {
        "rider_id": rider_id,
        "lat": lat,
        "lng": lng,
        "recorded_at": now_ts,
        "accepted": True,
        "stale_ignored": False,
        "published_orders": published_orders,
    }


def batch_seed_rider_locations(locations: list[tuple[str, float, float]], server_ts: Optional[float] = None) -> None:
    """Efficiently seed initial locations and fresh last-seen timestamps using a Redis pipeline."""
    if not locations:
        return
    now_ts = server_ts if server_ts is not None else time.time()
    meta_ttl = max(300, settings.rider_offline_seconds * 10)
    r = get_redis_client()
    pipe = r.pipeline(transaction=False)
    for rider_id, lat, lng in locations:
        pipe.geoadd(RIDER_GEO_KEY, (lng, lat, rider_id))
        pipe.zadd(RIDER_LAST_SEEN_KEY, {rider_id: now_ts})
        pipe.hset(rider_meta_key(rider_id), mapping={"lat": str(lat), "lng": str(lng), "ts": str(now_ts)})
        pipe.expire(rider_meta_key(rider_id), meta_ttl)
    pipe.execute()


def get_rider_location(rider_id: str) -> Optional[dict[str, float | bool]]:
    """Return rider's latest location and online status based on last-seen threshold."""
    r = get_redis_client()
    pipe = r.pipeline()
    pipe.hgetall(rider_meta_key(rider_id))
    pipe.zscore(RIDER_LAST_SEEN_KEY, rider_id)
    meta, last_seen = pipe.execute()

    if not meta or last_seen is None:
        return None

    last_seen_ts = float(last_seen)
    age_seconds = time.time() - last_seen_ts
    is_online = age_seconds < settings.rider_offline_seconds
    return {
        "lat": float(meta["lat"]),
        "lng": float(meta["lng"]),
        "last_seen_ts": last_seen_ts,
        "age_seconds": max(0.0, age_seconds),
        "is_online": is_online,
    }


def is_rider_online(rider_id: str) -> bool:
    r = get_redis_client()
    last_seen = r.zscore(RIDER_LAST_SEEN_KEY, rider_id)
    if last_seen is None:
        return False
    return (time.time() - float(last_seen)) < settings.rider_offline_seconds


def find_nearby_online_riders(
    lat: float,
    lng: float,
    radius_km: float,
    count: int = 25,
) -> list[tuple[str, float]]:
    """
    Query Redis GEOSEARCH for nearby riders sorted ascending by distance (km),
    excluding any rider whose last-seen timestamp is >= RIDER_OFFLINE_SECONDS old.
    Returns list of (rider_id, distance_km).
    """
    r = get_redis_client()
    results = r.geosearch(
        name=RIDER_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        count=count,
        withdist=True,
    )
    if not results:
        return []

    candidate_ids = [str(item[0]) for item in results]
    pipe = r.pipeline()
    for cid in candidate_ids:
        pipe.zscore(RIDER_LAST_SEEN_KEY, cid)
    last_seen_values = pipe.execute()

    now_ts = time.time()
    offline_cutoff = now_ts - settings.rider_offline_seconds
    online_candidates: list[tuple[str, float]] = []
    stale_ids: list[str] = []

    for (rider_id, dist), last_seen in zip(results, last_seen_values):
        rid = str(rider_id)
        if last_seen is None or float(last_seen) <= offline_cutoff:
            stale_ids.append(rid)
            continue
        online_candidates.append((rid, round(float(dist), 4)))

    # Opportunistic lazy eviction of stale entries spotted during search
    if stale_ids:
        try:
            clean_pipe = r.pipeline()
            clean_pipe.zrem(RIDER_GEO_KEY, *stale_ids)
            clean_pipe.zrem(RIDER_LAST_SEEN_KEY, *stale_ids)
            clean_pipe.execute()
        except Exception:
            pass

    return online_candidates


def cleanup_stale_riders(offline_seconds: Optional[int] = None) -> int:
    """
    Periodic cleanup of stale riders from Redis GEO and last-seen ZSET.
    Because Redis does not support per-member TTL inside GEO/ZSET structures,
    we track last-seen timestamps separately and prune expired members explicitly.
    """
    threshold = offline_seconds if offline_seconds is not None else settings.rider_offline_seconds
    cutoff = time.time() - threshold
    r = get_redis_client()
    stale_rider_ids = r.zrangebyscore(RIDER_LAST_SEEN_KEY, "-inf", cutoff)
    if not stale_rider_ids:
        return 0

    pipe = r.pipeline()
    pipe.zrem(RIDER_GEO_KEY, *stale_rider_ids)
    pipe.zrem(RIDER_LAST_SEEN_KEY, *stale_rider_ids)
    pipe.execute()
    return len(stale_rider_ids)


def count_online_riders() -> int:
    r = get_redis_client()
    cutoff = time.time() - settings.rider_offline_seconds
    return int(r.zcount(RIDER_LAST_SEEN_KEY, f"({cutoff}", "+inf"))
