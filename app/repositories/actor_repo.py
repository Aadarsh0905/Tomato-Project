from __future__ import annotations

from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.actors import Restaurant, Rider, User


def get_user_by_email(db: Session, email: str) -> Optional[User]:
    return db.execute(select(User).where(User.email == email.lower().strip())).scalar_one_or_none()


def get_user_by_id(db: Session, user_id: str) -> Optional[User]:
    return db.execute(select(User).where(User.id == user_id)).scalar_one_or_none()


def get_restaurant_by_id(db: Session, restaurant_id: str) -> Optional[Restaurant]:
    return db.execute(select(Restaurant).where(Restaurant.id == restaurant_id)).scalar_one_or_none()


def get_restaurant_ids_for_owner(db: Session, owner_user_id: str) -> list[str]:
    rows = db.execute(select(Restaurant.id).where(Restaurant.owner_user_id == owner_user_id)).scalars().all()
    return list(rows)


def get_rider_by_id(db: Session, rider_id: str) -> Optional[Rider]:
    return db.execute(select(Rider).where(Rider.id == rider_id)).scalar_one_or_none()


def get_rider_by_user_id(db: Session, user_id: str) -> Optional[Rider]:
    return db.execute(select(Rider).where(Rider.user_id == user_id)).scalar_one_or_none()


def get_rider_for_update(db: Session, rider_id: str) -> Optional[Rider]:
    return db.execute(select(Rider).where(Rider.id == rider_id).with_for_update()).scalar_one_or_none()


def get_riders_for_update_sorted(db: Session, rider_ids: list[str]) -> dict[str, Rider]:
    """Lock multiple rider rows in ascending ID order to avoid deadlocks."""
    if not rider_ids:
        return {}
    sorted_ids = sorted(set(rider_ids))
    rows = db.execute(
        select(Rider).where(Rider.id.in_(sorted_ids)).order_by(Rider.id.asc()).with_for_update()
    ).scalars().all()
    return {r.id: r for r in rows}
