from __future__ import annotations

import hmac
import json
import time
from typing import Optional

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import db_utc_now
from app.exceptions import AppError, AuthenticationError, ConflictError, NotFoundError
from app.logging_config import get_logger
from app.models.enums import PaymentEventStatus, PaymentStatus
from app.models.events import PaymentEvent
from app.redis_client import METRICS_PAYMENT_FAILURES_KEY, get_redis_client
from app.repositories import order_repo
from app.schemas.common import PaymentWebhookPayload, PaymentWebhookResponse
from app.services.tracking_service import build_tracking_payload, publish_tracking_event
from app.utils.geo import compute_webhook_signature, parse_signature_header, raw_bytes_sha256, to_paise

logger = get_logger(__name__)


def _record_payment_failure() -> None:
    try:
        get_redis_client().incr(METRICS_PAYMENT_FAILURES_KEY, 1)
    except Exception:
        pass


def verify_webhook_signature(raw_body: bytes, signature_header: Optional[str]) -> int:
    """
    Verify X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256> over '<t>.<raw_body>'.
    Returns the validated unix timestamp integer.
    """
    secret = settings.payment_webhook_secret
    if not secret:
        logger.error("PAYMENT_WEBHOOK_SECRET is not configured")
        raise AppError(
            code="WEBHOOK_NOT_CONFIGURED",
            message="Payment webhook secret is not configured",
            status_code=500,
        )

    if not signature_header:
        _record_payment_failure()
        raise AuthenticationError(code="MISSING_SIGNATURE", message="Missing X-Signature header")

    parsed = parse_signature_header(signature_header)
    if parsed is None:
        _record_payment_failure()
        raise AuthenticationError(code="INVALID_SIGNATURE_FORMAT", message="Malformed X-Signature header")

    sig_ts, provided_hex = parsed
    now_ts = int(time.time())
    tolerance = settings.webhook_timestamp_tolerance_seconds

    if abs(now_ts - sig_ts) > tolerance:
        _record_payment_failure()
        raise AuthenticationError(
            code="SIGNATURE_TIMESTAMP_OUT_OF_RANGE",
            message="Webhook signature timestamp is outside allowed tolerance",
            details={"tolerance_seconds": tolerance},
        )

    expected_hex = compute_webhook_signature(secret, sig_ts, raw_body)
    if not hmac.compare_digest(expected_hex, provided_hex):
        _record_payment_failure()
        raise AuthenticationError(code="INVALID_SIGNATURE", message="Webhook signature verification failed")

    return sig_ts


def process_payment_webhook(
    db: Session,
    raw_body: bytes,
    signature_header: Optional[str],
) -> PaymentWebhookResponse:
    """
    Verify signature over exact raw HTTP bytes, validate payload, enforce replay/duplicate
    protection, verify exact amount against order total, and transition payment_status to PAID
    without automatically accepting the order.
    """
    sig_ts = verify_webhook_signature(raw_body, signature_header)

    # Parse JSON only AFTER HMAC verification succeeds
    try:
        raw_dict = json.loads(raw_body.decode("utf-8"))
        payload = PaymentWebhookPayload.model_validate(raw_dict)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        _record_payment_failure()
        raise AppError(code="INVALID_JSON", message="Webhook body is not valid JSON", status_code=400) from exc
    except ValidationError as exc:
        _record_payment_failure()
        raise AppError(
            code="INVALID_WEBHOOK_PAYLOAD",
            message="Webhook payload failed schema validation",
            status_code=422,
            details={"errors": [{"field": ".".join(str(p) for p in e["loc"]), "message": e["msg"]} for e in exc.errors()]},
        ) from exc

    payload_hash = raw_bytes_sha256(raw_body)
    amount_paise = to_paise(payload.data.amount)

    # Check if event_id already exists before locking order (fast path)
    existing = order_repo.get_payment_event_by_event_id(db, payload.id)
    if existing is not None:
        if existing.payload_hash != payload_hash:
            _record_payment_failure()
            raise ConflictError(
                code="EVENT_ID_CONFLICT",
                message="Event ID was already used with a different payload",
                details={"event_id": payload.id},
            )
        order = order_repo.get_order_by_id(db, existing.order_id)
        return PaymentWebhookResponse(
            received=True,
            event_id=existing.event_id,
            order_id=existing.order_id,
            payment_status=order.payment_status if order else PaymentStatus.PAID.value,
            idempotent_replay=True,
        )

    # Lock order row inside transaction
    order = order_repo.get_order_for_update(db, payload.data.order_id)
    if order is None:
        _record_payment_failure()
        raise NotFoundError(code="ORDER_NOT_FOUND", message=f"Order '{payload.data.order_id}' not found")

    # Verify exact amount for payment events
    if payload.type in ("payment.succeeded", "payment.failed"):
        if amount_paise != order.total_paise:
            _record_payment_failure()
            raise AppError(
                code="PAYMENT_AMOUNT_MISMATCH",
                message="Payment amount does not match order total",
                status_code=400,
                details={
                    "expected_paise": order.total_paise,
                    "received_paise": amount_paise,
                },
            )

    now = db_utc_now(db)
    event_status = PaymentEventStatus.PROCESSED.value
    should_publish = False

    if payload.type == "payment.succeeded":
        if order.payment_status == PaymentStatus.PENDING.value or order.payment_status == PaymentStatus.FAILED.value:
            order.payment_status = PaymentStatus.PAID.value
            order.paid_at = now
            should_publish = True
        elif order.payment_status == PaymentStatus.PAID.value:
            # Already paid via another event; record event idempotently without re-updating paid_at
            event_status = PaymentEventStatus.IGNORED.value
        else:
            event_status = PaymentEventStatus.IGNORED.value
    elif payload.type == "payment.failed":
        if order.payment_status == PaymentStatus.PENDING.value:
            order.payment_status = PaymentStatus.FAILED.value
            should_publish = True
        else:
            event_status = PaymentEventStatus.IGNORED.value
    else:
        event_status = PaymentEventStatus.IGNORED.value

    payment_event = PaymentEvent(
        event_id=payload.id,
        order_id=order.id,
        event_type=payload.type,
        amount_paise=amount_paise,
        currency=payload.data.currency,
        payload_hash=payload_hash,
        signature_timestamp=sig_ts,
        status=event_status,
        raw_payload=raw_dict,
        processed_at=now,
    )
    db.add(payment_event)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing_after = order_repo.get_payment_event_by_event_id(db, payload.id)
        if existing_after is not None:
            if existing_after.payload_hash != payload_hash:
                _record_payment_failure()
                raise ConflictError(
                    code="EVENT_ID_CONFLICT",
                    message="Event ID was already used with a different payload",
                    details={"event_id": payload.id},
                )
            refreshed_order = order_repo.get_order_by_id(db, existing_after.order_id)
            return PaymentWebhookResponse(
                received=True,
                event_id=existing_after.event_id,
                order_id=existing_after.order_id,
                payment_status=refreshed_order.payment_status if refreshed_order else PaymentStatus.PAID.value,
                idempotent_replay=True,
            )
        raise

    if should_publish:
        publish_tracking_event(
            build_tracking_payload(
                order_id=order.id,
                status=order.status,
                rider_id=order.assigned_rider_id,
                event_type=payload.type,
            )
        )

    return PaymentWebhookResponse(
        received=True,
        event_id=payload.id,
        order_id=order.id,
        payment_status=order.payment_status,
        idempotent_replay=False,
    )
