from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class PaymentWebhookData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order_id: str = Field(..., min_length=1, max_length=64)
    amount: Decimal = Field(..., ge=Decimal("0.00"))
    currency: str = Field(default="INR", max_length=8)


class PaymentWebhookPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(..., min_length=1, max_length=255)
    type: str = Field(..., min_length=1, max_length=100)
    data: PaymentWebhookData


class PaymentWebhookResponse(BaseModel):
    received: bool = True
    event_id: str
    order_id: str
    payment_status: str
    idempotent_replay: bool = False


class SupportAskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1, max_length=64)
    question: str = Field(..., min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    answer: str
    order_id: str
    status: str
    eta_minutes: Optional[float] = None
    delay_reason: str
    sources: list[str]
    mode: str = "fallback"  # "llm" or "fallback"
    provider: Optional[str] = None


class EvalNearPoint(BaseModel):
    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)


class EvalActorsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    riders: int = Field(default=10, ge=0, le=500)
    restaurants: int = Field(default=5, ge=0, le=200)
    customers: int = Field(default=10, ge=0, le=500)
    near: EvalNearPoint
    rider_capacity: int = Field(default=2, ge=1, le=10)


class EvalRiderActor(BaseModel):
    id: str
    token: str
    capacity: int


class EvalSimpleActor(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRiderActor]
    restaurants: list[EvalSimpleActor]
    customers: list[EvalSimpleActor]


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    timestamp: datetime


class ReadinessResponse(BaseModel):
    status: str
    checks: dict[str, Any]
    timestamp: datetime
