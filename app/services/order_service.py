from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import db_utc_now
from app.dependencies import CurrentActor
from app.exceptions import AppError, AuthorizationError, ConflictError, NotFoundError
from app.logging_config import get_logger
from app.models.enums import (
    AssignmentStatus,
    OfferStatus,
    OrderStatus,
    OutboxStatus,
    PaymentStatus,
    UserRole,
)
from app.models.events import IdempotencyRecord, OutboxEvent
from app.models.orders import Order, OrderItem, OrderStatusHistory
from app.repositories import actor_repo, order_repo
from app.schemas.orders import (
    CreateOrderRequest,
    OrderItemResponse,
    OrderResponse,
    OrderStatusHistoryResponse,
    OrderStatusUpdateRequest,
)
from app.services.eta_service import calculate_eta_minutes
from app.services.location_service import get_rider_location
from app.services.tracking_service import (
    build_tracking_payload,
    cache_order_track_meta,
    publish_tracking_event,
    remove_rider_active_order,
)
from app.utils.geo import canonical_json_hash, from_paise, to_paise

logger = get_logger(__name__)

# Allowed forward state machine transitions (excluding CANCELLED which has role-specific rules)
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    OrderStatus.PLACED.value: {OrderStatus.ACCEPTED.value},
    OrderStatus.ACCEPTED.value: {OrderStatus.READY.value},
    OrderStatus.READY.value: {OrderStatus.PICKED_UP.value},
    OrderStatus.PICKED_UP.value: {OrderStatus.DELIVERED.value},
    OrderStatus.DELIVERED.value: set(),
    OrderStatus.CANCELLED.value: set(),
}

# Explicit cancellation policy documented in README.md and API_CONTRACT.md:
# - CUSTOMER may cancel PLACED orders.
# - RESTAURANT may cancel PLACED or ACCEPTED orders.
# - ADMIN may cancel PLACED, ACCEPTED, or READY orders (before PICKED_UP).
# - RIDER cannot cancel orders.
# - PICKED_UP and DELIVERED orders cannot be cancelled through normal workflows.
CANCELLATION_ALLOWED_STATUSES_BY_ROLE: dict[str, set[str]] = {
    UserRole.CUSTOMER.value: {OrderStatus.PLACED.value},
    UserRole.RESTAURANT.value: {OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value},
    UserRole.ADMIN.value: {OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value, OrderStatus.READY.value},
    UserRole.RIDER.value: set(),
}


