from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.enums import AssignmentStatus, OfferStatus, generate_uuid, utc_now


class RiderOffer(Base):
    __tablename__ = "rider_offers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    rider_id: Mapped[str] = mapped_column(String(36), ForeignKey("riders.id", ondelete="CASCADE"), nullable=False, index=True)
    dispatch_cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=OfferStatus.PENDING.value, index=True)
    distance_km: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    responded_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'EXPIRED', 'REJECTED', 'CANCELLED')",
            name="ck_rider_offers_status_valid",
        ),
        # At most one PENDING offer per order at the database level
        Index(
            "uq_rider_offers_one_pending_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_rider_offers_rider_status_expires", "rider_id", "status", "expires_at"),
        Index("ix_rider_offers_status_expires", "status", "expires_at"),
        Index("ix_rider_offers_order_rider_cycle", "order_id", "rider_id", "dispatch_cycle"),
    )


class RiderAssignment(Base):
    __tablename__ = "rider_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    order_id: Mapped[str] = mapped_column(String(36), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True)
    rider_id: Mapped[str] = mapped_column(String(36), ForeignKey("riders.id", ondelete="CASCADE"), nullable=False, index=True)
    offer_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("rider_offers.id", ondelete="SET NULL"), unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=AssignmentStatus.ACTIVE.value, index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now())
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE', 'COMPLETED', 'CANCELLED')",
            name="ck_rider_assignments_status_valid",
        ),
        # At most one ACTIVE assignment per order at the database level
        Index(
            "uq_rider_assignments_one_active_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index("ix_rider_assignments_rider_status", "rider_id", "status"),
    )
