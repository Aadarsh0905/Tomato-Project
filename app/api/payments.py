from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.common import PaymentWebhookResponse
from app.services import payment_service

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post("/webhook", response_model=PaymentWebhookResponse, status_code=status.HTTP_200_OK)
async def payment_webhook(
    request: Request,
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
) -> PaymentWebhookResponse:
    """
    Process signed payment webhooks using exact raw request bytes for HMAC-SHA256 verification.
    Header: X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256>
    Signed payload: <timestamp>.<raw request body>
    """
    raw_body = await request.body()
    return payment_service.process_payment_webhook(
        db=db,
        raw_body=raw_body,
        signature_header=x_signature,
    )
