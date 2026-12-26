from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import db_utc_now
from app.exceptions import AuthorizationError, ConflictError, GoneError, NotFoundError
from app.logging_config import get_logger
from app.models.actors import Rider
from app.models.dispatch import RiderAssignment, RiderOffer
from app.models.enums import AssignmentStatus, OfferStatus, OrderStatus, OutboxStatus
from app.models.events import OutboxEvent
from app.models.orders import Order
from app.redis_client import (
    METRICS_ASSIGNMENT_LATENCIES_KEY,
    METRICS_DISPATCH_LATENCIES_KEY,
    METRICS_OFFERS_EXPIRED_KEY,
    METRICS_QUEUE_FAILURES_KEY,
    get_redis_client,
)
from app.repositories import actor_repo, order_repo
from app.schemas.riders import OfferAcceptResponse, OfferRejectResponse, RiderOfferItem, RiderOffersResponse
from app.services.eta_service import calculate_eta_minutes, compute_detour_km
from app.services.location_service import count_online_riders, find_nearby_online_riders, get_rider_location
from app.services.tracking_service import build_tracking_payload, cache_order_track_meta, publish_tracking_event

logger = get_logger(__name__)

MAX_LATENCY_SAMPLES = 1000


def _push_metric_latency(key: str, latency_ms: float) -> None:
    try:
        r = get_redis_client()
        pipe = r.pipeline()
        pipe.lpush(key, f"{max(0.0, latency_ms):.2f}")
        pipe.ltrim(key, 0, MAX_LATENCY_SAMPLES - 1)
        pipe.execute()
    except Exception:
        pass


def _incr_metric(key: str, amount: int = 1) -> None:
    try:
        get_redis_client().incr(key, amount)
    except Exception:
        pass


def compute_effective_dispatch_radius_km(db: Session) -> float:
    """
    Surge-aware dispatch radius expansion (Bonus feature).
    When pending READY orders exceed available online rider capacity, smoothly expand
    the search radius up to SURGE_MAX_RADIUS_KM while preserving nearest-eligible-rider
    selection inside the chosen radius.
    """
    base_radius = max(0.5, settings.dispatch_radius_km)
    if not settings.enable_surge_dispatch:
        return base_radius

    max_radius = max(base_radius, settings.surge_max_radius_km)
    try:
        pending_ready = order_repo.count_pending_ready_orders(db)
        online_riders = max(1, count_online_riders())
        demand_ratio = pending_ready / online_riders
        if demand_ratio <= 0.5:
            return base_radius
        if demand_ratio >= 2.0:
            return max_radius
        # Linear scale between ratio 0.5 and 2.0
        scale = (demand_ratio - 0.5) / 1.5
        return round(base_radius + scale * (max_radius - base_radius), 2)
    except Exception:
        return base_radius


def _is_batch_compatible_for_rider(
    db: Session,
    rider_id: str,
    new_order: Order,
) -> bool:
    """
    Route-aware batching compatibility check (Bonus feature, enabled via ENABLE_ROUTE_BATCHING=true).
    Only runs when a rider already holds at least one ACTIVE assignment.
    """
    if not settings.enable_route_batching:
        return True

    active_orders = order_repo.get_active_orders_for_rider(db, rider_id)
    if not active_orders:
        return True

    loc = get_rider_location(rider_id)
    if not loc:
        return False
    r_lat, r_lng = float(loc["lat"]), float(loc["lng"])

    for existing in active_orders:
        pickup_dist, detour_km = compute_detour_km(
            rider_lat=r_lat,
            rider_lng=r_lng,
            existing_pickup=(existing.pickup_lat, existing.pickup_lng),
            existing_dropoff=(existing.delivery_lat, existing.delivery_lng),
            new_pickup=(new_order.pickup_lat, new_order.pickup_lng),
            new_dropoff=(new_order.delivery_lat, new_order.delivery_lng),
        )
        if pickup_dist > settings.batch_max_pickup_distance_km or detour_km > settings.batch_max_detour_km:
            return False
    return True


def _schedule_retry_backoff(order: Order, now) -> None:
    order.dispatch_attempts += 1
    exponent = min(order.dispatch_attempts - 1, 6)
    delay_sec = min(
        settings.dispatch_max_backoff_seconds,
        settings.dispatch_base_backoff_seconds * (2 ** exponent),
    )
    order.next_dispatch_at = now + timedelta(seconds=delay_sec)


