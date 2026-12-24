"""Add simulation_repair_incidents table and Phase 3 closed-loop columns.

Revision ID: q2a3b4c5d622
Revises: p1f2a3b4c521
Create Date: 2026-12-24
"""

from alembic import op
import sqlalchemy as sa


revision = "q2a3b4c5d622"
down_revision = "p1f2a3b4c521"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "autonomous_closed_loop",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "closed_loop_max_minutes",
            sa.Integer(),
            nullable=False,
            server_default="60",
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "closed_loop_max_cycles",
            sa.Integer(),
            nullable=False,
            server_default="5",
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column("closed_loop_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "closed_loop_cycles_used",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column("closed_loop_stop_reason", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column("last_watcher_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "simulation_repair_incidents",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "session_id",
            sa.Integer(),
            sa.ForeignKey("simulation_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "checkpoint_id",
            sa.Integer(),
            sa.ForeignKey("simulation_checkpoints.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "trigger_event_id",
            sa.Integer(),
            sa.ForeignKey("simulation_events.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("error_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("stage", sa.String(length=64), nullable=False),
        sa.Column("error_type", sa.String(length=120), nullable=False),
        sa.Column("error_summary", sa.String(length=500), nullable=False),
        sa.Column("error_details_json", sa.JSON(), nullable=True),
        sa.Column("cycle_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("watcher_id", sa.String(length=64), nullable=True),
        sa.Column("claim_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("root_cause_summary", sa.Text(), nullable=True),
        sa.Column("fix_summary", sa.Text(), nullable=True),
        sa.Column("commit_hash", sa.String(length=64), nullable=True),
        sa.Column("changed_files_json", sa.JSON(), nullable=True),
        sa.Column("test_summary", sa.Text(), nullable=True),
        sa.Column("test_verdict", sa.String(length=32), nullable=True),
        sa.Column("audit_verdict", sa.String(length=32), nullable=True),
        sa.Column("verification_status", sa.String(length=32), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_simulation_repair_incidents_tenant_id",
        "simulation_repair_incidents",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_session_id",
        "simulation_repair_incidents",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_checkpoint_id",
        "simulation_repair_incidents",
        ["checkpoint_id"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_error_fingerprint",
        "simulation_repair_incidents",
        ["error_fingerprint"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_status",
        "simulation_repair_incidents",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_lease_expires_at",
        "simulation_repair_incidents",
        ["lease_expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_repair_incidents_detected_at",
        "simulation_repair_incidents",
        ["detected_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_simulation_repair_incidents_detected_at", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_lease_expires_at", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_status", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_error_fingerprint", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_checkpoint_id", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_session_id", table_name="simulation_repair_incidents")
    op.drop_index("ix_simulation_repair_incidents_tenant_id", table_name="simulation_repair_incidents")
    op.drop_table("simulation_repair_incidents")

    with op.batch_alter_table("simulation_sessions") as batch_op:
        batch_op.drop_column("last_watcher_heartbeat_at")
        batch_op.drop_column("closed_loop_stop_reason")
        batch_op.drop_column("closed_loop_cycles_used")
        batch_op.drop_column("closed_loop_started_at")
        batch_op.drop_column("closed_loop_max_cycles")
        batch_op.drop_column("closed_loop_max_minutes")
        batch_op.drop_column("autonomous_closed_loop")
