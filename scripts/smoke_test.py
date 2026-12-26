"""End-to-end smoke test against a local or publicly deployed Tomato Live API."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import uuid

import httpx


def sign_webhook(secret: str, ts: int, raw: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test Tomato Live end-to-end flow")
    parser.add_argument("--base-url", default="http://localhost:8000", help="API base URL")
    parser.add_argument(
        "--webhook-secret",
        default=os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"),
    )
    parser.add_argument("--timeout", type=int, default=45, help="Max wait seconds for async dispatch")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(base_url=base, timeout=20.0) as client:
        print("[1/9] Checking /health and /ready ...")
        assert client.get("/health").status_code == 200, "Health check failed"
        ready = client.get("/ready")
        assert ready.status_code == 200, f"Readiness check failed: {ready.text}"
        print("      OK:", ready.json()["checks"])

        print("[2/9] Bootstrapping actors via POST /api/eval/actors ...")
        actors_resp = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 22.5726, "lng": 88.3639},
                "rider_capacity": 2,
            },
        )
        assert actors_resp.status_code == 200, f"Eval actors failed: {actors_resp.text}"
        actors = actors_resp.json()
        rider = actors["riders"][0]
        restaurant = actors["restaurants"][0]
        customer = actors["customers"][0]

        print("[3/9] Creating order with Idempotency-Key ...")
        idem_key = f"smoke-{uuid.uuid4().hex}"
        order_payload = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Chicken Biryani", "quantity": 2, "unit_price": 249.50}],
            "delivery_lat": 22.5820,
            "delivery_lng": 88.3720,
        }
        order_resp = client.post(
            "/api/orders",
            json=order_payload,
            headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": idem_key},
        )
        assert order_resp.status_code == 201, f"Order create failed: {order_resp.text}"
        order = order_resp.json()
        order_id = order["id"]
        total = order["total"]
        assert total == 499.0, f"Unexpected total: {total}"
        print(f"      Created order {order_id}, total={total}")

        print("[4/9] Verifying idempotent replay ...")
        replay = client.post(
            "/api/orders",
            json=order_payload,
            headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": idem_key},
        )
        assert replay.status_code == 200 and replay.json()["id"] == order_id

        print("[5/9] Verifying restaurant cannot accept before payment ...")
        premature = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {restaurant['token']}"},
        )
        assert premature.status_code == 409, f"Expected 409 before payment, got {premature.status_code}"

        print("[6/9] Sending signed payment webhook ...")
        evt = {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": total},
        }
        raw = json.dumps(evt, separators=(",", ":")).encode("utf-8")
        ts = int(time.time())
        wh_resp = client.post(
            "/api/payments/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Signature": sign_webhook(args.webhook_secret, ts, raw)},
        )
        assert wh_resp.status_code == 200 and wh_resp.json()["payment_status"] == "PAID", wh_resp.text

        print("[7/9] Accepting & marking order READY (triggers async dispatch) ...")
        assert (
            client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "ACCEPTED"},
                headers={"Authorization": f"Bearer {restaurant['token']}"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "READY"},
                headers={"Authorization": f"Bearer {restaurant['token']}"},
            ).status_code
            == 200
        )

        print("[8/9] Waiting for async offer and accepting ...")
        offer_found = None
        assigned_rider = None
        deadline = time.time() + args.timeout
        while time.time() < deadline and not offer_found:
            for r_actor in actors["riders"]:
                off_resp = client.get(
                    f"/api/riders/{r_actor['id']}/offers",
                    headers={"Authorization": f"Bearer {r_actor['token']}"},
                )
                if off_resp.status_code == 200:
                    for off in off_resp.json().get("offers", []):
                        if off["order_id"] == order_id:
                            offer_found = off
                            assigned_rider = r_actor
                            break
                if offer_found:
                    break
            if not offer_found:
                time.sleep(0.5)

        if not offer_found or not assigned_rider:
            print("FAIL: No dispatch offer received within timeout. Ensure Celery worker and beat are running.")
            sys.exit(1)

        acc = client.post(
            f"/api/riders/{assigned_rider['id']}/offers/{offer_found['offer_id']}/accept",
            headers={"Authorization": f"Bearer {assigned_rider['token']}"},
        )
        assert acc.status_code == 200, f"Accept failed: {acc.text}"
        print(f"      Rider {assigned_rider['id']} accepted offer {offer_found['offer_id']}")

        print("[9/9] Completing PICKED_UP -> DELIVERED & asking AI support ...")
        assert (
            client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "PICKED_UP"},
                headers={"Authorization": f"Bearer {assigned_rider['token']}"},
            ).status_code
            == 200
        )
        sup = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Where is my order?"},
            headers={"Authorization": f"Bearer {customer['token']}"},
        )
        assert sup.status_code == 200, sup.text
        print(f"      Support ({sup.json()['mode']}): {sup.json()['answer']}")

        assert (
            client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "DELIVERED"},
                headers={"Authorization": f"Bearer {assigned_rider['token']}"},
            ).status_code
            == 200
        )
        print("SUCCESS: Full end-to-end smoke test passed!")


if __name__ == "__main__":
    main()
