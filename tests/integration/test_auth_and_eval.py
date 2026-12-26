from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import jwt
from fastapi.testclient import TestClient

from app.config import settings


def test_register_login_and_admin_blocked(client: TestClient) -> None:
    # Public registration must reject ADMIN
    bad_role = client.post(
        "/api/auth/register",
        json={
            "email": "hacker@example.com",
            "password": "Password123!",
            "full_name": "Evil Admin",
            "role": "ADMIN",
        },
    )
    assert bad_role.status_code == 422

    # Valid customer registration
    reg = client.post(
        "/api/auth/register",
        json={
            "email": "alice@example.com",
            "password": "Password123!",
            "full_name": "Alice",
            "role": "CUSTOMER",
        },
    )
    assert reg.status_code == 201
    token_data = reg.json()
    assert token_data["role"] == "CUSTOMER"
    assert token_data["access_token"]

    # Login
    login = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "Password123!"},
    )
    assert login.status_code == 200
    assert login.json()["user_id"] == token_data["user_id"]


def test_invalid_and_expired_jwt_rejected(client: TestClient, eval_actors: dict) -> None:
    rider = eval_actors["riders"][0]

    # Missing token
    r_missing = client.post(f"/api/riders/{rider['id']}/location", json={"lat": 22.57, "lng": 88.36})
    assert r_missing.status_code == 401
    assert r_missing.json()["error"]["code"] == "MISSING_TOKEN"

    # Malformed/invalid token
    r_bad = client.post(
        f"/api/riders/{rider['id']}/location",
        json={"lat": 22.57, "lng": 88.36},
        headers={"Authorization": "Bearer not-a-valid-jwt"},
    )
    assert r_bad.status_code == 401

    # Expired token
    expired_payload = {
        "sub": str(uuid.uuid4()),
        "role": "RIDER",
        "rider_id": rider["id"],
        "exp": int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp()),
    }
    expired_tok = jwt.encode(expired_payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    r_exp = client.post(
        f"/api/riders/{rider['id']}/location",
        json={"lat": 22.57, "lng": 88.36},
        headers={"Authorization": f"Bearer {expired_tok}"},
    )
    assert r_exp.status_code == 401
    assert r_exp.json()["error"]["code"] == "TOKEN_EXPIRED"


def test_role_and_ownership_authorization(client: TestClient, eval_actors: dict) -> None:
    rider_a = eval_actors["riders"][0]
    rider_b = eval_actors["riders"][1]
    cust_a = eval_actors["customers"][0]
    cust_b = eval_actors["customers"][1]
    rest_a = eval_actors["restaurants"][0]

    # Rider B cannot update Rider A's location
    r_cross = client.post(
        f"/api/riders/{rider_a['id']}/location",
        json={"lat": 22.57, "lng": 88.36},
        headers={"Authorization": f"Bearer {rider_b['token']}"},
    )
    assert r_cross.status_code == 403

    # Rider B cannot view Rider A's offers
    r_offers = client.get(
        f"/api/riders/{rider_a['id']}/offers",
        headers={"Authorization": f"Bearer {rider_b['token']}"},
    )
    assert r_offers.status_code == 403

    # Customer A creates order; Customer B cannot read it
    order_resp = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest_a["id"],
            "items": [{"name": "Pasta", "quantity": 1, "unit_price": 250.0}],
            "delivery_lat": 22.58,
            "delivery_lng": 88.37,
        },
        headers={"Authorization": f"Bearer {cust_a['token']}", "Idempotency-Key": "auth-test-1"},
    )
    assert order_resp.status_code == 201
    order_id = order_resp.json()["id"]

    cust_b_read = client.get(
        f"/api/orders/{order_id}",
        headers={"Authorization": f"Bearer {cust_b['token']}"},
    )
    assert cust_b_read.status_code == 403

    # Customer cannot access admin metrics
    metrics_resp = client.get(
        "/api/admin/metrics",
        headers={"Authorization": f"Bearer {cust_a['token']}"},
    )
    assert metrics_resp.status_code == 403


def test_eval_endpoint_disabled_returns_404(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "enable_eval_endpoints", False)
    resp = client.post(
        "/api/eval/actors",
        json={"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 22.57, "lng": 88.36}, "rider_capacity": 2},
    )
    assert resp.status_code == 404
