"""Add booking_lifecycle_corrections and operator_scheduled_actions tables for Phase 6.

Revision ID: x9b0c1d2e329
Revises: w8a9b0c1d228
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa


revision = "x9b0c1d2e329"
down_revision = "w8a9b0c1d228"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_lifecycle_corrections",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("field_name", sa.String(length=32), nullable=False),
        sa.Column("previous_value", sa.DateTime(timezone=True), nullable=True),
        sa.Column("corrected_value", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("actor_user_id", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_lifecycle_correction_tenant_idempotency",
        ),
    )
    op.create_index(
        op.f("ix_booking_lifecycle_corrections_id"),
        "booking_lifecycle_corrections",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_lifecycle_corrections_tenant_id"),
        "booking_lifecycle_corrections",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_lifecycle_corrections_booking_id"),
        "booking_lifecycle_corrections",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_lifecycle_corrections_field_name"),
        "booking_lifecycle_corrections",
        ["field_name"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_lifecycle_corrections_actor_user_id"),
        "booking_lifecycle_corrections",
        ["actor_user_id"],
        unique=False,
    )
    op.create_index(
        "ix_booking_lifecycle_corrections_booking_recorded",
        "booking_lifecycle_corrections",
        ["booking_id", "recorded_at"],
        unique=False,
    )

    op.create_table(
        "operator_scheduled_actions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=True),
        sa.Column("booking_id", sa.Integer(), nullable=True),
        sa.Column("disruption_case_id", sa.Integer(), nullable=True),
        sa.Column("action_type", sa.String(length=32), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("preconditions_json", sa.JSON(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("expected_booking_version", sa.Integer(), nullable=True),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("skip_or_error_reason", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["disruption_case_id"], ["disruption_cases.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_scheduled_action_tenant_idempotency",
        ),
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_id"),
        "operator_scheduled_actions",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_tenant_id"),
        "operator_scheduled_actions",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_provider_id"),
        "operator_scheduled_actions",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_booking_id"),
        "operator_scheduled_actions",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_disruption_case_id"),
        "operator_scheduled_actions",
        ["disruption_case_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_action_type"),
        "operator_scheduled_actions",
        ["action_type"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_due_at"),
        "operator_scheduled_actions",
        ["due_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_expires_at"),
        "operator_scheduled_actions",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_status"),
        "operator_scheduled_actions",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_operator_scheduled_actions_created_by_user_id"),
        "operator_scheduled_actions",
        ["created_by_user_id"],
        unique=False,
    )
    op.create_index(
        "ix_operator_scheduled_actions_due_claim",
        "operator_scheduled_actions",
        ["status", "due_at", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_operator_scheduled_actions_due_claim",
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_created_by_user_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_status"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_expires_at"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_due_at"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_action_type"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_disruption_case_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_booking_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_provider_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_tenant_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_index(
        op.f("ix_operator_scheduled_actions_id"),
        table_name="operator_scheduled_actions",
    )
    op.drop_table("operator_scheduled_actions")

    op.drop_index(
        "ix_booking_lifecycle_corrections_booking_recorded",
        table_name="booking_lifecycle_corrections",
    )
    op.drop_index(
        op.f("ix_booking_lifecycle_corrections_actor_user_id"),
        table_name="booking_lifecycle_corrections",
    )
    op.drop_index(
        op.f("ix_booking_lifecycle_corrections_field_name"),
        table_name="booking_lifecycle_corrections",
    )
    op.drop_index(
        op.f("ix_booking_lifecycle_corrections_booking_id"),
        table_name="booking_lifecycle_corrections",
    )
    op.drop_index(
        op.f("ix_booking_lifecycle_corrections_tenant_id"),
        table_name="booking_lifecycle_corrections",
    )
    op.drop_index(
        op.f("ix_booking_lifecycle_corrections_id"),
        table_name="booking_lifecycle_corrections",
    )
    op.drop_table("booking_lifecycle_corrections")
