"""add_web_push_and_call_signals

Revision ID: a7c4e9d2f501
Revises: f3b1a8d4c902
Create Date: 2026-12-12 09:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a7c4e9d2f501"
down_revision: Union[str, Sequence[str], None] = "f3b1a8d4c902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "web_push_subscriptions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("endpoint", sa.Text(), nullable=False),
        sa.Column("endpoint_hash", sa.String(length=64), nullable=False),
        sa.Column("p256dh", sa.String(length=255), nullable=False),
        sa.Column("auth", sa.String(length=255), nullable=False),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "failed_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "endpoint_hash",
            name="uq_web_push_subscriptions_tenant_user_endpoint_hash",
        ),
    )
    op.create_index("ix_web_push_subscriptions_id", "web_push_subscriptions", ["id"], unique=False)
    op.create_index(
        "ix_web_push_subscriptions_tenant_id",
        "web_push_subscriptions",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_web_push_subscriptions_user_id",
        "web_push_subscriptions",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        "ix_web_push_subscriptions_endpoint_hash",
        "web_push_subscriptions",
        ["endpoint_hash"],
        unique=False,
    )

    op.create_table(
        "arrival_call_signals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("arrival_session_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("call_id", sa.String(length=64), nullable=False),
        sa.Column("sender_role", sa.String(length=16), nullable=False),
        sa.Column("signal_type", sa.String(length=32), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["arrival_session_id"],
            ["sms_arrival_sessions.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_arrival_call_signals_id", "arrival_call_signals", ["id"], unique=False)
    op.create_index(
        "ix_arrival_call_signals_arrival_session_id",
        "arrival_call_signals",
        ["arrival_session_id"],
        unique=False,
    )
    op.create_index(
        "ix_arrival_call_signals_tenant_id",
        "arrival_call_signals",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_arrival_call_signals_call_id",
        "arrival_call_signals",
        ["call_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_arrival_call_signals_call_id", table_name="arrival_call_signals")
    op.drop_index("ix_arrival_call_signals_tenant_id", table_name="arrival_call_signals")
    op.drop_index("ix_arrival_call_signals_arrival_session_id", table_name="arrival_call_signals")
    op.drop_index("ix_arrival_call_signals_id", table_name="arrival_call_signals")
    op.drop_table("arrival_call_signals")

    op.drop_index("ix_web_push_subscriptions_endpoint_hash", table_name="web_push_subscriptions")
    op.drop_index("ix_web_push_subscriptions_user_id", table_name="web_push_subscriptions")
    op.drop_index("ix_web_push_subscriptions_tenant_id", table_name="web_push_subscriptions")
    op.drop_index("ix_web_push_subscriptions_id", table_name="web_push_subscriptions")
    op.drop_table("web_push_subscriptions")
