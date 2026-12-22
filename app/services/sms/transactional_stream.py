"""Experimental transaction-bound arrival stream events; NOT wired to application."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import uuid
import re
from datetime import datetime
from sqlalchemy import select, event
from app.models.outbox import OutboxEvent
from app.models.sms_arrival import SmsArrivalSession, SmsArrivalMessage
from app.models.booking import Booking
from app.models.appointment_workflow import AppointmentAssistantMessage

_current = ContextVar('guarded_arrival_events', default=None)
_ALLOWED = {
 ('tenant','appointment_workflow_alert'): {'caseId','bookingId','providerId','messageId','severity','behavior','category','targetAlertId','alertId','deepLinkPath','ackEndpoint','title','bodyLines'},
 ('tenant','appointment_workflow_alert_acked'): {'caseId','bookingId','targetAlertId','ackedMessages','ackedCases'},
 ('tenant','calendar_refresh'): {'booking_id'},
 ('tenant','arrival_activated'): {'arrival_session_id','booking_id','arrived_at','promoted_from_deferred','title','bodyLines'},
 ('tenant','customer_arrival_deferred'): {'arrival_session_id','booking_id','arrived_at','deferred_until','behavior','burstCount','title','bodyLines'},
 ('tenant','arrival_message'): {'arrival_session_id','booking_id','message_id','sender_type','created_at'},
 ('session','arrival_checked_in'): {'state','arrived_at','deferred'},
 ('session','arrival_message'): {'id','sender_type','body','media_rel_path','media_url','created_at','concierge_enabled'},
}
_SAFE_TITLES = {'Appointment Assistant Needs Attention','Appointment Monitor Action Failed','Client Overdue Past ETA','Client No-Show Escalation','Client Requested Cancellation','Reschedule Conflict — Alternatives Offered','Reschedule Conflict — No Slots Available','Booking Rescheduled for Late Client','Client Running Late — Decision Needed','Unclear Client Reply — Review Needed','Next Guest Arrived via SMS (In-Room Active)','Next Guest Arrived (In-Room Active)'}
_SAFE_LINES = {'Loud alarm deferred until your current appointment finishes.'}

@contextmanager
def transactional_stream_events(db, tenant_id):
    if not isinstance(tenant_id,int) or tenant_id <= 0 or _current.get() is not None:
        raise ValueError('INVALID_STREAM_CONTEXT')
    # Nested SAVEPOINT release is allowed, but committing the enclosing
    # transaction while capture is active would release association locks early.
    def reject_outer_commit(session):
        if not session.in_nested_transaction():
            raise RuntimeError('STREAM_CONTEXT_COMMIT_FORBIDDEN')
    event.listen(db, 'before_commit', reject_outer_commit)
    token = _current.set((db,tenant_id))
    try:
        yield
    finally:
        _current.reset(token)
        event.remove(db, 'before_commit', reject_outer_commit)

def capture_event(scope,target_id,event_type,data):
    ctx = _current.get()
    if ctx is None:
        return False
    db,tenant_id=ctx
    allowed=_ALLOWED.get((scope,event_type))
    if not allowed or not isinstance(target_id,int) or target_id <= 0 or not isinstance(data,dict) or set(data)-allowed:
        raise ValueError('INVALID_STREAM_EVENT')
    if scope == 'tenant' and target_id != tenant_id:
        raise ValueError('INVALID_STREAM_TENANT')
    if scope == 'session':
        owner=db.scalar(select(Booking.tenant_id).join(SmsArrivalSession, SmsArrivalSession.booking_id == Booking.id).where(SmsArrivalSession.id==target_id))
        if owner != tenant_id:
            raise ValueError('INVALID_STREAM_SESSION')
    out=dict(data)
    integer_keys={'caseId','bookingId','providerId','messageId','booking_id','arrival_session_id','message_id','id','ackedMessages','ackedCases','burstCount'}
    boolean_keys={'promoted_from_deferred','deferred','concierge_enabled'}
    time_keys={'arrived_at','deferred_until','created_at'}
    for key,value in out.items():
        if key in integer_keys and value is not None and (type(value) is not int or value < 0): raise ValueError('INVALID_STREAM_FIELD')
        if key in boolean_keys and value is not None and type(value) is not bool: raise ValueError('INVALID_STREAM_FIELD')
        if key in time_keys and value is not None:
            if not isinstance(value,str) or len(value)>40: raise ValueError('INVALID_STREAM_FIELD')
            try: datetime.fromisoformat(value.replace('Z','+00:00'))
            except ValueError: raise ValueError('INVALID_STREAM_FIELD') from None
    patterns={'targetAlertId':r'(arrival:[0-9]+|workflow:([0-9]+|msg:[0-9]+|all))', 'alertId':r'workflow:([0-9]+|msg:[0-9]+)', 'deepLinkPath':r'/admin/sms-assistant\?tab=workflows', 'ackEndpoint':r'/api/mobile/appointment-workflows/([0-9]+/ack|alerts/ack)'}
    for key,pattern in patterns.items():
        if key in out and (not isinstance(out[key],str) or not re.fullmatch(pattern,out[key])): raise ValueError('INVALID_STREAM_FIELD')
    values={'severity':{'normal','urgent'}, 'behavior':{'burst','continuous_until_ack'}, 'category':{'appointment_workflow'}, 'state':{'arrived'}, 'sender_type':{'customer','concierge','staff','system','provider'}}
    for key,allowed_values in values.items():
        if key in out and out[key] not in allowed_values: raise ValueError('INVALID_STREAM_FIELD')
    title=out.get('title')
    if title is not None and title not in _SAFE_TITLES:
        raise ValueError('INVALID_STREAM_TITLE')
    if event_type=='appointment_workflow_alert':
        if not isinstance(out.get('messageId'),int):
            raise ValueError('INVALID_STREAM_MESSAGE')
        out.pop('bodyLines',None)
        out['_workflow_message_id']=out['messageId']
    elif event_type=='arrival_message' and scope=='session':
        if not isinstance(out.get('id'),int):
            raise ValueError('INVALID_STREAM_MESSAGE')
        out.pop('body',None)
        out.pop('media_rel_path',None)
        out.pop('media_url',None)
        out['_arrival_message_id']=out['id']
    elif 'bodyLines' in out:
        lines=out['bodyLines']
        if not isinstance(lines,list) or any(x not in _SAFE_LINES for x in lines):
            raise ValueError('INVALID_STREAM_BODY')
    payload=json.dumps({'scope':scope,'target_id':target_id,'event_type':event_type,'data':out},separators=(',',':'))
    if len(payload)>8192:
        raise ValueError('INVALID_STREAM_SIZE')
    db.add(OutboxEvent(tenant_id=tenant_id,type='arrival.stream',payload=payload,idempotency_key='arrival-stream:'+str(uuid.uuid4())))
    db.flush()
    return True

def hydrate_event(db,tenant_id,payload):
    scope=payload.get('scope'); target_id=payload.get('target_id'); event_type=payload.get('event_type'); data=payload.get('data')
    if not isinstance(tenant_id,int) or not isinstance(target_id,int) or not isinstance(data,dict) or (scope,event_type) not in _ALLOWED:
        raise ValueError('INVALID_STREAM_EVENT')
    if scope=='tenant' and target_id != tenant_id:
        raise ValueError('INVALID_STREAM_TENANT')
    if scope=='session':
        owner=db.scalar(select(Booking.tenant_id).join(SmsArrivalSession, SmsArrivalSession.booking_id==Booking.id).where(SmsArrivalSession.id==target_id))
        if owner != tenant_id:
            raise ValueError('INVALID_STREAM_SESSION')
    data=dict(data)
    if scope == 'tenant' and event_type in ('arrival_activated','customer_arrival_deferred'):
        session_id=data.get('arrival_session_id'); booking_id=data.get('booking_id')
        if type(session_id) is not int or type(booking_id) is not int:
            raise ValueError('INVALID_STREAM_SESSION')
        state=db.execute(select(SmsArrivalSession.acknowledged_at,SmsArrivalSession.closed_at)
            .join(Booking, SmsArrivalSession.booking_id==Booking.id)
            .where(SmsArrivalSession.id==session_id, SmsArrivalSession.booking_id==booking_id,
                   Booking.tenant_id==tenant_id)).one_or_none()
        if state is None or state.acknowledged_at is not None or state.closed_at is not None:
            return None
    aid=data.pop('_arrival_message_id',None)
    if aid is not None:
        msg=db.scalar(select(SmsArrivalMessage).where(SmsArrivalMessage.id==aid,SmsArrivalMessage.tenant_id==tenant_id,SmsArrivalMessage.arrival_session_id==target_id))
        if msg is None: return None
        data['body']=msg.body
        data['media_url']=(f'/api/public/arrival/media/{msg.media_rel_path}' if msg.media_rel_path else None)
        if msg.media_rel_path is not None: data['media_rel_path']=msg.media_rel_path
    wid=data.pop('_workflow_message_id',None)
    if wid is not None:
        msg=db.scalar(select(AppointmentAssistantMessage).where(AppointmentAssistantMessage.id==wid,AppointmentAssistantMessage.tenant_id==tenant_id))
        if msg is None or not msg.requires_alert or msg.alert_acked_at is not None: return None
        if msg.case_id != data.get('caseId') or msg.booking_id != data.get('bookingId') or msg.provider_id != data.get('providerId'): raise ValueError('INVALID_STREAM_MESSAGE')
        data['bodyLines']=[msg.text]
    if set(data)-_ALLOWED[(scope,event_type)]: raise ValueError('INVALID_STREAM_EVENT')
    return scope,target_id,event_type,data

def strict_dispatch(db,tenant_id,payload,broker,delivery_id=None):
    event=hydrate_event(db,tenant_id,payload)
    if event is None: return
    scope,target_id,event_type,data=event
    if not broker._publish_to_redis(scope,target_id,event_type,data,delivery_id):
        raise RuntimeError('STREAM_PUBLISH_FAILED')
    # Origin filtering excludes the worker itself; deliver only to its local listeners.
    if broker._mark_delivery_seen(delivery_id): return
    if scope=='tenant': broker._publish_local_tenant(target_id,event_type,data)
    else: broker._publish_local_session(target_id,event_type,data)
