"""add_google_calendar_sync_tables

Revision ID: g3d4e5f6a703
Revises: f2c3d4e5a602
Create Date: 2026-12-16 14:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "g3d4e5f6a703"
down_revision: Union[str, Sequence[str], None] = "f2c3d4e5a602"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "google_calendar_connections",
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
            sa.ForeignKey("providers.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("google_account_email", sa.String(length=255), nullable=False),
        sa.Column(
            "calendar_id",
            sa.String(length=255),
            nullable=False,
            server_default="primary",
        ),
        sa.Column("encrypted_access_token", sa.Text(), nullable=False),
        sa.Column("encrypted_refresh_token", sa.Text(), nullable=False),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sync_token", sa.Text(), nullable=True),
        sa.Column(
            "sync_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column("sync_locked_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "provider_id",
            name="uq_gcal_conn_tenant_provider",
        ),
    )
    op.create_index(
        op.f("ix_google_calendar_connections_id"),
        "google_calendar_connections",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_connections_tenant_id"),
        "google_calendar_connections",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_connections_provider_id"),
        "google_calendar_connections",
        ["provider_id"],
        unique=False,
    )

    op.create_table(
        "google_calendar_event_links",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "connection_id",
            sa.Integer(),
            sa.ForeignKey("google_calendar_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "booking_id",
            sa.Integer(),
            sa.ForeignKey("bookings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("google_event_id", sa.String(length=255), nullable=False),
        sa.Column("google_calendar_id", sa.String(length=255), nullable=False),
        sa.Column("etag", sa.String(length=255), nullable=True),
        sa.Column("last_pushed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "connection_id",
            "booking_id",
            name="uq_gcal_event_link_conn_booking",
        ),
    )
    op.create_index(
        op.f("ix_google_calendar_event_links_id"),
        "google_calendar_event_links",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_event_links_tenant_id"),
        "google_calendar_event_links",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_event_links_connection_id"),
        "google_calendar_event_links",
        ["connection_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_event_links_booking_id"),
        "google_calendar_event_links",
        ["booking_id"],
        unique=False,
    )

    op.create_table(
        "google_calendar_busy_blocks",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "connection_id",
            sa.Integer(),
            sa.ForeignKey("google_calendar_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider_id",
            sa.Integer(),
            sa.ForeignKey("providers.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("google_event_id", sa.String(length=255), nullable=False),
        sa.Column("summary", sa.String(length=255), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "is_all_day",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "connection_id",
            "google_event_id",
            name="uq_gcal_busy_block_conn_event",
        ),
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_id"),
        "google_calendar_busy_blocks",
        ["id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_tenant_id"),
        "google_calendar_busy_blocks",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_connection_id"),
        "google_calendar_busy_blocks",
        ["connection_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_provider_id"),
        "google_calendar_busy_blocks",
        ["provider_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_start_time"),
        "google_calendar_busy_blocks",
        ["start_time"],
        unique=False,
    )
    op.create_index(
        op.f("ix_google_calendar_busy_blocks_end_time"),
        "google_calendar_busy_blocks",
        ["end_time"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_google_calendar_busy_blocks_end_time"), table_name="google_calendar_busy_blocks")
    op.drop_index(op.f("ix_google_calendar_busy_blocks_start_time"), table_name="google_calendar_busy_blocks")
    op.drop_index(op.f("ix_google_calendar_busy_blocks_provider_id"), table_name="google_calendar_busy_blocks")
    op.drop_index(op.f("ix_google_calendar_busy_blocks_connection_id"), table_name="google_calendar_busy_blocks")
    op.drop_index(op.f("ix_google_calendar_busy_blocks_tenant_id"), table_name="google_calendar_busy_blocks")
    op.drop_index(op.f("ix_google_calendar_busy_blocks_id"), table_name="google_calendar_busy_blocks")
    op.drop_table("google_calendar_busy_blocks")

    op.drop_index(op.f("ix_google_calendar_event_links_booking_id"), table_name="google_calendar_event_links")
    op.drop_index(op.f("ix_google_calendar_event_links_connection_id"), table_name="google_calendar_event_links")
    op.drop_index(op.f("ix_google_calendar_event_links_tenant_id"), table_name="google_calendar_event_links")
    op.drop_index(op.f("ix_google_calendar_event_links_id"), table_name="google_calendar_event_links")
    op.drop_table("google_calendar_event_links")

    op.drop_index(op.f("ix_google_calendar_connections_provider_id"), table_name="google_calendar_connections")
    op.drop_index(op.f("ix_google_calendar_connections_tenant_id"), table_name="google_calendar_connections")
    op.drop_index(op.f("ix_google_calendar_connections_id"), table_name="google_calendar_connections")
    op.drop_table("google_calendar_connections")
