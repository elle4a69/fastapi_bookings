"""add_appointment_workflow_tables

Revision ID: b8e2f4a1c309
Revises: a7c4e9d2f501
Create Date: 2026-12-12 09:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b8e2f4a1c309"
down_revision: Union[str, Sequence[str], None] = "a7c4e9d2f501"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "appointment_workflow_cases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("conversation_id", sa.Integer(), nullable=True),
        sa.Column(
            "state",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'monitoring'"),
        ),
        sa.Column(
            "automation_paused",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("check_in_prompt_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "late_nudge_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_nudge_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reported_eta_minutes", sa.Integer(), nullable=True),
        sa.Column("reported_eta_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expected_arrival_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("escalation_reason", sa.String(length=64), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_reason", sa.String(length=64), nullable=True),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["sms_conversations.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "booking_id",
            name="uq_appointment_workflow_cases_tenant_booking",
        ),
    )
    op.create_index(
        "ix_appointment_workflow_cases_id",
        "appointment_workflow_cases",
        ["id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_tenant_id",
        "appointment_workflow_cases",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_booking_id",
        "appointment_workflow_cases",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_provider_id",
        "appointment_workflow_cases",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_client_id",
        "appointment_workflow_cases",
        ["client_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_conversation_id",
        "appointment_workflow_cases",
        ["conversation_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_state",
        "appointment_workflow_cases",
        ["state"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_next_check_at",
        "appointment_workflow_cases",
        ["next_check_at"],
        unique=False,
    )

    op.create_table(
        "appointment_workflow_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("actor_type", sa.String(length=32), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("meta", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["case_id"], ["appointment_workflow_cases.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "case_id",
            "idempotency_key",
            name="uq_appointment_workflow_events_case_idempotency",
        ),
    )
    op.create_index(
        "ix_appointment_workflow_events_id",
        "appointment_workflow_events",
        ["id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_events_case_id",
        "appointment_workflow_events",
        ["case_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_events_tenant_id",
        "appointment_workflow_events",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_events_event_type",
        "appointment_workflow_events",
        ["event_type"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_appointment_workflow_events_event_type",
        table_name="appointment_workflow_events",
    )
    op.drop_index(
        "ix_appointment_workflow_events_tenant_id",
        table_name="appointment_workflow_events",
    )
    op.drop_index(
        "ix_appointment_workflow_events_case_id",
        table_name="appointment_workflow_events",
    )
    op.drop_index(
        "ix_appointment_workflow_events_id",
        table_name="appointment_workflow_events",
    )
    op.drop_table("appointment_workflow_events")

    op.drop_index(
        "ix_appointment_workflow_cases_next_check_at",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_state",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_conversation_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_client_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_provider_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_booking_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_tenant_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_index(
        "ix_appointment_workflow_cases_id",
        table_name="appointment_workflow_cases",
    )
    op.drop_table("appointment_workflow_cases")
