"""add persisted platform-owner authority

Revision ID: d4b8f2a6c901
Revises: 10251fbf7103
Create Date: 2026-10-15
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d4b8f2a6c901"
down_revision: Union[str, Sequence[str], None] = "10251fbf7103"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add the fail-closed persisted platform-owner capability."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("users")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")}
    with op.batch_alter_table("users") as batch_op:
        if "is_platform_owner" not in existing_cols:
            batch_op.add_column(
                sa.Column(
                    "is_platform_owner",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )
            )
        if "ix_users_platform_owner_active" not in existing_indexes:
            batch_op.create_index(
                "ix_users_platform_owner_active",
                ["is_platform_owner", "is_active"],
                unique=False,
            )


def downgrade() -> None:
    """Remove the capability after application rollback and owner approval."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {col["name"] for col in inspector.get_columns("users")}
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("users")}
    with op.batch_alter_table("users") as batch_op:
        if "ix_users_platform_owner_active" in existing_indexes:
            batch_op.drop_index("ix_users_platform_owner_active")
        if "is_platform_owner" in existing_cols and "is_superuser" not in existing_cols:
            batch_op.drop_column("is_platform_owner")
