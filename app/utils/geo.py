from __future__ import annotations

import hashlib
import hmac
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from typing import Any


EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate great-circle distance between two WGS84 coordinates in kilometers."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lng2 - lng1)

    a = math.sin(delta_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_KM * c


def to_paise(amount: Decimal | float | int | str) -> int:
    """Convert a major-unit monetary value (e.g. 499.00) to integer minor units (paise)."""
    dec = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(dec * 100)


def from_paise(paise: int) -> float:
    """Convert integer minor units (paise) to a float rounded to 2 decimals for JSON output."""
    return float((Decimal(paise) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def canonical_json_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest for a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def raw_bytes_sha256(data: bytes) -> str:
    """Compute SHA-256 hex digest over raw bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_webhook_signature(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Compute HMAC-SHA256 hex signature over '<timestamp>.<raw_body>'."""
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    return hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()


def parse_signature_header(header_value: str) -> tuple[int, str] | None:
    """Parse X-Signature header of the form 't=<unix seconds>,v1=<hex>'."""
    if not header_value:
        return None
    parts: dict[str, str] = {}
    for segment in header_value.split(","):
        segment = segment.strip()
        if "=" not in segment:
            continue
        k, v = segment.split("=", 1)
        parts[k.strip()] = v.strip()
    t_str = parts.get("t")
    v1 = parts.get("v1")
    if not t_str or not v1:
        return None
    try:
        ts = int(t_str)
    except ValueError:
        return None
    if ts <= 0:
        return None
    # Validate v1 looks like hex
    if len(v1) != 64:
        return None
    try:
        int(v1, 16)
    except ValueError:
        return None
    return ts, v1.lower()


def validate_coordinates(lat: float, lng: float) -> bool:
    if math.isnan(lat) or math.isnan(lng) or math.isinf(lat) or math.isinf(lng):
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0


def offset_coordinates(lat: float, lng: float, north_km: float, east_km: float) -> tuple[float, float]:
    """Offset lat/lng by approximate north/east distances in km."""
    d_lat = north_km / 111.32
    cos_lat = max(0.01, math.cos(math.radians(lat)))
    d_lng = east_km / (111.32 * cos_lat)
    new_lat = max(-89.9999, min(89.9999, lat + d_lat))
    new_lng = max(-179.9999, min(179.9999, lng + d_lng))
    return round(new_lat, 6), round(new_lng, 6)
