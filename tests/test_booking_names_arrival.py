"""Synthetic checks that display names come from the appointment."""
from types import SimpleNamespace
from test_appointment_workflow import wf_env  # noqa: F401
from app.models.appointment_workflow import AppointmentWorkflowCase
from app.services.booking import appointment_workflow_service as workflow
from app.services.sms.arrival_service import _load_arrival_display_names
from app.services.sms.booking_notification_service import _build_template_variables


def test_booking_name_used_across_arrival_workflow_and_notifications(db_session, wf_env):
    env = wf_env
    booking = env['booking_a1']
    client = env['client_a1']
    client.name = 'Profile Alias'
    booking.client_name = 'Appointment Name'
    case = AppointmentWorkflowCase(tenant_id=booking.tenant_id, booking_id=booking.id,
        provider_id=booking.provider_id, client_id=booking.client_id,
        conversation_id=env['conv_a1'].id, state='monitoring', monitored_start_time=booking.start_time)
    db_session.add(case)
    db_session.flush()
    scoped = SimpleNamespace(booking=booking)
    def names():
        return (_load_arrival_display_names(db_session, scoped, include_client_name=True)['client_name'],
                workflow.serialize_case_summary(db_session, case)['client_name'],
                _build_template_variables(db_session, booking=booking, client=client,
                    tenant=env['tenant_a'], arrival_link=None, now_utc=env['now'])['name'])
    assert names() == ('Appointment Name',) * 3
    assert workflow._display_context(db_session, booking)[2] == 'Appointment'
    booking.client_name = None
    assert names() == ('name not recorded', 'name not recorded', 'Profile Alias')
    assert workflow._display_context(db_session, booking)[2] is None
    assert client.name == 'Profile Alias'
    client.name = 'name not recorded'
    assert _build_template_variables(db_session, booking=booking, client=client,
        tenant=env['tenant_a'], arrival_link=None, now_utc=env['now'])['name'] == 'there'
    client.name = None
    assert _build_template_variables(db_session, booking=booking, client=client,
        tenant=env['tenant_a'], arrival_link=None, now_utc=env['now'])['name'] == 'there'


def test_staff_facing_booking_names_scrub_numbers(db_session, wf_env):
    env = wf_env
    booking = env['booking_a1']
    case = AppointmentWorkflowCase(tenant_id=booking.tenant_id, booking_id=booking.id,
        provider_id=booking.provider_id, client_id=booking.client_id,
        conversation_id=env['conv_a1'].id, state='monitoring', monitored_start_time=booking.start_time)
    db_session.add(case)
    db_session.flush()
    for alias in ('0412345678', '0412 345 678'):
        booking.client_name = alias
        arrival = _load_arrival_display_names(db_session, SimpleNamespace(booking=booking), include_client_name=True)['client_name']
        summary = workflow.serialize_case_summary(db_session, case)['client_name']
        assert arrival == '[redacted-phone]'
        assert summary == '[redacted-phone]'
        assert booking.client_name == alias
