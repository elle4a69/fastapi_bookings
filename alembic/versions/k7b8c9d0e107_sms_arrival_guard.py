"""Per-client serialization for SMS arrival association decisions.

Revision ID: k7b8c9d0e107
Revises: j6a7b8c9d006
"""
from alembic import op

revision = "k7b8c9d0e107"
down_revision = "j6a7b8c9d006"
branch_labels = None
depends_on = None

SQL = r"""-- Experimental only. Not installed in application. Requires PostgreSQL.
CREATE OR REPLACE FUNCTION fb_sms_arrival_guard_key(p_tenant integer, p_client integer)
RETURNS bigint LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT hashtextextended('fb:arrival:' || p_tenant::text || ':' || p_client::text, 0)
$$;

CREATE OR REPLACE FUNCTION fb_sms_arrival_lock_keys(p_old bigint, p_new bigint)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
  IF p_old IS NULL THEN
    IF p_new IS NOT NULL THEN PERFORM pg_advisory_xact_lock(p_new); END IF;
  ELSIF p_new IS NULL OR p_old = p_new THEN
    PERFORM pg_advisory_xact_lock(p_old);
  ELSE
    PERFORM pg_advisory_xact_lock(LEAST(p_old,p_new));
    PERFORM pg_advisory_xact_lock(GREATEST(p_old,p_new));
  END IF;
END $$;

CREATE OR REPLACE FUNCTION fb_sms_arrival_lock_client_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a bigint; b bigint;
BEGIN
  IF TG_OP <> 'INSERT' THEN a := fb_sms_arrival_guard_key(OLD.tenant_id, OLD.client_id); END IF;
  IF TG_OP <> 'DELETE' THEN b := fb_sms_arrival_guard_key(NEW.tenant_id, NEW.client_id); END IF;
  PERFORM fb_sms_arrival_lock_keys(a,b);
  RETURN COALESCE(NEW,OLD);
END $$;

CREATE OR REPLACE FUNCTION fb_sms_arrival_lock_session_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a bigint; b bigint;
BEGIN
  IF TG_OP <> 'INSERT' THEN
    SELECT fb_sms_arrival_guard_key(tenant_id, client_id) INTO a FROM bookings WHERE id=OLD.booking_id;
  END IF;
  IF TG_OP <> 'DELETE' THEN
    SELECT fb_sms_arrival_guard_key(tenant_id, client_id) INTO b FROM bookings WHERE id=NEW.booking_id;
  END IF;
  PERFORM fb_sms_arrival_lock_keys(a,b);
  RETURN COALESCE(NEW,OLD);
END $$;

CREATE OR REPLACE FUNCTION fb_sms_arrival_lock_client_record()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a bigint; b bigint;
BEGIN
  IF TG_OP <> 'INSERT' THEN a := fb_sms_arrival_guard_key(OLD.tenant_id, OLD.id); END IF;
  IF TG_OP <> 'DELETE' THEN b := fb_sms_arrival_guard_key(NEW.tenant_id, NEW.id); END IF;
  PERFORM fb_sms_arrival_lock_keys(a,b);
  RETURN COALESCE(NEW,OLD);
END $$;

CREATE TRIGGER fb_sms_arrival_client_delete BEFORE DELETE ON clients
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_record();
CREATE TRIGGER fb_sms_arrival_client_update BEFORE UPDATE OF tenant_id,phone,active ON clients
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_record();

CREATE TRIGGER fb_sms_arrival_booking_insert_delete BEFORE INSERT OR DELETE ON bookings
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_booking_update BEFORE UPDATE OF tenant_id,client_id,provider_id,start_time,end_time,status ON bookings
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_case_insert_delete BEFORE INSERT OR DELETE ON appointment_workflow_cases
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_case_update BEFORE UPDATE OF tenant_id,client_id,provider_id,booking_id,conversation_id,state,automation_paused ON appointment_workflow_cases
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_conversation_insert_delete BEFORE INSERT OR DELETE ON sms_conversations
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_conversation_update BEFORE UPDATE OF tenant_id,client_id,provider_id,sms_account_id,customer_address,state,deleted_at ON sms_conversations
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_client_change();
CREATE TRIGGER fb_sms_arrival_session_insert_delete BEFORE INSERT OR DELETE ON sms_arrival_sessions
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_session_change();
CREATE TRIGGER fb_sms_arrival_session_update BEFORE UPDATE OF booking_id,conversation_id,status,arrived_at,expires_at,closed_at ON sms_arrival_sessions
FOR EACH ROW EXECUTE FUNCTION fb_sms_arrival_lock_session_change();
"""

def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.get_bind().exec_driver_sql(SQL)

def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table, name in (
        ("bookings","fb_sms_arrival_booking_insert_delete"),
        ("bookings","fb_sms_arrival_booking_update"),
        ("appointment_workflow_cases","fb_sms_arrival_case_insert_delete"),
        ("appointment_workflow_cases","fb_sms_arrival_case_update"),
        ("sms_conversations","fb_sms_arrival_conversation_insert_delete"),
        ("sms_conversations","fb_sms_arrival_conversation_update"),
        ("sms_arrival_sessions","fb_sms_arrival_session_insert_delete"),
        ("sms_arrival_sessions","fb_sms_arrival_session_update"),
        ("clients","fb_sms_arrival_client_delete"),
        ("clients","fb_sms_arrival_client_update"),
    ):
        bind.exec_driver_sql(f'DROP TRIGGER IF EXISTS {name} ON {table}')
    bind.exec_driver_sql("DROP FUNCTION IF EXISTS fb_sms_arrival_lock_client_record()")
    bind.exec_driver_sql("DROP FUNCTION IF EXISTS fb_sms_arrival_lock_session_change()")
    bind.exec_driver_sql("DROP FUNCTION IF EXISTS fb_sms_arrival_lock_client_change()")
    bind.exec_driver_sql("DROP FUNCTION IF EXISTS fb_sms_arrival_lock_keys(bigint,bigint)")
    bind.exec_driver_sql("DROP FUNCTION IF EXISTS fb_sms_arrival_guard_key(integer,integer)")
