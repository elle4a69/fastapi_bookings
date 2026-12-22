"""Synthetic regression tests for client identity and device ownership."""
import pytest

from app.core.security import create_access_token
from app.models.client import Client
from app.models.tenant import Tenant
from app.models.user import User


@pytest.fixture
def identity_env(db_session):
    tenant_a = Tenant(name="Synthetic A", subdomain="synthetic-identity-a")
    tenant_b = Tenant(name="Synthetic B", subdomain="synthetic-identity-b")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()
    staff_a = User(id=9001, tenant_id=tenant_a.id, login="synthetic-staff-a", password_hash="unused",
                   role="owner", is_active=True)
    staff_b = User(id=9002, tenant_id=tenant_b.id, login="synthetic-staff-b", password_hash="unused",
                   role="owner", is_active=True)
    customer = Client(id=9001, tenant_id=tenant_a.id, name="Synthetic Client", phone="0411000001",
                      email="identity@example.test", notes="Synthetic confidential note", active=True)
    db_session.add_all([staff_a, staff_b, customer])
    db_session.commit()
    def headers(tenant, token=None):
        value = {"X-Tenant": tenant.subdomain}
        if token:
            value["X-Token"] = token
        return value
    staff_a_token = create_access_token({"sub": str(staff_a.id), "role": "owner", "tenant_id": tenant_a.id})
    staff_b_token = create_access_token({"sub": str(staff_b.id), "role": "owner", "tenant_id": tenant_b.id})
    client_token = create_access_token({"sub": str(customer.id), "role": "client", "tenant_id": tenant_a.id})
    public_client_token = create_access_token({"sub": f"client:{customer.id}", "scope": "client"})
    return {"a": tenant_a, "b": tenant_b, "staff_a": staff_a, "staff_b": staff_b,
            "customer": customer, "headers": headers, "staff_a_token": staff_a_token,
            "staff_b_token": staff_b_token, "client_token": client_token,
            "public_client_token": public_client_token}


def test_identity_lookup_requires_staff_and_returns_only_id(client, identity_env):
    env = identity_env
    data = {"phone": "0411000001"}
    anonymous = client.post("/api/public/clients/identify", headers=env["headers"](env["a"]), json=data)
    assert anonymous.status_code == 401
    customer = client.post("/api/public/clients/identify",
                           headers=env["headers"](env["a"], env["client_token"]), json=data)
    assert customer.status_code == 401
    staff = client.post("/api/public/clients/identify",
                        headers=env["headers"](env["a"], env["staff_a_token"]), json=data)
    assert staff.status_code == 200
    assert staff.json() == {"ok": True, "data": {"id": env["customer"].id, "created": False}}
    assert "Synthetic confidential note" not in staff.text
    wrong_tenant = client.post("/api/public/clients/identify",
                               headers=env["headers"](env["b"], env["staff_a_token"]), json=data)
    assert wrong_tenant.status_code in (401, 403)
    query_only = client.post("/api/public/clients/identify",
                             headers=env["headers"](env["a"], env["staff_a_token"]), params=data)
    assert query_only.status_code == 422


def test_identity_lookup_refuses_duplicate_or_conflicting_matches(client, db_session, identity_env):
    env = identity_env
    duplicate = Client(tenant_id=env["a"].id, name="Synthetic Duplicate", phone="0411000001", active=True)
    db_session.add(duplicate)
    db_session.commit()
    response = client.post("/api/public/clients/identify",
                           headers=env["headers"](env["a"], env["staff_a_token"]),
                           json={"phone": "0411000001"})
    assert response.status_code == 409
    assert "Synthetic confidential note" not in response.text


def test_client_and_staff_tokens_do_not_cross_principals(client, identity_env):
    env = identity_env
    # Both tables intentionally contain the same numeric ID in the same tenant.
    client_headers = env["headers"](env["a"], env["client_token"])
    staff_headers = env["headers"](env["a"], env["staff_a_token"])
    assert client.get("/api/admin/clients", headers=client_headers).status_code == 401
    assert client.get("/api/portal/me", headers=staff_headers).status_code == 401
    assert client.get("/api/portal/me", headers=client_headers).status_code == 200
    assert client.get("/api/admin/clients", headers=staff_headers).status_code == 200


def test_device_registration_binds_to_authenticated_owner(client, identity_env):
    env = identity_env
    endpoint = "/api/v1/devices/register"
    payload = {"token": "synthetic-device-one", "platform": "ios"}
    assert client.post(endpoint, headers=env["headers"](env["a"]), json=payload).status_code == 401
    staff_headers = env["headers"](env["a"], env["staff_a_token"])
    result = client.post(endpoint, headers=staff_headers, json=payload)
    assert result.status_code == 200
    assert result.json()["data"]["user_id"] == env["staff_a"].id
    assert result.json()["data"]["client_id"] is None
    assert client.post(endpoint, headers=staff_headers,
                       json={**payload, "client_id": env["customer"].id}).status_code == 403
    client_headers = env["headers"](env["a"], env["client_token"])
    assert client.post(endpoint, headers=client_headers, json=payload).status_code == 403
    result = client.post(endpoint, headers=client_headers, json={"token": "synthetic-device-two"})
    assert result.status_code == 200
    assert result.json()["data"]["client_id"] == env["customer"].id
    assert result.json()["data"]["user_id"] is None
    assert client.post(endpoint, headers=client_headers,
                       json={"token": "synthetic-device-three", "user_id": env["staff_a"].id}).status_code == 403
    assert client.post(endpoint, headers=env["headers"](env["b"], env["staff_b_token"]),
                       json=payload).status_code == 403
    assert client.post(endpoint, headers=staff_headers, json={**payload, "enabled": False}).status_code == 200


