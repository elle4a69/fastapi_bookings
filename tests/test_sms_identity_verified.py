"""Synthetic SMS booking identity and per-appointment name regression tests."""
from app.models import Booking, Client
from app.services.booking.conversational_booking_service import propose_sms_booking, confirm_sms_booking_proposal
from tests.test_sms_conversational_booking import sms_booking_env, _future_local_iso


def propose(db, env, name='Synthetic alias'):
    return propose_sms_booking(db, tenant_id=env['t1'].id, provider_id=env['p1'].id,
        conversation_id=env['conv1'].id, service_id=env['s1'].id,
        start_time_iso=_future_local_iso(days=4, hour=14), created_turn_ref='synthetic-proposal', client_name=name)


def test_sms_booking_creates_nameless_identity_with_booking_name(db_session, sms_booking_env):
    env = sms_booking_env
    proposal = propose(db_session, env)
    assert proposal['success']
    result = confirm_sms_booking_proposal(db_session, tenant_id=env['t1'].id, provider_id=env['p1'].id,
        conversation_id=env['conv1'].id, proposal_id=proposal['proposal_id'], current_turn_ref='synthetic-confirm')
    assert result['success']
    booking = db_session.query(Booking).filter_by(id=result['booking_id']).one()
    customer = db_session.query(Client).filter_by(id=booking.client_id).one()
    assert booking.client_name == 'Synthetic alias' and customer.name is None
    assert customer.phone == '61411222333'


def test_sms_booking_reuses_normalized_phone(db_session, sms_booking_env):
    env = sms_booking_env
    customer = Client(tenant_id=env['t1'].id, phone='0411222333', active=True)
    db_session.add(customer); db_session.commit()
    proposal = propose(db_session, env)
    assert proposal['success']
    result = confirm_sms_booking_proposal(db_session, tenant_id=env['t1'].id, provider_id=env['p1'].id,
        conversation_id=env['conv1'].id, proposal_id=proposal['proposal_id'], current_turn_ref='synthetic-confirm')
    assert result['success']
    assert db_session.query(Booking).filter_by(id=result['booking_id']).one().client_id == customer.id


def test_sms_booking_rejects_duplicate_or_wrong_link(db_session, sms_booking_env):
    env = sms_booking_env
    first = Client(tenant_id=env['t1'].id, phone='0411222333', active=True)
    duplicate = Client(tenant_id=env['t1'].id, phone='61411222333', active=True)
    db_session.add_all([first, duplicate]); db_session.commit()
    result = propose(db_session, env)
    assert not result['success'] and result['requires_escalation']
    db_session.delete(duplicate); db_session.commit()
    wrong = Client(tenant_id=env['t1'].id, phone='0411999888', active=True)
    db_session.add(wrong); db_session.flush(); env['conv1'].client_id = wrong.id; db_session.commit()
    result = propose(db_session, env)
    assert not result['success'] and result['requires_escalation']
