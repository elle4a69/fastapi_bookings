"""Add disruption engine and versioned operations policy tables.

Revision ID: v7f8a9b0c127
Revises: u6e7f8a9b026
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa


revision = "v7f8a9b0c127"
down_revision = "u6e7f8a9b026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_operations_policies",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=True),
        sa.Column(
            "policy_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "autonomy_level",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'observe'"),
        ),
        sa.Column(
            "delay_intervention_threshold_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("15"),
        ),
        sa.Column(
            "delay_threshold_strict_gt",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "max_auto_pushback_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "max_affected_bookings",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3"),
        ),
        sa.Column(
            "planning_horizon_scope",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'local_day'"),
        ),
        sa.Column(
            "require_explicit_client_consent",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column(
            "allow_no_show_auto_cancel",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "allow_shortened_service",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "allow_provider_reassignment",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column(
            "eta_cooldown_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "checkin_window_before_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "checkin_window_after_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "no_show_threshold_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("25"),
        ),
        sa.Column(
            "wait_initial_debounce_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("60"),
        ),
        sa.Column(
            "wait_followup_debounce_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "arrival_followup_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("2"),
        ),
        sa.Column(
            "service_end_warning_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
        sa.Column(
            "manual_takeover_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "scheduled_action_min_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "scheduled_action_max_days",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("7"),
        ),
        sa.Column("updated_by_user_id", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["updated_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_booking_operations_policies_id"),
        "booking_operations_policies",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_operations_policies_tenant_id"),
        "booking_operations_policies",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_booking_operations_policies_provider_id"),
        "booking_operations_policies",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        "uq_booking_ops_policy_tenant_default",
        "booking_operations_policies",
        ["tenant_id"],
        unique=True,
        sqlite_where=sa.text("provider_id IS NULL"),
        postgresql_where=sa.text("provider_id IS NULL"),
    )
    op.create_index(
        "uq_booking_ops_policy_tenant_provider",
        "booking_operations_policies",
        ["tenant_id", "provider_id"],
        unique=True,
        sqlite_where=sa.text("provider_id IS NOT NULL"),
        postgresql_where=sa.text("provider_id IS NOT NULL"),
    )

    op.create_table(
        "disruption_cases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("target_local_date", sa.Date(), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'open'"),
        ),
        sa.Column("trigger_source", sa.String(length=64), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=True),
        sa.Column(
            "policy_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("schedule_version_snapshot", sa.String(length=128), nullable=True),
        sa.Column("escalation_reason", sa.String(length=255), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_by_user_id", sa.Integer(), nullable=True),
        sa.Column("next_evaluation_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["paused_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_disruption_cases_id"),
        "disruption_cases",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_tenant_id"),
        "disruption_cases",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_provider_id"),
        "disruption_cases",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_target_local_date"),
        "disruption_cases",
        ["target_local_date"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_state"),
        "disruption_cases",
        ["state"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_correlation_id"),
        "disruption_cases",
        ["correlation_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_cases_next_evaluation_at"),
        "disruption_cases",
        ["next_evaluation_at"],
        unique=False,
    )
    op.create_index(
        "uq_disruption_cases_active_provider_day",
        "disruption_cases",
        ["tenant_id", "provider_id", "target_local_date"],
        unique=True,
        sqlite_where=sa.text("state NOT IN ('resolved', 'closed')"),
        postgresql_where=sa.text("state NOT IN ('resolved', 'closed')"),
    )

    op.create_table(
        "disruption_participants",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("booking_version_snapshot", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("original_start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("original_end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("projected_start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("projected_end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "predicted_wait_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("proposed_start_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("proposed_end_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "consent_status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'not_requested'"),
        ),
        sa.Column("consent_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consent_evidence_ref", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["case_id"], ["disruption_cases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "case_id",
            "booking_id",
            name="uq_disruption_participants_case_booking",
        ),
    )
    op.create_index(
        op.f("ix_disruption_participants_id"),
        "disruption_participants",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_participants_case_id"),
        "disruption_participants",
        ["case_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_participants_booking_id"),
        "disruption_participants",
        ["booking_id"],
        unique=False,
    )

    op.create_table(
        "disruption_plans",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column(
            "feasible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("hard_constraint_violations_json", sa.JSON(), nullable=False),
        sa.Column("score_tuple_json", sa.JSON(), nullable=False),
        sa.Column("rationale", sa.Text(), nullable=False),
        sa.Column("steps_json", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'candidate'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["case_id"], ["disruption_cases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "case_id",
            "plan_version",
            name="uq_disruption_plans_case_version",
        ),
    )
    op.create_index(
        op.f("ix_disruption_plans_id"),
        "disruption_plans",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_disruption_plans_case_id"),
        "disruption_plans",
        ["case_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_disruption_plans_case_id"), table_name="disruption_plans")
    op.drop_index(op.f("ix_disruption_plans_id"), table_name="disruption_plans")
    op.drop_table("disruption_plans")

    op.drop_index(
        op.f("ix_disruption_participants_booking_id"),
        table_name="disruption_participants",
    )
    op.drop_index(
        op.f("ix_disruption_participants_case_id"),
        table_name="disruption_participants",
    )
    op.drop_index(
        op.f("ix_disruption_participants_id"),
        table_name="disruption_participants",
    )
    op.drop_table("disruption_participants")

    op.drop_index(
        "uq_disruption_cases_active_provider_day",
        table_name="disruption_cases",
    )
    op.drop_index(
        op.f("ix_disruption_cases_next_evaluation_at"),
        table_name="disruption_cases",
    )
    op.drop_index(
        op.f("ix_disruption_cases_correlation_id"),
        table_name="disruption_cases",
    )
    op.drop_index(op.f("ix_disruption_cases_state"), table_name="disruption_cases")
    op.drop_index(
        op.f("ix_disruption_cases_target_local_date"),
        table_name="disruption_cases",
    )
    op.drop_index(op.f("ix_disruption_cases_provider_id"), table_name="disruption_cases")
    op.drop_index(op.f("ix_disruption_cases_tenant_id"), table_name="disruption_cases")
    op.drop_index(op.f("ix_disruption_cases_id"), table_name="disruption_cases")
    op.drop_table("disruption_cases")

    op.drop_index(
        "uq_booking_ops_policy_tenant_provider",
        table_name="booking_operations_policies",
    )
    op.drop_index(
        "uq_booking_ops_policy_tenant_default",
        table_name="booking_operations_policies",
    )
    op.drop_index(
        op.f("ix_booking_operations_policies_provider_id"),
        table_name="booking_operations_policies",
    )
    op.drop_index(
        op.f("ix_booking_operations_policies_tenant_id"),
        table_name="booking_operations_policies",
    )
    op.drop_index(
        op.f("ix_booking_operations_policies_id"),
        table_name="booking_operations_policies",
    )
    op.drop_table("booking_operations_policies")
