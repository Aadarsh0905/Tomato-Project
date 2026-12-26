from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.redis_client import RIDER_LAST_SEEN_KEY, get_redis_client
from app.services import dispatch_service, location_service
from tests.conftest import create_paid_order


def test_nearest_rider_and_offline_exclusion(client: TestClient, db: Session, eval_actors: dict) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    riders = eval_actors["riders"]

    # Place rider[0] very close, rider[1] slightly further, make rider[0] offline (ping 65s ago)
    order = create_paid_order(client, cust["token"], rest["id"])
    rest_details = client.get(f"/api/orders/{order['id']}", headers={"Authorization": f"Bearer {cust['token']}"}).json()
    plat, plng = rest_details["pickup_lat"], rest_details["pickup_lng"]

    # Seed locations relative to restaurant pickup
    location_service.update_rider_location(riders[0]["id"], plat + 0.0002, plng + 0.0002)
    location_service.update_rider_location(riders[1]["id"], plat + 0.0010, plng + 0.0010)
    # Mark riders[2..4] far away so riders[1] is clearly nearest online
    for r in riders[2:]:
        location_service.update_rider_location(r["id"], plat + 0.03, plng + 0.03)

    # Backdate rider[0]'s last_seen to 70 seconds ago -> offline!
    get_redis_client().zadd(RIDER_LAST_SEEN_KEY, {riders[0]["id"]: time.time() - 70})

    # Transition ACCEPTED -> READY
    assert (
        client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "READY"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        ).status_code
        == 200
    )

    # Dispatch via service (simulating Celery worker)
    res = dispatch_service.dispatch_order(db, order["id"])
    assert res["status"] == "offered"
    assert res["rider_id"] == riders[1]["id"], "Offline closest rider must be excluded"

    # Exact offer envelope check
    off_resp = client.get(
        f"/api/riders/{riders[1]['id']}/offers",
        headers={"Authorization": f"Bearer {riders[1]['token']}"},
    )
    assert off_resp.status_code == 200
    offers = off_resp.json()["offers"]
    assert len(offers) == 1
    assert offers[0]["order_id"] == order["id"]
    offer_id = offers[0]["offer_id"]

    # Another rider cannot accept this offer
    steal = client.post(
        f"/api/riders/{riders[2]['id']}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {riders[2]['token']}"},
    )
    assert steal.status_code == 403

    # Correct rider accepts -> idempotent replay also returns 200
    acc1 = client.post(
        f"/api/riders/{riders[1]['id']}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {riders[1]['token']}"},
    )
    assert acc1.status_code == 200
    acc2 = client.post(
        f"/api/riders/{riders[1]['id']}/offers/{offer_id}/accept",
        headers={"Authorization": f"Bearer {riders[1]['token']}"},
    )
    assert acc2.status_code == 200
    assert acc2.json()["idempotent_replay"] is True

    # Non-assigned rider cannot pick up
    bad_pu = client.post(
        f"/api/orders/{order['id']}/status",
        json={"status": "PICKED_UP"},
        headers={"Authorization": f"Bearer {riders[2]['token']}"},
    )
    assert bad_pu.status_code == 403

    # Assigned rider completes PICKED_UP -> DELIVERED
    assert (
        client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "PICKED_UP"},
            headers={"Authorization": f"Bearer {riders[1]['token']}"},
        ).status_code
        == 200
    )
    delivered = client.post(
        f"/api/orders/{order['id']}/status",
        json={"status": "DELIVERED"},
        headers={"Authorization": f"Bearer {riders[1]['token']}"},
    )
    assert delivered.status_code == 200
    assert delivered.json()["status"] == "DELIVERED"
    assert delivered.json()["eta_minutes"] == 0.0


