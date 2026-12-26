from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models.actors import Rider
from app.models.dispatch import RiderAssignment, RiderOffer
from app.models.enums import AssignmentStatus, OfferStatus
from app.services import dispatch_service, location_service
from tests.conftest import create_paid_order, sign_webhook_body


def test_concurrent_idempotent_order_creation(client: TestClient, eval_actors: dict) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    idem_key = f"concurrent-{uuid.uuid4().hex}"
    payload = {
        "restaurant_id": rest["id"],
        "items": [{"name": "Paneer", "quantity": 1, "unit_price": 299.0}],
        "delivery_lat": 22.58,
        "delivery_lng": 88.37,
    }

    def fire(_i: int):
        return client.post(
            "/api/orders",
            json=payload,
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key},
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(fire, range(8)))

    assert all(r.status_code in (200, 201) for r in results)
    order_ids = {r.json()["id"] for r in results}
    assert len(order_ids) == 1, "Concurrent idempotent requests must create exactly one order"


def test_concurrent_dispatch_creates_one_pending_offer(client: TestClient, eval_actors: dict, db: Session) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    order = create_paid_order(client, cust["token"], rest["id"])

    client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})

    def run_dispatch(_i: int):
        s = SessionLocal()
        try:
            return dispatch_service.dispatch_order(s, order["id"])
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(run_dispatch, range(6)))

    offered = [r for r in results if r["status"] == "offered"]
    assert len(offered) == 1

    pending_count = int(
        db.execute(
            select(func.count(RiderOffer.id)).where(
                RiderOffer.order_id == order["id"],
                RiderOffer.status == OfferStatus.PENDING.value,
            )
        ).scalar_one()
    )
    assert pending_count == 1


def test_multiple_orders_never_exceed_rider_capacity(client: TestClient, eval_actors: dict, db: Session) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    # Keep only ONE rider online with capacity=2
    target_rider = eval_actors["riders"][0]
    for r in eval_actors["riders"][1:]:
        db_r = db.get(Rider, r["id"])
        if db_r:
            db_r.is_available = False
    db.commit()
    location_service.update_rider_location(target_rider["id"], 22.5726, 88.3639)

    orders = [create_paid_order(client, cust["token"], rest["id"]) for _ in range(5)]
    for o in orders:
        client.post(f"/api/orders/{o['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
        client.post(f"/api/orders/{o['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})

    def run_one(oid: str):
        s = SessionLocal()
        try:
            return dispatch_service.dispatch_order(s, oid)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(run_one, [o["id"] for o in orders]))

    db.expire_all()
    r_state = db.get(Rider, target_rider["id"])
    assert r_state is not None
    assert r_state.active_assignments_count + r_state.reserved_offers_count <= r_state.capacity
    assert r_state.reserved_offers_count == 2


def test_concurrent_accept_vs_cancel(client: TestClient, eval_actors: dict, db: Session) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    rider = eval_actors["riders"][0]
    order = create_paid_order(client, cust["token"], rest["id"])

    client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})
    res = dispatch_service.dispatch_order(db, order["id"])
    assert res["status"] == "offered"
    offer_id = res["offer_id"]
    assigned_rider_id = res["rider_id"]
    rider_tok = next(r["token"] for r in eval_actors["riders"] if r["id"] == assigned_rider_id)

    def do_accept():
        return client.post(
            f"/api/riders/{assigned_rider_id}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider_tok}"},
        )

    def do_cancel():
        # Customer cannot cancel READY; use admin? Or test accept-vs-accept race; let's test accept vs admin-free cancel by creating second scenario
        return client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "CANCELLED"},
            headers={"Authorization": f"Bearer {cust['token']}"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_acc = pool.submit(do_accept)
        f_can = pool.submit(do_cancel)
        acc_r = f_acc.result()
        can_r = f_can.result()

    # Accept succeeds; customer cannot cancel READY order (policy check)
    assert acc_r.status_code == 200
    assert can_r.status_code == 409

    active_assignments = int(
        db.execute(
            select(func.count(RiderAssignment.id)).where(
                RiderAssignment.order_id == order["id"],
                RiderAssignment.status == AssignmentStatus.ACTIVE.value,
            )
        ).scalar_one()
    )
    assert active_assignments == 1


def test_concurrent_admin_cancel_vs_accept(client: TestClient, eval_actors: dict, admin_token: str, db: Session) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    order = create_paid_order(client, cust["token"], rest["id"])

    client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})
    res = dispatch_service.dispatch_order(db, order["id"])
    assert res["status"] == "offered"
    offer_id = res["offer_id"]
    assigned_rider_id = res["rider_id"]
    rider_tok = next(r["token"] for r in eval_actors["riders"] if r["id"] == assigned_rider_id)

    def do_accept():
        return client.post(
            f"/api/riders/{assigned_rider_id}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider_tok}"},
        )

    def do_admin_cancel():
        return client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": "CANCELLED", "reason": "Admin cancellation race test"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_acc = pool.submit(do_accept)
        f_can = pool.submit(do_admin_cancel)
        acc_r = f_acc.result()
        can_r = f_can.result()

    # Valid serialized outcomes:
    # 1) Accept won first -> accept 200, admin cancel 200 (releases assignment cleanly!)
    # 2) Cancel won first -> cancel 200, accept 409 (order no longer READY)
    assert can_r.status_code == 200
    assert acc_r.status_code in (200, 409)

    db.expire_all()
    rider_obj = db.get(Rider, assigned_rider_id)
    assert rider_obj is not None
    assert rider_obj.active_assignments_count == 0
    assert rider_obj.reserved_offers_count == 0


