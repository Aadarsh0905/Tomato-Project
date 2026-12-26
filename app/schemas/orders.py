from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import OrderStatus


class GeoPoint(BaseModel):
    model_config = ConfigDict(extra="ignore")

    lat: float = Field(..., ge=-90.0, le=90.0)
    lng: float = Field(..., ge=-180.0, le=180.0)


class OrderItemInput(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    item_id: Optional[str] = Field(default=None, max_length=100)
    name: str = Field(..., min_length=1, max_length=255)
    quantity: int = Field(..., gt=0, le=100)
    unit_price: Decimal = Field(..., ge=Decimal("0.01"), le=Decimal("1000000.00"))

    @model_validator(mode="before")
    @classmethod
    def accept_price_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if "unit_price" not in data and "price" in data:
                data["unit_price"] = data["price"]
            if "name" not in data and "item_name" in data:
                data["name"] = data["item_name"]
            if "item_id" not in data and "id" in data:
                data["item_id"] = str(data["id"])
        return data

    @field_validator("unit_price", mode="before")
    @classmethod
    def validate_price(cls, value: Any) -> Decimal:
        try:
            dec = Decimal(str(value))
        except Exception as exc:
            raise ValueError("unit_price must be a valid decimal number") from exc
        if dec.is_nan() or dec.is_infinite():
            raise ValueError("unit_price must be finite")
        return dec


class CreateOrderRequest(BaseModel):
    # Ignore unknown client fields like client-supplied "total" (we ALWAYS calculate server-side)
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    restaurant_id: str = Field(..., min_length=1, max_length=64)
    items: list[OrderItemInput] = Field(..., min_length=1, max_length=100)
    delivery_lat: float = Field(..., ge=-90.0, le=90.0)
    delivery_lng: float = Field(..., ge=-180.0, le=180.0)
    pickup_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    pickup_lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    delivery_address: Optional[str] = Field(default=None, max_length=500)
    notes: Optional[str] = Field(default=None, max_length=1000)

    @model_validator(mode="before")
    @classmethod
    def accept_coordinate_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            # Support nested dropoff / delivery_location / delivery objects
            for alias in ("delivery_location", "dropoff", "dropoff_location", "customer_location"):
                nested = data.get(alias)
                if isinstance(nested, dict):
                    if "delivery_lat" not in data and "lat" in nested:
                        data["delivery_lat"] = nested["lat"]
                    if "delivery_lng" not in data and "lng" in nested:
                        data["delivery_lng"] = nested["lng"]
                    elif "delivery_lng" not in data and "lon" in nested:
                        data["delivery_lng"] = nested["lon"]
            # Support nested pickup / pickup_location
            for alias in ("pickup_location", "pickup"):
                nested = data.get(alias)
                if isinstance(nested, dict):
                    if "pickup_lat" not in data and "lat" in nested:
                        data["pickup_lat"] = nested["lat"]
                    if "pickup_lng" not in data and "lng" in nested:
                        data["pickup_lng"] = nested["lng"]
            # Flat aliases
            if "delivery_lat" not in data and "lat" in data:
                data["delivery_lat"] = data["lat"]
            if "delivery_lng" not in data and "lng" in data:
                data["delivery_lng"] = data["lng"]
        return data


class OrderStatusUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: OrderStatus
    reason: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def accept_status_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            if "status" not in data:
                for alias in ("new_status", "to_status", "state"):
                    if alias in data:
                        data["status"] = data[alias]
                        break
            if isinstance(data.get("status"), str):
                data["status"] = data["status"].strip().upper()
        return data


class OrderItemResponse(BaseModel):
    id: str
    item_id: str
    name: str
    quantity: int
    unit_price: float
    line_total: float


class OrderStatusHistoryResponse(BaseModel):
    from_status: Optional[str]
    to_status: str
    changed_by_role: Optional[str]
    reason: Optional[str]
    created_at: datetime


class OrderResponse(BaseModel):
    id: str
    status: str
    total: float
    subtotal: float
    delivery_fee: float
    currency: str = "INR"
    payment_status: str
    customer_id: str
    restaurant_id: str
    assigned_rider_id: Optional[str] = None
    pickup_lat: float
    pickup_lng: float
    delivery_lat: float
    delivery_lng: float
    delivery_address: Optional[str] = None
    notes: Optional[str] = None
    eta_minutes: Optional[float] = None
    placed_at: datetime
    paid_at: Optional[datetime] = None
    accepted_at: Optional[datetime] = None
    ready_at: Optional[datetime] = None
    picked_up_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    cancellation_reason: Optional[str] = None
    items: list[OrderItemResponse] = Field(default_factory=list)
    status_history: list[OrderStatusHistoryResponse] = Field(default_factory=list)
