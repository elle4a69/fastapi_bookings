"""Repair vector index omitted by older metadata-only bootstraps.

Revision ID: n9d0e1f2a319
Revises: m8c9d0e1f208

This transactionally builds the same index as j1 when absent.  Index creation
can block writes; operators must schedule and assess the maintenance window.
"""
import logging

from alembic import op
import sqlalchemy as sa

revision = 'n9d0e1f2a319'
down_revision = 'm8c9d0e1f208'
branch_labels = None
depends_on = None

_INDEX = 'ix_curated_memories_embedding_hnsw'
_LOG = logging.getLogger('alembic.runtime.migration')


def _equivalent(row):
    options = dict(item.split('=', 1) for item in (row['reloptions'] or []))
    return (
        row['amname'] == 'hnsw' and row['attname'] == 'embedding'
        and row['opcname'] == 'vector_cosine_ops'
        and row['indisvalid'] and row['indisready'] and row['indislive']
        and not row['indisunique'] and row['indnkeyatts'] == 1 and row['indnatts'] == 1
        and row['no_predicate'] and row['no_expression']
        and options.get('m', '16') == '16'
        and options.get('ef_construction', '64') == '64'
        and set(options).issubset({'m', 'ef_construction'})
    )


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != 'postgresql':
        return
    # Bound lock acquisition; index creation itself remains transactional and
    # may take time. Unlike CONCURRENTLY, a failed build cannot leave a
    # separately committed invalid index behind.
    bind.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    rows = bind.execute(sa.text('''
        SELECT c.relname, a.amname, att.attname, opc.opcname,
               i.indisvalid, i.indisready, i.indislive, i.indisunique,
               i.indnkeyatts, i.indnatts, i.indpred IS NULL AS no_predicate,
               i.indexprs IS NULL AS no_expression, c.reloptions
        FROM pg_index i
        JOIN pg_class c ON c.oid=i.indexrelid
        JOIN pg_class t ON t.oid=i.indrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        JOIN pg_am a ON a.oid=c.relam
        LEFT JOIN pg_attribute att ON att.attrelid=t.oid AND att.attnum=i.indkey[0]
        LEFT JOIN pg_opclass opc ON opc.oid=i.indclass[0]
        WHERE n.nspname=current_schema() AND t.relname='curated_memories'
    ''')).mappings().all()
    named = [r for r in rows if r['relname'] == _INDEX]
    name_exists = bind.execute(sa.text('''
        SELECT EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                      WHERE n.nspname=current_schema() AND c.relname=:name)
    '''), {'name': _INDEX}).scalar_one()
    if name_exists:
        if len(named) != 1 or not _equivalent(named[0]):
            raise RuntimeError('Vector index name exists with an invalid or conflicting definition; '
                               'inspect it before retrying this migration')
        return
    if any(_equivalent(row) for row in rows):
        _LOG.info('Equivalent valid curated-memory HNSW index already exists; preserving it')
        return
    try:
        bind.execute(sa.text('''CREATE INDEX ix_curated_memories_embedding_hnsw
            ON curated_memories USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64)'''))
    except Exception as exc:
        raise RuntimeError('Vector index creation failed or timed out; inspect the database '
                           'and retry during a suitable maintenance window') from exc


def downgrade():
    # The index may predate this revision or be an equivalent named index.
    # Never delete an index/data as part of this repair's downgrade.
    pass
