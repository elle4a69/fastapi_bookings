"""Prevent duplicate active Australian mobile identities within a tenant.

Revision ID: i5f6a7b8c905
Revises: h4e5f6a7b804

The unique index intentionally fails to build if existing records conflict.
Those records must be reviewed by staff; this migration never merges them.
"""
from alembic import op

revision = "i5f6a7b8c905"
down_revision = "h4e5f6a7b804"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        # Local SQLite can migrate but verified onboarding remains unavailable.
        return
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("Phone verification requires PostgreSQL phone identity enforcement")
    op.execute(r"""
    CREATE FUNCTION fb_au_mobile_identity(raw text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
      SELECT CASE
        WHEN digits ~ '^6104[0-9]{8}$' THEN '614' || substr(digits, 5)
        WHEN digits ~ '^04[0-9]{8}$' THEN '61' || substr(digits, 2)
        WHEN digits ~ '^4[0-9]{8}$' THEN '61' || digits
        WHEN digits ~ '^614[0-9]{8}$' THEN digits
        ELSE NULL END
      FROM (SELECT regexp_replace(raw, '[^0-9]', '', 'g') AS digits) AS input
    $$
    """)
    op.execute("""
    CREATE UNIQUE INDEX uq_clients_active_au_mobile
      ON clients (tenant_id, fb_au_mobile_identity(phone))
      WHERE active IS TRUE AND deleted_at IS NULL AND fb_au_mobile_identity(phone) IS NOT NULL
    """)


def downgrade():
    if op.get_bind().dialect.name == "sqlite":
        return
    op.execute("DROP INDEX IF EXISTS uq_clients_active_au_mobile")
    op.execute("DROP FUNCTION IF EXISTS fb_au_mobile_identity(text)")