def test_concurrent_accept_vs_expiry(client: TestClient, eval_actors: dict, db: Session) -> None:
    from datetime import timedelta

    from app.database import db_utc_now

    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    order = create_paid_order(client, cust["token"], rest["id"])

    client.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers={"Authorization": f"Bearer {rest['token']}"})
    client.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers={"Authorization": f"Bearer {rest['token']}"})
    res = dispatch_service.dispatch_order(db, order["id"])
    assert res["status"] == "offered"
    offer_id = res["offer_id"]
    assigned_rider_id = res["rider_id"]
    rider_tok = next(r["token"] for r in eval_actors["riders"] if r["id"] == assigned_rider_id)

    # Mark offer overdue right before racing accept() and expire_overdue_offers()
    offer = db.get(RiderOffer, offer_id)
    assert offer is not None
    offer.expires_at = db_utc_now(db) - timedelta(seconds=1)
    db.commit()

    def do_accept():
        return client.post(
            f"/api/riders/{assigned_rider_id}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider_tok}"},
        )

    def do_expire():
        s = SessionLocal()
        try:
            return dispatch_service.expire_overdue_offers(s)
        finally:
            s.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_acc = pool.submit(do_accept)
        f_exp = pool.submit(do_expire)
        acc_r = f_acc.result()
        _exp_count = f_exp.result()

    # Overdue offer can NEVER be accepted!
    assert acc_r.status_code == 410

    db.expire_all()
    offer_after = db.get(RiderOffer, offer_id)
    rider_after = db.get(Rider, assigned_rider_id)
    assert offer_after is not None and offer_after.status == OfferStatus.EXPIRED.value
    assert rider_after is not None and rider_after.active_assignments_count == 0
    assert rider_after.reserved_offers_count == 0


def test_concurrent_payment_webhook_delivery(client: TestClient, eval_actors: dict) -> None:
    cust = eval_actors["customers"][0]
    rest = eval_actors["restaurants"][0]
    resp = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest["id"],
            "items": [{"name": "Roll", "quantity": 1, "unit_price": 150.0}],
            "delivery_lat": 22.58,
            "delivery_lng": 88.37,
        },
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"whconc-{uuid.uuid4().hex}"},
    )
    order = resp.json()
    evt = {"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": 150.0}}
    raw = json.dumps(evt, separators=(",", ":")).encode("utf-8")
    sig, _ = sign_webhook_body(raw)

    def send_wh(_i: int):
        return client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Signature": sig},
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(send_wh, range(6)))

    assert all(r.status_code == 200 for r in results)
    non_replays = [r for r in results if r.json()["idempotent_replay"] is False]
    assert len(non_replays) == 1
