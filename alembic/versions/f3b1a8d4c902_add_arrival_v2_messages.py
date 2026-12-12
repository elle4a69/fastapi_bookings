"""add_arrival_v2_messages

Revision ID: f3b1a8d4c902
Revises: e8a3f9c2b104
Create Date: 2026-12-12 08:00:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f3b1a8d4c902"
down_revision: Union[str, Sequence[str], None] = "e8a3f9c2b104"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("sms_arrival_sessions") as batch_op:
        batch_op.add_column(
            sa.Column(
                "concierge_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("true"),
            )
        )
        batch_op.add_column(
            sa.Column(
                "last_customer_activity_at",
                sa.DateTime(timezone=True),
                nullable=True,
            )
        )

    op.create_table(
        "arrival_messages",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("arrival_session_id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("sender_type", sa.String(length=32), nullable=False),
        sa.Column("sender_user_id", sa.Integer(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("ai_metadata", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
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
        sa.ForeignKeyConstraint(
            ["sender_user_id"],
            ["users.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_arrival_messages_id", "arrival_messages", ["id"], unique=False)
    op.create_index(
        "ix_arrival_messages_arrival_session_id",
        "arrival_messages",
        ["arrival_session_id"],
        unique=False,
    )
    op.create_index(
        "ix_arrival_messages_tenant_id",
        "arrival_messages",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_arrival_messages_session_id_id",
        "arrival_messages",
        ["arrival_session_id", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_arrival_messages_session_id_id", table_name="arrival_messages")
    op.drop_index("ix_arrival_messages_tenant_id", table_name="arrival_messages")
    op.drop_index("ix_arrival_messages_arrival_session_id", table_name="arrival_messages")
    op.drop_index("ix_arrival_messages_id", table_name="arrival_messages")
    op.drop_table("arrival_messages")

    with op.batch_alter_table("sms_arrival_sessions") as batch_op:
        batch_op.drop_column("last_customer_activity_at")
        batch_op.drop_column("concierge_enabled")
