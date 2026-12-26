from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.exceptions import NotFoundError
from app.schemas.common import EvalActorsRequest, EvalActorsResponse
from app.services import auth_service

router = APIRouter(prefix="/api/eval", tags=["Evaluation"])


@router.post("/actors", response_model=EvalActorsResponse, status_code=status.HTTP_200_OK)
def create_eval_actors(
    payload: EvalActorsRequest,
    db: Session = Depends(get_db),
) -> EvalActorsResponse:
    """
    Bootstrap persisted riders, restaurants, and customers with valid JWTs and fresh Redis locations.
    Enabled only when ENABLE_EVAL_ENDPOINTS=true; otherwise returns HTTP 404.
    """
    if not settings.enable_eval_endpoints:
        raise NotFoundError(code="NOT_FOUND", message="Evaluation endpoints are disabled")
    return auth_service.create_eval_actors(db, payload)
