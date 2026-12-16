from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, mapped_column
from datetime import datetime, timezone
from sqlalchemy import DateTime, Numeric, Enum
from typing import Optional
from decimal import Decimal


db = SQLAlchemy()

class Shipping(db.Model):
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(unique=True, nullable=False)
    carrier: Mapped[str] = mapped_column(nullable=True)
    shipping_method: Mapped[str] = mapped_column(Enum(
        "standard",
        "express",
        "free",
        name="shipping_method_enum",
        create_constraint=True,
        validate_strings=True
        ),
        nullable=False
    )
    shipping_cost: Mapped[Decimal] = mapped_column(Numeric(10,2), nullable=False)
    tracking_number: Mapped[str] = mapped_column(unique=True, nullable=False)
    tracking_shipment_status: Mapped[str] = mapped_column(Enum(
        "pending",
        "processing",
        "in_transit",
        "out_for_delivery",
        "delivered",
        "available_for_pickup",
        "failed_delivery",
        "delayed",
        "cancelled",
        name="tracking_status",
        create_constraint=True,
        validate_strings=True
        ),
        default="pending",
        nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    shipped_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
