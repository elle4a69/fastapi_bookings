"""Regression tests for guarded arrival-stream outbox delivery."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models.outbox import OutboxEvent
from app.services import outbox_worker
from app.services.sms.arrival_event_broker import ArrivalEventBroker
from app.services.sms.transactional_stream import (
    capture_event, hydrate_event, transactional_stream_events,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE tenants (id INTEGER PRIMARY KEY)"))
        connection.execute(text("INSERT INTO tenants (id) VALUES (1), (2)"))
        OutboxEvent.__table__.create(connection)
    with Session(engine) as db:
        yield db
    engine.dispose()


def test_capture_rolls_back_and_forbids_commit_inside_scope(session):
    broker = ArrivalEventBroker()
    broker._publish_to_redis = lambda *args: pytest.fail("publish occurred before commit")
    with transactional_stream_events(session, 1):
        broker.publish_tenant_event(1, "calendar_refresh", {"booking_id": 42})
        with pytest.raises(RuntimeError, match="STREAM_CONTEXT_COMMIT_FORBIDDEN"):
            session.commit()
    session.rollback()
    assert session.scalar(select(OutboxEvent.id)) is None
    with transactional_stream_events(session, 1):
        nested = session.begin_nested()
        capture_event("tenant", 1, "calendar_refresh", {"booking_id": 43})
        nested.rollback()
    session.commit()
    assert session.scalar(select(OutboxEvent.id)) is None


def test_capture_rejects_wrong_tenant_and_unsupported_types(session):
    with transactional_stream_events(session, 1):
        with pytest.raises(ValueError):
            capture_event("tenant", 2, "calendar_refresh", {"booking_id": 1})
        with pytest.raises(ValueError):
            capture_event("tenant", 1, "call_signal", {})
        with pytest.raises(ValueError):
            capture_event("tenant", 1, "calendar_refresh", {"booking_id": "private"})


def test_arrival_worker_retries_and_leaves_other_outbox_events(session, monkeypatch):
    from app.services.sms import arrival_event_broker as broker_module
    class Broker:
        online = False
        delivered = []
        def _publish_to_redis(self, *args):
            if not self.online: return False
            self.delivered.append(args); return True
        def _mark_delivery_seen(self, *args): return False
        def _publish_local_tenant(self, *args): return 0
        def _publish_local_session(self, *args): return 0
    broker = Broker()
    monkeypatch.setattr(broker_module, "arrival_event_broker", broker)
    with transactional_stream_events(session, 1):
        capture_event("tenant", 1, "calendar_refresh", {"booking_id": 44})
    session.add(OutboxEvent(tenant_id=1,type="booking.created",payload="{}",idempotency_key="test-unrelated"))
    session.commit()
    asyncio.run(outbox_worker.process_pending_outbox_events(session,worker_id="test",only_type="arrival.stream",jitter=lambda:0))
    session.expire_all()
    stream = session.scalar(select(OutboxEvent).where(OutboxEvent.type == "arrival.stream"))
    assert stream.status == "RETRY"
    assert session.scalar(select(OutboxEvent).where(OutboxEvent.idempotency_key == "test-unrelated")).status == "PENDING"
    stream.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    session.commit(); broker.online = True
    asyncio.run(outbox_worker.process_pending_outbox_events(session,worker_id="test",only_type="arrival.stream",jitter=lambda:0))
    session.expire_all()
    assert session.scalar(select(OutboxEvent).where(OutboxEvent.type == "arrival.stream")).status == "SUCCEEDED"
    assert len(broker.delivered) == 1


def test_acknowledged_alerts_are_not_republished():
    class Result:
        def __init__(self, value): self.value = value
        def one_or_none(self): return self.value
    class DB:
        def __init__(self, state=None, msg=None): self.state=state; self.msg=msg
        def execute(self, *args): return Result(self.state)
        def scalar(self, *args): return self.msg
    payload={"scope":"tenant","target_id":1,"event_type":"arrival_activated","data":{"arrival_session_id":4,"booking_id":5}}
    assert hydrate_event(DB(SimpleNamespace(acknowledged_at=None,closed_at=None)),1,payload)
    assert hydrate_event(DB(SimpleNamespace(acknowledged_at=datetime.now(timezone.utc),closed_at=None)),1,payload) is None
    alert={"scope":"tenant","target_id":1,"event_type":"appointment_workflow_alert","data":{"caseId":None,"bookingId":None,"providerId":2,"messageId":8,"_workflow_message_id":8}}
    msg=SimpleNamespace(text="test",requires_alert=True,alert_acked_at=None,case_id=None,booking_id=None,provider_id=2)
    assert hydrate_event(DB(msg=msg),1,alert)[3]["bodyLines"] == ["test"]
    msg.alert_acked_at=datetime.now(timezone.utc)
    assert hydrate_event(DB(msg=msg),1,alert) is None


def test_connected_broker_deduplicates_stable_delivery_id():
    producer = ArrivalEventBroker(); subscriber = ArrivalEventBroker(); delivered = []
    subscriber._publish_local_tenant=lambda *args: delivered.append(args) or 1
    payload=producer.encode_redis_envelope("tenant",1,"calendar_refresh",{"booking_id":3},999)
    assert subscriber.handle_redis_message(payload)==1
    assert subscriber.handle_redis_message(payload)==0
    assert len(delivered)==1
