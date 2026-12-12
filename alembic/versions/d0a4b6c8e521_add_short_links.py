"""add_short_links

Revision ID: d0a4b6c8e521
Revises: c9f3a5b2d410
Create Date: 2026-12-12 10:10:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "d0a4b6c8e521"
down_revision: Union[str, Sequence[str], None] = "c9f3a5b2d410"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "short_links",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column(
            "kind",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'general'"),
        ),
        sa.Column("target_url", sa.Text(), nullable=True),
        sa.Column("encrypted_fragment", sa.Text(), nullable=True),
        sa.Column("arrival_session_id", sa.Integer(), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "click_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["arrival_session_id"], ["sms_arrival_sessions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_short_links_id", "short_links", ["id"], unique=False)
    op.create_index("ix_short_links_tenant_id", "short_links", ["tenant_id"], unique=False)
    op.create_index("ix_short_links_code", "short_links", ["code"], unique=True)
    op.create_index(
        "ix_short_links_arrival_session_id",
        "short_links",
        ["arrival_session_id"],
        unique=False,
    )
    op.create_index(
        "ix_short_links_created_by_user_id",
        "short_links",
        ["created_by_user_id"],
        unique=False,
    )
    op.create_index(
        "ix_short_links_expires_at", "short_links", ["expires_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_short_links_expires_at", table_name="short_links")
    op.drop_index("ix_short_links_created_by_user_id", table_name="short_links")
    op.drop_index("ix_short_links_arrival_session_id", table_name="short_links")
    op.drop_index("ix_short_links_code", table_name="short_links")
    op.drop_index("ix_short_links_tenant_id", table_name="short_links")
    op.drop_index("ix_short_links_id", table_name="short_links")
    op.drop_table("short_links")
