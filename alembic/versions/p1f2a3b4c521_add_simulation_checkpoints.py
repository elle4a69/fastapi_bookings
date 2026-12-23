"""Add simulation_checkpoints table and Phase 2 replay/checkpoint columns.

Revision ID: p1f2a3b4c521
Revises: o0e1f2a3b420
Create Date: 2026-12-23
"""

from alembic import op
import sqlalchemy as sa


revision = "p1f2a3b4c521"
down_revision = "o0e1f2a3b420"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "replay_recorded_turns",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column("replay_script_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "auto_checkpoint_interval_sim_minutes",
            sa.Integer(),
            nullable=False,
            server_default="30",
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column(
            "max_checkpoints",
            sa.Integer(),
            nullable=False,
            server_default="20",
        ),
    )
    op.add_column(
        "simulation_sessions",
        sa.Column("last_checkpoint_virtual_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "simulation_checkpoints",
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
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column(
            "kind",
            sa.String(length=24),
            nullable=False,
            server_default="manual",
        ),
        sa.Column("virtual_now", sa.DateTime(timezone=True), nullable=False),
        sa.Column("run_epoch", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("actors_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bookings_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("messages_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("errors_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_simulation_checkpoints_tenant_id",
        "simulation_checkpoints",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_checkpoints_session_id",
        "simulation_checkpoints",
        ["session_id"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_checkpoints_kind",
        "simulation_checkpoints",
        ["kind"],
        unique=False,
    )
    op.create_index(
        "ix_simulation_checkpoints_virtual_now",
        "simulation_checkpoints",
        ["virtual_now"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_simulation_checkpoints_virtual_now", table_name="simulation_checkpoints")
    op.drop_index("ix_simulation_checkpoints_kind", table_name="simulation_checkpoints")
    op.drop_index("ix_simulation_checkpoints_session_id", table_name="simulation_checkpoints")
    op.drop_index("ix_simulation_checkpoints_tenant_id", table_name="simulation_checkpoints")
    op.drop_table("simulation_checkpoints")

    with op.batch_alter_table("simulation_sessions") as batch_op:
        batch_op.drop_column("last_checkpoint_virtual_at")
        batch_op.drop_column("max_checkpoints")
        batch_op.drop_column("auto_checkpoint_interval_sim_minutes")
        batch_op.drop_column("replay_script_json")
        batch_op.drop_column("replay_recorded_turns")
