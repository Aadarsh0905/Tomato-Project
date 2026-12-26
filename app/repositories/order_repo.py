from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.dispatch import RiderAssignment, RiderOffer
from app.models.enums import AssignmentStatus, OfferStatus, OrderStatus, OutboxStatus
from app.models.events import IdempotencyRecord, OutboxEvent, PaymentEvent
from app.models.orders import Order


def get_order_by_id(db: Session, order_id: str) -> Optional[Order]:
    return db.execute(select(Order).where(Order.id == order_id)).scalar_one_or_none()


def get_order_for_update(db: Session, order_id: str) -> Optional[Order]:
    return db.execute(select(Order).where(Order.id == order_id).with_for_update()).scalar_one_or_none()


def get_idempotency_record(
    db: Session,
    customer_id: str,
    idempotency_key: str,
    endpoint: str = "POST /api/orders",
) -> Optional[IdempotencyRecord]:
    return db.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.customer_id == customer_id,
            IdempotencyRecord.idempotency_key == idempotency_key,
            IdempotencyRecord.endpoint == endpoint,
        )
    ).scalar_one_or_none()


def get_payment_event_by_event_id(db: Session, event_id: str) -> Optional[PaymentEvent]:
    return db.execute(select(PaymentEvent).where(PaymentEvent.event_id == event_id)).scalar_one_or_none()


def get_offer_by_id(db: Session, offer_id: str) -> Optional[RiderOffer]:
    return db.execute(select(RiderOffer).where(RiderOffer.id == offer_id)).scalar_one_or_none()


def get_offer_for_update(db: Session, offer_id: str) -> Optional[RiderOffer]:
    return db.execute(select(RiderOffer).where(RiderOffer.id == offer_id).with_for_update()).scalar_one_or_none()


def get_pending_offer_for_order(db: Session, order_id: str) -> Optional[RiderOffer]:
    return db.execute(
        select(RiderOffer).where(
            RiderOffer.order_id == order_id,
            RiderOffer.status == OfferStatus.PENDING.value,
        )
    ).scalar_one_or_none()


def get_pending_offers_for_order_for_update(db: Session, order_id: str) -> list[RiderOffer]:
    return list(
        db.execute(
            select(RiderOffer)
            .where(RiderOffer.order_id == order_id, RiderOffer.status == OfferStatus.PENDING.value)
            .order_by(RiderOffer.id.asc())
            .with_for_update()
        )
        .scalars()
        .all()
    )


def get_active_pending_offers_for_rider(db: Session, rider_id: str, now: datetime) -> list[RiderOffer]:
    return list(
        db.execute(
            select(RiderOffer)
            .where(
                RiderOffer.rider_id == rider_id,
                RiderOffer.status == OfferStatus.PENDING.value,
                RiderOffer.expires_at > now,
            )
            .order_by(RiderOffer.created_at.asc())
        )
        .scalars()
        .all()
    )


def get_excluded_rider_ids_for_cycle(db: Session, order_id: str, dispatch_cycle: int) -> set[str]:
    rows = db.execute(
        select(RiderOffer.rider_id).where(
            RiderOffer.order_id == order_id,
            RiderOffer.dispatch_cycle == dispatch_cycle,
            RiderOffer.status.in_(
                [
                    OfferStatus.PENDING.value,
                    OfferStatus.EXPIRED.value,
                    OfferStatus.REJECTED.value,
                ]
            ),
        )
    ).scalars().all()
    return set(rows)


def get_active_assignment_for_order(db: Session, order_id: str) -> Optional[RiderAssignment]:
    return db.execute(
        select(RiderAssignment).where(
            RiderAssignment.order_id == order_id,
            RiderAssignment.status == AssignmentStatus.ACTIVE.value,
        )
    ).scalar_one_or_none()


def get_active_assignment_for_order_for_update(db: Session, order_id: str) -> Optional[RiderAssignment]:
    return db.execute(
        select(RiderAssignment)
        .where(
            RiderAssignment.order_id == order_id,
            RiderAssignment.status == AssignmentStatus.ACTIVE.value,
        )
        .with_for_update()
    ).scalar_one_or_none()


def get_active_orders_for_rider(db: Session, rider_id: str) -> list[Order]:
    return list(
        db.execute(
            select(Order)
            .join(RiderAssignment, RiderAssignment.order_id == Order.id)
            .where(
                RiderAssignment.rider_id == rider_id,
                RiderAssignment.status == AssignmentStatus.ACTIVE.value,
            )
        )
        .scalars()
        .all()
    )


def get_expired_pending_offer_refs(db: Session, now: datetime, limit: int = 100) -> list[tuple[str, str]]:
    """Return (offer_id, order_id) pairs for expired PENDING offers."""
    rows = db.execute(
        select(RiderOffer.id, RiderOffer.order_id)
        .where(
            RiderOffer.status == OfferStatus.PENDING.value,
            RiderOffer.expires_at <= now,
        )
        .order_by(RiderOffer.expires_at.asc())
        .limit(limit)
    ).all()
    return [(r[0], r[1]) for r in rows]


def get_ready_unassigned_order_ids(db: Session, now: datetime, limit: int = 100) -> list[str]:
    """Return READY orders with no active assignment, no pending offer, and ready for retry."""
    active_assignment_subq = (
        select(RiderAssignment.order_id)
        .where(RiderAssignment.status == AssignmentStatus.ACTIVE.value)
        .subquery()
    )
    pending_offer_subq = (
        select(RiderOffer.order_id)
        .where(
            RiderOffer.status == OfferStatus.PENDING.value,
            RiderOffer.expires_at > now,
        )
        .subquery()
    )
    rows = db.execute(
        select(Order.id)
        .where(
            Order.status == OrderStatus.READY.value,
            Order.assigned_rider_id.is_(None),
            Order.id.notin_(select(active_assignment_subq.c.order_id)),
            Order.id.notin_(select(pending_offer_subq.c.order_id)),
            or_(Order.next_dispatch_at.is_(None), Order.next_dispatch_at <= now),
        )
        .order_by(Order.ready_at.asc().nulls_last(), Order.created_at.asc())
        .limit(limit)
    ).scalars().all()
    return list(rows)


def claim_pending_outbox_events(db: Session, now: datetime, limit: int = 50) -> list[OutboxEvent]:
    """Claim pending outbox events with SKIP LOCKED for safe concurrent relays."""
    return list(
        db.execute(
            select(OutboxEvent)
            .where(
                OutboxEvent.status == OutboxStatus.PENDING.value,
                OutboxEvent.next_attempt_at <= now,
            )
            .order_by(OutboxEvent.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )


def count_pending_ready_orders(db: Session) -> int:
    return int(
        db.execute(
            select(func.count(Order.id)).where(
                Order.status == OrderStatus.READY.value,
                Order.assigned_rider_id.is_(None),
            )
        ).scalar_one()
    )
