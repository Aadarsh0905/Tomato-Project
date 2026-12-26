from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

# Ensure test environment defaults before importing app
os.environ.setdefault("ENABLE_EVAL_ENDPOINTS", "true")
os.environ.setdefault("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
os.environ.setdefault("JWT_SECRET", "pytest-jwt-secret-key-at-least-32-bytes-long")
os.environ.setdefault("ENABLE_RATE_LIMITING", "false")

from app.config import settings  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.actors import User  # noqa: E402
from app.models.enums import UserRole  # noqa: E402
from app.redis_client import get_redis_client  # noqa: E402
from app.utils.security import create_access_token, hash_password  # noqa: E402


def sign_webhook_body(raw_body: bytes, timestamp: int | None = None, secret: str | None = None) -> tuple[str, int]:
    ts = timestamp if timestamp is not None else int(time.time())
    sec = secret if secret is not None else settings.payment_webhook_secret
    signed = f"{ts}.".encode("utf-8") + raw_body
    digest = hmac.new(sec.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}", ts


@pytest.fixture(scope="session", autouse=True)
def verify_services() -> None:
    """Ensure tests run against real PostgreSQL and Redis (never SQLite)."""
    assert "postgresql" in settings.database_url, "Tests require real PostgreSQL DATABASE_URL"
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    assert get_redis_client().ping() is True, "Tests require real Redis"


@pytest.fixture(autouse=True)
def clean_state() -> Generator[None, None, None]:
    """Truncate DB tables and flush Redis keys between tests for isolation."""
    yield
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE outbox_events, idempotency_records, payment_events, "
                "rider_assignments, rider_offers, order_status_history, order_items, "
                "orders, riders, restaurants, users CASCADE"
            )
        )
    r = get_redis_client()
    r.flushdb()


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client() -> Generator[TestClient, None, None]:
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def eval_actors(client: TestClient) -> dict:
    resp = client.post(
        "/api/eval/actors",
        json={
            "riders": 5,
            "restaurants": 2,
            "customers": 3,
            "near": {"lat": 22.5726, "lng": 88.3639},
            "rider_capacity": 2,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture()
def admin_token(db: Session) -> str:
    admin = User(
        id=str(uuid.uuid4()),
        email=f"admin_{uuid.uuid4().hex[:8]}@tomato.local",
        full_name="Test Admin",
        password_hash=hash_password("AdminPass123!"),
        role=UserRole.ADMIN.value,
        is_active=True,
    )
    db.add(admin)
    db.commit()
    return create_access_token(admin.id, admin.role)


def create_paid_order(
    client: TestClient,
    customer_token: str,
    restaurant_id: str,
    unit_price: float = 249.50,
    quantity: int = 2,
    delivery_lat: float = 22.5820,
    delivery_lng: float = 88.3720,
    idem_key: str | None = None,
) -> dict:
    key = idem_key or f"idem-{uuid.uuid4().hex}"
    resp = client.post(
        "/api/orders",
        json={
            "restaurant_id": restaurant_id,
            "items": [{"name": "Biryani", "quantity": quantity, "unit_price": unit_price}],
            "delivery_lat": delivery_lat,
            "delivery_lng": delivery_lng,
        },
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": key},
    )
    assert resp.status_code in (200, 201), resp.text
    order = resp.json()

    evt = {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": order["total"]},
    }
    raw = json.dumps(evt, separators=(",", ":")).encode("utf-8")
    sig, _ = sign_webhook_body(raw)
    wh = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert wh.status_code == 200, wh.text
    return order
