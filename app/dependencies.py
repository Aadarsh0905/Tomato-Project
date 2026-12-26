from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from app.database import get_db
from app.exceptions import AuthenticationError, AuthorizationError
from app.models.actors import Rider, User
from app.models.enums import UserRole
from app.repositories import actor_repo
from app.utils.security import decode_access_token


@dataclass
class CurrentActor:
    user_id: str
    role: str
    rider_id: Optional[str] = None
    restaurant_ids: list[str] = field(default_factory=list)


def _extract_bearer_token(authorization: Optional[str]) -> str:
    if not authorization:
        raise AuthenticationError(message="Missing Authorization header", code="MISSING_TOKEN")
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthenticationError(message="Invalid Authorization header format. Expected 'Bearer <token>'", code="INVALID_AUTH_HEADER")
    return parts[1].strip()


def get_current_actor_fast(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
) -> CurrentActor:
    """
    Zero-DB-hit JWT actor extraction for high-frequency endpoints like rider location pings.
    Verifies cryptographic signature, issuer, and expiry strictly using the signed token claims.
    """
    token = _extract_bearer_token(authorization)
    payload = decode_access_token(token)

    user_id = payload.get("sub")
    role = payload.get("role")
    if not user_id or not role:
        raise AuthenticationError(message="Token missing required claims", code="INVALID_TOKEN")

    return CurrentActor(
        user_id=user_id,
        role=role,
        rider_id=payload.get("rider_id"),
        restaurant_ids=list(payload.get("restaurant_ids") or []),
    )


def get_current_actor(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> CurrentActor:
    token = _extract_bearer_token(authorization)
    payload = decode_access_token(token)

    user_id = payload.get("sub")
    role = payload.get("role")
    if not user_id or not role:
        raise AuthenticationError(message="Token missing required claims", code="INVALID_TOKEN")

    # Fast Redis cache for active user check to reduce DB pool pressure under burst load
    from app.redis_client import get_redis_client

    cache_key = f"auth:user_active:{user_id}"
    cached_role: Optional[str] = None
    try:
        cached_role = get_redis_client().get(cache_key)
    except Exception:
        cached_role = None

    if cached_role == "0":
        raise AuthenticationError(message="User account not found or inactive", code="USER_INACTIVE")

    if cached_role is None:
        user: Optional[User] = actor_repo.get_user_by_id(db, user_id)
        if user is None or not user.is_active:
            try:
                get_redis_client().set(cache_key, "0", ex=15)
            except Exception:
                pass
            raise AuthenticationError(message="User account not found or inactive", code="USER_INACTIVE")
        cached_role = user.role
        try:
            get_redis_client().set(cache_key, cached_role, ex=60)
        except Exception:
            pass

    rider_id: Optional[str] = payload.get("rider_id")
    if cached_role == UserRole.RIDER.value and not rider_id:
        rider: Optional[Rider] = actor_repo.get_rider_by_user_id(db, user_id)
        rider_id = rider.id if rider else None

    restaurant_ids: list[str]
    if cached_role == UserRole.RESTAURANT.value:
        if "restaurant_ids" in payload and payload.get("restaurant_ids") is not None:
            restaurant_ids = list(payload["restaurant_ids"])
        else:
            restaurant_ids = actor_repo.get_restaurant_ids_for_owner(db, user_id)
    else:
        restaurant_ids = []

    return CurrentActor(
        user_id=user_id,
        role=cached_role,
        rider_id=rider_id,
        restaurant_ids=restaurant_ids,
    )


def require_roles(*allowed_roles: str):
    def dependency(actor: CurrentActor = Depends(get_current_actor)) -> CurrentActor:
        if actor.role not in allowed_roles:
            raise AuthorizationError(
                message=f"Role '{actor.role}' is not permitted to access this resource",
                details={"required_roles": list(allowed_roles)},
            )
        return actor

    return dependency
