from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import CurrentActor, require_roles
from app.models.actors import Rider
from app.models.dispatch import RiderAssignment, RiderOffer
from app.models.enums import AssignmentStatus, OfferStatus, OutboxStatus, UserRole
from app.models.events import OutboxEvent
from app.models.orders import Order
from app.redis_client import (
    METRICS_AI_FALLBACK_CALLS_KEY,
    METRICS_AI_LLM_CALLS_KEY,
    METRICS_ASSIGNMENT_LATENCIES_KEY,
    METRICS_DISPATCH_LATENCIES_KEY,
    METRICS_OFFERS_EXPIRED_KEY,
    METRICS_PAYMENT_FAILURES_KEY,
    METRICS_QUEUE_FAILURES_KEY,
    get_redis_client,
    worker_heartbeat_key,
)
from app.services.location_service import count_online_riders

router = APIRouter(prefix="/api/admin", tags=["Admin"])


def _latency_summary(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0}
    sorted_vals = sorted(values)
    n = len(sorted_vals)

    def percentile(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return round(sorted_vals[idx], 2)

    return {
        "count": n,
        "avg_ms": round(sum(sorted_vals) / n, 2),
        "p50_ms": percentile(50),
        "p95_ms": percentile(95),
        "p99_ms": percentile(99),
    }


@router.get("/metrics")
def get_admin_metrics(
    _actor: CurrentActor = Depends(require_roles(UserRole.ADMIN.value)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Operational metrics and invariant verification (ADMIN only)."""
    # Order counts by status
    order_rows = db.execute(select(Order.status, func.count(Order.id)).group_by(Order.status)).all()
    orders_by_status = {status: int(count) for status, count in order_rows}

    # Offer counts by status
    offer_rows = db.execute(select(RiderOffer.status, func.count(RiderOffer.id)).group_by(RiderOffer.status)).all()
    offers_by_status = {status: int(count) for status, count in offer_rows}

    # Outbox counts
    outbox_rows = db.execute(select(OutboxEvent.status, func.count(OutboxEvent.id)).group_by(OutboxEvent.status)).all()
    outbox_by_status = {status: int(count) for status, count in outbox_rows}

    # Rider counts
    total_riders = int(db.execute(select(func.count(Rider.id))).scalar_one())
    try:
        online_riders = count_online_riders()
    except Exception:
        online_riders = 0
    offline_riders = max(0, total_riders - online_riders)

    # Invariant checks
    dup_assignments_subq = (
        select(RiderAssignment.order_id)
        .where(RiderAssignment.status == AssignmentStatus.ACTIVE.value)
        .group_by(RiderAssignment.order_id)
        .having(func.count(RiderAssignment.id) > 1)
        .subquery()
    )
    duplicate_active_assignments = int(db.execute(select(func.count()).select_from(dup_assignments_subq)).scalar_one())

    capacity_violations = int(
        db.execute(
            select(func.count(Rider.id)).where(
                Rider.active_assignments_count + Rider.reserved_offers_count > Rider.capacity
            )
        ).scalar_one()
    )

    # Redis metrics
    dispatch_samples: list[float] = []
    assignment_samples: list[float] = []
    counters: dict[str, int] = {
        "ai_llm_calls": 0,
        "ai_fallback_calls": 0,
        "queue_failures": 0,
        "payment_failures": 0,
        "offers_expired_total": 0,
    }
    worker_alive = False
    try:
        r = get_redis_client()
        raw_d = r.lrange(METRICS_DISPATCH_LATENCIES_KEY, 0, -1)
        raw_a = r.lrange(METRICS_ASSIGNMENT_LATENCIES_KEY, 0, -1)
        dispatch_samples = [float(v) for v in raw_d]
        assignment_samples = [float(v) for v in raw_a]
        counters = {
            "ai_llm_calls": int(r.get(METRICS_AI_LLM_CALLS_KEY) or 0),
            "ai_fallback_calls": int(r.get(METRICS_AI_FALLBACK_CALLS_KEY) or 0),
            "queue_failures": int(r.get(METRICS_QUEUE_FAILURES_KEY) or 0),
            "payment_failures": int(r.get(METRICS_PAYMENT_FAILURES_KEY) or 0),
            "offers_expired_total": int(r.get(METRICS_OFFERS_EXPIRED_KEY) or 0),
        }
        worker_alive = bool(r.exists(worker_heartbeat_key("beat")) or r.exists(worker_heartbeat_key("worker")))
    except Exception:
        pass

    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "orders": {
            "by_status": orders_by_status,
            "total": sum(orders_by_status.values()),
        },
        "riders": {
            "total": total_riders,
            "online": online_riders,
            "offline": offline_riders,
        },
        "offers": {
            "by_status": offers_by_status,
            "pending": offers_by_status.get(OfferStatus.PENDING.value, 0),
            "expired": offers_by_status.get(OfferStatus.EXPIRED.value, 0),
        },
        "outbox": {
            "by_status": outbox_by_status,
            "pending": outbox_by_status.get(OutboxStatus.PENDING.value, 0),
        },
        "dispatch_latency": _latency_summary(dispatch_samples),
        "assignment_latency": _latency_summary(assignment_samples),
        "counters": counters,
        "worker_alive": worker_alive,
        "invariants": {
            "duplicate_active_assignments": duplicate_active_assignments,
            "capacity_violations": capacity_violations,
        },
    }
