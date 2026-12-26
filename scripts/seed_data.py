"""Seed local development data (admin user + demo actors) directly via SQLAlchemy/Redis."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.actors import Restaurant, Rider, User
from app.models.enums import UserRole
from app.repositories import actor_repo
from app.services.location_service import batch_seed_rider_locations
from app.utils.security import create_access_token, hash_password


def main() -> None:
    db = SessionLocal()
    try:
        admin_email = os.getenv("SEED_ADMIN_EMAIL", "admin@tomato.test")
        admin_password = os.getenv("SEED_ADMIN_PASSWORD", "AdminPass123!")

        admin = actor_repo.get_user_by_email(db, admin_email)
        if admin is None:
            admin = User(
                email=admin_email,
                full_name="Tomato Admin",
                password_hash=hash_password(admin_password),
                role=UserRole.ADMIN.value,
                is_active=True,
            )
            db.add(admin)
            db.flush()
            print(f"Created admin user: {admin_email} / {admin_password}")
        else:
            print(f"Admin user already exists: {admin_email}")

        # Demo restaurant
        rest_email = "restaurant@tomato.test"
        rest_user = actor_repo.get_user_by_email(db, rest_email)
        if rest_user is None:
            rest_user = User(
                email=rest_email,
                full_name="Kolkata Spice House Owner",
                password_hash=hash_password("RestPass123!"),
                role=UserRole.RESTAURANT.value,
                is_active=True,
            )
            db.add(rest_user)
            db.flush()
            restaurant = Restaurant(
                owner_user_id=rest_user.id,
                name="Kolkata Spice House",
                lat=22.5726,
                lng=88.3639,
                is_active=True,
            )
            db.add(restaurant)
            db.flush()
            print(f"Created restaurant owner: {rest_email} / RestPass123! (restaurant_id={restaurant.id})")

        # Demo rider
        rider_email = "rider@tomato.test"
        rider_user = actor_repo.get_user_by_email(db, rider_email)
        if rider_user is None:
            rider_user = User(
                email=rider_email,
                full_name="Demo Rider",
                password_hash=hash_password("RiderPass123!"),
                role=UserRole.RIDER.value,
                is_active=True,
            )
            db.add(rider_user)
            db.flush()
            rider = Rider(user_id=rider_user.id, capacity=2, is_available=True, last_lat=22.5730, last_lng=88.3642)
            db.add(rider)
            db.flush()
            batch_seed_rider_locations([(rider.id, 22.5730, 88.3642)])
            print(f"Created rider: {rider_email} / RiderPass123! (rider_id={rider.id})")

        # Demo customer
        cust_email = "customer@tomato.test"
        cust_user = actor_repo.get_user_by_email(db, cust_email)
        if cust_user is None:
            cust_user = User(
                email=cust_email,
                full_name="Demo Customer",
                password_hash=hash_password("CustPass123!"),
                role=UserRole.CUSTOMER.value,
                is_active=True,
            )
            db.add(cust_user)
            db.flush()
            print(f"Created customer: {cust_email} / CustPass123!")

        db.commit()
        admin_token = create_access_token(admin.id, admin.role)
        print(f"Admin JWT (for /api/admin/metrics): {admin_token}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
