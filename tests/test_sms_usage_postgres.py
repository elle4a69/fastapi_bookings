"""Run with --noconftest and labelled disposable PostgreSQL; no live transport."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import os
from pathlib import Path
from threading import Event
import time
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.models  # register model mappings
from app.db.database import Base
from app.models.client import Client
from app.models.bulk_sms import BulkSmsRecipient
from app.models.platform_billing import PlatformEntitlementGrant, UsageEventOutbox
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.bulk_sms import BulkSmsCampaignCreate, ManualRecipientInput
from app.services.platform_billing.entitlement_guard import EntitlementGuardService, QuotaExceededError
from app.services.platform_billing.flexprice_client import FlexpriceClient
from app.services.platform_billing.metering_service import UsageMeteringService
from app.services.sms import bulk_campaign_service, outbox_worker, verified_phone_delivery
from app.services.sms.outbound_service import enqueue_outbound_message_transactional
from app.services.sms.quota_reservations import UNCONFIRMED, queued_key, reserve_sms_usage, settle_sms_usage
from app.services.sms.transports.base import TransportSendResult, normalize_sms_destination


@pytest.fixture(scope="module")
def session_factory():
    if os.environ.get("SMS_BILLING_TEST_ACK") != "isolated-synthetic-only":
        pytest.skip("Disposable SMS billing PostgreSQL not configured")
    url = make_url(os.environ["SMS_BILLING_TEST_DATABASE_URL"])
    assert url.get_backend_name() == "postgresql"
    assert url.host.startswith("sms-billing-pg") and url.database == "sms_billing_synthetic"
    engine = create_engine(url)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT current_database()")).scalar_one() == "sms_billing_synthetic"
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, autoflush=False)
    engine.dispose()


def _seed(session_factory, *, quota=1):
    with session_factory() as db:
        suffix = uuid4().hex[:10]
        tenant = Tenant(name=f"Synthetic SMS billing {suffix}", subdomain=f"sms-billing-{suffix}",
                        status="active", timezone="UTC", subscription_tier="growth")
        db.add(tenant)
        db.flush()
        provider = Provider(tenant_id=tenant.id, name="Synthetic provider", active=True)
        admin = User(tenant_id=tenant.id, login=f"admin-{suffix}@example.test",
                     email=f"admin-{suffix}@example.test", password_hash="test-only",
                     role="admin", is_active=True)
        db.add_all([provider, admin])
        db.flush()
        account = SmsAccount(tenant_id=tenant.id, provider_id=provider.id, transport_type="mobilemessage",
                             display_name="Synthetic line", sender_address="61400000210", is_enabled=True)
        db.add(account)
        db.flush()
        conversation = SmsConversation(tenant_id=tenant.id, provider_id=provider.id,
                                       sms_account_id=account.id, customer_address="61400000211")
        db.add(conversation)
        for key, typ, value in (("sms.enabled", "boolean", "true"),
                                ("sms.monthly_outbound_messages", "numeric", str(quota))):
            db.add(PlatformEntitlementGrant(tenant_id=tenant.id, entitlement_key=key,
                    value_type=typ, granted_value=value, reason="Synthetic billing test"))
        db.commit()
        return tenant.id, provider.id, admin.id, account.id, conversation.id


def _enqueue(db, account_id, conversation_id):
    return enqueue_outbound_message_transactional(
        db, db.get(SmsAccount, account_id), db.get(SmsConversation, conversation_id),
        "Synthetic queued message", "staff", commit_metering=False,
    )


def _fake_billing(http_handler):
    return FlexpriceClient(base_url="https://billing-synthetic.invalid/v1", api_key="synthetic-only",
                           transport=httpx.MockTransport(http_handler))


def _check_request(request):
    assert request.url.path == "/v1/events/bulk"
    assert request.headers["x-api-key"] == "synthetic-only"
    return json.loads(request.content)["events"]


def test_actual_verification_ordinary_and_bulk_share_last_slot(session_factory, monkeypatch):
    tenant, provider, admin, account, conversation = _seed(session_factory)
    with session_factory() as db:
        campaign = bulk_campaign_service.create_campaign(db, tenant, admin, BulkSmsCampaignCreate(
            sms_account_id=account, name="Synthetic campaign", body_template="Synthetic notice",
            timezone="UTC", send_window_start="00:00", send_window_end="23:59",
            manual_recipients=[ManualRecipientInput(phone="+61400000212")],
        ))
        bulk_campaign_service.start_campaign(db, tenant, campaign.id)
    entered, proceed = Event(), Event()

    class Carrier:
        async def send(self, *_args):
            entered.set()
            assert proceed.wait(10)
            return TransportSendResult(status="success", provider_message_id="synthetic-accepted")

    class MustNotSend:
        async def send(self, *_args):
            pytest.fail("A second sender exceeded the shared quota")

    monkeypatch.setattr(verified_phone_delivery, "get_transport_adapter", lambda _: Carrier())
    monkeypatch.setattr(bulk_campaign_service, "get_transport_adapter", lambda _: MustNotSend())

    def verify_send():
        with session_factory() as db:
            return asyncio.run(verified_phone_delivery.deliver_verification_sms(
                db, tenant, provider, "0410000213", "000000", f"synthetic-quota-race-{tenant}",
            ))

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(verify_send)
        try:
            assert entered.wait(10)
            with session_factory() as db:
                with pytest.raises(QuotaExceededError):
                    _enqueue(db, account, conversation)
                db.rollback()
                result = asyncio.run(bulk_campaign_service.process_bulk_sms_campaigns(db, tenant_id=tenant))
                assert result["paused"] == 1 and result["dispatched"] == 0
        finally:
            proceed.set()
        assert future.result(10) == "accepted"
    with session_factory() as db:
        rows = db.query(UsageEventOutbox).filter_by(tenant_id=tenant).all()
        assert [(r.sms_source, r.delivery_state) for r in rows] == [("verification", "pending")]
        assert db.query(SmsOutboundJob).join(SmsMessage).filter(SmsMessage.tenant_id == tenant).count() == 0
        assert db.query(BulkSmsRecipient).filter_by(tenant_id=tenant, status="pending").count() == 1


def test_enqueue_rollback_releases_lock_and_quota(session_factory):
    tenant, _, _, account, conversation = _seed(session_factory)
    queued, unwind = Event(), Event()
    attempted = Event()

    def first():
        with session_factory() as db:
            _enqueue(db, account, conversation)
            queued.set()
            assert unwind.wait(10)
            db.rollback()

    def second():
        assert queued.wait(10)
        with session_factory() as db:
            attempted.set()
            _enqueue(db, account, conversation)
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(first), pool.submit(second)
        try:
            assert attempted.wait(10)
            assert not b.done()
        finally:
            unwind.set()
        a.result(10)
        b.result(10)
    with session_factory() as db:
        assert db.query(SmsMessage).filter_by(tenant_id=tenant).count() == 1
        assert db.query(UsageEventOutbox).filter_by(tenant_id=tenant, delivery_state="held").count() == 1


def test_ordinary_enqueue_does_not_hold_quota_in_front_of_guarded_conversation(session_factory):
    from runpy import run_path
    from app.services.booking.association_guard import try_arrival_decision_guard

    tenant, _, _, account, conversation = _seed(session_factory, quota=2)
    with session_factory() as db:
        # Install the real production eligibility triggers in this disposable
        # schema; none of the other cases depend on removing those triggers.
        migration = run_path("alembic/versions/k7b8c9d0e107_sms_arrival_guard.py")
        trigger_exists = db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='fb_sms_arrival_client_update')"
        )).scalar_one()
        if not trigger_exists:
            db.connection().exec_driver_sql(migration["SQL"])
        client = Client(tenant_id=tenant, active=True, phone="+61400000211", sms_consent=True)
        db.add(client)
        db.flush()
        client_id = client.id
        db.get(SmsConversation, conversation).client_id = client_id
        db.commit()

    ready = Event()
    worker_pid = []

    def ordinary_send():
        with session_factory() as db:
            worker_pid.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
            ready.set()
            _enqueue(db, account, conversation)
            db.commit()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with session_factory() as guarded:
            assert try_arrival_decision_guard(guarded, tenant_id=tenant, client_id=client_id)
            guarded.query(SmsConversation.id).filter(SmsConversation.id == conversation).with_for_update(nowait=True).one()
            ordinary = pool.submit(ordinary_send)
            try:
                assert ready.wait(3)
                deadline = time.monotonic() + 0.8
                with session_factory() as monitor:
                    while time.monotonic() < deadline:
                        blockers = monitor.execute(text("SELECT pg_blocking_pids(:pid)"), {"pid": worker_pid[0]}).scalar_one()
                        if blockers:
                            break
                        time.sleep(0.02)
                assert blockers, "ordinary enqueue did not wait on guarded conversation"
                # With tenant-first ordering this would time out: the ordinary
                # transaction would hold quota while waiting for this row.
                _enqueue(guarded, account, conversation)
                guarded.commit()
            finally:
                guarded.rollback()
        ordinary.result(10)
    with session_factory() as db:
        assert db.query(UsageEventOutbox).filter_by(tenant_id=tenant, delivery_state="held").count() == 2


def test_verification_and_bulk_distinguish_rejection_from_unknown(session_factory, monkeypatch):
    tenant, provider, admin, account, _conversation = _seed(session_factory, quota=3)
    calls = []
    outcomes = iter([False, True, True, False, False])

    class Carrier:
        async def send(self, _account, command):
            calls.append(command.idempotency_key)
            return TransportSendResult(status="error", retryable=next(outcomes))

    monkeypatch.setattr(verified_phone_delivery, "get_transport_adapter", lambda _: Carrier())
    monkeypatch.setattr(bulk_campaign_service, "get_transport_adapter", lambda _: Carrier())
    with session_factory() as db:
        def verify(attempt):
            return asyncio.run(verified_phone_delivery.deliver_verification_sms(
                db, tenant, provider, "0410000213", "000000", attempt,
            ))

        with pytest.raises(HTTPException) as rejected:
            verify("synthetic-rejected")
        assert rejected.value.status_code == 503
        assert verify("synthetic-unknown") == "unknown"
        assert verify("synthetic-unknown") == "unknown"
        assert len(calls) == 2
        assert EntitlementGuardService.get_current_usage(db, tenant, "sms.monthly_outbound_messages") == 1

        campaign = bulk_campaign_service.create_campaign(db, tenant, admin, BulkSmsCampaignCreate(
            sms_account_id=account, name="Synthetic failure campaign", body_template="Synthetic notice",
            timezone="UTC", send_window_start="00:00", send_window_end="23:59",
            manual_recipients=[ManualRecipientInput(phone="+61400000214"),
                               ManualRecipientInput(phone="+61400000215")],
        ))
        bulk_campaign_service.start_campaign(db, tenant, campaign.id)
        summary = asyncio.run(bulk_campaign_service.process_bulk_sms_campaigns(db, tenant_id=tenant))
        assert summary["failed"] == 2
        bulk_campaign_service.retry_failed_campaign(db, tenant, campaign.id)
        summary = asyncio.run(bulk_campaign_service.process_bulk_sms_campaigns(db, tenant_id=tenant))
        assert summary["failed"] == 1 and len(calls) == 5
        states = [(r.sms_source, r.delivery_state) for r in
                  db.query(UsageEventOutbox).filter_by(tenant_id=tenant).order_by(UsageEventOutbox.id)]
        assert states == [("verification", "released"), ("verification", "uncertain"),
                          ("bulk", "uncertain"), ("bulk", "released")]
        assert EntitlementGuardService.get_current_usage(db, tenant, "sms.monthly_outbound_messages") == 2


def test_rejected_and_unknown_queued_outcomes_and_legacy_key(session_factory, monkeypatch):
    from app.services.sms import rate_limit_service, ai_orchestrator, arrival_service, booking_notification_service
    from app.services.booking import appointment_workflow_service

    monkeypatch.setattr(rate_limit_service, "check_rate_limit_and_quiet_hours", lambda *_args: True)

    async def noop(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(outbox_worker, "reconcile_pending_android_gateway_messages", noop)
    monkeypatch.setattr(ai_orchestrator, "process_pending_sms_ai_jobs", noop)
    monkeypatch.setattr(arrival_service, "process_arrival_lifecycle_tick", noop)
    monkeypatch.setattr(bulk_campaign_service, "process_bulk_sms_campaigns", noop)
    monkeypatch.setattr(appointment_workflow_service, "process_appointment_workflow_tick", noop)
    monkeypatch.setattr(booking_notification_service, "process_due_booking_reminders", lambda *_a, **_k: 0)
    tenant, provider, _, account, conversation = _seed(session_factory, quota=2)
    outcomes = iter([("error", False), ("error", True), ("success", False)])
    calls = []

    class Carrier:
        normalise_address = staticmethod(normalize_sms_destination)

        async def send(self, _account, command):
            calls.append(command.idempotency_key)
            state, retryable = next(outcomes)
            return TransportSendResult(status=state, retryable=retryable)

    monkeypatch.setattr(outbox_worker, "get_transport_adapter", lambda _: Carrier())
    with session_factory() as db:
        # Other tests may leave reservations, but only these jobs are eligible.
        db.query(SmsOutboundJob).filter_by(status="PENDING").update({"status": "FAILED"})
        db.commit()
        rejected = _enqueue(db, account, conversation)
        rejected_id = rejected.id
        db.commit()
        asyncio.run(outbox_worker.process_pending_sms_outbound_jobs(db))
        assert EntitlementGuardService.get_current_usage(db, tenant, "sms.monthly_outbound_messages") == 0
        unknown = _enqueue(db, account, conversation)
        unknown_id = unknown.id
        db.commit()
        asyncio.run(outbox_worker.process_pending_sms_outbound_jobs(db))
        asyncio.run(outbox_worker.process_pending_sms_outbound_jobs(db))
        assert len(calls) == 2
        assert db.query(SmsOutboundJob).filter_by(message_id=unknown_id).one().error_log == UNCONFIRMED
        old = SmsMessage(tenant_id=tenant, provider_id=provider, sms_account_id=account,
                         conversation_id=conversation, direction="outbound", body="Synthetic old job",
                         normalized_body="synthetic old job", author_type="staff", status="queued")
        db.add(old)
        db.flush()
        old_id = old.id
        db.add(SmsOutboundJob(message_id=old_id, sms_account_id=account, status="PENDING"))
        UsageMeteringService.record_usage(db, tenant, "sms_outbound", idempotency_key=queued_key(tenant, old_id))
        asyncio.run(outbox_worker.process_pending_sms_outbound_jobs(db))
        assert len(calls) == 3
        rows = {r.idempotency_key: (r.delivery_state, r.sms_source) for r in
                db.query(UsageEventOutbox).filter_by(tenant_id=tenant)}
        assert rows == {
            queued_key(tenant, rejected_id): ("released", "queued"),
            queued_key(tenant, unknown_id): ("uncertain", "queued"),
            queued_key(tenant, old_id): ("pending", None),
        }


def _crash_after_remote_acceptance(database_url, receipt_file):
    engine = create_engine(database_url)

    def carrier_accepted(request):
        Path(receipt_file).write_text(json.dumps(_check_request(request), sort_keys=True))
        os._exit(23)

    with sessionmaker(bind=engine)() as db:
        UsageMeteringService.dispatch_pending_usage(db, _fake_billing(carrier_accepted))


def test_billing_multiworker_retry_and_crash_keep_stable_ids(session_factory, tmp_path):
    tenant, _, _, _, _ = _seed(session_factory, quota=3)
    restart_key = f"synthetic-billing-restart-{tenant}"
    unknown_key = f"synthetic-never-charge-{tenant}"
    legacy_key = f"synthetic-legacy-{tenant}"
    # Isolate this worker test from pending test rows of other tenants.
    with session_factory() as db:
        db.query(UsageEventOutbox).filter(UsageEventOutbox.sms_source.is_not(None),
            UsageEventOutbox.delivery_state.in_(["pending", "dispatching"])).update({"delivery_state": "delivered"})
        reserve_sms_usage(db, tenant, restart_key, "bulk")
        settle_sms_usage(db, tenant, restart_key, "accepted")
        reserve_sms_usage(db, tenant, unknown_key, "verification")
        settle_sms_usage(db, tenant, unknown_key, "unknown")
        db.commit()
        UsageMeteringService.record_usage(db, tenant, "sms_outbound", idempotency_key=legacy_key)

    started, resume = Event(), Event()
    first_payloads = []

    def timed_out(request):
        first_payloads.extend(_check_request(request))
        started.set()
        assert resume.wait(10)
        raise httpx.ReadTimeout("synthetic lost response", request=request)

    def first_worker():
        with session_factory() as db:
            return UsageMeteringService.dispatch_pending_usage(db, _fake_billing(timed_out))

    def must_not_call(_request):
        pytest.fail("Second billing worker reused an active claim")

    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(first_worker)
        try:
            assert started.wait(10)
            with session_factory() as db:
                assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(must_not_call)) == 0
        finally:
            resume.set()
        assert active.result(10) == 0

    with session_factory() as db:
        db.execute(update(UsageEventOutbox).where(UsageEventOutbox.idempotency_key == restart_key)
                   .values(dispatch_next_attempt_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        db.commit()
    receipt_file = tmp_path / "synthetic-provider-receipt.json"
    process = multiprocessing.get_context("spawn").Process(target=_crash_after_remote_acceptance,
        args=(os.environ["SMS_BILLING_TEST_DATABASE_URL"], str(receipt_file)))
    process.start()
    process.join(15)
    if process.is_alive():
        process.kill()
        process.join(5)
    assert process.exitcode == 23 and json.loads(receipt_file.read_text()) == first_payloads

    with session_factory() as db:
        assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(must_not_call)) == 0
        record = db.query(UsageEventOutbox).filter_by(idempotency_key=restart_key).one()
        assert record.delivery_state == "dispatching"
        record.dispatch_claim_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

        def accepts(request):
            assert _check_request(request) == first_payloads
            return httpx.Response(202, json={"message": "Event accepted for processing"})

        assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(accepts)) == 1
        db.refresh(record)
        assert record.delivery_state == "delivered" and record.retry_count == 3
        assert db.query(UsageEventOutbox).filter_by(idempotency_key=unknown_key).one().delivery_state == "uncertain"
        assert db.query(UsageEventOutbox).filter_by(idempotency_key=legacy_key).one().delivery_state == "pending"


def test_billing_expired_worker_cannot_overwrite_new_claim(session_factory):
    tenant, _, _, _, _ = _seed(session_factory)
    key = f"synthetic-worker-fence-{tenant}"
    with session_factory() as db:
        reserve_sms_usage(db, tenant, key, "queued")
        settle_sms_usage(db, tenant, key, "accepted")
        db.commit()

    entered, resume = Event(), Event()
    payloads = []

    def losing_worker(request):
        payloads.extend(_check_request(request))
        entered.set()
        assert resume.wait(10)
        return httpx.Response(503, json={"message": "synthetic unavailable"})

    def complete_first():
        with session_factory() as db:
            return UsageMeteringService.dispatch_pending_usage(db, _fake_billing(losing_worker))

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(complete_first)
        try:
            assert entered.wait(10)
            with session_factory() as db:
                record = db.query(UsageEventOutbox).filter_by(idempotency_key=key).one()
                record.dispatch_claim_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                db.commit()

                def winning_worker(request):
                    assert _check_request(request) == payloads
                    return httpx.Response(202, json={"message": "Event accepted for processing"})

                assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(winning_worker)) == 1
        finally:
            resume.set()
        assert first.result(10) == 0
    with session_factory() as db:
        record = db.query(UsageEventOutbox).filter_by(idempotency_key=key).one()
        assert record.delivery_state == "delivered" and record.retry_count == 2


def test_old_first_submission_allowed_but_ambiguous_replay_needs_review(session_factory):
    tenant, _, _, _, _ = _seed(session_factory, quota=2)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    first_key = f"synthetic-old-first-{tenant}"
    crashed_key = f"synthetic-old-crash-{tenant}"
    with session_factory() as db:
        reserve_sms_usage(db, tenant, first_key, "queued", occurred_at=old)
        settle_sms_usage(db, tenant, first_key, "accepted")
        crashed, _ = reserve_sms_usage(db, tenant, crashed_key, "bulk", occurred_at=old)
        crashed.delivery_state = "dispatching"
        crashed.retry_count = 1
        crashed.dispatch_claim_token = "synthetic-worker-crash"
        crashed.dispatch_claim_expires_at = old + timedelta(minutes=2)
        db.commit()

        seen = []

        def loses_receipt(request):
            seen.extend(_check_request(request))
            raise httpx.ReadTimeout("synthetic acceptance without receipt", request=request)

        assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(loses_receipt)) == 0
        assert [(e["event_id"], e["timestamp"]) for e in seen] == [(first_key, old.isoformat())]

        def must_not_retry(_request):
            pytest.fail("An old ambiguous billing submission was sent again")

        assert UsageMeteringService.dispatch_pending_usage(db, _fake_billing(must_not_retry)) == 0
        states = {r.idempotency_key: r.delivery_state for r in
                  db.query(UsageEventOutbox).filter_by(tenant_id=tenant)}
        assert states == {first_key: "dispatch_review", crashed_key: "dispatch_review"}


def test_booking_confirmation_obeys_caller_commit_and_rollback(session_factory):
    from app.core.state_machine import BookingStatus
    from app.models.booking import Booking
    from app.models.notification import NotificationLog, ReminderRule
    from app.models.service import Service
    from app.services.sms.booking_notification_service import enqueue_booking_confirmation_sms

    tenant, provider, _, account, conversation = _seed(session_factory, quota=5)
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        client = Client(tenant_id=tenant, phone='0410000211', active=True)
        service = Service(tenant_id=tenant, name='Synthetic appointment', duration=45, active=True)
        rule = ReminderRule(tenant_id=tenant, name='Synthetic confirmation',
            event_type='booking.confirmed', channel='sms', timing='after', offset_minutes=0, active=True)
        db.add_all([client, service, rule]); db.commit()
        client_id, service_id = client.id, service.id

    def create_booking(db):
        booking=Booking(tenant_id=tenant, client_id=client_id, provider_id=provider,
            service_id=service_id, start_time=now+timedelta(hours=4),
            end_time=now+timedelta(hours=5), status=BookingStatus.CONFIRMED, client_name='Synthetic alias')
        db.add(booking); db.flush()
        result=enqueue_booking_confirmation_sms(db,booking,base_url='https://example.invalid',now=now,commit=False)
        assert result['enqueued'], result
        return booking.id, result['message_id']

    with session_factory() as db:
        booking_id, message_id = create_booking(db)
        with session_factory() as observer:
            assert observer.get(Booking,booking_id) is None
            assert observer.get(SmsMessage,message_id) is None
        db.rollback()
    with session_factory() as observer:
        assert observer.get(Booking,booking_id) is None
        assert observer.get(SmsMessage,message_id) is None
        assert observer.query(NotificationLog).filter_by(booking_id=booking_id).count() == 0
        assert observer.query(UsageEventOutbox).filter_by(tenant_id=tenant).count() == 0
    with session_factory() as db:
        booking_id, message_id = create_booking(db)
        db.commit()
    with session_factory() as observer:
        assert observer.get(Booking,booking_id) is not None
        assert observer.get(SmsMessage,message_id) is not None
        assert observer.query(NotificationLog).filter_by(booking_id=booking_id).count() == 1
        assert observer.query(UsageEventOutbox).filter_by(tenant_id=tenant,delivery_state='held').count() == 1


def test_public_arrival_reschedule_rollback_includes_confirmation(session_factory, monkeypatch):
    from starlette.background import BackgroundTasks
    from starlette.requests import Request
    from app.api.routers import public_arrival as route
    from app.core.state_machine import BookingStatus
    from app.models.booking import Booking
    from app.models.schedule import ProviderWorkDay
    from app.models.service import Service
    from app.schemas.sms_arrival import PublicArrivalRescheduleRequest
    from app.services.booking import slot_allocation_service
    from app.services.sms.arrival_service import create_arrival_session

    tenant, provider, _, account, conversation = _seed(session_factory, quota=5)
    now=datetime.now(timezone.utc).replace(minute=0,second=0,microsecond=0)
    original=now+timedelta(hours=2); target=now+timedelta(hours=4)
    with session_factory() as db:
        client=Client(tenant_id=tenant,phone='0410000211',active=True)
        service=Service(tenant_id=tenant,name='Synthetic appointment',duration=60,active=True)
        db.add_all([client,service]);db.flush()
        conv=db.get(SmsConversation,conversation);conv.client_id=client.id
        for weekday in range(7):
            db.add(ProviderWorkDay(tenant_id=tenant,provider_id=provider,weekday=weekday,
                start_time='00:00',end_time='23:59',is_working=True))
        booking=Booking(tenant_id=tenant,client_id=client.id,provider_id=provider,service_id=service.id,
            start_time=original,end_time=original+timedelta(hours=1),status=BookingStatus.CONFIRMED,service_mode='in_call')
        db.add(booking);db.flush();slot_allocation_service.create_allocations_for_booking(db,booking=booking,buffer_before=0,buffer_after=0)
        invitation=create_arrival_session(db,tenant_id=tenant,booking_id=booking.id,conversation_id=conversation)
        booking_id=booking.id;token=invitation.token;db.commit()

    original_enqueue=route.enqueue_outbound_message_transactional
    def fail_after_enqueue(*args,**kwargs):
        original_enqueue(*args,**kwargs)
        raise RuntimeError('synthetic failure after queueing')
    monkeypatch.setattr(route,'enqueue_outbound_message_transactional',fail_after_enqueue)
    request=Request({'type':'http','method':'POST','path':'/api/public/arrival/reschedule',
                     'headers':[],'client':('127.0.0.1',1234),'server':('test',80),'scheme':'http'})
    with session_factory() as db:
        handler=getattr(route.post_public_arrival_reschedule,'__wrapped__',route.post_public_arrival_reschedule)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(handler(request=request,payload=PublicArrivalRescheduleRequest(new_start=target),
                background_tasks=BackgroundTasks(),x_arrival_token=token,db=db))
        assert exc.value.status_code==503
    with session_factory() as db:
        assert db.get(Booking,booking_id).start_time==original
        assert db.query(SmsMessage).filter_by(tenant_id=tenant,direction='outbound').count()==0
        assert db.query(UsageEventOutbox).filter_by(tenant_id=tenant).count()==0
    monkeypatch.setattr(route,'enqueue_outbound_message_transactional',original_enqueue)
    with session_factory() as db:
        response=asyncio.run(handler(request=request,payload=PublicArrivalRescheduleRequest(new_start=target),
            background_tasks=BackgroundTasks(),x_arrival_token=token,db=db))
        assert response.status == 'rescheduled'
    with session_factory() as db:
        assert db.get(Booking,booking_id).start_time==target
        assert db.query(SmsMessage).filter_by(tenant_id=tenant,direction='outbound').count()==1
        assert db.query(UsageEventOutbox).filter_by(tenant_id=tenant,delivery_state='held').count()==1
