from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import CurrentActor, get_current_actor
from app.schemas.common import SupportAskRequest, SupportAskResponse
from app.services import support_service
from app.utils.rate_limit import check_rate_limit

router = APIRouter(prefix="/api/support", tags=["AI Support"])


@router.post("/ask", response_model=SupportAskResponse, status_code=status.HTTP_200_OK)
async def ask_support(
    payload: SupportAskRequest,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> SupportAskResponse:
    """Answer grounded order questions using authorized read-only tools and LLM tool calling."""
    check_rate_limit(actor.user_id, "support")
    return await support_service.ask_support(
        db=db,
        actor=actor,
        order_id=payload.order_id,
        question=payload.question,
    )
