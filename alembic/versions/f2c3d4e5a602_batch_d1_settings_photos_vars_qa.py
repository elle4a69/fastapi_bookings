"""batch_d1_settings_photos_vars_qa

Revision ID: f2c3d4e5a602
Revises: e1b2c3d4f501
Create Date: 2026-12-16 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f2c3d4e5a602"
down_revision: Union[str, Sequence[str], None] = "e1b2c3d4f501"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "user_assistant_ai_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "notify_only_during_scheduled_hours",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "audio_notify_before_shift_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "mute_audio_during_active_booking",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "min_booking_notice_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "show_message_avatars",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column("daily_agent_note", sa.Text(), nullable=True),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column("daily_agent_note_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column("daily_agent_note_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column("custom_variables_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column("custom_qa_rules_json", sa.JSON(), nullable=True),
    )

    op.create_table(
        "ai_photo_assets",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("providers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("content_type", sa.String(length=100), nullable=False),
        sa.Column("file_path", sa.String(length=255), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "label",
            sa.String(length=120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "ok_to_share",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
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
    )
    op.create_index("ix_ai_photo_assets_id", "ai_photo_assets", ["id"], unique=False)
    op.create_index(
        "ix_ai_photo_assets_tenant_id", "ai_photo_assets", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_ai_photo_assets_provider_id", "ai_photo_assets", ["provider_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_ai_photo_assets_provider_id", table_name="ai_photo_assets")
    op.drop_index("ix_ai_photo_assets_tenant_id", table_name="ai_photo_assets")
    op.drop_index("ix_ai_photo_assets_id", table_name="ai_photo_assets")
    op.drop_table("ai_photo_assets")

    op.drop_column("tenant_operational_settings", "custom_qa_rules_json")
    op.drop_column("tenant_operational_settings", "custom_variables_json")
    op.drop_column("tenant_operational_settings", "daily_agent_note_updated_at")
    op.drop_column("tenant_operational_settings", "daily_agent_note_expires_at")
    op.drop_column("tenant_operational_settings", "daily_agent_note")
    op.drop_column("tenant_operational_settings", "show_message_avatars")
    op.drop_column("tenant_operational_settings", "min_booking_notice_minutes")
    op.drop_column("tenant_operational_settings", "mute_audio_during_active_booking")
    op.drop_column("tenant_operational_settings", "audio_notify_before_shift_minutes")
    op.drop_column("tenant_operational_settings", "notify_only_during_scheduled_hours")
    op.drop_column("tenant_operational_settings", "user_assistant_ai_enabled")
