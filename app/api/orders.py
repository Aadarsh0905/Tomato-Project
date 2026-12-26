from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, Response, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import CurrentActor, get_current_actor
from app.schemas.orders import CreateOrderRequest, OrderResponse, OrderStatusUpdateRequest
from app.services import order_service
from app.utils.rate_limit import check_rate_limit

router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
def create_order(
    payload: CreateOrderRequest,
    response: Response,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """Create a new order. Requires Idempotency-Key header scoped to the customer."""
    check_rate_limit(actor.user_id, "orders")
    order_resp, is_replay = order_service.create_order(db, actor, payload, idempotency_key)
    if is_replay:
        response.status_code = status.HTTP_200_OK
        response.headers["X-Idempotent-Replay"] = "true"
    return order_resp


@router.get("/{id}", response_model=OrderResponse, status_code=status.HTTP_200_OK)
def get_order(
    id: str,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """Retrieve full order details for an authorized actor."""
    check_rate_limit(actor.user_id, "default")
    return order_service.get_order(db, actor, id)


@router.post("/{id}/status", response_model=OrderResponse, status_code=status.HTTP_200_OK)
def update_order_status(
    id: str,
    payload: OrderStatusUpdateRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OrderResponse:
    """Transition an order status following the strict state machine and role rules."""
    check_rate_limit(actor.user_id, "orders")
    return order_service.transition_order_status(db, actor, id, payload)
