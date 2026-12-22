"""Store the customer-entered name on each booking.

Existing rows remain NULL; no historical alias is inferred from a client profile.
"""
from alembic import op
import sqlalchemy as sa

revision = "h4e5f6a7b804"
down_revision = "g3d4e5f6a703"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("bookings", sa.Column("client_name", sa.String(length=200), nullable=True))

def downgrade():
    op.drop_column("bookings", "client_name")
