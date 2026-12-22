"""Opt-in, destructive-only-to-disposable-DB vector-index migration regression."""
import os
from pathlib import Path
import socket
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine, inspect, text


def test_vector_repair_preserves_existing_and_refuses_conflicts():
    url=os.getenv('TEST_VECTOR_REPAIR_DATABASE_URL')
    if not url:
        pytest.skip('requires a dedicated disconnected PostgreSQL test database')
    parsed=urlsplit(url)
    assert parsed.hostname=='audit-release-pg' and parsed.path=='/codex_vector_pytest'
    try: socket.create_connection(('1.1.1.1',443),timeout=1)
    except OSError: pass
    else: pytest.fail('test requires an externally disconnected network')
    engine=create_engine(url)
    with engine.connect() as db:
        assert inspect(db).get_table_names()==[], 'test database must begin empty'
    env=os.environ.copy(); env['DATABASE_URL']=url; env['OTEL_SDK_DISABLED']='true'
    root=Path(__file__).resolve().parents[1]

    def alembic(*args,ok=True):
        result=subprocess.run([sys.executable,'-m','alembic',*args],cwd=root,env=env,
                              capture_output=True,text=True,timeout=90)
        assert (result.returncode==0)==ok, result.stderr
        return result

    def exec_sql(sql):
        with engine.begin() as db: return db.execute(text(sql))

    def read(sql):
        with engine.connect() as db: return db.execute(text(sql)).scalar_one()

    alembic('upgrade','head')
    assert read("select to_regclass('ix_curated_memories_embedding_hnsw') is not null")
    alembic('stamp','m8c9d0e1f208')
    exec_sql('drop index ix_curated_memories_embedding_hnsw')
    alembic('upgrade','head')
    assert read("select to_regclass('ix_curated_memories_embedding_hnsw') is not null")

    oid=read("select 'ix_curated_memories_embedding_hnsw'::regclass::oid")
    alembic('stamp','m8c9d0e1f208')
    alembic('upgrade','head')
    assert read("select 'ix_curated_memories_embedding_hnsw'::regclass::oid")==oid

    alembic('stamp','m8c9d0e1f208')
    exec_sql('alter index ix_curated_memories_embedding_hnsw rename to synthetic_equivalent_vector_index')
    alembic('upgrade','head')
    assert read("select to_regclass('ix_curated_memories_embedding_hnsw') is null")
    assert read("select 'synthetic_equivalent_vector_index'::regclass::oid")==oid

    alembic('stamp','m8c9d0e1f208')
    exec_sql('create index ix_curated_memories_embedding_hnsw on curated_memories (id)')
    result=alembic('upgrade','head',ok=False)
    assert 'invalid or conflicting definition' in result.stderr
    assert read('select version_num from alembic_version')=='m8c9d0e1f208'
    assert read("select to_regclass('ix_curated_memories_embedding_hnsw') is not null")
    assert read("select 'synthetic_equivalent_vector_index'::regclass::oid")==oid
