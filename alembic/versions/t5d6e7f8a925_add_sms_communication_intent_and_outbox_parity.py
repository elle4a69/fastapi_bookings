"""Add SMS communication intent, arbiter expectations, and outbox parity columns.

Revision ID: t5d6e7f8a925
Revises: s4c5d6e7f824
Create Date: 2027-01-01
"""

from alembic import op
import sqlalchemy as sa


revision = "t5d6e7f8a925"
down_revision = "s4c5d6e7f824"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_sms_outbound_jobs_correlation_id",
        "sms_outbound_jobs",
        ["correlation_id"],
        unique=False,
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_sms_outbound_jobs_next_attempt_at",
        "sms_outbound_jobs",
        ["next_attempt_at"],
        unique=False,
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column(
            "max_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("5"),
        ),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("intent_type", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column(
            "expected_booking_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_sms_outbound_jobs_expected_booking_id",
        "sms_outbound_jobs",
        ["expected_booking_id"],
        unique=False,
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("expected_booking_version", sa.Integer(), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("expected_booking_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("expected_booking_start_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("dispatch_disposition", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "sms_outbound_jobs",
        sa.Column("suppression_reason", sa.String(length=128), nullable=True),
    )

    op.add_column(
        "sms_ai_jobs",
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "sms_ai_jobs",
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "sms_ai_jobs",
        sa.Column("lease_token", sa.String(length=36), nullable=True),
    )
    op.add_column(
        "sms_ai_jobs",
        sa.Column(
            "retry_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.add_column(
        "outbox_events",
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("outbox_events", "correlation_id")

    op.drop_column("sms_ai_jobs", "retry_count")
    op.drop_column("sms_ai_jobs", "lease_token")
    op.drop_column("sms_ai_jobs", "lease_owner")
    op.drop_column("sms_ai_jobs", "correlation_id")

    op.drop_column("sms_outbound_jobs", "suppression_reason")
    op.drop_column("sms_outbound_jobs", "dispatch_disposition")
    op.drop_column("sms_outbound_jobs", "expected_booking_start_at")
    op.drop_column("sms_outbound_jobs", "expected_booking_status")
    op.drop_column("sms_outbound_jobs", "expected_booking_version")
    op.drop_index("ix_sms_outbound_jobs_expected_booking_id", table_name="sms_outbound_jobs")
    op.drop_column("sms_outbound_jobs", "expected_booking_id")
    op.drop_column("sms_outbound_jobs", "intent_type")
    op.drop_column("sms_outbound_jobs", "max_attempts")
    op.drop_index("ix_sms_outbound_jobs_next_attempt_at", table_name="sms_outbound_jobs")
    op.drop_column("sms_outbound_jobs", "next_attempt_at")
    op.drop_column("sms_outbound_jobs", "lease_owner")
    op.drop_index("ix_sms_outbound_jobs_correlation_id", table_name="sms_outbound_jobs")
    op.drop_column("sms_outbound_jobs", "correlation_id")
