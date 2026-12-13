"""port3_late_client_appointment_monitor

Revision ID: c5f9a1b3d076
Revises: b4e8f0a2c965
Create Date: 2026-12-13 04:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c5f9a1b3d076"
down_revision: Union[str, Sequence[str], None] = "b4e8f0a2c965"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add 8 Late-Client Appointment Monitor columns to tenant_operational_settings
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_workflow_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_grace_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_followup_interval_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_max_followups",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("2"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_no_show_threshold_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("25"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_ignore_buffer_on_late_reschedule",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_auto_reschedule_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "appointment_escalate_on_conflict",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    # 2. Add 8 Port 3 columns to appointment_workflow_cases
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("monitored_start_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("proposed_start_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("proposed_end_time", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("offered_slots_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column(
            "requires_user_attention",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("user_alert_acked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "appointment_workflow_cases",
        sa.Column("context_json", sa.JSON(), nullable=True),
    )
    op.create_index(
        "ix_appointment_workflow_cases_requires_user_attention",
        "appointment_workflow_cases",
        ["requires_user_attention"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_workflow_cases_lease_until",
        "appointment_workflow_cases",
        ["lease_until"],
        unique=False,
    )

    # 3. Create appointment_assistant_messages table
    op.create_table(
        "appointment_assistant_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=True),
        sa.Column("case_id", sa.Integer(), nullable=True),
        sa.Column("booking_id", sa.Integer(), nullable=True),
        sa.Column("sender", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column(
            "requires_alert",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("alert_acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["case_id"], ["appointment_workflow_cases.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_appointment_assistant_messages_id",
        "appointment_assistant_messages",
        ["id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_tenant_id",
        "appointment_assistant_messages",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_provider_id",
        "appointment_assistant_messages",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_case_id",
        "appointment_assistant_messages",
        ["case_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_booking_id",
        "appointment_assistant_messages",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_requires_alert",
        "appointment_assistant_messages",
        ["requires_alert"],
        unique=False,
    )
    op.create_index(
        "ix_appointment_assistant_messages_created_at",
        "appointment_assistant_messages",
        ["created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_appointment_assistant_messages_created_at",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_requires_alert",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_booking_id",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_case_id",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_provider_id",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_tenant_id",
        table_name="appointment_assistant_messages",
    )
    op.drop_index(
        "ix_appointment_assistant_messages_id",
        table_name="appointment_assistant_messages",
    )
    op.drop_table("appointment_assistant_messages")

    with op.batch_alter_table("appointment_workflow_cases") as batch_op:
        batch_op.drop_index("ix_appointment_workflow_cases_lease_until")
        batch_op.drop_index("ix_appointment_workflow_cases_requires_user_attention")
        batch_op.drop_column("context_json")
        batch_op.drop_column("lease_until")
        batch_op.drop_column("user_alert_acked_at")
        batch_op.drop_column("requires_user_attention")
        batch_op.drop_column("offered_slots_json")
        batch_op.drop_column("proposed_end_time")
        batch_op.drop_column("proposed_start_time")
        batch_op.drop_column("monitored_start_time")

    with op.batch_alter_table("tenant_operational_settings") as batch_op:
        batch_op.drop_column("appointment_escalate_on_conflict")
        batch_op.drop_column("appointment_auto_reschedule_enabled")
        batch_op.drop_column("appointment_ignore_buffer_on_late_reschedule")
        batch_op.drop_column("appointment_no_show_threshold_minutes")
        batch_op.drop_column("appointment_max_followups")
        batch_op.drop_column("appointment_followup_interval_minutes")
        batch_op.drop_column("appointment_grace_minutes")
        batch_op.drop_column("appointment_workflow_enabled")
