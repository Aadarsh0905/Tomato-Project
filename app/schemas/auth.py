from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


PublicRole = Literal["CUSTOMER", "RESTAURANT", "RIDER"]


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(..., min_length=1, max_length=200)
    role: PublicRole = "CUSTOMER"
    # Optional fields when registering as RIDER or RESTAURANT
    rider_capacity: Optional[int] = Field(default=2, ge=1, le=10)
    restaurant_name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    restaurant_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    restaurant_lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)

    @field_validator("role", mode="before")
    @classmethod
    def normalize_role(cls, value: str) -> str:
        if isinstance(value, str):
            upper = value.strip().upper()
            if upper == "ADMIN":
                raise ValueError("Public registration cannot create ADMIN accounts")
            return upper
        return value


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user_id: str
    role: str
    rider_id: Optional[str] = None
    restaurant_ids: list[str] = Field(default_factory=list)
