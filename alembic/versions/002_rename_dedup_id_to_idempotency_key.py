"""rename dedup_id to idempotency_key

Revision ID: 002
Revises: 001
Create Date: 2026-11-30

"""
from typing import Sequence, Union

from alembic import op
from sqlalchemy import text


revision: str = "002"
down_revision: Union[str, Sequence[str], None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    has_old = conn.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'bookings'
              AND column_name = 'dedup_id'
            """
        )
    ).first()
    if not has_old:
        return

    op.execute(text("ALTER TABLE bookings RENAME COLUMN dedup_id TO idempotency_key"))
    op.execute(
        text(
            "ALTER INDEX IF EXISTS user_dedup_idx RENAME TO user_idempotency_key_idx"
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    has_new = conn.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'bookings'
              AND column_name = 'idempotency_key'
            """
        )
    ).first()
    if not has_new:
        return

    op.execute(text("ALTER TABLE bookings RENAME COLUMN idempotency_key TO dedup_id"))
    op.execute(
        text(
            "ALTER INDEX IF EXISTS user_idempotency_key_idx RENAME TO user_dedup_idx"
        )
    )
