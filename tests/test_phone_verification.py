"""Synthetic verification journey; no real SMS providers or customer records."""
from types import SimpleNamespace

import pytest
from app.core.security import create_access_token
from app.models import Client, Provider, Service, Tenant
from app.models.sms_account import SmsAccount
from app.api.routers import phone_verification as verification, client_portal
from app.services.sms import verification_challenges as challenges


class SyntheticRedis:
    def __init__(self):
        self.records = {}
        self.counters = {}

    def eval(self, script, nkeys, *args):
        if nkeys == 3:
            key, dst, src, ttl, digest, source_limit = args
            self.counters[dst] = self.counters.get(dst, 0) + 1
            self.counters[src] = self.counters.get(src, 0) + 1
            if self.counters[dst] > 3 or self.counters[src] > source_limit:
                return 0
            self.records[key] = [digest, 0]
            return 1
        key, digest = args
        record = self.records.get(key)
        if not record:
            return 0
        record[1] += 1
        if record[0] == digest:
            self.records.pop(key)
            return 1
        if record[1] >= 5:
            self.records.pop(key)
        return 0

    def delete(self, key):
        self.records.pop(key, None)


@pytest.fixture
def journey(client, db_session, monkeypatch):
    tenant = Tenant(name="Synthetic phone journey", subdomain="synthetic-phone", timezone="UTC")
    db_session.add(tenant); db_session.flush()
    provider = Provider(tenant_id=tenant.id, name="Synthetic provider", active=True)
    service = Service(tenant_id=tenant.id, name="Synthetic service", duration=30, active=True)
    db_session.add_all([provider, service]); db_session.commit()
    sent = []
    async def synthetic_send(db, tenant_id, provider_id, phone, code, challenge_id):
        sent.append((code, challenge_id))
        return "accepted"
    monkeypatch.setattr(verification, "_require_identity_constraint", lambda db: None)
    monkeypatch.setattr(client_portal, "_require_identity_constraint", lambda db: None)
    monkeypatch.setattr(challenges, "get_redis_client", lambda: SyntheticRedisSingleton)
    monkeypatch.setattr(challenges, "deliver_verification_sms", synthetic_send)
    SyntheticRedisSingleton.records.clear()
    SyntheticRedisSingleton.counters.clear()
    return SimpleNamespace(http=client, db=db_session, tenant=tenant, provider=provider,
        service=service, sent=sent, headers={"X-Tenant": tenant.subdomain})


SyntheticRedisSingleton = SyntheticRedis()


def test_verified_phone_journey_and_replay(journey):
    j = journey
    body = {"phone": "0411000001", "provider_id": j.provider.id, "service_id": j.service.id}
    sent = j.http.post("/api/public/phone-verification/challenge", headers=j.headers, json=body)
    assert sent.status_code == 200
    challenge_id = sent.json()["data"]["challenge_id"]
    assert j.sent and j.sent[-1][1] == challenge_id
    assert j.sent[-1][0] not in sent.text
    answer = {**body, "challenge_id": challenge_id, "code": j.sent[-1][0]}
    result = j.http.post("/api/public/phone-verification/verify", headers=j.headers, json=answer)
    assert result.status_code == 200, result.text
    assert j.sent[-1][0] not in result.text
    identity = result.json()["data"]
    customer = j.db.query(Client).filter_by(id=identity["client_id"]).one()
    assert customer.phone == "61411000001" and customer.name is None
    replay = j.http.post("/api/public/phone-verification/verify", headers=j.headers, json=answer)
    assert replay.status_code == 400
    assert len(j.db.query(Client).filter_by(tenant_id=j.tenant.id).all()) == 1


def test_old_tokens_do_not_prove_phone_and_portal_otp_fails_closed(journey):
    j = journey
    customer = Client(tenant_id=j.tenant.id, phone="61411000002", active=True)
    j.db.add(customer); j.db.commit()
    token = create_access_token({"sub": f"client:{customer.id}", "scope": "client"})
    result = j.http.post("/api/public/bookings", headers={**j.headers, "X-Client-Token": token}, json={
        "client_id": customer.id, "provider_id": j.provider.id, "service_id": j.service.id,
        "start_time": "2031-01-01T10:00:00Z", "end_time": "2031-01-01T10:30:00Z"})
    assert result.status_code == 401
    assert j.http.post('/api/public/clients/register', headers=j.headers, json={
        'email': 'synthetic@example.invalid', 'phone': '0411000002', 'password': 'synthetic-password'}).status_code == 410
    assert j.http.post('/api/public/clients/login', headers=j.headers, json={
        'email': 'synthetic@example.invalid', 'password': 'synthetic-password'}).status_code == 410
    assert j.http.post('/api/public/clients', headers=j.headers, json={
        'phone': '0411000002', 'management_approval_required': True}).status_code == 401
    assert j.http.post('/api/v1/devices/register', headers={**j.headers, 'X-Client-Token': token},
        json={'token': 'synthetic-device', 'client_id': customer.id}).status_code == 401
    legacy = j.http.post("/api/portal/auth/send-otp", headers=j.headers, json={"phone_or_email": "0411000002"})
    assert legacy.status_code == 422 and "demo_code" not in legacy.text
    old_portal = create_access_token({"sub": str(customer.id), "tenant_id": j.tenant.id, "role": "client"})
    assert j.http.get("/api/portal/me", headers={**j.headers, "X-Token": old_portal}).status_code == 401


