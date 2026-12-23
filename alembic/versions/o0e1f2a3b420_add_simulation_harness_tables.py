"""Add simulation harness tables and tenant sandbox flag.

Revision ID: o0e1f2a3b420
Revises: n9d0e1f2a319
Create Date: 2026-12-23
"""

from alembic import op
import sqlalchemy as sa


revision = "o0e1f2a3b420"
down_revision = "n9d0e1f2a319"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "is_sandbox",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_index("ix_tenants_is_sandbox", "tenants", ["is_sandbox"], unique=False)

    op.create_table(
        "simulation_sessions",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="stopped",
        ),
        sa.Column("virtual_now", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "speed_multiplier",
            sa.Float(),
            nullable=False,
            server_default="15.0",
        ),
        sa.Column(
            "spawn_interval_sim_minutes",
            sa.Integer(),
            nullable=False,
            server_default="45",
        ),
        sa.Column(
            "max_concurrent_clients",
            sa.Integer(),
            nullable=False,
            server_default="8",
        ),
        sa.Column("behavior_weights_json", sa.JSON(), nullable=False),
        sa.Column("next_spawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_tick_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tick_locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tick_lease_token", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("total_ticks", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_clients_spawned", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_bookings_created", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_arrivals_completed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("run_epoch", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("seed_value", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", name="uq_simulation_sessions_tenant_id"),
    )
    op.create_index(
        "ix_simulation_sessions_tenant_id",
        "simulation_sessions",
        ["tenant_id"],
        unique=True,
    )
    op.create_index(
        "ix_simulation_sessions_status",
        "simulation_sessions",
        ["status"],
        unique=False,
    )

    op.create_table(
        "simulation_actors",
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
        sa.Column("persona_key", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("behavior_profile", sa.String(length=32), nullable=False),
        sa.Column(
            "stage",
            sa.String(length=32),
            nullable=False,
            server_default="inquiring",
        ),
        sa.Column(
            "conversation_id",
            sa.Integer(),
            sa.ForeignKey("sms_conversations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "booking_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "arrival_session_id",
            sa.Integer(),
            sa.ForeignKey("sms_arrival_sessions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("next_action_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("turn_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_turns", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("last_processed_outbound_msg_id", sa.Integer(), nullable=True),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_simulation_actors_tenant_id", "simulation_actors", ["tenant_id"], unique=False)
    op.create_index("ix_simulation_actors_session_id", "simulation_actors", ["session_id"], unique=False)
    op.create_index("ix_simulation_actors_phone", "simulation_actors", ["phone"], unique=False)
    op.create_index("ix_simulation_actors_stage", "simulation_actors", ["stage"], unique=False)
    op.create_index("ix_simulation_actors_next_action_at", "simulation_actors", ["next_action_at"], unique=False)

    op.create_table(
        "simulation_events",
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
            "actor_id",
            sa.Integer(),
            sa.ForeignKey("simulation_actors.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("virtual_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("wall_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "level",
            sa.String(length=16),
            nullable=False,
            server_default="info",
        ),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column("details_json", sa.JSON(), nullable=True),
    )
    op.create_index("ix_simulation_events_tenant_id", "simulation_events", ["tenant_id"], unique=False)
    op.create_index("ix_simulation_events_session_id", "simulation_events", ["session_id"], unique=False)
    op.create_index("ix_simulation_events_actor_id", "simulation_events", ["actor_id"], unique=False)
    op.create_index("ix_simulation_events_virtual_at", "simulation_events", ["virtual_at"], unique=False)
    op.create_index("ix_simulation_events_level", "simulation_events", ["level"], unique=False)
    op.create_index("ix_simulation_events_category", "simulation_events", ["category"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_simulation_events_category", table_name="simulation_events")
    op.drop_index("ix_simulation_events_level", table_name="simulation_events")
    op.drop_index("ix_simulation_events_virtual_at", table_name="simulation_events")
    op.drop_index("ix_simulation_events_actor_id", table_name="simulation_events")
    op.drop_index("ix_simulation_events_session_id", table_name="simulation_events")
    op.drop_index("ix_simulation_events_tenant_id", table_name="simulation_events")
    op.drop_table("simulation_events")

    op.drop_index("ix_simulation_actors_next_action_at", table_name="simulation_actors")
    op.drop_index("ix_simulation_actors_stage", table_name="simulation_actors")
    op.drop_index("ix_simulation_actors_phone", table_name="simulation_actors")
    op.drop_index("ix_simulation_actors_session_id", table_name="simulation_actors")
    op.drop_index("ix_simulation_actors_tenant_id", table_name="simulation_actors")
    op.drop_table("simulation_actors")

    op.drop_index("ix_simulation_sessions_status", table_name="simulation_sessions")
    op.drop_index("ix_simulation_sessions_tenant_id", table_name="simulation_sessions")
    op.drop_table("simulation_sessions")

    op.drop_index("ix_tenants_is_sandbox", table_name="tenants")
    with op.batch_alter_table("tenants") as batch_op:
        batch_op.drop_column("is_sandbox")
