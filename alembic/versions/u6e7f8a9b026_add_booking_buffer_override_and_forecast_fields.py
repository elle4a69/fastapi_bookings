"""Add booking buffer override and minute-level forecast fields.

Revision ID: u6e7f8a9b026
Revises: t5d6e7f8a925
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa


revision = "u6e7f8a9b026"
down_revision = "t5d6e7f8a925"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "bookings",
        sa.Column(
            "ignore_buffers",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "bookings",
        sa.Column("forecast_arrival_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("forecast_start_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "bookings",
        sa.Column("forecast_end_time", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("bookings", "forecast_end_time")
    op.drop_column("bookings", "forecast_start_time")
    op.drop_column("bookings", "forecast_arrival_time")
    op.drop_column("bookings", "ignore_buffers")
