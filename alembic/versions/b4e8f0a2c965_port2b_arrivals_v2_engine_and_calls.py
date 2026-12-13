"""port2b_arrivals_v2_engine_and_calls

Revision ID: b4e8f0a2c965
Revises: a3d7e9f1b854
Create Date: 2026-12-13 02:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b4e8f0a2c965"
down_revision: Union[str, Sequence[str], None] = "a3d7e9f1b854"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Drop unique index on sms_arrival_sessions.booking_id and recreate non-unique
    # (allows clean revoke-on-reissue of arrival links; PG16 + SQLite safe)
    op.drop_index(
        "ix_sms_arrival_sessions_booking_id",
        table_name="sms_arrival_sessions",
    )
    op.create_index(
        "ix_sms_arrival_sessions_booking_id",
        "sms_arrival_sessions",
        ["booking_id"],
        unique=False,
    )

    # 2. Add Arrivals v2 lifecycle, timer, collision, and voice-guard columns
    op.add_column(
        "sms_arrival_sessions",
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'invited'"),
        ),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("room_details_sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("last_alert_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("next_alert_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("deferred_loud_alert_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("deferred_wait_msg_due_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("deferred_ai_reply_due_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("provider_manual_reply_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("followup_alert_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("followup_reason", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column(
            "followup_alert_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column(
            "alert_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("booking_end_alarm_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column(
            "booking_end_alarm_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("booking_end_alarm_acked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column(
            "booking_end_alarm_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("voice_guard_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_arrival_sessions",
        sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_sms_arrival_sessions_status",
        "sms_arrival_sessions",
        ["status"],
        unique=False,
    )

    # Backfill status on existing rows
    op.execute(
        sa.text(
            "UPDATE sms_arrival_sessions SET status = 'acknowledged' "
            "WHERE acknowledged_at IS NOT NULL"
        )
    )
    op.execute(
        sa.text(
            "UPDATE sms_arrival_sessions SET status = 'arrived' "
            "WHERE arrived_at IS NOT NULL AND acknowledged_at IS NULL"
        )
    )

    # 3. Add optional media_rel_path to arrival_messages
    op.add_column(
        "arrival_messages",
        sa.Column("media_rel_path", sa.String(length=255), nullable=True),
    )

    # 4. Create arrival_call_sessions table for stateful WebRTC calls
    op.create_table(
        "arrival_call_sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("arrival_session_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("caller", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'ringing'"),
        ),
        sa.Column("offer_sdp", sa.Text(), nullable=True),
        sa.Column("answer_sdp", sa.Text(), nullable=True),
        sa.Column("client_candidates_json", sa.JSON(), nullable=True),
        sa.Column("provider_candidates_json", sa.JSON(), nullable=True),
        sa.Column(
            "sms_wake_sent",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["arrival_session_id"],
            ["sms_arrival_sessions.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_arrival_call_sessions_id"),
        "arrival_call_sessions",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_arrival_call_sessions_arrival_session_id"),
        "arrival_call_sessions",
        ["arrival_session_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_arrival_call_sessions_tenant_id"),
        "arrival_call_sessions",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_arrival_call_sessions_status"),
        "arrival_call_sessions",
        ["status"],
        unique=False,
    )

    # 5. Add reschedule_count to bookings for 1-reschedule client self-service limit
    op.add_column(
        "bookings",
        sa.Column(
            "reschedule_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("bookings", "reschedule_count")

    op.drop_index(
        op.f("ix_arrival_call_sessions_status"), table_name="arrival_call_sessions"
    )
    op.drop_index(
        op.f("ix_arrival_call_sessions_tenant_id"), table_name="arrival_call_sessions"
    )
    op.drop_index(
        op.f("ix_arrival_call_sessions_arrival_session_id"),
        table_name="arrival_call_sessions",
    )
    op.drop_index(
        op.f("ix_arrival_call_sessions_id"), table_name="arrival_call_sessions"
    )
    op.drop_table("arrival_call_sessions")

    op.drop_column("arrival_messages", "media_rel_path")

    op.drop_index(
        "ix_sms_arrival_sessions_status", table_name="sms_arrival_sessions"
    )
    for col_name in (
        "last_activity_at",
        "closed_at",
        "voice_guard_until",
        "booking_end_alarm_count",
        "booking_end_alarm_acked_at",
        "booking_end_alarm_active",
        "booking_end_alarm_at",
        "alert_count",
        "followup_alert_active",
        "followup_reason",
        "followup_alert_at",
        "provider_manual_reply_at",
        "deferred_ai_reply_due_at",
        "deferred_wait_msg_due_at",
        "deferred_loud_alert_at",
        "next_alert_at",
        "last_alert_at",
        "room_details_sent_at",
        "expires_at",
        "status",
    ):
        op.drop_column("sms_arrival_sessions", col_name)

    op.drop_index(
        "ix_sms_arrival_sessions_booking_id",
        table_name="sms_arrival_sessions",
    )
    op.create_index(
        "ix_sms_arrival_sessions_booking_id",
        "sms_arrival_sessions",
        ["booking_id"],
        unique=True,
    )