def test_device_accepts_existing_prefixed_client_token(client, identity_env):
    env = identity_env
    headers = {"X-Tenant": env["a"].subdomain, "X-Client-Token": env["public_client_token"]}
    result = client.post("/api/v1/devices/register", headers=headers, json={"token": "synthetic-device-four"})
    assert result.status_code == 200
    assert result.json()["data"]["client_id"] == env["customer"].id


def test_registration_does_not_store_booking_alias_on_shared_identity(client, db_session, identity_env):
    env = identity_env
    response = client.post("/api/public/clients/register", headers=env["headers"](env["a"]), json={
        "email": "new-synthetic@example.test", "password": "synthetic-pass-123",
        "name": "Synthetic Booking Alias", "phone": "0411000002",
        "accept_terms": True, "accept_privacy": True,
    })
    assert response.status_code == 200
    customer = db_session.query(Client).filter(Client.email == "new-synthetic@example.test").one()
    assert customer.name is None


def test_shared_client_create_and_update_do_not_write_booking_name(client, db_session, identity_env):
    env = identity_env
    staff_headers = env["headers"](env["a"], env["staff_a_token"])
    created = client.post("/api/admin/clients", headers=staff_headers, json={
        "name": "Synthetic Alias", "phone": "0411000020"})
    assert created.status_code == 200
    new_id = created.json()["data"]["id"]
    stored = db_session.query(Client).filter(Client.id == new_id).one()
    assert stored.name is None
    existing = env["customer"]
    changed = client.put(f"/api/admin/clients/{existing.id}", headers=staff_headers,
                         json={"name": "Different Alias"})
    assert changed.status_code == 200
    db_session.refresh(existing)
    assert existing.name == "Synthetic Client"


def test_public_contact_and_profile_cannot_write_shared_name(client, db_session, identity_env):
    env = identity_env
    created = client.post("/api/public/clients", headers=env["headers"](env["a"]),
                          json={"name": "Synthetic Alias", "phone": "0411000021"})
    assert created.status_code == 200
    stored = db_session.query(Client).filter(Client.id == created.json()["data"]["id"]).one()
    assert stored.name is None
    headers = env["headers"](env["a"])
    headers["X-Client-Token"] = env["public_client_token"]
    updated = client.put("/api/public/clients/me", headers=headers, json={"name": "New Alias"})
    assert updated.status_code == 200
    db_session.refresh(env["customer"])
    assert env["customer"].name == "Synthetic Client"


def test_identify_normalizes_mobile_and_refuses_equivalent_duplicate(client, db_session, identity_env):
    env = identity_env
    headers = env["headers"](env["a"], env["staff_a_token"])
    response = client.post("/api/public/clients/identify", headers=headers,
                           json={"phone": "+61 411 000 001"})
    assert response.status_code == 200
    assert response.json()["data"]["id"] == env["customer"].id
    db_session.add(Client(tenant_id=env["a"].id, phone="61411000001", active=True))
    db_session.commit()
    response = client.post("/api/public/clients/identify", headers=headers,
                           json={"phone": "0411 000 001"})
    assert response.status_code == 409


def test_sms_booking_rejects_equivalent_duplicate_phone(db_session, identity_env):
    from app.services.sms.booking_facade import create_booking
    from datetime import datetime, timezone, timedelta
    env = identity_env
    db_session.add(Client(tenant_id=env["a"].id, phone="61411000001", active=True))
    db_session.commit()
    with pytest.raises(ValueError, match="ambiguous"):
        create_booking(db_session, env["a"].id, 1, 1, "+61 411 000 001", "Booking Alias",
                       datetime.now(timezone.utc) + timedelta(days=1))


def test_nameless_client_booking_can_be_listed_and_alias_saved(client, db_session, identity_env):
    from datetime import datetime, timezone, timedelta
    from app.models import Booking, Provider, Service
    env = identity_env
    customer = Client(tenant_id=env["a"].id, phone="0411000088", active=True)
    provider = Provider(tenant_id=env["a"].id, name="Synthetic provider", active=True)
    service = Service(tenant_id=env["a"].id, name="Synthetic service", duration=30, active=True)
    db_session.add_all([customer, provider, service]); db_session.flush()
    start = datetime.now(timezone.utc) + timedelta(days=5)
    booking = Booking(tenant_id=env["a"].id, client_id=customer.id,
                      provider_id=provider.id, service_id=service.id,
                      start_time=start, end_time=start + timedelta(minutes=30))
    db_session.add(booking); db_session.commit()
    headers = env["headers"](env["a"], env["staff_a_token"])
    listing = client.get("/api/bookings", headers=headers)
    assert listing.status_code == 200, listing.text
    response = client.get(f"/api/bookings/{booking.id}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["client"]["name"] is None
    changed = client.put(f"/api/bookings/{booking.id}", headers=headers,
                         json={"client_name": "Appointment alias"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["data"]["client_name"] == "Appointment alias"
    db_session.expire_all()
    assert db_session.query(Booking).filter_by(id=booking.id).one().client_name == "Appointment alias"
    assert db_session.query(Client).filter_by(id=customer.id).one().name is None
