from __future__ import annotations

import secrets
import uuid

from sqlalchemy.orm import Session

from app.config import settings
from app.exceptions import AuthenticationError, ConflictError
from app.models.actors import Restaurant, Rider, User
from app.models.enums import UserRole
from app.repositories import actor_repo
from app.schemas.auth import LoginRequest, RegisterRequest, TokenResponse
from app.schemas.common import EvalActorsRequest, EvalActorsResponse, EvalRiderActor, EvalSimpleActor
from app.services.location_service import batch_seed_rider_locations
from app.utils.geo import offset_coordinates
from app.utils.security import create_access_token, hash_password, verify_password


def register_user(db: Session, req: RegisterRequest) -> TokenResponse:
    existing = actor_repo.get_user_by_email(db, req.email)
    if existing is not None:
        raise ConflictError(message="An account with this email already exists", code="EMAIL_ALREADY_EXISTS")

    if req.role == UserRole.ADMIN.value:
        raise ConflictError(message="Public registration cannot create ADMIN accounts", code="INVALID_ROLE")

    user = User(
        email=req.email.lower().strip(),
        full_name=req.full_name.strip(),
        password_hash=hash_password(req.password),
        role=req.role,
        is_active=True,
    )
    db.add(user)
    db.flush()

    rider_id = None
    restaurant_ids: list[str] = []

    if req.role == UserRole.RIDER.value:
        rider = Rider(
            user_id=user.id,
            capacity=req.rider_capacity or 2,
            is_available=True,
        )
        db.add(rider)
        db.flush()
        rider_id = rider.id

    elif req.role == UserRole.RESTAURANT.value:
        if req.restaurant_lat is not None and req.restaurant_lng is not None:
            restaurant = Restaurant(
                owner_user_id=user.id,
                name=(req.restaurant_name or f"{req.full_name}'s Kitchen").strip(),
                lat=req.restaurant_lat,
                lng=req.restaurant_lng,
                is_active=True,
            )
            db.add(restaurant)
            db.flush()
            restaurant_ids.append(restaurant.id)

    db.commit()

    token = create_access_token(
        subject_user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_ids=restaurant_ids,
    )
    return TokenResponse(
        access_token=token,
        expires_in=settings.access_token_expire_minutes * 60,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_ids=restaurant_ids,
    )


def login_user(db: Session, req: LoginRequest) -> TokenResponse:
    user = actor_repo.get_user_by_email(db, req.email)
    if user is None or not user.is_active or not verify_password(req.password, user.password_hash):
        raise AuthenticationError(message="Invalid email or password", code="INVALID_CREDENTIALS")

    rider_id = None
    restaurant_ids: list[str] = []
    if user.role == UserRole.RIDER.value:
        rider = actor_repo.get_rider_by_user_id(db, user.id)
        rider_id = rider.id if rider else None
    elif user.role == UserRole.RESTAURANT.value:
        restaurant_ids = actor_repo.get_restaurant_ids_for_owner(db, user.id)

    token = create_access_token(
        subject_user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_ids=restaurant_ids,
    )
    return TokenResponse(
        access_token=token,
        expires_in=settings.access_token_expire_minutes * 60,
        user_id=user.id,
        role=user.role,
        rider_id=rider_id,
        restaurant_ids=restaurant_ids,
    )


