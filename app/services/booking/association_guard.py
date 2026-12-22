"""Experimental per-client SMS-arrival decision guard; not production integrated."""
from sqlalchemy import text

REQUIRED_TRIGGERS = frozenset({
    ('bookings','fb_sms_arrival_booking_insert_delete'), ('bookings','fb_sms_arrival_booking_update'),
    ('appointment_workflow_cases','fb_sms_arrival_case_insert_delete'), ('appointment_workflow_cases','fb_sms_arrival_case_update'),
    ('sms_conversations','fb_sms_arrival_conversation_insert_delete'), ('sms_conversations','fb_sms_arrival_conversation_update'),
    ('sms_arrival_sessions','fb_sms_arrival_session_insert_delete'), ('sms_arrival_sessions','fb_sms_arrival_session_update'),
    ('clients','fb_sms_arrival_client_delete'), ('clients','fb_sms_arrival_client_update'),
})

def try_arrival_decision_guard(db, *, tenant_id, client_id):
    """Return False without acting when transaction safety cannot be established."""
    if tenant_id is None or client_id is None or db.get_bind().dialect.name != 'postgresql':
        return False
    if db.execute(text('SHOW transaction_isolation')).scalar_one().lower() != 'read committed':
        return False
    # Never run the guarded algorithm on a database that has only been stamped
    # but lacks any of its eligibility-changing write guards.
    names = set(db.execute(text("SELECT c.relname,t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                                "WHERE n.nspname=current_schema() AND NOT t.tgisinternal "
                                "AND t.tgenabled IN ('O','A') AND t.tgname LIKE 'fb_sms_arrival_%'" )).all())
    if not REQUIRED_TRIGGERS.issubset(names):
        return False
    # PostgreSQL 16 lacks transaction_timeout. Bound each statement and close a
    # stalled idle transaction so a crashed/paused handler cannot retain this
    # client's advisory guard indefinitely.
    db.execute(text("SET LOCAL idle_in_transaction_session_timeout = '3000ms'"))
    db.execute(text("SET LOCAL statement_timeout = '2000ms'"))
    db.execute(text("SET LOCAL lock_timeout = '500ms'"))
    return bool(db.execute(text('SELECT pg_try_advisory_xact_lock(fb_sms_arrival_guard_key(:tenant,:client))'),
                           {'tenant':tenant_id,'client':client_id}).scalar_one())
