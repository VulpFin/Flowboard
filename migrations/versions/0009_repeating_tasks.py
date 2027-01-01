"""repeating tasks

Revision ID: 0009
Revises: 0008
Create Date: 2027-01-01 12:00:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("repeat", sa.String(length=80), nullable=True))
    op.add_column("tasks", sa.Column("repeat_anchor", sa.Date(), nullable=True))
    op.add_column("tasks", sa.Column("repeat_from_id", sa.String(length=36), nullable=True))
    # unique: a task is followed by one next occurrence, however often Done is pressed
    op.create_index("ix_tasks_repeat_from_id", "tasks", ["repeat_from_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_tasks_repeat_from_id", table_name="tasks")
    op.drop_column("tasks", "repeat_from_id")
    op.drop_column("tasks", "repeat_anchor")
    op.drop_column("tasks", "repeat")
