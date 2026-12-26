from __future__ import annotations

from typing import Optional

from app.config import settings
from app.models.enums import OrderStatus
from app.utils.geo import haversine_km


def calculate_eta_minutes(
    status: str,
    pickup_lat: float,
    pickup_lng: float,
    delivery_lat: float,
    delivery_lng: float,
    rider_lat: Optional[float] = None,
    rider_lng: Optional[float] = None,
) -> Optional[float]:
    """
    Estimate ETA in minutes using Haversine distance, configurable urban speed,
    pickup buffer, and road-distance multiplier.

    Note: This is a deterministic geometric estimate, not a live traffic routing API.
    """
    if status == OrderStatus.DELIVERED.value:
        return 0.0
    if status == OrderStatus.CANCELLED.value:
        return None
    if rider_lat is None or rider_lng is None:
        return None

    speed_kmh = max(1.0, settings.average_rider_speed_kmh)
    road_mult = max(1.0, settings.road_distance_multiplier)
    pickup_buffer = max(0.0, settings.pickup_buffer_minutes)

    if status == OrderStatus.PICKED_UP.value:
        dist_km = haversine_km(rider_lat, rider_lng, delivery_lat, delivery_lng) * road_mult
        eta = (dist_km / speed_kmh) * 60.0
        return round(max(1.0, eta), 1)

    # Before pickup (PLACED, ACCEPTED, READY): rider->restaurant + pickup buffer + restaurant->customer
    rider_to_pickup = haversine_km(rider_lat, rider_lng, pickup_lat, pickup_lng) * road_mult
    pickup_to_dropoff = haversine_km(pickup_lat, pickup_lng, delivery_lat, delivery_lng) * road_mult
    eta = ((rider_to_pickup + pickup_to_dropoff) / speed_kmh) * 60.0 + pickup_buffer
    return round(max(1.0, eta), 1)


def compute_detour_km(
    rider_lat: float,
    rider_lng: float,
    existing_pickup: tuple[float, float],
    existing_dropoff: tuple[float, float],
    new_pickup: tuple[float, float],
    new_dropoff: tuple[float, float],
) -> tuple[float, float]:
    """
    Evaluate pickup proximity and naive route detour for order batching.
    Returns (pickup_distance_km, extra_detour_km).
    """
    pickup_dist = haversine_km(existing_pickup[0], existing_pickup[1], new_pickup[0], new_pickup[1])

    # Baseline sequential trip: rider -> p1 -> d1
    base_existing = (
        haversine_km(rider_lat, rider_lng, existing_pickup[0], existing_pickup[1])
        + haversine_km(existing_pickup[0], existing_pickup[1], existing_dropoff[0], existing_dropoff[1])
    )
    # Batched trip candidate: rider -> p1 -> p2 -> d1 -> d2
    batched_a = (
        haversine_km(rider_lat, rider_lng, existing_pickup[0], existing_pickup[1])
        + haversine_km(existing_pickup[0], existing_pickup[1], new_pickup[0], new_pickup[1])
        + haversine_km(new_pickup[0], new_pickup[1], existing_dropoff[0], existing_dropoff[1])
        + haversine_km(existing_dropoff[0], existing_dropoff[1], new_dropoff[0], new_dropoff[1])
    )
    # Batched trip candidate: rider -> p1 -> p2 -> d2 -> d1
    batched_b = (
        haversine_km(rider_lat, rider_lng, existing_pickup[0], existing_pickup[1])
        + haversine_km(existing_pickup[0], existing_pickup[1], new_pickup[0], new_pickup[1])
        + haversine_km(new_pickup[0], new_pickup[1], new_dropoff[0], new_dropoff[1])
        + haversine_km(new_dropoff[0], new_dropoff[1], existing_dropoff[0], existing_dropoff[1])
    )
    best_batched = min(batched_a, batched_b)
    # Estimate detour relative to independent dropoff leg from p2 to d2
    independent_new_leg = haversine_km(new_pickup[0], new_pickup[1], new_dropoff[0], new_dropoff[1])
    extra_detour = max(0.0, best_batched - (base_existing + independent_new_leg))
    return round(pickup_dist, 3), round(extra_detour, 3)
