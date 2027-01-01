"""Add booking lifecycle timestamps, booking version, and provider schedule_version columns.

Revision ID: s4c5d6e7f824
Revises: r3b4c5d6e723
Create Date: 2026-12-31
"""

from alembic import op
import sqlalchemy as sa


revision = "s4c5d6e7f824"
down_revision = "r3b4c5d6e723"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bookings",
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.add_column(
        "bookings",
        sa.Column("actual_arrival_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("actual_start_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("actual_end_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("no_show_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "providers",
        sa.Column(
            "schedule_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )


def downgrade() -> None:
    op.drop_column("providers", "schedule_version")
    op.drop_column("bookings", "no_show_at")
    op.drop_column("bookings", "completed_at")
    op.drop_column("bookings", "cancelled_at")
    op.drop_column("bookings", "actual_end_time")
    op.drop_column("bookings", "actual_start_time")
    op.drop_column("bookings", "actual_arrival_time")
    op.drop_column("bookings", "version")
