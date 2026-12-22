"""Experimental SMS arrival decision helper, not installed in application."""
import re
from datetime import timedelta
from sqlalchemy import text
from ...core.state_machine import BookingStatus
from ...models.booking import Booking
from ...models.client import Client
from ...models.operational_settings import TenantOperationalSettings
from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ..booking.association_guard import try_arrival_decision_guard
from .transports.base import normalize_sms_destination

_NEGATIVE_OR_FUTURE = re.compile(r"\b(?:not|never|isn.t|aren.t|wasn.t|won.t|cannot|can.t|almost|soon|tomorrow|later)\b", re.I)
_POSITIVE = re.compile(r"\b(?:i\s*(?:'m|am)\s+(?:here|outside|parked|in\s+(?:the\s+)?lobby)|i\s*(?:'ve|have)\s+arrived|i\s+arrived)\b", re.I)
_UNQUALIFIED = re.compile(
    r"\s*(?:(?:hi|hello|hey)[,!\s]+)?"
    r"(?:i\s*(?:'m|am)\s+(?:here|outside|parked|in\s+(?:the\s+)?lobby)"
    r"|i\s*(?:'ve|have)\s+arrived|i\s+arrived)"
    r"(?:[,\s]+(?:now|outside|in\s+(?:the\s+)?(?:lobby|car\s*park)|at\s+(?:the|your)\s+(?:door|entrance)))*"
    r"[\s.!]*", re.I)

def classify_arrival_phrase(body, configured_keywords):
    text_body = (body or '').strip().replace('’', "'")
    if not text_body:
        return 'none'
    clean = re.sub(r'[\s.!]+$', '', text_body.casefold()).strip()
    configured = {str(k).strip().casefold() for k in configured_keywords or [] if str(k).strip()}
    configured.add('parked')
    if not _NEGATIVE_OR_FUTURE.search(text_body) and (_UNQUALIFIED.fullmatch(text_body) or clean in configured):
        return 'affirmative'
    # A qualified first-person arrival statement may refer to a different
    # appointment or person. Do not infer that the nearest booking is intended.
    if _POSITIVE.search(text_body):
        return 'clarification'
    return 'none'

def is_positive_arrival_phrase(body, configured_keywords):
    return classify_arrival_phrase(body, configured_keywords) == 'affirmative'

def select_guarded_sms_arrival(db, *, conversation, occurred_at):
    """Select after nonblocking guard; caller owns short transaction/rollback."""
    tenant_id, client_id, conv_id = conversation.tenant_id, conversation.client_id, conversation.id
    if client_id is None:
        # No identity means no booking may be selected. A neutral question can
        # still be queued without claiming or creating any client record.
        current = (db.query(SmsConversation).populate_existing().filter(
            SmsConversation.id==conv_id, SmsConversation.tenant_id==tenant_id)
            .with_for_update(nowait=True).first())
        if current is None or current.client_id is not None or current.deleted_at is not None:
            return {'outcome':'identity_changed'}
        account = (db.query(SmsAccount).populate_existing().filter(
            SmsAccount.id==current.sms_account_id, SmsAccount.tenant_id==tenant_id)
            .with_for_update(nowait=True).first())
        cfg = (db.query(TenantOperationalSettings).populate_existing().filter(
            TenantOperationalSettings.tenant_id==tenant_id).with_for_update(nowait=True).first())
        if (account is None or not account.is_enabled or account.provider_id != current.provider_id
                or cfg is None or normalize_sms_destination(current.customer_address or '') is None):
            return {'outcome':'identity_changed'}
        return {'outcome':'identity_missing', 'conversation':current, 'account':account, 'settings':cfg}
    if not try_arrival_decision_guard(db, tenant_id=tenant_id, client_id=client_id):
        return {'outcome':'guard_unavailable'}
    # No waits after guard acquisition: competing writers may have acquired a
    # row before their own trigger; NOWAIT breaks the reverse lock order.
    current = (db.query(SmsConversation).populate_existing().filter(
        SmsConversation.id==conv_id, SmsConversation.tenant_id==tenant_id)
        .with_for_update(nowait=True).first())
    if current is None or current.client_id != client_id or current.deleted_at is not None:
        return {'outcome':'identity_changed'}
    client = (db.query(Client).populate_existing().filter(Client.id==client_id, Client.tenant_id==tenant_id)
              .with_for_update(nowait=True).first())
    account = (db.query(SmsAccount).populate_existing().filter(SmsAccount.id==current.sms_account_id,
               SmsAccount.tenant_id==tenant_id).with_for_update(nowait=True).first())
    cfg = (db.query(TenantOperationalSettings).populate_existing().filter(
        TenantOperationalSettings.tenant_id==tenant_id).with_for_update(nowait=True).first())
    if (client is None or not client.active or account is None or not account.is_enabled
            or account.provider_id != current.provider_id or cfg is None
            or normalize_sms_destination(client.phone or '') != normalize_sms_destination(current.customer_address or '')
            or normalize_sms_destination(current.customer_address or '') is None):
        return {'outcome':'identity_changed'}
    before = max(0, int(cfg.arrival_window_before_minutes or 0))
    after = max(0, int(cfg.arrival_window_after_minutes or 0))
    candidates = (db.query(Booking).populate_existing().filter(
        Booking.tenant_id==tenant_id, Booking.client_id==client_id, Booking.provider_id==current.provider_id,
        Booking.status==BookingStatus.CONFIRMED,
        Booking.start_time >= occurred_at-timedelta(minutes=after),
        Booking.start_time <= occurred_at+timedelta(minutes=before))
        .order_by(Booking.start_time,Booking.id).limit(2).with_for_update(nowait=True).all())
    if not candidates:
        return {'outcome':'no_nearby_booking', 'conversation':current, 'account':account, 'settings':cfg}
    if len(candidates) > 1:
        return {'outcome':'ambiguous', 'conversation':current, 'account':account, 'settings':cfg}
    return {'outcome':'selected', 'conversation':current, 'account':account, 'settings':cfg, 'booking':candidates[0]}
