"""Mock payment provider script generating properly HMAC-signed webhook requests."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import time
import uuid

import httpx


def sign_payload(secret: str, timestamp: int, raw_body: bytes) -> str:
    signed = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def send_signed_webhook(
    base_url: str,
    order_id: str,
    amount: float,
    secret: str,
    event_type: str = "payment.succeeded",
    event_id: str | None = None,
    timestamp: int | None = None,
) -> httpx.Response:
    evt_id = event_id or f"evt_{uuid.uuid4().hex}"
    ts = timestamp if timestamp is not None else int(time.time())
    body = {
        "id": evt_id,
        "type": event_type,
        "data": {
            "order_id": order_id,
            "amount": round(float(amount), 2),
        },
    }
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    sig = sign_payload(secret, ts, raw)
    with httpx.Client(timeout=15.0) as client:
        return client.post(
            f"{base_url.rstrip('/')}/api/payments/webhook",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Signature": sig,
            },
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Send a signed payment webhook to Tomato Live")
    parser.add_argument("--base-url", default="http://localhost:8000", help="API base URL")
    parser.add_argument("--order-id", required=True, help="Order ID to mark paid")
    parser.add_argument("--amount", required=True, type=float, help="Exact order total amount")
    parser.add_argument(
        "--secret",
        default=os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"),
        help="Webhook HMAC secret",
    )
    parser.add_argument("--event-type", default="payment.succeeded", choices=["payment.succeeded", "payment.failed"])
    parser.add_argument("--event-id", default=None, help="Optional fixed event ID for replay testing")
    args = parser.parse_args()

    resp = send_signed_webhook(
        base_url=args.base_url,
        order_id=args.order_id,
        amount=args.amount,
        secret=args.secret,
        event_type=args.event_type,
        event_id=args.event_id,
    )
    print(f"HTTP {resp.status_code}: {resp.text}")


if __name__ == "__main__":
    main()
