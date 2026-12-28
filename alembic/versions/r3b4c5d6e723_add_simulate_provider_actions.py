"""Add simulate_provider_actions column to simulation_sessions.

Revision ID: r3b4c5d6e723
Revises: q2a3b4c5d622
Create Date: 2026-12-28
"""

from alembic import op
import sqlalchemy as sa


revision = "r3b4c5d6e723"
down_revision = "q2a3b4c5d622"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "simulate_provider_actions",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    op.drop_column("simulation_sessions", "simulate_provider_actions")
