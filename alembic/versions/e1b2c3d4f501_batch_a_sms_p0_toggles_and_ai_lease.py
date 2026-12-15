"""batch_a_sms_p0_toggles_and_ai_lease

Revision ID: e1b2c3d4f501
Revises: d4a1e7b8f902
Create Date: 2026-12-15 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "e1b2c3d4f501"
down_revision: Union[str, Sequence[str], None] = "d4a1e7b8f902"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "global_ai_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )
    op.add_column(
        "tenant_operational_settings",
        sa.Column(
            "training_mode_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "sms_ai_jobs",
        sa.Column(
            "lease_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_sms_ai_jobs_lease_expires_at",
        "sms_ai_jobs",
        ["lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_sms_ai_jobs_lease_expires_at", table_name="sms_ai_jobs")
    op.drop_column("sms_ai_jobs", "lease_expires_at")
    op.drop_column("tenant_operational_settings", "training_mode_enabled")
    op.drop_column("tenant_operational_settings", "global_ai_enabled")
