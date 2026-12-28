"""Synthetic regression tests for ambiguous arrival and appointment replies."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentAssistantMessage, AppointmentWorkflowCase
from app.models.booking import Booking
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_message import SmsMessage
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.tools import AssistantToolEngine
from app.services.booking import appointment_workflow_service as workflow
from test_port1a_live_sms_ai import port1a_env  # noqa: F401
from test_appointment_workflow import wf_env  # noqa: F401


def _signal(db, env, **overrides):
    values = dict(tenant_id=env["t1"].id, provider_id=env["p1"].id,
                  channel_type="sms", channel_account_id=env["acc1"].id,
                  conversation_id=env["conv1"].id)
    values.update(overrides)
    return AssistantToolEngine(allow_booking_mutations=True).execute_tool(
        "signal_customer_arrival", {}, RuntimeContext(**values), db)


def _booking(db, env, start, *, status=BookingStatus.CONFIRMED, with_session=True):
    booking = Booking(tenant_id=env["t1"].id, client_id=env["c1"].id,
                      provider_id=env["p1"].id, service_id=env["s1"].id,
                      start_time=start, end_time=start + timedelta(minutes=30), status=status)
    db.add(booking)
    db.flush()
    session = None
    if with_session:
        session = SmsArrivalSession(booking_id=booking.id, conversation_id=env["conv1"].id,
                                    status="invited")
        db.add(session)
    db.commit()
    return booking, session


def test_single_booking_unbound_tool_requires_review(db_session, port1a_env):
    booking, session = _booking(db_session, port1a_env, datetime.now(timezone.utc) + timedelta(minutes=15))
    result = _signal(db_session, port1a_env)
    assert result["success"] is False and result["status"] == "needs_review"
    db_session.expire_all()
    saved = db_session.get(SmsArrivalSession, session.id)
    assert saved.arrived_at is None and saved.status == "invited"


def test_two_plausible_bookings_are_not_guessed(db_session, port1a_env):
    now = datetime.now(timezone.utc)
    _, first = _booking(db_session, port1a_env, now + timedelta(minutes=15))
    _, second = _booking(db_session, port1a_env, now + timedelta(minutes=45))
    result = _signal(db_session, port1a_env)
    assert result["success"] is False and result["status"] == "needs_review"
    db_session.expire_all()
    assert db_session.get(SmsArrivalSession, first.id).arrived_at is None
    assert db_session.get(SmsArrivalSession, second.id).arrived_at is None


def test_distant_session_and_account_mismatch_are_rejected(db_session, port1a_env):
    _, far = _booking(db_session, port1a_env, datetime.now(timezone.utc) + timedelta(days=5))
    assert _signal(db_session, port1a_env)["success"] is False
    assert _signal(db_session, port1a_env, channel_account_id=port1a_env["acc2"].id)["success"] is False
    db_session.expire_all()
    assert db_session.get(SmsArrivalSession, far.id).arrived_at is None


def test_unbound_tool_does_not_create_arrival_session(db_session, port1a_env):
    booking, _ = _booking(db_session, port1a_env, datetime.now(timezone.utc) + timedelta(minutes=10), with_session=False)
    result = _signal(db_session, port1a_env)
    assert result["success"] is False and result["status"] == "needs_review"
    assert db_session.query(SmsArrivalSession).filter_by(booking_id=booking.id).count() == 0


def _workflow_case(db, env, booking):
    case = AppointmentWorkflowCase(tenant_id=env["tenant_a"].id, provider_id=env["provider_a1"].id,
        client_id=env["client_a1"].id, conversation_id=env["conv_a1"].id,
        booking_id=booking.id, state="awaiting_client_reply", monitored_start_time=booking.start_time)
    db.add(case)
    db.flush()
    return case


def _workflow_message(db, env):
    message = SmsMessage(tenant_id=env["tenant_a"].id, provider_id=env["provider_a1"].id,
        sms_account_id=env["account_a1"].id, conversation_id=env["conv_a1"].id,
        body="Synthetic reply", direction="inbound", author_type="customer", status="received",
        occurred_at=env["now"], received_at=env["now"])
    db.add(message)
    db.commit()
    return message


def _second_booking(db, env):
    first = env["booking_a1"]
    second = Booking(tenant_id=first.tenant_id, client_id=first.client_id, provider_id=first.provider_id,
        service_id=first.service_id, start_time=env["now"] + timedelta(hours=2),
        end_time=env["now"] + timedelta(hours=3), status=BookingStatus.CONFIRMED, service_mode="in_call")
    db.add(second)
    db.flush()
    return second


def test_sqlite_guard_fails_closed_before_classification(db_session, wf_env, monkeypatch):
    first = _workflow_case(db_session, wf_env, wf_env["booking_a1"])
    second = _workflow_case(db_session, wf_env, _second_booking(db_session, wf_env))
    message = _workflow_message(db_session, wf_env)
    async def no_model(*args, **kwargs):
        raise AssertionError("Unsupported guard must not reach the model")
    monkeypatch.setattr(workflow, "_classify_client_reply", no_model)
    result = asyncio.run(workflow.handle_client_workflow_reply(db_session, wf_env["conv_a1"], message, now=wf_env["now"]))
    db_session.commit()
    assert result is None
    assert all(case.state == "awaiting_client_reply" for case in (first, second))
    assert wf_env["conv_a1"].state == "auto-reply"
    assert db_session.query(AppointmentAssistantMessage).filter(AppointmentAssistantMessage.requires_alert.is_(True)).count() == 1


def test_signal_customer_arrival_returns_no_booking_yet_without_confirmed_booking(
    db_session, port1a_env
):
    # Without any confirmed booking, signal_customer_arrival must return no_booking_yet
    res_no_booking = _signal(db_session, port1a_env)
    assert res_no_booking["success"] is False
    assert res_no_booking["status"] == "no_booking_yet"

    # Once a confirmed booking exists, it preserves needs_review
    _booking(db_session, port1a_env, datetime.now(timezone.utc) + timedelta(minutes=15), with_session=False)
    res_with_booking = _signal(db_session, port1a_env)
    assert res_with_booking["success"] is False
    assert res_with_booking["status"] == "needs_review"
