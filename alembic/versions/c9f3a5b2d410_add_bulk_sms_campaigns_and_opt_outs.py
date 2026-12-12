"""add_bulk_sms_campaigns_and_opt_outs

Revision ID: c9f3a5b2d410
Revises: b8e2f4a1c309
Create Date: 2026-12-12 09:40:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c9f3a5b2d410"
down_revision: Union[str, Sequence[str], None] = "b8e2f4a1c309"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Per-account SMS opt-outs
    op.create_table(
        "sms_opt_outs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("sms_account_id", sa.Integer(), nullable=False),
        sa.Column("phone_e164", sa.String(length=32), nullable=False),
        sa.Column(
            "opted_out",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "source",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'inbound_stop'"),
        ),
        sa.Column("last_keyword", sa.String(length=32), nullable=True),
        sa.Column("opted_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("opted_in_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["sms_account_id"], ["sms_accounts.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "sms_account_id",
            "phone_e164",
            name="uq_sms_opt_outs_tenant_account_phone",
        ),
    )
    op.create_index("ix_sms_opt_outs_id", "sms_opt_outs", ["id"], unique=False)
    op.create_index(
        "ix_sms_opt_outs_tenant_id", "sms_opt_outs", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_sms_opt_outs_sms_account_id",
        "sms_opt_outs",
        ["sms_account_id"],
        unique=False,
    )
    op.create_index(
        "ix_sms_opt_outs_phone_e164", "sms_opt_outs", ["phone_e164"], unique=False
    )
    op.create_index(
        "ix_sms_opt_outs_opted_out", "sms_opt_outs", ["opted_out"], unique=False
    )

    # 2. Bulk SMS Campaigns
    op.create_table(
        "bulk_sms_campaigns",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("sms_account_id", sa.Integer(), nullable=False),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("body_template", sa.Text(), nullable=False),
        sa.Column(
            "include_opt_out_footer",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "hide_from_thread",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'draft'"),
        ),
        sa.Column(
            "timezone",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'Australia/Sydney'"),
        ),
        sa.Column(
            "send_window_start",
            sa.String(length=5),
            nullable=False,
            server_default=sa.text("'09:00'"),
        ),
        sa.Column(
            "send_window_end",
            sa.String(length=5),
            nullable=False,
            server_default=sa.text("'19:00'"),
        ),
        sa.Column(
            "rate_per_minute",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("6"),
        ),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_send_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pause_reason", sa.String(length=255), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "total_recipients",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "sent_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "failed_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "skipped_opt_out_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["sms_account_id"], ["sms_accounts.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["created_by_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_bulk_sms_campaigns_id", "bulk_sms_campaigns", ["id"], unique=False
    )
    op.create_index(
        "ix_bulk_sms_campaigns_tenant_id",
        "bulk_sms_campaigns",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_campaigns_sms_account_id",
        "bulk_sms_campaigns",
        ["sms_account_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_campaigns_status",
        "bulk_sms_campaigns",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_campaigns_scheduled_at",
        "bulk_sms_campaigns",
        ["scheduled_at"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_campaigns_next_send_at",
        "bulk_sms_campaigns",
        ["next_send_at"],
        unique=False,
    )

    # 3. Bulk SMS Recipients
    op.create_table(
        "bulk_sms_recipients",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("campaign_id", sa.Integer(), nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=True),
        sa.Column("phone_e164", sa.String(length=32), nullable=False),
        sa.Column("recipient_name", sa.String(length=160), nullable=True),
        sa.Column("rendered_body", sa.Text(), nullable=False),
        sa.Column(
            "position",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "status",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("provider_message_id", sa.String(length=128), nullable=True),
        sa.Column("error_code", sa.String(length=128), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["campaign_id"], ["bulk_sms_campaigns.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["client_id"], ["clients.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "campaign_id",
            "phone_e164",
            name="uq_bulk_sms_recipients_campaign_phone",
        ),
    )
    op.create_index(
        "ix_bulk_sms_recipients_id", "bulk_sms_recipients", ["id"], unique=False
    )
    op.create_index(
        "ix_bulk_sms_recipients_tenant_id",
        "bulk_sms_recipients",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_recipients_campaign_id",
        "bulk_sms_recipients",
        ["campaign_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_recipients_client_id",
        "bulk_sms_recipients",
        ["client_id"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_recipients_phone_e164",
        "bulk_sms_recipients",
        ["phone_e164"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_recipients_status",
        "bulk_sms_recipients",
        ["status"],
        unique=False,
    )
    op.create_index(
        "ix_bulk_sms_recipients_sent_at",
        "bulk_sms_recipients",
        ["sent_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_bulk_sms_recipients_sent_at", table_name="bulk_sms_recipients")
    op.drop_index("ix_bulk_sms_recipients_status", table_name="bulk_sms_recipients")
    op.drop_index("ix_bulk_sms_recipients_phone_e164", table_name="bulk_sms_recipients")
    op.drop_index("ix_bulk_sms_recipients_client_id", table_name="bulk_sms_recipients")
    op.drop_index(
        "ix_bulk_sms_recipients_campaign_id", table_name="bulk_sms_recipients"
    )
    op.drop_index("ix_bulk_sms_recipients_tenant_id", table_name="bulk_sms_recipients")
    op.drop_index("ix_bulk_sms_recipients_id", table_name="bulk_sms_recipients")
    op.drop_table("bulk_sms_recipients")

    op.drop_index("ix_bulk_sms_campaigns_next_send_at", table_name="bulk_sms_campaigns")
    op.drop_index("ix_bulk_sms_campaigns_scheduled_at", table_name="bulk_sms_campaigns")
    op.drop_index("ix_bulk_sms_campaigns_status", table_name="bulk_sms_campaigns")
    op.drop_index(
        "ix_bulk_sms_campaigns_sms_account_id", table_name="bulk_sms_campaigns"
    )
    op.drop_index("ix_bulk_sms_campaigns_tenant_id", table_name="bulk_sms_campaigns")
    op.drop_index("ix_bulk_sms_campaigns_id", table_name="bulk_sms_campaigns")
    op.drop_table("bulk_sms_campaigns")

    op.drop_index("ix_sms_opt_outs_opted_out", table_name="sms_opt_outs")
    op.drop_index("ix_sms_opt_outs_phone_e164", table_name="sms_opt_outs")
    op.drop_index("ix_sms_opt_outs_sms_account_id", table_name="sms_opt_outs")
    op.drop_index("ix_sms_opt_outs_tenant_id", table_name="sms_opt_outs")
    op.drop_index("ix_sms_opt_outs_id", table_name="sms_opt_outs")
    op.drop_table("sms_opt_outs")
