from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from app.config import settings
from app.models.enums import OrderStatus, PaymentStatus
from app.models.orders import Order
from app.services.location_service import get_rider_location


DELAY_NO_DELAY = "NO_DELAY"
DELAY_PAYMENT_PENDING = "PAYMENT_PENDING"
DELAY_RESTAURANT_PREP = "RESTAURANT_PREPARATION_DELAY"
DELAY_WAITING_FOR_RIDER = "WAITING_FOR_RIDER"
DELAY_RIDER_OFFLINE = "RIDER_OFFLINE"
DELAY_PICKUP = "PICKUP_DELAY"
DELAY_DELIVERY = "DELIVERY_DELAY"
DELAY_UNKNOWN = "UNKNOWN"


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def classify_delay(
    order: Order,
    eta_minutes: Optional[float] = None,
    now: Optional[datetime] = None,
) -> dict[str, object]:
    """
    Deterministic delay classifier based strictly on persisted timestamps,
    payment state, rider assignment, and Redis rider online status.
    Never invents weather or traffic causes.
    """
    current_time = _ensure_utc(now or datetime.now(timezone.utc))

    if order.status in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
        return {
            "delay_reason": DELAY_NO_DELAY,
            "explanation": f"Order is already {order.status.lower()}.",
            "elapsed_minutes": 0.0,
        }

    # Payment gate check
    if order.status == OrderStatus.PLACED.value and order.payment_status != PaymentStatus.PAID.value:
        elapsed = (current_time - _ensure_utc(order.placed_at)).total_seconds() / 60.0
        return {
            "delay_reason": DELAY_PAYMENT_PENDING,
            "explanation": f"Payment status is {order.payment_status}. Restaurant cannot accept until payment succeeds.",
            "elapsed_minutes": round(max(0.0, elapsed), 1),
        }

    # Paid & waiting for restaurant acceptance or preparation
    if order.status == OrderStatus.PLACED.value:
        elapsed = (current_time - _ensure_utc(order.placed_at)).total_seconds() / 60.0
        if elapsed > settings.prep_delay_threshold_minutes:
            return {
                "delay_reason": DELAY_RESTAURANT_PREP,
                "explanation": f"Order has been waiting for restaurant acceptance for {elapsed:.1f} minutes (threshold: {settings.prep_delay_threshold_minutes} min).",
                "elapsed_minutes": round(elapsed, 1),
            }
        return {
            "delay_reason": DELAY_NO_DELAY,
            "explanation": "Order is paid and awaiting restaurant confirmation within expected time.",
            "elapsed_minutes": round(max(0.0, elapsed), 1),
        }

    if order.status == OrderStatus.ACCEPTED.value:
        ref_time = _ensure_utc(order.accepted_at or order.placed_at)
        elapsed = (current_time - ref_time).total_seconds() / 60.0
        if elapsed > settings.prep_delay_threshold_minutes:
            return {
                "delay_reason": DELAY_RESTAURANT_PREP,
                "explanation": f"Restaurant preparation has taken {elapsed:.1f} minutes (threshold: {settings.prep_delay_threshold_minutes} min).",
                "elapsed_minutes": round(elapsed, 1),
            }
        return {
            "delay_reason": DELAY_NO_DELAY,
            "explanation": "Restaurant is preparing the order within the expected preparation window.",
            "elapsed_minutes": round(max(0.0, elapsed), 1),
        }

    # Ready for pickup
    if order.status == OrderStatus.READY.value:
        ref_time = _ensure_utc(order.ready_at or order.accepted_at or order.placed_at)
        elapsed = (current_time - ref_time).total_seconds() / 60.0

        if not order.assigned_rider_id:
            return {
                "delay_reason": DELAY_WAITING_FOR_RIDER,
                "explanation": f"Order is ready and waiting for a rider assignment ({elapsed:.1f} minutes since ready).",
                "elapsed_minutes": round(max(0.0, elapsed), 1),
            }

        rider_loc = get_rider_location(order.assigned_rider_id)
        if not rider_loc or not rider_loc.get("is_online"):
            return {
                "delay_reason": DELAY_RIDER_OFFLINE,
                "explanation": f"Assigned rider has not sent a location update within {settings.rider_offline_seconds} seconds.",
                "elapsed_minutes": round(max(0.0, elapsed), 1),
            }

        if elapsed > settings.pickup_delay_threshold_minutes:
            return {
                "delay_reason": DELAY_PICKUP,
                "explanation": f"Rider is assigned and online, but pickup has been pending for {elapsed:.1f} minutes (threshold: {settings.pickup_delay_threshold_minutes} min).",
                "elapsed_minutes": round(elapsed, 1),
            }
        return {
            "delay_reason": DELAY_NO_DELAY,
            "explanation": "Order is ready and the assigned rider is heading to the restaurant.",
            "elapsed_minutes": round(max(0.0, elapsed), 1),
        }

    # Picked up / in transit
    if order.status == OrderStatus.PICKED_UP.value:
        ref_time = _ensure_utc(order.picked_up_at or order.ready_at or order.placed_at)
        elapsed = (current_time - ref_time).total_seconds() / 60.0

        rider_loc = get_rider_location(order.assigned_rider_id) if order.assigned_rider_id else None
        if not rider_loc or not rider_loc.get("is_online"):
            return {
                "delay_reason": DELAY_RIDER_OFFLINE,
                "explanation": f"Order is picked up, but the rider has not sent a location ping within {settings.rider_offline_seconds} seconds.",
                "elapsed_minutes": round(max(0.0, elapsed), 1),
            }

        expected_threshold = (eta_minutes if eta_minutes is not None else 15.0) + settings.delivery_delay_buffer_minutes
        if elapsed > expected_threshold:
            return {
                "delay_reason": DELAY_DELIVERY,
                "explanation": f"Order has been in transit for {elapsed:.1f} minutes, exceeding the estimated delivery window.",
                "elapsed_minutes": round(elapsed, 1),
            }
        return {
            "delay_reason": DELAY_NO_DELAY,
            "explanation": "Order is on the way with the assigned rider within expected delivery time.",
            "elapsed_minutes": round(max(0.0, elapsed), 1),
        }

    return {
        "delay_reason": DELAY_UNKNOWN,
        "explanation": "Insufficient data to classify delay.",
        "elapsed_minutes": 0.0,
    }