def compute_order_eta(order: Order) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Return (eta_minutes, rider_lat, rider_lng) for an order."""
    if order.status == OrderStatus.DELIVERED.value:
        return 0.0, None, None
    if order.status == OrderStatus.CANCELLED.value or not order.assigned_rider_id:
        return None, None, None

    loc = get_rider_location(order.assigned_rider_id)
    if not loc or not loc.get("is_online"):
        return None, (float(loc["lat"]) if loc else None), (float(loc["lng"]) if loc else None)

    r_lat = float(loc["lat"])
    r_lng = float(loc["lng"])
    eta = calculate_eta_minutes(
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        rider_lat=r_lat,
        rider_lng=r_lng,
    )
    return eta, r_lat, r_lng


def serialize_order(order: Order, include_eta: bool = True) -> OrderResponse:
    eta_val: Optional[float] = None
    if include_eta:
        eta_val, _, _ = compute_order_eta(order)

    return OrderResponse(
        id=order.id,
        status=order.status,
        total=from_paise(order.total_paise),
        subtotal=from_paise(order.subtotal_paise),
        delivery_fee=from_paise(order.delivery_fee_paise),
        currency=order.currency,
        payment_status=order.payment_status,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        assigned_rider_id=order.assigned_rider_id,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        delivery_address=order.delivery_address,
        notes=order.notes,
        eta_minutes=eta_val,
        placed_at=order.placed_at,
        paid_at=order.paid_at,
        accepted_at=order.accepted_at,
        ready_at=order.ready_at,
        picked_up_at=order.picked_up_at,
        delivered_at=order.delivered_at,
        cancelled_at=order.cancelled_at,
        cancellation_reason=order.cancellation_reason,
        items=[
            OrderItemResponse(
                id=item.id,
                item_id=item.item_id,
                name=item.name,
                quantity=item.quantity,
                unit_price=from_paise(item.unit_price_paise),
                line_total=from_paise(item.line_total_paise),
            )
            for item in (order.items or [])
        ],
        status_history=[
            OrderStatusHistoryResponse(
                from_status=h.from_status,
                to_status=h.to_status,
                changed_by_role=h.changed_by_role,
                reason=h.reason,
                created_at=h.created_at,
            )
            for h in (order.status_history or [])
        ],
    )


def ensure_can_view_order(actor: CurrentActor, order: Order) -> None:
    if actor.role == UserRole.ADMIN.value:
        return
    if actor.role == UserRole.CUSTOMER.value and order.customer_id == actor.user_id:
        return
    if actor.role == UserRole.RESTAURANT.value and order.restaurant_id in actor.restaurant_ids:
        return
    if actor.role == UserRole.RIDER.value and actor.rider_id and order.assigned_rider_id == actor.rider_id:
        return
    raise AuthorizationError(message="You are not authorized to access this order", code="ORDER_ACCESS_DENIED")


def _canonical_order_payload(req: CreateOrderRequest) -> dict:
    return {
        "restaurant_id": req.restaurant_id,
        "delivery_lat": round(req.delivery_lat, 6),
        "delivery_lng": round(req.delivery_lng, 6),
        "pickup_lat": round(req.pickup_lat, 6) if req.pickup_lat is not None else None,
        "pickup_lng": round(req.pickup_lng, 6) if req.pickup_lng is not None else None,
        "delivery_address": req.delivery_address or "",
        "notes": req.notes or "",
        "items": [
            {
                "item_id": item.item_id or "",
                "name": item.name.strip(),
                "quantity": item.quantity,
                "unit_price_paise": to_paise(item.unit_price),
            }
            for item in req.items
        ],
    }


def create_order(
    db: Session,
    actor: CurrentActor,
    req: CreateOrderRequest,
    idempotency_key: Optional[str],
) -> tuple[OrderResponse, bool]:
    """
    Create a new order with strict PostgreSQL-backed idempotency scoped to customer_id.
    Returns (OrderResponse, is_replay).
    """
    if actor.role not in (UserRole.CUSTOMER.value, UserRole.ADMIN.value):
        raise AuthorizationError(message="Only customers can create orders", code="CUSTOMER_ROLE_REQUIRED")

    if not idempotency_key or not idempotency_key.strip():
        raise AppError(
            code="MISSING_IDEMPOTENCY_KEY",
            message="The 'Idempotency-Key' header is required for creating orders",
            status_code=400,
        )
    idem_key = idempotency_key.strip()
    if len(idem_key) > 255:
        raise AppError(code="INVALID_IDEMPOTENCY_KEY", message="Idempotency-Key exceeds max length of 255", status_code=400)

    req_hash = canonical_json_hash(_canonical_order_payload(req))

    # Fast check for existing idempotency record
    existing = order_repo.get_idempotency_record(db, actor.user_id, idem_key)
    if existing is not None:
        if existing.request_hash != req_hash:
            raise ConflictError(
                code="IDEMPOTENCY_KEY_REUSED",
                message="Idempotency-Key was already used with a different request payload",
            )
        return OrderResponse.model_validate(existing.response_body), True

    restaurant = actor_repo.get_restaurant_by_id(db, req.restaurant_id)
    if restaurant is None or not restaurant.is_active:
        raise NotFoundError(code="RESTAURANT_NOT_FOUND", message=f"Restaurant '{req.restaurant_id}' not found")

    # Calculate totals strictly server-side using integer minor units (paise)
    subtotal_paise = 0
    order_items: list[OrderItem] = []
    for idx, item_in in enumerate(req.items):
        unit_paise = to_paise(item_in.unit_price)
        if unit_paise <= 0:
            raise AppError(code="INVALID_ITEM_PRICE", message="Item unit price must be greater than zero", status_code=422)
        line_paise = unit_paise * item_in.quantity
        subtotal_paise += line_paise
        order_items.append(
            OrderItem(
                id=str(uuid.uuid4()),
                item_id=item_in.item_id or f"item_{idx + 1}",
                name=item_in.name.strip(),
                quantity=item_in.quantity,
                unit_price_paise=unit_paise,
                line_total_paise=line_paise,
            )
        )

    delivery_fee_paise = max(0, settings.default_delivery_fee_paise)
    total_paise = subtotal_paise + delivery_fee_paise

    now = db_utc_now(db)
    order_id = str(uuid.uuid4())
    pickup_lat = req.pickup_lat if req.pickup_lat is not None else restaurant.lat
    pickup_lng = req.pickup_lng if req.pickup_lng is not None else restaurant.lng

    order = Order(
        id=order_id,
        customer_id=actor.user_id,
        restaurant_id=restaurant.id,
        status=OrderStatus.PLACED.value,
        payment_status=PaymentStatus.PENDING.value,
        currency="INR",
        subtotal_paise=subtotal_paise,
        delivery_fee_paise=delivery_fee_paise,
        total_paise=total_paise,
        pickup_lat=pickup_lat,
        pickup_lng=pickup_lng,
        delivery_lat=req.delivery_lat,
        delivery_lng=req.delivery_lng,
        delivery_address=req.delivery_address,
        notes=req.notes,
        placed_at=now,
        created_at=now,
        updated_at=now,
        items=order_items,
        status_history=[
            OrderStatusHistory(
                id=str(uuid.uuid4()),
                order_id=order_id,
                from_status=None,
                to_status=OrderStatus.PLACED.value,
                changed_by_user_id=actor.user_id,
                changed_by_role=actor.role,
                reason="Order placed",
                created_at=now,
            )
        ],
    )

    # Flush order first to serialize response body inside same transaction
    db.add(order)
    db.flush()

    response_model = serialize_order(order, include_eta=False)
    response_json = response_model.model_dump(mode="json")

    idem_record = IdempotencyRecord(
        id=str(uuid.uuid4()),
        customer_id=actor.user_id,
        idempotency_key=idem_key,
        endpoint="POST /api/orders",
        request_hash=req_hash,
        response_status=201,
        response_body=response_json,
        order_id=order.id,
        created_at=now,
    )
    db.add(idem_record)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing_after = order_repo.get_idempotency_record(db, actor.user_id, idem_key)
        if existing_after is not None:
            if existing_after.request_hash != req_hash:
                raise ConflictError(
                    code="IDEMPOTENCY_KEY_REUSED",
                    message="Idempotency-Key was already used with a different request payload",
                )
            return OrderResponse.model_validate(existing_after.response_body), True
        raise

    cache_order_track_meta(
        order_id=order.id,
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        rider_id=None,
    )
    return response_model, False


def get_order(db: Session, actor: CurrentActor, order_id: str) -> OrderResponse:
    order = order_repo.get_order_by_id(db, order_id)
    if order is None:
        raise NotFoundError(code="ORDER_NOT_FOUND", message=f"Order '{order_id}' not found")
    ensure_can_view_order(actor, order)
    return serialize_order(order, include_eta=True)


def get_order_tracking_snapshot(db: Session, actor: CurrentActor, order_id: str) -> dict:
    order = order_repo.get_order_by_id(db, order_id)
    if order is None:
        raise NotFoundError(code="ORDER_NOT_FOUND", message=f"Order '{order_id}' not found")
    ensure_can_view_order(actor, order)
    eta, r_lat, r_lng = compute_order_eta(order)
    return build_tracking_payload(
        order_id=order.id,
        status=order.status,
        rider_id=order.assigned_rider_id,
        lat=r_lat,
        lng=r_lng,
        eta_minutes=eta,
        event_type="snapshot",
    )


def transition_order_status(
    db: Session,
    actor: CurrentActor,
    order_id: str,
    req: OrderStatusUpdateRequest,
) -> OrderResponse:
    """
    Execute an authorized, concurrency-safe order status transition using strict lock ordering:
    Order -> Rider(s) sorted by ID -> RiderOffer(s) sorted by ID -> RiderAssignment.
    When transitioning to READY, writes an OutboxEvent in the SAME transaction (no inline dispatch!).
    """
    target = req.status.value
    outbox_event_id: Optional[str] = None
    dispatch_cycle_to_trigger: Optional[int] = None
    prev_rider_id: Optional[str] = None

    # Step 1: Lock Order row first
    order = order_repo.get_order_for_update(db, order_id)
    if order is None:
        raise NotFoundError(code="ORDER_NOT_FOUND", message=f"Order '{order_id}' not found")

    current = order.status
    prev_rider_id = order.assigned_rider_id

    # Authorization checks per role & ownership
    if target == OrderStatus.CANCELLED.value:
        # Ownership check first
        if actor.role == UserRole.CUSTOMER.value and order.customer_id != actor.user_id:
            raise AuthorizationError(message="Customers can only cancel their own orders")
        if actor.role == UserRole.RESTAURANT.value and order.restaurant_id not in actor.restaurant_ids:
            raise AuthorizationError(message="Restaurants can only cancel their own orders")
        if actor.role == UserRole.RIDER.value:
            raise AuthorizationError(message="Riders are not permitted to cancel orders")

        allowed_from = CANCELLATION_ALLOWED_STATUSES_BY_ROLE.get(actor.role, set())
        if current in (OrderStatus.PICKED_UP.value, OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value):
            raise ConflictError(
                code="INVALID_STATE_TRANSITION",
                message=f"Cannot cancel order in status '{current}'",
                details={"current_status": current, "requested_status": target},
            )
        if current not in allowed_from:
            raise ConflictError(
                code="INVALID_STATE_TRANSITION",
                message=f"Role '{actor.role}' cannot cancel an order in status '{current}'",
                details={"current_status": current, "requested_status": target, "role": actor.role},
            )
    else:
        # Role permission check for forward transitions
        if target in (OrderStatus.ACCEPTED.value, OrderStatus.READY.value):
            if actor.role == UserRole.RESTAURANT.value:
                if order.restaurant_id not in actor.restaurant_ids:
                    raise AuthorizationError(message="Restaurants can only update orders belonging to their restaurant")
            elif actor.role != UserRole.ADMIN.value:
                raise AuthorizationError(message=f"Only the restaurant or admin can mark an order as {target}")

        elif target in (OrderStatus.PICKED_UP.value, OrderStatus.DELIVERED.value):
            if actor.role == UserRole.RIDER.value:
                if not actor.rider_id or order.assigned_rider_id != actor.rider_id:
                    raise AuthorizationError(
                        message=f"Only the assigned rider can mark an order as {target}",
                        code="NOT_ASSIGNED_RIDER",
                    )
            else:
                raise AuthorizationError(
                    message=f"Only the assigned rider can mark an order as {target}",
                    code="RIDER_ROLE_REQUIRED",
                )

        # Validate state transition legality
        if target not in ALLOWED_TRANSITIONS.get(current, set()):
            raise ConflictError(
                code="INVALID_STATE_TRANSITION",
                message=f"Transition from '{current}' to '{target}' is not allowed",
                details={"current_status": current, "requested_status": target},
            )

        # Payment gate: restaurant acceptance strictly requires PAID status
        if target == OrderStatus.ACCEPTED.value and order.payment_status != PaymentStatus.PAID.value:
            raise ConflictError(
                code="PAYMENT_REQUIRED",
                message="Order cannot be accepted before successful payment (payment_status must be PAID)",
                details={"payment_status": order.payment_status},
            )

        # Rider assignment gate for pickup
        if target == OrderStatus.PICKED_UP.value and not order.assigned_rider_id:
            raise ConflictError(
                code="RIDER_NOT_ASSIGNED",
                message="Order cannot be picked up without an assigned rider",
            )

    now = db_utc_now(db)

    # Step 2: Handle side effects under strict lock order (Order -> Rider -> Offer -> Assignment)
    if target == OrderStatus.CANCELLED.value:
        # Peek rider IDs without locking offers/assignments first
        pending_offer_peek = order_repo.get_pending_offer_for_order(db, order.id)
        rider_ids_to_lock: list[str] = []
        if order.assigned_rider_id:
            rider_ids_to_lock.append(order.assigned_rider_id)
        if pending_offer_peek is not None:
            rider_ids_to_lock.append(pending_offer_peek.rider_id)

        locked_riders = actor_repo.get_riders_for_update_sorted(db, rider_ids_to_lock)
        pending_offers = order_repo.get_pending_offers_for_order_for_update(db, order.id)
        for po in pending_offers:
            if po.status == OfferStatus.PENDING.value:
                po.status = OfferStatus.CANCELLED.value
                po.responded_at = now
                po.updated_at = now
                rider_obj = locked_riders.get(po.rider_id)
                if rider_obj and rider_obj.reserved_offers_count > 0:
                    rider_obj.reserved_offers_count -= 1

        active_assignment = order_repo.get_active_assignment_for_order_for_update(db, order.id)
        if active_assignment is not None:
            active_assignment.status = AssignmentStatus.CANCELLED.value
            active_assignment.cancelled_at = now
            rider_obj = locked_riders.get(active_assignment.rider_id)
            if rider_obj and rider_obj.active_assignments_count > 0:
                rider_obj.active_assignments_count -= 1

        order.cancelled_at = now
        order.cancellation_reason = req.reason or f"Cancelled by {actor.role}"
        order.next_dispatch_at = None

    elif target == OrderStatus.ACCEPTED.value:
        order.accepted_at = now

    elif target == OrderStatus.READY.value:
        order.ready_at = now
        order.dispatch_cycle += 1
        order.dispatch_attempts = 0
        order.next_dispatch_at = now
        dispatch_cycle_to_trigger = order.dispatch_cycle

        # Transactional Outbox: enqueue dispatch request atomically with READY state change
        outbox = OutboxEvent(
            id=str(uuid.uuid4()),
            event_type="order.dispatch_requested",
            aggregate_type="order",
            aggregate_id=order.id,
            payload={"order_id": order.id, "dispatch_cycle": order.dispatch_cycle},
            status=OutboxStatus.PENDING.value,
            attempts=0,
            next_attempt_at=now,
            created_at=now,
        )
        db.add(outbox)
        outbox_event_id = outbox.id

    elif target == OrderStatus.PICKED_UP.value:
        order.picked_up_at = now

    elif target == OrderStatus.DELIVERED.value:
        # Lock Rider before Assignment
        locked_rider = actor_repo.get_rider_for_update(db, order.assigned_rider_id) if order.assigned_rider_id else None
        active_assignment = order_repo.get_active_assignment_for_order_for_update(db, order.id)
        if active_assignment is not None:
            active_assignment.status = AssignmentStatus.COMPLETED.value
            active_assignment.completed_at = now
            if locked_rider and locked_rider.active_assignments_count > 0:
                locked_rider.active_assignments_count -= 1
        order.delivered_at = now

    order.status = target
    order.updated_at = now
    db.add(
        OrderStatusHistory(
            id=str(uuid.uuid4()),
            order_id=order.id,
            from_status=current,
            to_status=target,
            changed_by_user_id=actor.user_id,
            changed_by_role=actor.role,
            reason=req.reason,
            created_at=now,
        )
    )

    db.commit()
    db.refresh(order)

    # Post-commit side effects (never hold DB tx during Redis/broker calls)
    cache_order_track_meta(
        order_id=order.id,
        status=order.status,
        pickup_lat=order.pickup_lat,
        pickup_lng=order.pickup_lng,
        delivery_lat=order.delivery_lat,
        delivery_lng=order.delivery_lng,
        rider_id=order.assigned_rider_id,
    )
    if target in (OrderStatus.DELIVERED.value, OrderStatus.CANCELLED.value) and prev_rider_id:
        remove_rider_active_order(prev_rider_id, order.id)

    eta, r_lat, r_lng = compute_order_eta(order)
    publish_tracking_event(
        build_tracking_payload(
            order_id=order.id,
            status=order.status,
            rider_id=order.assigned_rider_id,
            lat=r_lat,
            lng=r_lng,
            eta_minutes=eta,
            event_type="status_changed",
        )
    )

    # Best-effort immediate relay nudge to Celery; Beat outbox relay guarantees delivery even if this fails
    if outbox_event_id is not None and dispatch_cycle_to_trigger is not None:
        try:
            from app.workers.dispatch_tasks import relay_outbox_events_task

            relay_outbox_events_task.delay()
        except Exception as exc:
            logger.warning(
                "Immediate outbox relay trigger failed; periodic relay will retry",
                extra={"order_id": order.id, "outbox_id": outbox_event_id, "error": str(exc)},
            )

    return serialize_order(order, include_eta=True)
