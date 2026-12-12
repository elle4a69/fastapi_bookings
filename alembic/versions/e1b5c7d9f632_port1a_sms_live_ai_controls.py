"""port1a_sms_live_ai_controls

Revision ID: e1b5c7d9f632
Revises: d0a4b6c8e521
Create Date: 2026-12-12 22:10:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e1b5c7d9f632"
down_revision: Union[str, Sequence[str], None] = "d0a4b6c8e521"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. sms_accounts: autoresponder cooldown/delay, AI debounce bounds, AU mobile restriction
    op.add_column(
        "sms_accounts",
        sa.Column(
            "autoresponder_cooldown_days",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.add_column(
        "sms_accounts",
        sa.Column(
            "autoresponder_delay_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "sms_accounts",
        sa.Column(
            "ai_debounce_min_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.add_column(
        "sms_accounts",
        sa.Column(
            "ai_debounce_max_seconds",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("120"),
        ),
    )
    op.add_column(
        "sms_accounts",
        sa.Column(
            "restrict_au_mobile_only",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )

    # 2. sms_conversations: soft-delete timestamp + composite tenant index
    op.add_column(
        "sms_conversations",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_sms_conversations_tenant_deleted",
        "sms_conversations",
        ["tenant_id", "deleted_at"],
        unique=False,
    )

    # 3. sms_ai_jobs: job_type + source_message_id FK
    with op.batch_alter_table("sms_ai_jobs", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "job_type",
                sa.String(length=32),
                nullable=False,
                server_default=sa.text("'ai_reply'"),
            )
        )
        batch_op.add_column(
            sa.Column("source_message_id", sa.Integer(), nullable=True)
        )
        batch_op.create_foreign_key(
            "fk_sms_ai_jobs_source_message_id",
            "sms_messages",
            ["source_message_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("sms_ai_jobs", schema=None) as batch_op:
        batch_op.drop_constraint("fk_sms_ai_jobs_source_message_id", type_="foreignkey")
        batch_op.drop_column("source_message_id")
        batch_op.drop_column("job_type")

    op.drop_index("ix_sms_conversations_tenant_deleted", table_name="sms_conversations")
    op.drop_column("sms_conversations", "deleted_at")

    op.drop_column("sms_accounts", "restrict_au_mobile_only")
    op.drop_column("sms_accounts", "ai_debounce_max_seconds")
    op.drop_column("sms_accounts", "ai_debounce_min_seconds")
    op.drop_column("sms_accounts", "autoresponder_delay_seconds")
    op.drop_column("sms_accounts", "autoresponder_cooldown_days")
