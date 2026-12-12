"""port1b_notification_log_dedupe

Revision ID: f2c6d8e0a743
Revises: e1b5c7d9f632
Create Date: 2026-12-12 22:45:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f2c6d8e0a743"
down_revision: Union[str, Sequence[str], None] = "e1b5c7d9f632"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "notification_logs",
        sa.Column("dedupe_key", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "uq_notification_logs_dedupe_key",
        "notification_logs",
        ["dedupe_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_notification_logs_dedupe_key", table_name="notification_logs")
    op.drop_column("notification_logs", "dedupe_key")