def dispatch_order(db: Session, order_id: str, dispatch_cycle: Optional[int] = None) -> dict[str, object]:
    """
    Asynchronous dispatch algorithm executed by background Celery workers.
    Guarantees:
    - Zero inline HTTP dispatch.
    - Strict lock ordering: Order -> Rider -> RiderOffer -> RiderAssignment.
    - Database constraints enforce at most 1 PENDING offer and 1 ACTIVE assignment per order.
    - Rider active_assignments_count + reserved_offers_count never exceeds capacity.
    - Offline riders (last_seen >= RIDER_OFFLINE_SECONDS) are excluded.
    - Previously offered/expired/rejected riders in the current cycle are excluded.
    """
    # Phase 1: Lightweight read (no DB lock held during Redis GEO lookup)
    order_peek = order_repo.get_order_by_id(db, order_id)
    if order_peek is None:
        return {"status": "order_not_found", "order_id": order_id}
    if order_peek.status != OrderStatus.READY.value:
        return {"status": "order_not_ready", "order_id": order_id, "order_status": order_peek.status}
    if order_peek.assigned_rider_id is not None:
        return {"status": "already_assigned", "order_id": order_id, "rider_id": order_peek.assigned_rider_id}

    existing_pending = order_repo.get_pending_offer_for_order(db, order_id)
    now_peek = db_utc_now(db)
    if existing_pending is not None and existing_pending.expires_at > now_peek:
        return {"status": "offer_already_pending", "order_id": order_id, "offer_id": existing_pending.id}

    cycle = dispatch_cycle if dispatch_cycle is not None else order_peek.dispatch_cycle
    excluded_ids = order_repo.get_excluded_rider_ids_for_cycle(db, order_id, cycle)
    radius_km = compute_effective_dispatch_radius_km(db)

    # Query Redis GEO outside of DB row locks
    nearby_candidates = find_nearby_online_riders(
        lat=order_peek.pickup_lat,
        lng=order_peek.pickup_lng,
        radius_km=radius_km,
        count=settings.dispatch_geo_limit,
    )

    filtered_candidates = [(rid, dist) for (rid, dist) in nearby_candidates if rid not in excluded_ids]

    # If every nearby rider has already been tried this cycle, advance cycle after backoff
    if not filtered_candidates:
        order = order_repo.get_order_for_update(db, order_id)
        if order is None or order.status != OrderStatus.READY.value or order.assigned_rider_id is not None:
            db.rollback()
            return {"status": "skipped", "order_id": order_id}
        now = db_utc_now(db)
        if nearby_candidates and excluded_ids:
            # Start a fresh dispatch cycle so previously timed-out riders can be reconsidered on backoff
            order.dispatch_cycle += 1
        _schedule_retry_backoff(order, now)
        db.commit()
        return {"status": "no_eligible_rider", "order_id": order_id, "radius_km": radius_km}

    # Phase 2: Iterate candidates nearest-first; attempt atomic reservation under strict lock order
    for candidate_rider_id, distance_km in filtered_candidates:
        try:
            # Lock Order first
            order = order_repo.get_order_for_update(db, order_id)
            if order is None:
                db.rollback()
                return {"status": "order_not_found", "order_id": order_id}
            if order.status != OrderStatus.READY.value:
                db.rollback()
                return {"status": "order_not_ready", "order_id": order_id, "order_status": order.status}
            if order.assigned_rider_id is not None:
                db.rollback()
                return {"status": "already_assigned", "order_id": order_id, "rider_id": order.assigned_rider_id}

            now = db_utc_now(db)
            active_assignment = order_repo.get_active_assignment_for_order(db, order_id)
            if active_assignment is not None:
                order.assigned_rider_id = active_assignment.rider_id
                db.commit()
                return {"status": "already_assigned", "order_id": order_id, "rider_id": active_assignment.rider_id}

            # Check if a live pending offer already exists
            live_pending = order_repo.get_pending_offer_for_order(db, order_id)
            if live_pending is not None and live_pending.expires_at > now:
                db.rollback()
                return {"status": "offer_already_pending", "order_id": order_id, "offer_id": live_pending.id}

            # Lock Rider second
            rider = actor_repo.get_rider_for_update(db, candidate_rider_id)
            if rider is None or not rider.is_available:
                db.rollback()
                continue

            # Check capacity strictly under Rider row lock
            if rider.active_assignments_count + rider.reserved_offers_count >= rider.capacity:
                db.rollback()
                continue

            # Optional route-aware batching compatibility check when rider already has an order
            if rider.active_assignments_count > 0 and not _is_batch_compatible_for_rider(db, rider.id, order):
                db.rollback()
                continue

            # Reserve slot & persist offer atomically
            expires_at = now + timedelta(seconds=settings.offer_expiry_seconds)
            offer = RiderOffer(
                id=str(uuid.uuid4()),
                order_id=order.id,
                rider_id=rider.id,
                dispatch_cycle=order.dispatch_cycle,
                status=OfferStatus.PENDING.value,
                distance_km=distance_km,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            rider.reserved_offers_count += 1
            rider.updated_at = now
            order.next_dispatch_at = expires_at + timedelta(seconds=1)
            order.updated_at = now
            db.add(offer)
            db.commit()

            # Record dispatch latency metric (READY -> offer created)
            if order.ready_at is not None:
                latency_ms = (now - order.ready_at).total_seconds() * 1000.0
                _push_metric_latency(METRICS_DISPATCH_LATENCIES_KEY, latency_ms)

            publish_tracking_event(
                build_tracking_payload(
                    order_id=order.id,
                    status=order.status,
                    rider_id=None,
                    event_type="offer_created",
                )
            )
            return {
                "status": "offered",
                "order_id": order.id,
                "offer_id": offer.id,
                "rider_id": rider.id,
                "distance_km": distance_km,
                "expires_at": expires_at.isoformat(),
                "radius_km": radius_km,
            }
        except IntegrityError:
            db.rollback()
            # Either partial unique index prevented duplicate pending offer, or rider check failed
            check_pending = order_repo.get_pending_offer_for_order(db, order_id)
            if check_pending is not None:
                return {"status": "offer_already_pending", "order_id": order_id, "offer_id": check_pending.id}
            continue

    # All candidates were full/unavailable at lock time
    order = order_repo.get_order_for_update(db, order_id)
    if order is not None and order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
        now = db_utc_now(db)
        _schedule_retry_backoff(order, now)
        db.commit()
    else:
        db.rollback()

    return {"status": "all_candidates_unavailable", "order_id": order_id, "radius_km": radius_km}


def list_rider_offers(db: Session, rider_id: str) -> RiderOffersResponse:
    now = db_utc_now(db)
    offers = order_repo.get_active_pending_offers_for_rider(db, rider_id, now)
    return RiderOffersResponse(
        offers=[
            RiderOfferItem(
                offer_id=o.id,
                order_id=o.order_id,
                status=o.status,
                expires_at=o.expires_at,
                distance_km=o.distance_km,
                created_at=o.created_at,
            )
            for o in offers
        ]
    )


def accept_offer(db: Session, rider_id: str, offer_id: str) -> OfferAcceptResponse:
    """
    Atomically accept a rider offer.
    Strict lock order: Order -> Rider -> RiderOffer -> RiderAssignment.
    Prevents double assignment, capacity violations, cross-rider acceptance, and
    late acceptance after expiry. Supports safe idempotent replay.
    """
    # Peek offer first (unlocked) to discover order_id & rider ownership
    offer_peek = order_repo.get_offer_by_id(db, offer_id)
    if offer_peek is None:
        raise NotFoundError(code="OFFER_NOT_FOUND", message=f"Offer '{offer_id}' not found")
    if offer_peek.rider_id != rider_id:
        raise AuthorizationError(code="OFFER_NOT_OWNED", message="You cannot accept an offer assigned to another rider")

    # Lock strictly: Order -> Rider -> RiderOffer
    order = order_repo.get_order_for_update(db, offer_peek.order_id)
    if order is None:
        raise NotFoundError(code="ORDER_NOT_FOUND", message="Order associated with offer not found")

    rider = actor_repo.get_rider_for_update(db, rider_id)
    if rider is None:
        raise NotFoundError(code="RIDER_NOT_FOUND", message="Rider profile not found")

    offer = order_repo.get_offer_for_update(db, offer_id)
    if offer is None:
        raise NotFoundError(code="OFFER_NOT_FOUND", message="Offer not found")

    if offer.rider_id != rider_id:
        raise AuthorizationError(code="OFFER_NOT_OWNED", message="You cannot accept an offer assigned to another rider")

    now = db_utc_now(db)

    # Idempotent replay if already accepted by this rider
    if offer.status == OfferStatus.ACCEPTED.value:
        existing_assignment = order_repo.get_active_assignment_for_order(db, order.id)
        if existing_assignment is None:
            # Might be completed/cancelled later; look up by offer_id
            existing_assignment = db.execute(
                select(RiderAssignment).where(RiderAssignment.offer_id == offer.id)
            ).scalar_one_or_none()
        return OfferAcceptResponse(
            offer_id=offer.id,
            order_id=order.id,
            rider_id=rider.id,
            assignment_id=existing_assignment.id if existing_assignment else "",
            status=offer.status,
            order_status=order.status,
            accepted_at=offer.responded_at or now,
            idempotent_replay=True,
        )

    # Handle expired offer (either already swept or past expires_at deadline)
    if offer.status == OfferStatus.EXPIRED.value:
        raise GoneError(code="OFFER_EXPIRED", message="This offer has already expired")

    if offer.status == OfferStatus.PENDING.value and offer.expires_at <= now:
        offer.status = OfferStatus.EXPIRED.value
        offer.responded_at = now
        offer.updated_at = now
        if rider.reserved_offers_count > 0:
            rider.reserved_offers_count -= 1
        rider.updated_at = now
        if order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
            order.next_dispatch_at = now
            db.add(
                OutboxEvent(
                    id=str(uuid.uuid4()),
                    event_type="order.dispatch_requested",
                    aggregate_type="order",
                    aggregate_id=order.id,
                    payload={"order_id": order.id, "dispatch_cycle": order.dispatch_cycle},
                    status=OutboxStatus.PENDING.value,
                    next_attempt_at=now,
                    created_at=now,
                )
            )
        db.commit()
        _incr_metric(METRICS_OFFERS_EXPIRED_KEY, 1)
        raise GoneError(code="OFFER_EXPIRED", message="Offer expired before acceptance")

    if offer.status in (OfferStatus.REJECTED.value, OfferStatus.CANCELLED.value):
        raise ConflictError(code="OFFER_NOT_PENDING", message=f"Offer is no longer pending (status: {offer.status})")

    # Order must still be READY and unassigned
    if order.status != OrderStatus.READY.value:
        offer.status = OfferStatus.CANCELLED.value
        offer.responded_at = now
        offer.updated_at = now
        if rider.reserved_offers_count > 0:
            rider.reserved_offers_count -= 1
        rider.updated_at = now
        db.commit()
        raise ConflictError(
            code="ORDER_NOT_READY",
            message=f"Order cannot be accepted in status '{order.status}'",
        )

    existing_active = order_repo.get_active_assignment_for_order(db, order.id)
    if order.assigned_rider_id is not None or existing_active is not None:
        offer.status = OfferStatus.CANCELLED.value
        offer.responded_at = now
        offer.updated_at = now
        if rider.reserved_offers_count > 0:
            rider.reserved_offers_count -= 1
        rider.updated_at = now
        db.commit()
        raise ConflictError(code="ORDER_ALREADY_ASSIGNED", message="Order has already been assigned to another rider")

    # Convert reserved offer slot -> active assignment atomically
    offer.status = OfferStatus.ACCEPTED.value
    offer.responded_at = now
    offer.updated_at = now

    if rider.reserved_offers_count > 0:
        rider.reserved_offers_count -= 1
    if rider.active_assignments_count >= rider.capacity:
        db.rollback()
        raise ConflictError(code="RIDER_CAPACITY_EXCEEDED", message="Rider capacity would be exceeded")
    rider.active_assignments_count += 1
    rider.updated_at = now

    assignment = RiderAssignment(
        id=str(uuid.uuid4()),
        order_id=order.id,
        rider_id=rider.id,
        offer_id=offer.id,
        status=AssignmentStatus.ACTIVE.value,
        assigned_at=now,
    )
    order.assigned_rider_id = rider.id
    order.next_dispatch_at = None
    order.updated_at = now
    db.add(assignment)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError(code="ASSIGNMENT_CONFLICT", message="Order could not be assigned due to a concurrent update") from exc

    # Post-commit: cache tracking meta, publish SSE event, record assignment latency
    if order.ready_at is not None:
        _push_metric_latency(METRICS_ASSIGNMENT_LATENCIES_KEY, (now - order.ready_at).total_seconds() * 1000.0)

    cache_order_track_meta(
        order_id=order.id,
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        rider_id=rider.id,
    )
    loc = get_rider_location(rider.id)
    r_lat = float(loc["lat"]) if loc else None
    r_lng = float(loc["lng"]) if loc else None
    eta = calculate_eta_minutes(
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        rider_lat=r_lat,
        rider_lng=r_lng,
    )
    publish_tracking_event(
        build_tracking_payload(
            order_id=order.id,
            status=order.status,
            rider_id=rider.id,
            lat=r_lat,
            lng=r_lng,
            eta_minutes=eta,
            event_type="rider_assigned",
        )
    )

    return OfferAcceptResponse(
        offer_id=offer.id,
        order_id=order.id,
        rider_id=rider.id,
        assignment_id=assignment.id,
        status=offer.status,
        order_status=order.status,
        accepted_at=now,
        idempotent_replay=False,
    )


def reject_offer(db: Session, rider_id: str, offer_id: str) -> OfferRejectResponse:
    """Allow a rider to explicitly reject a pending offer, releasing capacity & triggering re-dispatch."""
    offer_peek = order_repo.get_offer_by_id(db, offer_id)
    if offer_peek is None:
        raise NotFoundError(code="OFFER_NOT_FOUND", message=f"Offer '{offer_id}' not found")
    if offer_peek.rider_id != rider_id:
        raise AuthorizationError(code="OFFER_NOT_OWNED", message="You cannot reject another rider's offer")

    order = order_repo.get_order_for_update(db, offer_peek.order_id)
    rider = actor_repo.get_rider_for_update(db, rider_id)
    offer = order_repo.get_offer_for_update(db, offer_id)
    if order is None or rider is None or offer is None:
        raise NotFoundError(code="OFFER_NOT_FOUND", message="Offer not found")

    if offer.status != OfferStatus.PENDING.value:
        raise ConflictError(code="OFFER_NOT_PENDING", message=f"Offer cannot be rejected in status '{offer.status}'")

    now = db_utc_now(db)
    offer.status = OfferStatus.REJECTED.value
    offer.responded_at = now
    offer.updated_at = now
    if rider.reserved_offers_count > 0:
        rider.reserved_offers_count -= 1
    rider.updated_at = now

    should_redispatch = order.status == OrderStatus.READY.value and order.assigned_rider_id is None
    if should_redispatch:
        order.next_dispatch_at = now
        db.add(
            OutboxEvent(
                id=str(uuid.uuid4()),
                event_type="order.dispatch_requested",
                aggregate_type="order",
                aggregate_id=order.id,
                payload={"order_id": order.id, "dispatch_cycle": order.dispatch_cycle},
                status=OutboxStatus.PENDING.value,
                next_attempt_at=now,
                created_at=now,
            )
        )
    db.commit()

    if should_redispatch:
        try:
            from app.workers.dispatch_tasks import relay_outbox_events_task

            relay_outbox_events_task.delay()
        except Exception:
            pass

    return OfferRejectResponse(
        offer_id=offer.id,
        order_id=order.id,
        rider_id=rider.id,
        status=offer.status,
    )


def expire_overdue_offers(db: Session, batch_size: int = 100) -> int:
    """
    Sweep all overdue PENDING offers under strict lock ordering (Order -> Rider -> Offer).
    Releases reserved_offers_count and writes an OutboxEvent for immediate re-dispatch.
    """
    now = db_utc_now(db)
    refs = order_repo.get_expired_pending_offer_refs(db, now, limit=batch_size)
    expired_count = 0

    for offer_id, order_id in refs:
        try:
            order = order_repo.get_order_for_update(db, order_id)
            if order is None:
                db.rollback()
                continue
            offer_peek = order_repo.get_offer_by_id(db, offer_id)
            if offer_peek is None or offer_peek.status != OfferStatus.PENDING.value:
                db.rollback()
                continue

            rider = actor_repo.get_rider_for_update(db, offer_peek.rider_id)
            offer = order_repo.get_offer_for_update(db, offer_id)
            if offer is None or offer.status != OfferStatus.PENDING.value:
                db.rollback()
                continue

            check_now = db_utc_now(db)
            if offer.expires_at > check_now:
                db.rollback()
                continue

            offer.status = OfferStatus.EXPIRED.value
            offer.responded_at = check_now
            offer.updated_at = check_now
            if rider is not None and rider.reserved_offers_count > 0:
                rider.reserved_offers_count -= 1
                rider.updated_at = check_now

            if order.status == OrderStatus.READY.value and order.assigned_rider_id is None:
                order.next_dispatch_at = check_now
                order.updated_at = check_now
                db.add(
                    OutboxEvent(
                        id=str(uuid.uuid4()),
                        event_type="order.dispatch_requested",
                        aggregate_type="order",
                        aggregate_id=order.id,
                        payload={"order_id": order.id, "dispatch_cycle": order.dispatch_cycle},
                        status=OutboxStatus.PENDING.value,
                        next_attempt_at=check_now,
                        created_at=check_now,
                    )
                )
            db.commit()
            expired_count += 1
        except Exception as exc:
            db.rollback()
            logger.warning("Error expiring offer", extra={"offer_id": offer_id, "order_id": order_id, "error": str(exc)})
            _incr_metric(METRICS_QUEUE_FAILURES_KEY, 1)

    if expired_count > 0:
        _incr_metric(METRICS_OFFERS_EXPIRED_KEY, expired_count)

    return expired_count


def relay_outbox_events(db: Session, batch_size: int = 50) -> int:
    """
    Poll pending OutboxEvent rows using FOR UPDATE SKIP LOCKED and publish them to Celery.
    Handles failures with exponential backoff and max attempts.
    """
    now = db_utc_now(db)
    events = order_repo.claim_pending_outbox_events(db, now, limit=batch_size)
    if not events:
        return 0

    from app.workers.dispatch_tasks import dispatch_order_task

    published = 0
    for evt in events:
        try:
            if evt.event_type == "order.dispatch_requested":
                payload = evt.payload or {}
                dispatch_order_task.delay(payload["order_id"], payload.get("dispatch_cycle"))
            evt.status = OutboxStatus.PUBLISHED.value
            evt.published_at = db_utc_now(db)
            evt.last_error = None
            published += 1
        except Exception as exc:
            evt.attempts += 1
            evt.last_error = str(exc)[:500]
            _incr_metric(METRICS_QUEUE_FAILURES_KEY, 1)
            if evt.attempts >= evt.max_attempts:
                evt.status = OutboxStatus.FAILED.value
            else:
                backoff_sec = min(60, 2 ** min(evt.attempts, 6))
                evt.next_attempt_at = now + timedelta(seconds=backoff_sec)

    db.commit()
    return published


def reconcile_rider_capacity_counters(db: Session) -> dict[str, int]:
    """
    Audit and repair any drift between denormalized Rider counters
    (active_assignments_count, reserved_offers_count) and authoritative row counts.
    """
    riders = db.execute(select(Rider).order_by(Rider.id.asc()).with_for_update()).scalars().all()
    checked = 0
    repaired = 0

    for rider in riders:
        checked += 1
        actual_active = int(
            db.execute(
                select(func.count(RiderAssignment.id)).where(
                    RiderAssignment.rider_id == rider.id,
                    RiderAssignment.status == AssignmentStatus.ACTIVE.value,
                )
            ).scalar_one()
        )
        actual_reserved = int(
            db.execute(
                select(func.count(RiderOffer.id)).where(
                    RiderOffer.rider_id == rider.id,
                    RiderOffer.status == OfferStatus.PENDING.value,
                )
            ).scalar_one()
        )
        if rider.active_assignments_count != actual_active or rider.reserved_offers_count != actual_reserved:
            logger.warning(
                "Repairing drifted rider capacity counters",
                extra={
                    "rider_id": rider.id,
                    "old_active": rider.active_assignments_count,
                    "new_active": actual_active,
                    "old_reserved": rider.reserved_offers_count,
                    "new_reserved": actual_reserved,
                },
            )
            if actual_active + actual_reserved <= rider.capacity:
                rider.active_assignments_count = actual_active
                rider.reserved_offers_count = actual_reserved
                repaired += 1

    db.commit()
    return {"checked": checked, "repaired": repaired}
