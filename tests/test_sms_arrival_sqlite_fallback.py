"""An unsupported DB must retain incoming SMS and persist staff review."""
import asyncio
from datetime import datetime, timedelta, timezone

from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentAssistantMessage
from app.models.booking import Booking
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.service import Service
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent
from app.services.sms.inbound_service import process_inbound_webhook
from tests.test_batch_a_sms_p0 import _make_request, _seed_tenant_env


def _request():
    return _make_request({'event':'sms:received','payload':{
        'messageId':'synthetic-sqlite-arrival','phoneNumber':'+61412999888',
        'message':"I'm here"}})


def test_sqlite_webhook_preserves_message_and_requests_staff_review(db_session):
    tenant, _, provider, account, _ = _seed_tenant_env(db_session, 'arrival-no-guard')
    customer = Client(tenant_id=tenant.id,phone='0412999888',active=True)
    service = Service(tenant_id=tenant.id,name='Synthetic arrival',duration=30,active=True)
    db_session.add_all([customer,service]);db_session.flush()
    now=datetime.now(timezone.utc)
    booking=Booking(tenant_id=tenant.id,client_id=customer.id,provider_id=provider.id,
        service_id=service.id,start_time=now,end_time=now+timedelta(minutes=30),
        status=BookingStatus.CONFIRMED)
    db_session.add(booking);db_session.commit()

    result=asyncio.run(process_inbound_webhook(db_session,'android_gateway',account.public_id,_request()))
    duplicate=asyncio.run(process_inbound_webhook(db_session,'android_gateway',account.public_id,_request()))
    conversation=db_session.get(SmsConversation,result['conversation_id'])
    assert result['status']=='success' and not result['duplicate'] and duplicate['duplicate']
    assert db_session.query(SmsMessage).filter_by(conversation_id=conversation.id,direction='inbound',body="I'm here").count()==1
    assert db_session.query(SmsArrivalSession).filter_by(booking_id=booking.id).count()==0
    assert db_session.query(SmsConversationEvent).filter_by(conversation_id=conversation.id,type='arrival_sms_needs_review').count()==1
    assert db_session.query(AppointmentAssistantMessage).filter_by(tenant_id=tenant.id,requires_alert=True).count()==1
    assert db_session.query(OutboxEvent).filter_by(tenant_id=tenant.id,type='arrival.stream').count()==1
