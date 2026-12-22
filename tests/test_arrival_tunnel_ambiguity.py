"""Synthetic SMS arrival association regression tests."""
from datetime import timedelta
import pytest

from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.sms_arrival import SmsArrivalMessage, SmsArrivalSession
from app.services.sms.arrival_service import handle_inbound_sms_arrival_tunnel, SmsArrivalDecisionUnavailable
from test_arrivals_v2_port2b import port2b_fixture  # noqa: F401


def test_two_live_sessions_do_not_guess_or_check_in(db_session, port2b_fixture):
    env = port2b_fixture
    first = env['inv1'].session
    first_booking = env['booking1']
    booking = Booking(tenant_id=first_booking.tenant_id, client_id=first_booking.client_id,
                      provider_id=first_booking.provider_id, service_id=first_booking.service_id,
                      start_time=env['now'] + timedelta(minutes=40),
                      end_time=env['now'] + timedelta(minutes=100),
                      status=BookingStatus.CONFIRMED)
    db_session.add(booking)
    db_session.flush()
    second = SmsArrivalSession(booking_id=booking.id, conversation_id=env['conv1'].id,
                               status='invited')
    db_session.add(second)
    db_session.flush()

    # SQLite has no per-client trigger guard: the direct service must refuse.
    # The actual webhook catches this and persists a staff alert; the separate
    # PostgreSQL integration probe verifies two candidates cause clarification.
    with pytest.raises(SmsArrivalDecisionUnavailable):
        handle_inbound_sms_arrival_tunnel(db_session, conversation=env['conv1'],
                                         inbound_body='I have arrived', now=env['now'])
    assert first.arrived_at is None and second.arrived_at is None
    assert db_session.query(SmsArrivalMessage).filter(
        SmsArrivalMessage.arrival_session_id.in_([first.id, second.id])).count() == 0
