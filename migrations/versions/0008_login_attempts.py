"""count failed password sign-ins

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-30 22:00:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "login_attempts",
        sa.Column("name_key", sa.String(length=64), nullable=False),
        sa.Column("address_key", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_login_attempts_name", "login_attempts", ["name_key", "created_at"], unique=False)
    op.create_index("ix_login_attempts_address", "login_attempts", ["address_key", "created_at"], unique=False)
    op.create_index("ix_login_attempts_created", "login_attempts", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_table("login_attempts")