def test_offer_expiry_and_reassignment(client: TestClient, db: Session, eval_actors: dict) -> None:
    from datetime import timedelta

    from app.database import db_utc_now
    from app.models.dispatch import RiderOffer

    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    riders = eval_actors["riders"]

    order = create_paid_order(client, cust["token"], rest["id"])
    rest_details = client.get(f"/api/orders/{order['id']}", headers={"Authorization": f"Bearer {cust['token']}"}).json()
    plat, plng = rest_details["pickup_lat"], rest_details["pickup_lng"]

    location_service.update_rider_location(riders[0]["id"], plat + 0.0001, plng + 0.0001)
    location_service.update_rider_location(riders[1]["id"], plat + 0.0010, plng + 0.0010)
    for r in riders[2:]:
        location_service.update_rider_location(r["id"], plat + 0.05, plng + 0.05)

    client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})

    first = dispatch_service.dispatch_order(db, order["id"])
    assert first["rider_id"] == riders[0]["id"]
    first_offer_id = first["offer_id"]

    # Force offer expiry timestamp into the past
    offer = db.get(RiderOffer, first_offer_id)
    assert offer is not None
    offer.expires_at = db_utc_now(db) - timedelta(seconds=5)
    db.commit()

    # Late acceptance must fail with 410 Gone
    late = client.post(
        f"/api/riders/{riders[0]['id']}/offers/{first_offer_id}/accept",
        headers={"Authorization": f"Bearer {riders[0]['token']}"},
    )
    assert late.status_code == 410

    # Re-dispatch must skip expired rider[0] and offer to rider[1]
    second = dispatch_service.dispatch_order(db, order["id"])
    assert second["status"] == "offered"
    assert second["rider_id"] == riders[1]["id"]


async def test_sse_tracking_initial_snapshot_and_auth(client: TestClient, eval_actors: dict) -> None:
    import asyncio

    from app.services import tracking_service

    cust_a = eval_actors["customers"][0]
    cust_b = eval_actors["customers"][1]
    rest = eval_actors["restaurants"][0]

    order = create_paid_order(client, cust_a["token"], rest["id"])

    # Unauthorized SSE rejected at HTTP layer
    unauth = client.get(f"/api/orders/{order['id']}/track", headers={"Authorization": f"Bearer {cust_b['token']}"})
    assert unauth.status_code == 403

    # Verify streaming generator sends immediate snapshot, receives live Pub/Sub event, and cleans up
    class _FakeRequest:
        def __init__(self) -> None:
            self.calls = 0

        async def is_disconnected(self) -> bool:
            self.calls += 1
            return self.calls > 3

    fake_req = _FakeRequest()
    initial_snapshot = tracking_service.build_tracking_payload(
        order_id=order["id"],
        status="PLACED",
        event_type="snapshot",
    )
    gen = tracking_service.stream_order_tracking(order["id"], initial_snapshot, fake_req)

    # First yielded chunk must be immediate initial snapshot
    first_chunk = await asyncio.wait_for(anext(gen), timeout=5.0)
    assert first_chunk.startswith("event: tracking\ndata: ")
    data_line = first_chunk.splitlines()[1]
    snapshot = json.loads(data_line[len("data: ") :])
    assert snapshot["order_id"] == order["id"]
    assert snapshot["status"] == "PLACED"

    # Publish live event over Redis Pub/Sub after short subscribe delay & confirm delivery
    async def publish_soon() -> None:
        await asyncio.sleep(0.15)
        tracking_service.publish_tracking_event(
            tracking_service.build_tracking_payload(
                order_id=order["id"],
                status="ACCEPTED",
                event_type="status_changed",
            )
        )

    pub_task = asyncio.create_task(publish_soon())
    second_chunk = await asyncio.wait_for(anext(gen), timeout=5.0)
    await pub_task
    assert second_chunk.startswith("event: tracking\ndata: ")
    live_evt = json.loads(second_chunk.splitlines()[1][len("data: ") :])
    assert live_evt["order_id"] == order["id"]
    assert live_evt["status"] == "ACCEPTED"

    await gen.aclose()
