"""merge_platform_owner_and_wp3_heads

Revision ID: 14ce58b60482
Revises: d4b8f2a6c901, d5e6f7a8b9c0
Create Date: 2026-12-10 21:25:10.683136

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '14ce58b60482'
down_revision: Union[str, Sequence[str], None] = ('d4b8f2a6c901', 'd5e6f7a8b9c0')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
