"""Install PostgreSQL Google outbound capture and durable recovery state."""
from alembic import op

revision = 'j6a7b8c9d006'
down_revision = 'i5f6a7b8c905'
branch_labels = None
depends_on = None


def upgrade():
    from app.db.google_calendar_capture_v1 import install_capture_v1
    install_capture_v1(op.get_bind())


def downgrade():
    bind=op.get_bind()
    if bind.dialect.name!='postgresql':
        return
    for table in ('google_calendar_sync_queue','google_calendar_sync_tombstones',
                  'google_calendar_sync_reservations'):
        if bind.exec_driver_sql(f'SELECT EXISTS (SELECT 1 FROM {table})').scalar_one():
            raise RuntimeError('calendar capture data exists; review reconciliation before downgrade')
    bind.exec_driver_sql('''
      DROP TRIGGER experimental_capture_gcal_booking_change ON bookings;
      DROP TRIGGER experimental_capture_gcal_link_deletion ON google_calendar_event_links;
      DROP TRIGGER experimental_capture_gcal_connection_change ON google_calendar_connections;
      DROP TRIGGER experimental_capture_gcal_connection_deletion ON google_calendar_connections;
      DROP FUNCTION experimental_capture_gcal_booking_change();
      DROP FUNCTION experimental_capture_gcal_link_deletion();
      DROP FUNCTION experimental_capture_gcal_connection_change();
      DROP FUNCTION experimental_capture_gcal_connection_deletion();
      DROP FUNCTION experimental_gcal_requeue_sweep();
      DROP TABLE google_calendar_sync_maintenance;
      DROP TABLE google_calendar_sync_tombstones;
      DROP TABLE google_calendar_sync_reservations;
      DROP TABLE google_calendar_sync_queue;
    ''')
