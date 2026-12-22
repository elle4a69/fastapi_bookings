"""Synthetic end-to-end checks for booking-specific customer names."""
from datetime import datetime, timedelta, timezone
from app.core.security import create_access_token
from app.api.routers.phone_verification import _phone_digest
from app.models import Booking, Client, Provider, Service, Tenant, User
from tests.test_sms_conversational_booking import sms_booking_env, _future_local_iso
from app.services.booking.conversational_booking_service import propose_sms_booking, confirm_sms_booking_proposal


def test_public_bookings_preserve_names_for_one_client(client, db_session):
    tenant = Tenant(name="Name test", subdomain="name-test", timezone="UTC")
    db_session.add(tenant); db_session.flush()
    customer = Client(tenant_id=tenant.id, name="Original profile", phone="+61400000991", active=True)
    provider = Provider(tenant_id=tenant.id, name="Provider", active=True)
    service = Service(tenant_id=tenant.id, name="Service", duration=30, active=True, buffer_before=0, buffer_after=0)
    db_session.add_all([customer, provider, service]); db_session.commit()
    token = create_access_token({"sub": str(customer.id), "tenant_id": tenant.id, "provider_id": provider.id, "service_id": service.id, "phone_digest": _phone_digest(customer.phone.removeprefix("+")), "purpose": "booking_phone_verification"})
    headers = {"X-Tenant": tenant.subdomain, "X-Booking-Verification": token}
    start = (datetime.now(timezone.utc) + timedelta(days=5)).replace(hour=10, minute=0, second=0, microsecond=0)
    for index, name in enumerate(("First alias", "Second alias")):
        slot = start + timedelta(hours=index * 2)
        response = client.post("/api/public/bookings", headers=headers, json={
            "client_id": customer.id, "client_name": name, "provider_id": provider.id,
            "service_id": service.id, "start_time": slot.isoformat(),
            "end_time": (slot + timedelta(minutes=30)).isoformat(),
        })
        assert response.status_code == 200, response.text
        assert response.json()["data"]["client_name"] == name
    db_session.expire_all()
    rows = db_session.query(Booking).filter_by(client_id=customer.id).order_by(Booking.id).all()
    assert [row.client_name for row in rows] == ["First alias", "Second alias"]
    assert db_session.query(Client).filter_by(id=customer.id).one().name == "Original profile"
    admin = User(tenant_id=tenant.id, login="name-test-admin", password_hash="test", role="admin")
    db_session.add(admin); db_session.commit()
    admin_token = create_access_token({"sub": str(admin.id), "tenant_id": tenant.id, "role": "admin"})
    changed = client.put(f"/api/bookings/{rows[0].id}", headers={"X-Tenant": tenant.subdomain, "X-Token": admin_token}, json={"client_name": "Corrected alias"})
    assert changed.status_code == 200, changed.text
    db_session.expire_all()
    saved = db_session.query(Booking).filter_by(client_id=customer.id).order_by(Booking.id).all()
    assert [row.client_name for row in saved] == ["Corrected alias", "Second alias"]
    assert db_session.query(Client).filter_by(id=customer.id).one().name == "Original profile"


def test_sms_bookings_preserve_distinct_names_per_client(db_session, sms_booking_env):
    env = sms_booking_env
    booking_ids = []
    for index, name in enumerate(("First alias", "Second alias")):
        prop = propose_sms_booking(db_session, tenant_id=env["t1"].id,
            provider_id=env["p1"].id, conversation_id=env["conv1"].id,
            service_id=env["s1"].id, start_time_iso=_future_local_iso(days=4, hour=12 + index * 2),
            created_turn_ref=f"proposal-{index}", client_name=name)
        assert prop["success"], prop
        result = confirm_sms_booking_proposal(db_session, tenant_id=env["t1"].id,
            provider_id=env["p1"].id, conversation_id=env["conv1"].id,
            proposal_id=prop["proposal_id"], current_turn_ref=f"confirm-{index}")
        assert result["success"], result
        booking_ids.append(result["booking_id"])
    db_session.expire_all()
    rows = db_session.query(Booking).filter(Booking.id.in_(booking_ids)).order_by(Booking.id).all()
    assert [row.client_name for row in rows] == ["First alias", "Second alias"]
    assert rows[0].client_id == rows[1].client_id
    assert db_session.query(Client).filter_by(id=rows[0].client_id).one().name is None
