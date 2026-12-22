import asyncio
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentAssistantMessage, AppointmentWorkflowCase
from app.models.outbox import OutboxEvent
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob, SmsConversationEvent, SmsOutboundJob
from app.services.booking import appointment_workflow_service as workflow
from app.services.sms.inbound_service import process_inbound_webhook
from tests.test_batch_a_sms_p0 import _make_request
from test_appointment_workflow import wf_env  # noqa: F401


def test_sqlite_late_webhook_retains_one_review_without_automation(db_session, wf_env, monkeypatch):
    tenant, booking, conv, account = (wf_env[k] for k in ('tenant_a','booking_a1','conv_a1','account_a1'))
    account.transport_type = 'android_gateway'
    account.credentials = {'webhook_secret':'test-secret-xyz'}
    wf_env['client_a1'].phone = '+61412999888'
    conv.customer_address = '61412999888'
    case = AppointmentWorkflowCase(tenant_id=tenant.id, booking_id=booking.id,
        provider_id=booking.provider_id, client_id=booking.client_id, conversation_id=conv.id,
        state='awaiting_client_reply', monitored_start_time=booking.start_time)
    db_session.add(case); db_session.commit()
    original_start, original_status = booking.start_time, booking.status
    async def no_model(*args, **kwargs):
        raise AssertionError('guard failure must not call a model')
    monkeypatch.setattr(workflow, '_classify_client_reply', no_model)
    monkeypatch.setattr(workflow, '_call_openai_chat', no_model)
    def request():
        return _make_request({'event':'sms:received','payload':{'messageId':'synthetic-late-no-guard',
            'phoneNumber':'+61412999888','message':'Sorry, running 20 minutes late'}})
    result = asyncio.run(process_inbound_webhook(db_session,'android_gateway',account.public_id,request()))
    duplicate = asyncio.run(process_inbound_webhook(db_session,'android_gateway',account.public_id,request()))
    db_session.expire_all()
    assert result['status'] == 'success' and not result['duplicate'] and duplicate['duplicate']
    assert db_session.query(SmsMessage).filter_by(conversation_id=conv.id,direction='inbound').count() == 1
    assert db_session.query(SmsMessage).filter_by(conversation_id=conv.id,direction='outbound').count() == 0
    assert db_session.query(SmsOutboundJob).count() == 0
    assert db_session.query(SmsAiJob).count() == 0
    assert booking.status == original_status == BookingStatus.CONFIRMED and booking.start_time == original_start
    assert case.state == 'awaiting_client_reply' and conv.state == 'auto-reply'
    assert db_session.query(SmsConversationEvent).filter_by(conversation_id=conv.id,type='workflow_reply_needs_review').count() == 1
    assert db_session.query(AppointmentAssistantMessage).filter_by(tenant_id=tenant.id,requires_alert=True).count() == 1
    assert db_session.query(OutboxEvent).filter_by(tenant_id=tenant.id,type='arrival.stream').count() == 1
