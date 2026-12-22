"""Persist SMS usage provenance and durable billing dispatch claims."""

import sqlalchemy as sa
from alembic import op

revision = "m8c9d0e1f208"
down_revision = "k7b8c9d0e107"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("usage_event_outbox", sa.Column("sms_source", sa.String(24), nullable=True))
    op.add_column("usage_event_outbox", sa.Column("dispatch_claim_token", sa.String(36), nullable=True))
    op.add_column("usage_event_outbox", sa.Column("dispatch_claim_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("usage_event_outbox", sa.Column("dispatch_next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_usage_event_outbox_sms_dispatch", "usage_event_outbox", ["sms_source", "delivery_state", "id"])


def downgrade():
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM usage_event_outbox WHERE sms_source IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("SMS metering history exists; reconcile before downgrading")
    op.drop_index("ix_usage_event_outbox_sms_dispatch", table_name="usage_event_outbox")
    op.drop_column("usage_event_outbox", "dispatch_next_attempt_at")
    op.drop_column("usage_event_outbox", "dispatch_claim_expires_at")
    op.drop_column("usage_event_outbox", "dispatch_claim_token")
    op.drop_column("usage_event_outbox", "sms_source")
