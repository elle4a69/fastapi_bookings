"""Add client_commitments table for Phase 5 negotiation and commitment ledger.

Revision ID: w8a9b0c1d228
Revises: v7f8a9b0c127
Create Date: 2027-01-02
"""

from alembic import op
import sqlalchemy as sa


revision = "w8a9b0c1d228"
down_revision = "v7f8a9b0c127"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_commitments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("booking_id", sa.Integer(), nullable=False),
        sa.Column("disruption_case_id", sa.Integer(), nullable=True),
        sa.Column("commitment_type", sa.String(length=32), nullable=False),
        sa.Column("proposed_value_json", sa.JSON(), nullable=True),
        sa.Column("agreed_value_json", sa.JSON(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column("booking_version", sa.Integer(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=True),
        sa.Column(
            "source_channel",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'sms'"),
        ),
        sa.Column("source_message_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "recorded_at",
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
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["disruption_case_id"], ["disruption_cases.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["source_message_id"], ["sms_messages.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_client_commitments_id"),
        "client_commitments",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_tenant_id"),
        "client_commitments",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_provider_id"),
        "client_commitments",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_client_id"),
        "client_commitments",
        ["client_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_booking_id"),
        "client_commitments",
        ["booking_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_disruption_case_id"),
        "client_commitments",
        ["disruption_case_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_commitment_type"),
        "client_commitments",
        ["commitment_type"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_status"),
        "client_commitments",
        ["status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_source_message_id"),
        "client_commitments",
        ["source_message_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_client_commitments_expires_at"),
        "client_commitments",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_client_commitments_case_booking_status",
        "client_commitments",
        ["disruption_case_id", "booking_id", "status"],
        unique=False,
    )
    op.create_index(
        "ix_client_commitments_booking_type_recorded",
        "client_commitments",
        ["booking_id", "commitment_type", "recorded_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_client_commitments_booking_type_recorded",
        table_name="client_commitments",
    )
    op.drop_index(
        "ix_client_commitments_case_booking_status",
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_expires_at"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_source_message_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_status"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_commitment_type"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_disruption_case_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_booking_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_client_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_provider_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_tenant_id"),
        table_name="client_commitments",
    )
    op.drop_index(
        op.f("ix_client_commitments_id"),
        table_name="client_commitments",
    )
    op.drop_table("client_commitments")
