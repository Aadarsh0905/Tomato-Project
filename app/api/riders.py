from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import CurrentActor, get_current_actor, get_current_actor_fast
from app.exceptions import AuthorizationError
from app.models.enums import UserRole
from app.schemas.riders import (
    OfferAcceptResponse,
    OfferRejectResponse,
    RiderLocationUpdateRequest,
    RiderLocationUpdateResponse,
    RiderOffersResponse,
)
from app.services import dispatch_service, location_service
from app.utils.rate_limit import check_rate_limit

router = APIRouter(prefix="/api/riders", tags=["Riders"])


def _ensure_rider_self(actor: CurrentActor, rider_id: str) -> None:
    if actor.role == UserRole.ADMIN.value:
        return
    if actor.role != UserRole.RIDER.value or actor.rider_id != rider_id:
        raise AuthorizationError(
            code="RIDER_OWNERSHIP_REQUIRED",
            message="You can only access or modify your own rider resource",
        )


@router.post("/{id}/location", response_model=RiderLocationUpdateResponse, status_code=status.HTTP_200_OK)
def update_location(
    id: str,
    payload: RiderLocationUpdateRequest,
    actor: CurrentActor = Depends(get_current_actor_fast),
) -> RiderLocationUpdateResponse:
    """Ingest high-frequency rider GPS location ping into Redis GEO (no DB write per ping)."""
    _ensure_rider_self(actor, id)
    check_rate_limit(actor.rider_id or actor.user_id, "location")
    result = location_service.update_rider_location(
        rider_id=id,
        lat=payload.lat,
        lng=payload.lng,
        client_ts=payload.effective_client_ts,
    )
    return RiderLocationUpdateResponse(**result)


@router.get("/{id}/offers", response_model=RiderOffersResponse, status_code=status.HTTP_200_OK)
def get_offers(
    id: str,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> RiderOffersResponse:
    """Return currently valid PENDING offers belonging to the authenticated rider."""
    _ensure_rider_self(actor, id)
    check_rate_limit(actor.rider_id or actor.user_id, "default")
    return dispatch_service.list_rider_offers(db, id)


@router.post("/{id}/offers/{offerId}/accept", response_model=OfferAcceptResponse, status_code=status.HTTP_200_OK)
def accept_offer(
    id: str,
    offerId: str,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OfferAcceptResponse:
    """Atomically accept a pending dispatch offer assigned to the authenticated rider."""
    _ensure_rider_self(actor, id)
    check_rate_limit(actor.rider_id or actor.user_id, "default")
    return dispatch_service.accept_offer(db, rider_id=id, offer_id=offerId)


@router.post("/{id}/offers/{offerId}/reject", response_model=OfferRejectResponse, status_code=status.HTTP_200_OK)
def reject_offer(
    id: str,
    offerId: str,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> OfferRejectResponse:
    """Explicitly reject a pending dispatch offer and trigger re-dispatch."""
    _ensure_rider_self(actor, id)
    check_rate_limit(actor.rider_id or actor.user_id, "default")
    return dispatch_service.reject_offer(db, rider_id=id, offer_id=offerId)
