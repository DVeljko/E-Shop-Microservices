from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Enum, Numeric, ForeignKey,UniqueConstraint, Index, text, JSON
from datetime import datetime, timezone
from decimal import Decimal

db = SQLAlchemy()

class Payment(db.Model):

    __table_args__ = (
        Index(
            "uq_active_payment_per_order",
            "order_id",
            unique=True,
            sqlite_where=text(
                "status IN ('pending', 'succeeded')"
            )
        ),
)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(nullable=False)
    user_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    guest_token_hash: Mapped[str | None] = mapped_column(nullable=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    date: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))
    provider_event_id: Mapped[str | None] = mapped_column(nullable=True)
    provider_event_type: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(Enum(
        "pending",
        "failed",
        "succeeded",
        name="payment_status",
        validate_strings=True,
        create_constraint=True
    ), nullable=False)


class Refund(db.Model):
    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payment.id"), nullable=False)
    provider_event_id: Mapped[str | None] = mapped_column(nullable=True)
    provider_event_type: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(Enum(
        "pending",
        "failed",
        "succeeded",
        name="refund_status",
        validate_strings=True,
        create_constraint=True
    ), nullable=False)


class RefundItem(db.Model):

    __table_args__ = (UniqueConstraint("refund_id", "order_item_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    refund_id: Mapped[int] = mapped_column(ForeignKey("refund.id"),nullable=False,index=True)
    order_item_id: Mapped[int] = mapped_column(nullable=False,index=True)
    quantity: Mapped[int] = mapped_column(nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2),nullable=False)

class WebhookEvent(db.Model):
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(unique=True, nullable=False)
    event_type: Mapped[str] = mapped_column(nullable=False)
    payload: Mapped[dict] = mapped_column(JSON,nullable=False)
    status: Mapped[str] = mapped_column(Enum(
        "pending",
        "processed",
        "failed",
        name="webhook_status",
        validate_strings=True,
        create_constraint=True
    ), nullable=False)
    attempts: Mapped[int] = mapped_column(default=0)
    date: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))