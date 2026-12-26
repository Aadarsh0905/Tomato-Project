from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models.orders import Order
from app.services.delay_classifier import (
    DELAY_DELIVERY,
    DELAY_NO_DELAY,
    DELAY_PAYMENT_PENDING,
    DELAY_RESTAURANT_PREP,
    DELAY_RIDER_OFFLINE,
    DELAY_WAITING_FOR_RIDER,
    classify_delay,
)
from app.services.eta_service import calculate_eta_minutes, compute_detour_km
from app.utils.geo import (
    compute_webhook_signature,
    from_paise,
    haversine_km,
    parse_signature_header,
    to_paise,
    validate_coordinates,
)


def test_haversine_and_eta() -> None:
    d = haversine_km(22.5726, 88.3639, 22.5826, 88.3739)
    assert 1.0 < d < 2.0

    assert calculate_eta_minutes("DELIVERED", 22.57, 88.36, 22.58, 88.37, 22.57, 88.36) == 0.0
    assert calculate_eta_minutes("CANCELLED", 22.57, 88.36, 22.58, 88.37, 22.57, 88.36) is None
    assert calculate_eta_minutes("READY", 22.57, 88.36, 22.58, 88.37, None, None) is None

    eta_before_pickup = calculate_eta_minutes("READY", 22.5726, 88.3639, 22.5826, 88.3739, 22.5700, 88.3600)
    eta_after_pickup = calculate_eta_minutes("PICKED_UP", 22.5726, 88.3639, 22.5826, 88.3739, 22.5726, 88.3639)
    assert eta_before_pickup is not None and eta_after_pickup is not None
    assert eta_before_pickup > eta_after_pickup


def test_detour_calculation() -> None:
    pickup_dist, detour = compute_detour_km(
        rider_lat=22.5726,
        rider_lng=88.3639,
        existing_pickup=(22.5730, 88.3640),
        existing_dropoff=(22.5830, 88.3740),
        new_pickup=(22.5735, 88.3645),
        new_dropoff=(22.5840, 88.3750),
    )
    assert pickup_dist < 0.2
    assert detour >= 0.0


def test_money_and_coordinates_helpers() -> None:
    assert to_paise(499.00) == 49900
    assert to_paise("249.555") == 24956
    assert from_paise(49900) == 499.0
    assert validate_coordinates(22.5726, 88.3639) is True
    assert validate_coordinates(91.0, 88.3639) is False
    assert validate_coordinates(22.5726, 181.0) is False
    assert validate_coordinates(float("nan"), 88.3639) is False


def test_signature_parsing_and_hmac() -> None:
    raw = b'{"id":"evt_1","type":"payment.succeeded"}'
    sig = compute_webhook_signature("whsec_test", 1700000000, raw)
    parsed = parse_signature_header(f"t=1700000000,v1={sig}")
    assert parsed == (1700000000, sig)
    assert parse_signature_header("malformed") is None
    assert parse_signature_header("t=abc,v1=" + sig) is None


def test_delay_classifier_deterministic() -> None:
    now = datetime.now(timezone.utc)

    o_unpaid = Order(
        id="o1",
        customer_id="c1",
        restaurant_id="r1",
        status="PLACED",
        payment_status="PENDING",
        placed_at=now - timedelta(minutes=3),
    )
    assert classify_delay(o_unpaid, now=now)["delay_reason"] == DELAY_PAYMENT_PENDING

    o_prep = Order(
        id="o2",
        customer_id="c1",
        restaurant_id="r1",
        status="ACCEPTED",
        payment_status="PAID",
        placed_at=now - timedelta(minutes=25),
        accepted_at=now - timedelta(minutes=20),
    )
    assert classify_delay(o_prep, now=now)["delay_reason"] == DELAY_RESTAURANT_PREP

    o_wait = Order(
        id="o3",
        customer_id="c1",
        restaurant_id="r1",
        status="READY",
        payment_status="PAID",
        placed_at=now - timedelta(minutes=15),
        ready_at=now - timedelta(minutes=6),
        assigned_rider_id=None,
    )
    assert classify_delay(o_wait, now=now)["delay_reason"] == DELAY_WAITING_FOR_RIDER

    o_offline = Order(
        id="o4",
        customer_id="c1",
        restaurant_id="r1",
        status="READY",
        payment_status="PAID",
        placed_at=now - timedelta(minutes=15),
        ready_at=now - timedelta(minutes=6),
        assigned_rider_id="nonexistent-rider",
    )
    assert classify_delay(o_offline, now=now)["delay_reason"] == DELAY_RIDER_OFFLINE

    o_done = Order(
        id="o5",
        customer_id="c1",
        restaurant_id="r1",
        status="DELIVERED",
        payment_status="PAID",
        placed_at=now - timedelta(minutes=30),
        delivered_at=now - timedelta(minutes=1),
    )
    assert classify_delay(o_done, now=now)["delay_reason"] == DELAY_NO_DELAY

    o_transit = Order(
        id="o6",
        customer_id="c1",
        restaurant_id="r1",
        status="PICKED_UP",
        payment_status="PAID",
        placed_at=now - timedelta(minutes=45),
        picked_up_at=now - timedelta(minutes=30),
        assigned_rider_id="nonexistent-rider",
    )
    # Without online rider ping, reports RIDER_OFFLINE rather than inventing traffic
    assert classify_delay(o_transit, eta_minutes=10.0, now=now)["delay_reason"] == DELAY_RIDER_OFFLINE
    assert DELAY_DELIVERY == "DELIVERY_DELAY"