def create_eval_actors(db: Session, req: EvalActorsRequest) -> EvalActorsResponse:
    """
    Batch-create unique riders, restaurants, and customers near the specified coordinate.
    Seeds fresh Redis GEO coordinates and last-seen timestamps so riders start online.
    Uses a single CSPRNG bcrypt password hash per batch for fast bootstrap (< 1 second).
    """
    batch_tag = uuid.uuid4().hex[:10]
    shared_pw_hash = hash_password(secrets.token_urlsafe(32))

    users_to_insert: list[User] = []
    riders_to_insert: list[Rider] = []
    restaurants_to_insert: list[Restaurant] = []
    rider_locations: list[tuple[str, float, float]] = []

    rider_outputs: list[EvalRiderActor] = []
    restaurant_outputs: list[EvalSimpleActor] = []
    customer_outputs: list[EvalSimpleActor] = []

    base_lat = req.near.lat
    base_lng = req.near.lng

    # Spread riders in a tight deterministic grid/ring near base coordinates (~0.05 - 1.5 km)
    for i in range(req.riders):
        user_id = str(uuid.uuid4())
        rider_id = str(uuid.uuid4())
        north_km = ((i % 10) - 4.5) * 0.12
        east_km = (((i // 10) % 10) - 4.5) * 0.12
        r_lat, r_lng = offset_coordinates(base_lat, base_lng, north_km, east_km)

        users_to_insert.append(
            User(
                id=user_id,
                email=f"eval_rider_{batch_tag}_{i}@tomato.local",
                full_name=f"Eval Rider {batch_tag}-{i}",
                password_hash=shared_pw_hash,
                role=UserRole.RIDER.value,
                is_active=True,
            )
        )
        riders_to_insert.append(
            Rider(
                id=rider_id,
                user_id=user_id,
                capacity=req.rider_capacity,
                active_assignments_count=0,
                reserved_offers_count=0,
                is_available=True,
                last_lat=r_lat,
                last_lng=r_lng,
            )
        )
        rider_locations.append((rider_id, r_lat, r_lng))
        token = create_access_token(
            subject_user_id=user_id,
            role=UserRole.RIDER.value,
            rider_id=rider_id,
        )
        rider_outputs.append(EvalRiderActor(id=rider_id, token=token, capacity=req.rider_capacity))

    # Restaurants near base coordinates (~0.0 - 0.8 km)
    for i in range(req.restaurants):
        owner_id = str(uuid.uuid4())
        rest_id = str(uuid.uuid4())
        north_km = ((i % 5) - 2.0) * 0.15
        east_km = (((i // 5) % 5) - 1.0) * 0.15
        rest_lat, rest_lng = offset_coordinates(base_lat, base_lng, north_km, east_km)

        users_to_insert.append(
            User(
                id=owner_id,
                email=f"eval_rest_{batch_tag}_{i}@tomato.local",
                full_name=f"Eval Restaurant Owner {batch_tag}-{i}",
                password_hash=shared_pw_hash,
                role=UserRole.RESTAURANT.value,
                is_active=True,
            )
        )
        restaurants_to_insert.append(
            Restaurant(
                id=rest_id,
                owner_user_id=owner_id,
                name=f"Eval Kitchen {batch_tag}-{i}",
                lat=rest_lat,
                lng=rest_lng,
                is_active=True,
            )
        )
        token = create_access_token(
            subject_user_id=owner_id,
            role=UserRole.RESTAURANT.value,
            restaurant_ids=[rest_id],
        )
        restaurant_outputs.append(EvalSimpleActor(id=rest_id, token=token))

    # Customers
    for i in range(req.customers):
        cust_id = str(uuid.uuid4())
        users_to_insert.append(
            User(
                id=cust_id,
                email=f"eval_cust_{batch_tag}_{i}@tomato.local",
                full_name=f"Eval Customer {batch_tag}-{i}",
                password_hash=shared_pw_hash,
                role=UserRole.CUSTOMER.value,
                is_active=True,
            )
        )
        token = create_access_token(
            subject_user_id=cust_id,
            role=UserRole.CUSTOMER.value,
        )
        customer_outputs.append(EvalSimpleActor(id=cust_id, token=token))

    # Batch DB insertion (parents first, then children)
    db.bulk_save_objects(users_to_insert)
    db.flush()
    if riders_to_insert:
        db.bulk_save_objects(riders_to_insert)
    if restaurants_to_insert:
        db.bulk_save_objects(restaurants_to_insert)
    db.commit()

    # Pipeline Redis GEO seeding
    if rider_locations:
        batch_seed_rider_locations(rider_locations)

    return EvalActorsResponse(
        riders=rider_outputs,
        restaurants=restaurant_outputs,
        customers=customer_outputs,
    )
