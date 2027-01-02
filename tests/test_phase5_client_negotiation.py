"""Phase 5 verification tests: Autonomous Client Negotiation, Commitment Ledger & R-17 Row Locks."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.client import Client
from app.models.disruption import (
    ClientCommitment,
    DisruptionCase,
    DisruptionParticipant,
    DisruptionPlan,
)
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import BookingCommandService
from app.services.booking.disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    DisruptionValidationError,
    detect_or_update_disruption,
)
from app.services.booking.negotiation_service import (
    handle_no_show_threshold_breach,
    invalidate_pending_commitments_for_booking,
    record_client_negotiation_response,
    request_downstream_eta_or_pushback,
)
from app.services.booking.operational_window import normalize_to_utc
from app.services.booking.operations_policy_service import upsert_policy
from app.services.sms.arrival_service import (
    create_arrival_session,
    mark_customer_arrived,
    resolve_arrival_token,
)
from app.services.sms.communication_arbiter import (
    AI_AUTOMATED_INTENTS,
    evaluate_outbound_dispatch,
)


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def _seed_negotiation_env(db_session, *, subdomain: str, tz: str = "UTC"):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone=tz,
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
    )
    db_session.add(tenant)
    db_session.flush()

    owner = User(
        tenant_id=tenant.id,
        login=f"owner_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="owner",
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name="SYNTHETIC Deep Tissue",
        duration=60,
        price=120.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        buffer_before=0,
        buffer_after=0,
    )
    client_1 = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Alice Trigger",
        email=f"alice_{subdomain}@example.invalid",
        phone="+61400000101",
    )
    client_2 = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Bob Downstream",
        email=f"bob_{subdomain}@example.invalid",
        phone="+61400000102",
    )
    db_session.add_all([owner, provider, service, client_1, client_2])
    db_session.flush()

    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id, service_id=service.id, provider_id=provider.id
        )
    )
    for wd in range(7):
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd,
                is_working=True,
                start_time="00:00",
                end_time="23:59",
            )
        )

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name=f"SYNTHETIC Line {subdomain}",
        sender_address="+61400000999",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    conv_1 = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61400000101",
        client_id=client_1.id,
        state="auto-reply",
        ai_enabled=True,
    )
    conv_2 = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61400000102",
        client_id=client_2.id,
        state="auto-reply",
        ai_enabled=True,
    )
    db_session.add_all([conv_1, conv_2])
    db_session.flush()

    return {
        "tenant": tenant,
        "owner": owner,
        "provider": provider,
        "service": service,
        "client_1": client_1,
        "client_2": client_2,
        "account": account,
        "conv_1": conv_1,
        "conv_2": conv_2,
    }


def _create_booking(
    db_session,
    *,
    env: dict,
    client_obj: Client,
    start_dt: datetime,
    end_dt: datetime,
    status: BookingStatus = BookingStatus.CONFIRMED,
) -> Booking:
    booking = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        client_id=client_obj.id,
        start_time=start_dt,
        end_time=end_dt,
        service_mode=ServiceMode.IN_CALL.value,
        status=status,
    )
    db_session.flush()
    return booking


def _setup_disruption_pair(db_session, *, subdomain: str, autonomy_level: str = "auto_notify"):
    env = _seed_negotiation_env(db_session, subdomain=subdomain)
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={
            "autonomy_level": autonomy_level,
            "eta_cooldown_minutes": 30,
            "max_auto_pushback_minutes": 60,
            "delay_intervention_threshold_minutes": 15,
            "delay_threshold_strict_gt": True,
        },
        actor_user_id=env["owner"].id,
    )
    d = date(2027, 3, 15)
    b1 = _create_booking(
        db_session,
        env=env,
        client_obj=env["client_1"],
        start_dt=datetime(2027, 3, 15, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 3, 15, 10, 0, tzinfo=timezone.utc),
    )
    b2 = _create_booking(
        db_session,
        env=env,
        client_obj=env["client_2"],
        start_dt=datetime(2027, 3, 15, 10, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 3, 15, 11, 0, tzinfo=timezone.utc),
    )
    # Trigger a 30-minute delay on b1 (IN_PROGRESS overrun)
    BookingCommandService.transition_status(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b1.id,
        target_status=BookingStatus.IN_PROGRESS,
    )
    now_t = datetime(2027, 3, 15, 10, 30, tzinfo=timezone.utc)
    case = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="test_overrun",
        now=now_t,
    )
    db_session.flush()
    assert case is not None
    return env, case, b1, b2, now_t


def test_alembic_w8a9b0c1d228_upgrade_downgrade_and_schema_parity(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.db.database import Base

    db_path = tmp_path / "phase5_mig.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    eng = create_engine(db_url)
    Base.metadata.create_all(
        eng,
        tables=[t for t in Base.metadata.sorted_tables if t.name != "client_commitments"],
    )
    cfg = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    alembic_command.stamp(cfg, "v7f8a9b0c127")
    alembic_command.upgrade(cfg, "w8a9b0c1d228")

    insp = inspect(eng)
    assert "client_commitments" in insp.get_table_names()
    idx_names = {ix["name"] for ix in insp.get_indexes("client_commitments")}
    assert "ix_client_commitments_case_booking_status" in idx_names
    assert "ix_client_commitments_booking_type_recorded" in idx_names

    alembic_command.downgrade(cfg, "v7f8a9b0c127")
    insp_after = inspect(create_engine(db_url))
    assert "client_commitments" not in insp_after.get_table_names()


def test_t04_eta_cooldown_suppresses_duplicates_and_allows_after_expiry(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t04", autonomy_level="auto_notify"
    )
    c1 = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="eta_request",
        operator_triggered=False,
        now=now_t,
    )
    assert c1.status == "pending"
    assert c1.commitment_type == "eta_request"

    # Within 30-minute cooldown -> suppressed
    with pytest.raises(DisruptionConflictError, match="eta_cooldown_minutes"):
        request_downstream_eta_or_pushback(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            booking_id=b2.id,
            negotiation_type="eta_request",
            operator_triggered=False,
            now=now_t + timedelta(minutes=15),
        )

    # After 30-minute cooldown -> allowed
    c2 = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="eta_request",
        operator_triggered=False,
        now=now_t + timedelta(minutes=31),
    )
    assert c2.id != c1.id


def test_t08_zero_cross_client_disclosure_and_arbiter_manual_takeover(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t08", autonomy_level="auto_notify"
    )
    assert "disruption_eta_request" in AI_AUTOMATED_INTENTS
    assert "disruption_pushback_offer" in AI_AUTOMATED_INTENTS

    c1 = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="pushback_offer",
        operator_triggered=False,
        now=now_t,
    )
    msg = db_session.query(SmsMessage).filter(SmsMessage.id == c1.source_message_id).one()
    job = db_session.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == msg.id).one()

    # Zero cross-client disclosure: must NOT contain client_1's name or internal overrun wording
    assert "Alice" not in msg.body
    assert "Trigger" not in msg.body
    assert "overrun" not in msg.body.lower()
    assert "disruption" not in msg.body.lower()
    assert job.intent_type == "disruption_pushback_offer"
    assert job.expected_booking_id == b2.id
    assert job.expected_booking_version == b2.version

    # Manual takeover suppresses AI-authored negotiation SMS via communication_arbiter
    env["conv_2"].state = "taken-over"
    db_session.flush()
    decision = evaluate_outbound_dispatch(db_session, job, msg, env["conv_2"], now=now_t)
    assert decision.disposition == "suppress"
    assert decision.reason == "conversation_manual_takeover"


def test_t06_eta_report_never_grants_move_consent_and_rejects_accept_decline(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t06", autonomy_level="auto_notify"
    )
    c_eta = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="eta_request",
        operator_triggered=False,
        now=now_t,
    )

    with pytest.raises(DisruptionValidationError):
        record_client_negotiation_response(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            commitment_id=c_eta.id,
            outcome="accept",
            now=now_t + timedelta(minutes=2),
        )

    res = record_client_negotiation_response(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        commitment_id=c_eta.id,
        outcome="eta_report",
        eta_minutes=12,
        now=now_t + timedelta(minutes=2),
    )
    assert res.outcome == "eta_recorded"
    assert res.commitment.status == "accepted"

    # Must create an eta_reported ledger row
    eta_rows = (
        db_session.query(ClientCommitment)
        .filter(
            ClientCommitment.booking_id == b2.id,
            ClientCommitment.commitment_type == "eta_reported",
        )
        .all()
    )
    assert len(eta_rows) == 1

    # ETA report must NEVER grant move consent on DisruptionParticipant
    part = (
        db_session.query(DisruptionParticipant)
        .filter(DisruptionParticipant.case_id == case.id, DisruptionParticipant.booking_id == b2.id)
        .one()
    )
    assert part.consent_status != "granted"


def test_t05_decline_protects_punctual_client_and_escalates(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t05", autonomy_level="auto_reschedule_with_consent"
    )
    orig_start = b2.start_time
    orig_end = b2.end_time

    offer = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="pushback_offer",
        operator_triggered=False,
        now=now_t,
    )
    res = record_client_negotiation_response(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        commitment_id=offer.id,
        outcome="decline",
        now=now_t + timedelta(minutes=3),
    )
    assert res.outcome == "declined"
    assert res.commitment.status == "declined"

    db_session.refresh(b2)
    db_session.refresh(case)
    assert normalize_to_utc(b2.start_time) == normalize_to_utc(orig_start)
    assert normalize_to_utc(b2.end_time) == normalize_to_utc(orig_end)
    assert case.state == "escalated"
    assert case.escalation_reason == "client_declined_pushback"


def test_t19_autonomy_gate_and_auto_reschedule_with_consent(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t19", autonomy_level="observe"
    )
    with pytest.raises(DisruptionAuthorityError):
        request_downstream_eta_or_pushback(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            booking_id=b2.id,
            negotiation_type="pushback_offer",
            operator_triggered=False,
            now=now_t,
        )

    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={"autonomy_level": "auto_reschedule_with_consent"},
        actor_user_id=env["owner"].id,
    )
    # Re-sync case policy_version
    case = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=case.target_local_date,
        trigger_source="policy_refresh",
        now=now_t,
    )
    offer = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="pushback_offer",
        operator_triggered=False,
        now=now_t,
    )
    res = record_client_negotiation_response(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        commitment_id=offer.id,
        outcome="accept",
        now=now_t + timedelta(minutes=2),
    )
    assert res.outcome == "accepted"
    db_session.refresh(b2)
    db_session.refresh(case)
    assert normalize_to_utc(b2.start_time) > datetime(2027, 3, 15, 10, 0, tzinfo=timezone.utc)
    assert case.state == "resolved"


def test_t25_conservative_no_show_default_escalates_without_cancelling(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t25", autonomy_level="auto_reschedule_with_consent"
    )
    updated_case = handle_no_show_threshold_breach(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        now=now_t,
    )
    db_session.refresh(b2)
    assert b2.status == BookingStatus.CONFIRMED
    assert updated_case.state == "escalated"
    assert updated_case.escalation_reason == "no_show_threshold_exceeded_staff_review"

    ev = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["tenant"].id,
            OutboxEvent.type == "disruption.no_show_staff_escalation",
        )
        .first()
    )
    assert ev is not None


def test_t26_post_cancellation_reply_never_restores_booking(db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t26", autonomy_level="auto_reschedule_with_consent"
    )
    offer = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="pushback_offer",
        operator_triggered=False,
        now=now_t,
    )
    BookingCommandService.transition_status(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b2.id,
        target_status=BookingStatus.CANCELLED,
        reason="client_cancelled",
    )
    db_session.flush()

    res = record_client_negotiation_response(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        commitment_id=offer.id,
        outcome="accept",
        now=now_t + timedelta(minutes=5),
    )
    assert res.outcome == "post_cancellation_escalated"
    assert res.commitment.status == "cancelled"
    db_session.refresh(b2)
    db_session.refresh(case)
    assert b2.status == BookingStatus.CANCELLED
    assert case.state == "escalated"
    assert case.escalation_reason == "post_cancellation_client_reply"


def test_t10_t11_r17_arrival_checkin_locks_and_invalidates_pending_commitments(client, db_session):
    env = _seed_negotiation_env(db_session, subdomain="p5-r17")
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={
            "autonomy_level": "auto_notify",
            "max_auto_pushback_minutes": 60,
            "delay_intervention_threshold_minutes": 15,
        },
        actor_user_id=env["owner"].id,
    )
    now_real = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    b1 = _create_booking(
        db_session,
        env=env,
        client_obj=env["client_1"],
        start_dt=now_real - timedelta(minutes=60),
        end_dt=now_real - timedelta(minutes=15),
    )
    b2 = _create_booking(
        db_session,
        env=env,
        client_obj=env["client_2"],
        start_dt=now_real + timedelta(minutes=10),
        end_dt=now_real + timedelta(minutes=70),
    )
    BookingCommandService.transition_status(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b1.id,
        target_status=BookingStatus.IN_PROGRESS,
    )
    now_t = now_real + timedelta(minutes=10)
    case = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=b2.start_time.date(),
        trigger_source="test_overrun_arrival",
        now=now_t,
    )
    assert case is not None
    offer = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b2.id,
        negotiation_type="pushback_offer",
        proposed_start=b2.start_time + timedelta(minutes=20),
        proposed_end=b2.end_time + timedelta(minutes=20),
        operator_triggered=False,
        now=now_real,
    )
    inv = create_arrival_session(
        db_session,
        tenant_id=env["tenant"].id,
        conversation_id=env["conv_2"].id,
        booking_id=b2.id,
        now=now_real - timedelta(minutes=5),
    )
    db_session.commit()

    # Verify R-17 lock_for_update=True works on resolve_arrival_token
    scoped = resolve_arrival_token(
        db_session,
        inv.token,
        now=now_real,
        lock_for_update=True,
    )
    assert scoped.booking.id == b2.id

    res = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv.token},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "arrived"

    db_session.refresh(offer)
    assert offer.status == "superseded"
    assert offer.agreed_value_json == {"invalidation_reason": "client_arrived"}

    # Subsequent response must fail closed with DisruptionConflictError
    with pytest.raises(DisruptionConflictError):
        record_client_negotiation_response(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            commitment_id=offer.id,
            outcome="accept",
            now=datetime(2027, 3, 15, 9, 56, tzinfo=timezone.utc),
        )

    # T-11: direct helper invalidates pending commitments on booking mutation
    c_new = request_downstream_eta_or_pushback(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        booking_id=b1.id,
        negotiation_type="pushback_offer",
        proposed_start=datetime(2027, 3, 15, 9, 15, tzinfo=timezone.utc),
        proposed_end=datetime(2027, 3, 15, 10, 15, tzinfo=timezone.utc),
        operator_triggered=True,
        now=now_t,
    )
    count = invalidate_pending_commitments_for_booking(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b1.id,
        reason="booking_rescheduled",
        now_utc=now_t + timedelta(minutes=1),
    )
    assert count == 1
    db_session.refresh(c_new)
    assert c_new.status == "superseded"


def test_t28_stale_offer_persists_superseded_and_returns_409_via_api(client, db_session):
    env, case, b1, b2, now_t = _setup_disruption_pair(
        db_session, subdomain="p5-t28", autonomy_level="auto_notify"
    )
    headers = _auth_headers(env["tenant"], env["owner"])
    db_session.commit()

    # Dispatch pushback offer via REST API
    res_neg = client.post(
        f"/api/admin/booking-operations/disruptions/{case.id}/negotiate",
        headers=headers,
        json={"booking_id": b2.id, "negotiation_type": "pushback_offer"},
    )
    assert res_neg.status_code == 201
    commitment_id = res_neg.json()["id"]

    # List commitments endpoint
    res_list = client.get(
        f"/api/admin/booking-operations/disruptions/{case.id}/commitments",
        headers=headers,
    )
    assert res_list.status_code == 200
    assert res_list.json()["total"] == 1

    # Mutate booking version behind the offer (stale offer)
    BookingCommandService.reschedule_booking(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b2.id,
        new_start=datetime(2027, 3, 15, 11, 0, tzinfo=timezone.utc),
        new_end=datetime(2027, 3, 15, 12, 0, tzinfo=timezone.utc),
    )
    db_session.commit()

    res_resp = client.post(
        f"/api/admin/booking-operations/disruptions/{case.id}/commitments/{commitment_id}/respond",
        headers=headers,
        json={"outcome": "accept", "source_channel": "sms"},
    )
    assert res_resp.status_code == 409
    body = res_resp.json()
    assert body["outcome"] == "stale_superseded"
    assert body["commitment"]["status"] == "superseded"

    # Verify supersession survived in DB (was NOT rolled back on 409)
    db_session.expire_all()
    persisted = db_session.query(ClientCommitment).filter(ClientCommitment.id == commitment_id).one()
    assert persisted.status == "superseded"
    assert persisted.agreed_value_json["stale_rejected"] is True
