"""Create booking_idempotency_keys table for POST /api/v1/bookings retry safety.

Revision ID: 0005_booking_idempotency_keys
Revises: 0004_webhooks_and_outbox
Create Date: 2026-12-03 18:05:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_booking_idempotency_keys"
down_revision: str | Sequence[str] | None = "0004_webhooks_and_outbox"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "booking_idempotency_keys",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("response_payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["booking_id"],
            ["bookings.id"],
            name=op.f("fk_booking_idempotency_keys_booking_id_bookings"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_booking_idempotency_keys_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_booking_idempotency_keys")),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_booking_idem_user_key"),
    )
    op.create_index(
        op.f("ix_booking_idempotency_keys_user_id"),
        "booking_idempotency_keys",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    with op.batch_alter_table("booking_idempotency_keys") as batch_op:
        batch_op.drop_index(op.f("ix_booking_idempotency_keys_user_id"))
    op.drop_table("booking_idempotency_keys")