def test_portal_signin_verifies_mobile_and_expires_after_phone_changes(journey):
    j = journey
    account = SmsAccount(tenant_id=j.tenant.id, provider_id=j.provider.id, transport_type="mobilemessage",
        display_name="Synthetic sender", sender_address="61411000000", is_enabled=True)
    j.db.add(account); j.db.commit()
    providers = j.http.get("/api/portal/auth/providers", headers=j.headers)
    assert providers.status_code == 200 and providers.json()["data"][0]["id"] == j.provider.id
    body = {"phone_or_email": "0411000008", "provider_id": j.provider.id}
    sent = j.http.post("/api/portal/auth/send-otp", headers=j.headers, json=body)
    assert sent.status_code == 200 and j.sent[-1][0] not in sent.text
    answer = {**body, "challenge_id": sent.json()["challenge_id"], "code": j.sent[-1][0]}
    verified = j.http.post("/api/portal/auth/verify-otp", headers=j.headers, json=answer)
    assert verified.status_code == 200, verified.text
    token = verified.json()["data"]["access_token"]
    assert j.sent[-1][0] not in verified.text
    assert j.http.post("/api/portal/auth/verify-otp", headers=j.headers, json=answer).status_code == 400
    response = j.http.get("/api/portal/me", headers={**j.headers, "X-Token": token})
    assert response.status_code == 200 and response.json()["name"] is None
    customer = j.db.query(Client).filter_by(id=verified.json()["data"]["client"]["id"]).one()
    customer.name = 'Legacy alias'
    customer.notes = 'Private staff note'
    customer.restriction_reason = 'Private restriction'
    j.db.commit()
    public_profile = j.http.get('/api/public/clients/me', headers={**j.headers, 'X-Client-Token': token})
    assert public_profile.status_code == 200
    for field in ('name', 'notes', 'management_approval_required', 'restriction_reason', 'restricted_by_id'):
        assert field not in public_profile.json()['data']
    changed = j.http.put('/api/public/clients/me', headers={**j.headers, 'X-Client-Token': token},
                         json={'phone': '0411000009'})
    assert changed.status_code == 403
    customer.phone = "0411000009"
    j.db.commit()
    assert j.http.get("/api/portal/me", headers={**j.headers, "X-Token": token}).status_code == 401


def test_duplicate_existing_client_requires_review(journey):
    j = journey
    j.db.add_all([Client(tenant_id=j.tenant.id, phone="0411000003", active=True),
                  Client(tenant_id=j.tenant.id, phone="+61411000003", active=True)])
    j.db.commit()
    body = {"phone": "0411000003", "provider_id": j.provider.id, "service_id": j.service.id}
    sent = j.http.post("/api/public/phone-verification/challenge", headers=j.headers, json=body)
    answer = {**body, "challenge_id": sent.json()["data"]["challenge_id"], "code": j.sent[-1][0]}
    response = j.http.post("/api/public/phone-verification/verify", headers=j.headers, json=answer)
    assert response.status_code == 409
    assert len(j.db.query(Client).filter_by(tenant_id=j.tenant.id).all()) == 2


def test_delivery_failure_and_redis_unavailable(journey, monkeypatch):
    j = journey
    body = {"phone": "0411000004", "provider_id": j.provider.id, "service_id": j.service.id}
    async def failed_send(*args):
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail="SMS unavailable")
    monkeypatch.setattr(challenges, "deliver_verification_sms", failed_send)
    failed = j.http.post("/api/public/phone-verification/challenge", headers=j.headers, json=body)
    assert failed.status_code == 503 and not SyntheticRedisSingleton.records
    monkeypatch.setattr(challenges, "get_redis_client", lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    unavailable = j.http.post("/api/public/phone-verification/challenge", headers=j.headers, json=body)
    assert unavailable.status_code == 503


def test_proxy_address_is_trusted_only_for_configured_proxies(monkeypatch):
    from starlette.requests import Request
    from app.core.config import settings
    def request(peer, forwarded):
        return Request({"type": "http", "method": "POST", "path": "/", "headers":
            [(b"x-forwarded-for", forwarded.encode())], "client": (peer, 1234), "server": ("test", 80)})
    monkeypatch.setattr(settings, "PHONE_VERIFICATION_TRUSTED_PROXIES", "10.0.0.0/8")
    assert challenges.verification_source(request("203.0.113.4", "198.51.100.9")) == "203.0.113.4"
    assert challenges.verification_source(request("10.0.0.5", "198.51.100.9, 10.0.0.6")) == "198.51.100.9"
    assert challenges.verification_source(request("10.0.0.5", "198.51.100.1, 203.0.113.9")) == "203.0.113.9"


def test_non_ascii_digits_are_rejected(journey):
    j = journey
    response = j.http.post('/api/public/phone-verification/challenge', headers=j.headers,
        json={'phone': '614١١٠٠٠٠٠١', 'provider_id': j.provider.id, 'service_id': j.service.id})
    assert response.status_code == 400 and not j.sent
