from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.dependencies import CurrentActor, get_current_actor
from app.services import order_service, tracking_service

router = APIRouter(prefix="/api/orders", tags=["Tracking"])


@router.get("/{id}/track")
async def track_order(
    id: str,
    request: Request,
    actor: CurrentActor = Depends(get_current_actor),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream real-time order tracking updates over Server-Sent Events (SSE)."""
    initial_snapshot = order_service.get_order_tracking_snapshot(db, actor, id)
    # Explicitly close DB session early before opening long-lived SSE stream
    db.close()

    headers = {
        "Cache-Control": "no-cache, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",  # Disable proxy buffering on Nginx/Render/Railway
    }
    return StreamingResponse(
        tracking_service.stream_order_tracking(
            order_id=id,
            initial_snapshot=initial_snapshot,
            request=request,
        ),
        media_type="text/event-stream",
        headers=headers,
    )
