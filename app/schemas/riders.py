from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RiderLocationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)
    timestamp: Optional[float] = Field(default=None, description="Optional Unix timestamp in seconds from client")
    client_timestamp: Optional[float] = Field(default=None, description="Alias for timestamp")

    @field_validator("lat", "lng")
    @classmethod
    def check_finite(cls, value: float) -> float:
        import math

        if math.isnan(value) or math.isinf(value):
            raise ValueError("Coordinate must be finite")
        return value

    @property
    def effective_client_ts(self) -> Optional[float]:
        return self.timestamp if self.timestamp is not None else self.client_timestamp


class RiderLocationUpdateResponse(BaseModel):
    rider_id: str
    lat: float
    lng: float
    recorded_at: float
    accepted: bool = True
    stale_ignored: bool = False
    published_orders: int = 0


class RiderOfferItem(BaseModel):
    offer_id: str
    order_id: str
    status: str
    expires_at: datetime
    distance_km: Optional[float] = None
    created_at: Optional[datetime] = None


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferItem]


class OfferAcceptResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    assignment_id: str
    status: str
    order_status: str
    accepted_at: datetime
    idempotent_replay: bool = False


class OfferRejectResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
