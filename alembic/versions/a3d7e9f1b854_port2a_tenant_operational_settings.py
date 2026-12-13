"""port2a_tenant_operational_settings

Revision ID: a3d7e9f1b854
Revises: f2c6d8e0a743
Create Date: 2026-12-13 02:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a3d7e9f1b854"
down_revision: Union[str, Sequence[str], None] = "f2c6d8e0a743"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tenant_operational_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column(
            "arrival_window_before_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "arrival_window_after_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("30"),
        ),
        sa.Column(
            "client_manage_cutoff_minutes",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "voice_call_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "arrival_chat_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "allow_call_before_checkin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "require_checkin_for_chat_and_call",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "arrival_address",
            sa.String(length=500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "arrival_parking_instructions",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "arrival_parking_image_rel_path",
            sa.String(length=255),
            nullable=True,
        ),
        sa.Column(
            "arrival_google_maps_url",
            sa.String(length=2000),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "arrival_welcome_message",
            sa.Text(),
            nullable=False,
            server_default=sa.text(
                "'You''ll receive instructions to find my apartment. I''ll send instructions here, so don''t close this window.'"
            ),
        ),
        sa.Column("arrival_quick_replies_json", sa.JSON(), nullable=True),
        sa.Column("arrival_trigger_sms_numbers_json", sa.JSON(), nullable=True),
        sa.Column("arrival_trigger_sms_keywords_json", sa.JSON(), nullable=True),
        sa.Column(
            "new_booking_chime_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("2"),
        ),
        sa.Column("webrtc_stun_urls_json", sa.JSON(), nullable=True),
        sa.Column("webrtc_turn_urls_json", sa.JSON(), nullable=True),
        sa.Column(
            "webrtc_turn_username",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "webrtc_turn_password",
            sa.String(length=255),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "webrtc_force_relay",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "voice_trigger_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "voice_trigger_phrase",
            sa.String(length=100),
            nullable=False,
            server_default=sa.text("'emergency'"),
        ),
        sa.Column(
            "voice_trigger_message_1",
            sa.String(length=300),
            nullable=False,
            server_default=sa.text(
                "'Your current location and request for assistance has been sent to Police.'"
            ),
        ),
        sa.Column(
            "voice_trigger_message_2",
            sa.String(length=300),
            nullable=False,
            server_default=sa.text("'Monitoring continues. Help is on the way.'"),
        ),
        sa.Column(
            "browser_alarm_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "browser_alarm_volume",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("65"),
        ),
        sa.Column(
            "config_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", name="uq_tenant_operational_settings_tenant_id"),
    )
    op.create_index(
        op.f("ix_tenant_operational_settings_id"),
        "tenant_operational_settings",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_tenant_operational_settings_tenant_id"),
        "tenant_operational_settings",
        ["tenant_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_tenant_operational_settings_tenant_id"),
        table_name="tenant_operational_settings",
    )
    op.drop_index(
        op.f("ix_tenant_operational_settings_id"),
        table_name="tenant_operational_settings",
    )
    op.drop_table("tenant_operational_settings")
