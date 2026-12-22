"""Opt-in integration test; only runs against a dedicated disposable database."""
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session


def test_fresh_postgres_bootstrap_enforces_normalized_phone_uniqueness(monkeypatch):
    url = os.getenv('TEST_ALEMBIC_BOOTSTRAP_DATABASE_URL')
    if not url:
        pytest.skip('requires a dedicated isolated PostgreSQL test database')
    parsed = urlsplit(url)
    assert parsed.hostname == 'audit-release-pg'
    assert parsed.path == '/codex_release_pytest'
    engine = create_engine(url)
    with engine.connect() as conn:
        assert inspect(conn).get_table_names() == [], 'test database must be empty'
        assert not conn.execute(text("select exists(select 1 from pg_extension where extname = 'vector')")).scalar_one(), 'vector must start uninstalled'
    env = os.environ.copy()
    env['DATABASE_URL'] = url
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'],
                            cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv('DATABASE_URL', url)
    from app.models import Tenant, Client
    with Session(engine) as session:
        assert session.execute(text("select to_regclass('uq_clients_active_au_mobile') is not null")).scalar_one()
        assert session.execute(text("select exists(select 1 from pg_extension where extname = 'vector')")).scalar_one()
        assert session.execute(text("select to_regclass('ix_curated_memories_embedding_hnsw') is not null")).scalar_one()
        for table in ('google_calendar_sync_queue', 'google_calendar_sync_reservations',
                      'google_calendar_sync_tombstones', 'google_calendar_sync_maintenance'):
            assert session.execute(text("select to_regclass(:table) is not null"), {'table': table}).scalar_one()
        trigger_count = session.execute(text("select count(*) from pg_trigger where tgname like 'experimental_capture_gcal%' and not tgisinternal")).scalar_one()
        assert trigger_count == 4
        tenant = Tenant(name='Synthetic test tenant', subdomain='synthetic-test')
        session.add(tenant)
        session.flush()
        session.add(Client(tenant_id=tenant.id, phone='0411000007'))
        session.flush()
        with pytest.raises(IntegrityError):
            with session.begin_nested():
                session.add(Client(tenant_id=tenant.id, phone='+61 411 000 007'))
                session.flush()
        session.rollback()
