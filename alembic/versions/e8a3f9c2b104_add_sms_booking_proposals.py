"""add_sms_booking_proposals

Revision ID: e8a3f9c2b104
Revises: 14ce58b60482
Create Date: 2026-12-12 07:45:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e8a3f9c2b104"
down_revision: Union[str, Sequence[str], None] = "14ce58b60482"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sms_booking_proposals",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("proposal_token", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("provider_id", sa.Integer(), nullable=False),
        sa.Column("sms_account_id", sa.Integer(), nullable=True),
        sa.Column("conversation_id", sa.Integer(), nullable=False),
        sa.Column("service_id", sa.Integer(), nullable=False),
        sa.Column("location_id", sa.Integer(), nullable=True),
        sa.Column("client_id", sa.Integer(), nullable=True),
        sa.Column("booking_id", sa.Integer(), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("service_mode", sa.String(length=20), nullable=False, server_default="in_call"),
        sa.Column("client_name", sa.String(length=255), nullable=True),
        sa.Column("service_address", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_turn_ref", sa.String(length=128), nullable=False),
        sa.Column("confirmed_turn_ref", sa.String(length=128), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default="awaiting_confirmation",
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["provider_id"], ["providers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["sms_account_id"], ["sms_accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["conversation_id"], ["sms_conversations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["location_id"], ["locations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sms_booking_proposals_id", "sms_booking_proposals", ["id"], unique=False)
    op.create_index(
        "ix_sms_booking_proposals_proposal_token",
        "sms_booking_proposals",
        ["proposal_token"],
        unique=True,
    )
    op.create_index(
        "ix_sms_booking_proposals_tenant_id",
        "sms_booking_proposals",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_sms_booking_proposals_provider_id",
        "sms_booking_proposals",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        "ix_sms_booking_proposals_sms_account_id",
        "sms_booking_proposals",
        ["sms_account_id"],
        unique=False,
    )
    op.create_index(
        "ix_sms_booking_proposals_conversation_id",
        "sms_booking_proposals",
        ["conversation_id"],
        unique=False,
    )
    op.create_index(
        "ix_sms_booking_proposals_status",
        "sms_booking_proposals",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_sms_booking_proposals_conv_status",
        "sms_booking_proposals",
        ["tenant_id", "conversation_id", "status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_sms_booking_proposals_conv_status", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_status", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_conversation_id", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_sms_account_id", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_provider_id", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_tenant_id", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_proposal_token", table_name="sms_booking_proposals")
    op.drop_index("ix_sms_booking_proposals_id", table_name="sms_booking_proposals")
    op.drop_table("sms_booking_proposals")
