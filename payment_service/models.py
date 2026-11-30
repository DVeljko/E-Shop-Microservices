from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Enum, Numeric
from datetime import datetime, timezone
from decimal import Decimal

db = SQLAlchemy()

class Payment(db.Model):

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(nullable=False)
    user_id: Mapped[int | None] = mapped_column(nullable=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    date: Mapped[datetime] = mapped_column(default=lambda: datetime.now(timezone.utc))
    status: Mapped[str] = mapped_column(Enum(
        "pending",
        "failed",
        "succeeded",
        name="payment_status",
        validate_strings=True,
        create_constraint=True
    ), nullable=False)

