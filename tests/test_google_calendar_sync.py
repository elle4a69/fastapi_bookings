"""Comprehensive regression tests for Batch D3 Google Calendar OAuth 2-way sync.

Uses httpx.MockTransport strictly inside tests (zero real network calls).
Covers:
1. Unconfigured GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET -> HTTP 503
2. Signed HMAC state CSRF + return_origin allowlist validation & open-redirect rejection
3. Fernet encryption at rest + automatic refresh-token rotation + invalid_grant fail-closed error
4. Outbound booking create/reschedule/cancel/no_show push (extendedProperties.private.fb_booking_id)
   and BackgroundTasks wiring on admin booking mutation routes
5. Inbound incremental syncToken pull, 410 Gone full-resync recovery, echo-loop suppression,
   transparent/cancelled filtering, all-day tenant-timezone parsing, zero-PII fixed summary,
   and per-connection sync_locked_until concurrency lease
6. Availability engine integration (scheduling_service.compute_availability) with sync_enabled
   toggle and strict cross-tenant isolation
7. Disconnect best-effort revocation and cascade cleanup
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.client import Client
from app.models.google_calendar import (
    GoogleCalendarBusyBlock,
    GoogleCalendarConnection,
    GoogleCalendarEventLink,
    decrypt_gcal_token,
    encrypt_gcal_token,
)
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.tenant import Tenant
from app.models.user import User
from app.services import scheduling_service
from app.services.calendar import google_calendar_service as gcal_svc


def _auth_headers(tenant: Tenant, user: User, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }
    if extra:
        headers.update(extra)
    return headers


def _seed_tenant_env(db: Session, subdomain: str, tz_name: str = "Australia/Hobart") -> dict[str, Any]:
    tenant = Tenant(
        name=f"SYNTHETIC GCal Studio {subdomain}",
        subdomain=subdomain,
        timezone=tz_name,
        allow_in_call=True,
        allow_out_call=True,
    )
    db.add(tenant)
    db.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{subdomain}@example.invalid",
        email=f"admin-{subdomain}@example.invalid",
        password_hash="synthetic-not-a-credential",
        role="admin",
        is_active=True,
    )
    db.add(admin)
    db.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
    )
    db.add(provider)
    db.flush()

    service = Service(
        tenant_id=tenant.id,
        name="SYNTHETIC Deep Tissue 60m",
        duration=60,
        price=120.0,
        buffer_before=0,
        buffer_after=0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
    )
    db.add(service)
    db.flush()

    db.add(ServiceProvider(tenant_id=tenant.id, provider_id=provider.id, service_id=service.id))

    client_obj = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Client",
        phone="+61411000202",
        email=f"client-{subdomain}@example.invalid",
        sms_consent=True,
        opted_out=False,
        active=True,
    )
    db.add(client_obj)
    db.flush()

    return {
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "service": service,
        "client": client_obj,
    }


def _create_connection(
    db: Session,
    tenant_id: int,
    *,
    provider_id: int | None = None,
    email: str = "owner@example.invalid",
    calendar_id: str = "primary",
    access_token: str = "synthetic-access-token",
    refresh_token: str = "synthetic-refresh-token",
    expires_delta: timedelta = timedelta(hours=1),
    sync_enabled: bool = True,
    sync_token: str | None = None,
) -> GoogleCalendarConnection:
    conn = GoogleCalendarConnection(
        tenant_id=tenant_id,
        provider_id=provider_id,
        google_account_email=email,
        calendar_id=calendar_id,
        token_expires_at=datetime.now(timezone.utc) + expires_delta,
        sync_enabled=sync_enabled,
        sync_token=sync_token,
    )
    conn.access_token = access_token
    conn.refresh_token = refresh_token
    db.add(conn)
    db.commit()
    db.refresh(conn)
    return conn


@pytest.fixture
def configured_gcal(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "synthetic-client-id.apps.googleusercontent.com")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "synthetic-client-secret-value")
    monkeypatch.setattr(
        settings,
        "GOOGLE_CALENDAR_REDIRECT_URI",
        "http://localhost:8000/api/integrations/google-calendar/callback",
    )
    monkeypatch.setattr(settings, "FRONTEND_ORIGINS", "http://localhost:5173,https://app.example.com")
    yield


@pytest.fixture
def unconfigured_gcal(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", None)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", None)
    yield


# ---------------------------------------------------------------------------
# 1. Unconfigured OAuth -> HTTP 503 fail-closed
# ---------------------------------------------------------------------------


def test_unconfigured_oauth_returns_503(
    client: TestClient,
    db_session: Session,
    unconfigured_gcal,
):
    env = _seed_tenant_env(db_session, "gcal-unconf")
    db_session.commit()
    headers = _auth_headers(env["tenant"], env["admin"])

    status_resp = client.get("/api/admin/integrations/google-calendar/status", headers=headers)
    assert status_resp.status_code == 200
    assert status_resp.json()["data"]["configured"] is False
    assert status_resp.json()["data"]["connected"] is False

    connect_resp = client.post("/api/admin/integrations/google-calendar/connect", headers=headers)
    assert connect_resp.status_code == 503

    calendars_resp = client.get("/api/admin/integrations/google-calendar/calendars", headers=headers)
    assert calendars_resp.status_code == 503

    sync_resp = client.post("/api/admin/integrations/google-calendar/sync-now", headers=headers)
    assert sync_resp.status_code == 503


# ---------------------------------------------------------------------------
# 2. Signed state CSRF + return_origin allowlist & open-redirect rejection
# ---------------------------------------------------------------------------


def test_state_csrf_and_open_redirect_rejection(
    client: TestClient,
    db_session: Session,
    configured_gcal,
):
    env = _seed_tenant_env(db_session, "gcal-csrf")
    db_session.commit()

    # Untrusted Origin on /connect -> 400
    bad_headers = _auth_headers(env["tenant"], env["admin"], {"Origin": "https://evil.attacker.invalid"})
    resp_bad = client.post("/api/admin/integrations/google-calendar/connect", headers=bad_headers)
    assert resp_bad.status_code == 400

    # Allowed tenant subdomain Origin on /connect -> 200 with signed state
    good_origin = "https://gcal-csrf.bookings.example.com"
    good_headers = _auth_headers(env["tenant"], env["admin"], {"Origin": good_origin})
    resp_good = client.post("/api/admin/integrations/google-calendar/connect", headers=good_headers)
    assert resp_good.status_code == 200
    auth_url = resp_good.json()["data"]["auth_url"]
    parsed_url = urlparse(auth_url)
    qs = parse_qs(parsed_url.query)
    state_token = qs["state"][0]
    verified = gcal_svc.verify_oauth_state(state_token)
    assert verified["tenant_id"] == env["tenant"].id
    assert verified["user_id"] == env["admin"].id
    assert verified["return_origin"] == good_origin

    # Tampered state -> fails closed with relative error redirect
    tampered = state_token[:-4] + "0000"
    with pytest.raises(gcal_svc.GoogleCalendarStateError):
        gcal_svc.verify_oauth_state(tampered)

    cb_tampered = client.get(
        "/api/integrations/google-calendar/callback",
        params={"code": "fake-code", "state": tampered},
        follow_redirects=False,
    )
    assert cb_tampered.status_code == 302
    assert cb_tampered.headers["location"] == "/admin/settings/business?gcal=error&reason=invalid_state"

    # Expired state -> fails closed
    expired_state = gcal_svc.build_oauth_state(
        tenant_id=env["tenant"].id,
        user_id=env["admin"].id,
        return_origin=good_origin,
        ttl_seconds=-10,
    )
    with pytest.raises(gcal_svc.GoogleCalendarStateError):
        gcal_svc.verify_oauth_state(expired_state)

    # Signed state containing untrusted return_origin -> stripped to relative path on redirect
    evil_origin_state = gcal_svc.build_oauth_state(
        tenant_id=env["tenant"].id,
        user_id=env["admin"].id,
        return_origin="https://evil.attacker.invalid",
        ttl_seconds=300,
    )
    cb_denied = client.get(
        "/api/integrations/google-calendar/callback",
        params={"error": "access_denied", "state": evil_origin_state},
        follow_redirects=False,
    )
    assert cb_denied.status_code == 302
    assert cb_denied.headers["location"] == "/admin/settings/business?gcal=error&reason=oauth_denied"

    # Valid tenant origin preserved on oauth_denied redirect
    cb_valid_denied = client.get(
        "/api/integrations/google-calendar/callback",
        params={"error": "access_denied", "state": state_token},
        follow_redirects=False,
    )
    assert cb_valid_denied.status_code == 302
    assert (
        cb_valid_denied.headers["location"]
        == f"{good_origin}/admin/settings/business?gcal=error&reason=oauth_denied"
    )


# ---------------------------------------------------------------------------
# 3. Fernet encryption at rest + refresh-token rotation + invalid_grant fail-closed
# ---------------------------------------------------------------------------


def test_fernet_encryption_refresh_rotation_and_invalid_grant(
    db_session: Session,
    configured_gcal,
    monkeypatch: pytest.MonkeyPatch,
):
    env = _seed_tenant_env(db_session, "gcal-crypto")
    db_session.commit()

    conn = _create_connection(
        db_session,
        env["tenant"].id,
        access_token="plain-access-123",
        refresh_token="plain-refresh-456",
        expires_delta=timedelta(seconds=-30),  # expired
    )

    # Stored ciphertext must not leak plaintext
    assert "plain-access-123" not in conn.encrypted_access_token
    assert "plain-refresh-456" not in conn.encrypted_refresh_token
    assert conn.access_token == "plain-access-123"
    assert conn.refresh_token == "plain-refresh-456"

    # Blank SECRET_KEY fails closed
    orig_secret = settings.SECRET_KEY
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    with pytest.raises(ValueError):
        encrypt_gcal_token("some-token")
    with pytest.raises(ValueError):
        decrypt_gcal_token(conn.encrypted_access_token)
    monkeypatch.setattr(settings, "SECRET_KEY", orig_secret)

    # Automatic refresh-token rotation
    calls: list[dict[str, Any]] = []

    def _rotate_handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url), "body": request.content.decode("utf-8")})
        return httpx.Response(
            200,
            json={
                "access_token": "rotated-access-789",
                "refresh_token": "rotated-refresh-999",
                "expires_in": 3600,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_rotate_handler)) as mock_client:
        new_token = gcal_svc.ensure_valid_access_token(db_session, conn, http_client=mock_client)

    assert new_token == "rotated-access-789"
    db_session.refresh(conn)
    assert conn.access_token == "rotated-access-789"
    assert conn.refresh_token == "rotated-refresh-999"
    assert conn.last_sync_error is None
    assert len(calls) == 1
    assert "grant_type=refresh_token" in calls[0]["body"]

    # invalid_grant fails closed and persists sanitized last_sync_error
    conn.token_expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()

    def _invalid_grant_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
        )

    with httpx.Client(transport=httpx.MockTransport(_invalid_grant_handler)) as mock_client:
        with pytest.raises(gcal_svc.GoogleCalendarSyncError, match="reconnect required"):
            gcal_svc.ensure_valid_access_token(db_session, conn, http_client=mock_client)

    db_session.refresh(conn)
    assert conn.last_sync_error is not None
    assert "reconnect required" in conn.last_sync_error.lower()


# ---------------------------------------------------------------------------
# 4. Outbound booking push (create / reschedule / cancel / no_show) + router hooks
# ---------------------------------------------------------------------------


def test_outbound_booking_push_lifecycle(
    db_session: Session,
    configured_gcal,
):
    env = _seed_tenant_env(db_session, "gcal-outbound")
    db_session.commit()

    conn = _create_connection(db_session, env["tenant"].id, calendar_id="team@group.calendar.google.com")

    start_dt = datetime.now(timezone.utc) + timedelta(days=3)
    end_dt = start_dt + timedelta(hours=1)
    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start_dt,
        end_time=end_dt,
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.commit()
    db_session.refresh(booking)

    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    def _outbound_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, str(request.url), body))
        if request.method == "POST":
            return httpx.Response(200, json={"id": "gcal-evt-001", "etag": '"etag-v1"'})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": "gcal-evt-001", "etag": '"etag-v2"'})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(_outbound_handler)) as mock_client:
        # 1. Create push
        gcal_svc.sync_booking_to_google_calendar(db_session, booking, action="upsert", http_client=mock_client)

        link = (
            db_session.query(GoogleCalendarEventLink)
            .filter(GoogleCalendarEventLink.booking_id == booking.id)
            .first()
        )
        assert link is not None
        assert link.google_event_id == "gcal-evt-001"
        assert link.etag == '"etag-v1"'
        assert recorded[0][0] == "POST"
        priv = recorded[0][2]["extendedProperties"]["private"]
        assert priv["fb_booking_id"] == str(booking.id)
        assert priv["fb_tenant_id"] == str(env["tenant"].id)

        # 2. Reschedule/update push -> PATCH
        booking.start_time = start_dt + timedelta(hours=2)
        booking.end_time = end_dt + timedelta(hours=2)
        db_session.commit()
        gcal_svc.sync_booking_to_google_calendar(db_session, booking, action="upsert", http_client=mock_client)

        db_session.refresh(link)
        assert link.etag == '"etag-v2"'
        assert recorded[1][0] == "PATCH"
        assert "gcal-evt-001" in recorded[1][1]

        # 3. Cancel / no_show push -> DELETE & link removed
        gcal_svc.sync_booking_to_google_calendar(db_session, booking, action="delete", http_client=mock_client)

        assert recorded[2][0] == "DELETE"
        assert (
            db_session.query(GoogleCalendarEventLink)
            .filter(GoogleCalendarEventLink.booking_id == booking.id)
            .first()
            is None
        )


def test_booking_router_mutations_schedule_google_calendar_background_sync(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    env = _seed_tenant_env(db_session, "gcal-router-hooks")
    db_session.commit()

    scheduled: list[tuple[int, int, str]] = []

    def _capture_bg(booking_id: int, tenant_id: int, action: str = "upsert") -> None:
        scheduled.append((booking_id, tenant_id, action))

    monkeypatch.setattr(
        "app.api.routers.bookings.run_booking_google_calendar_sync_in_background",
        _capture_bg,
    )

    headers = _auth_headers(env["tenant"], env["admin"])
    start_dt = (datetime.now(timezone.utc) + timedelta(days=5)).replace(hour=10, minute=0, second=0, microsecond=0)
    end_dt = start_dt + timedelta(hours=1)

    # POST /api/bookings -> upsert
    create_resp = client.post(
        "/api/bookings",
        headers=headers,
        json={
            "client_id": env["client"].id,
            "provider_id": env["provider"].id,
            "service_id": env["service"].id,
            "start_time": start_dt.isoformat(),
            "end_time": end_dt.isoformat(),
            "status": "pending",
        },
    )
    assert create_resp.status_code == 200
    booking_id = create_resp.json()["data"]["id"]
    assert scheduled[-1] == (booking_id, env["tenant"].id, "upsert")

    # POST /api/bookings/{id}/confirm -> upsert
    confirm_resp = client.post(f"/api/bookings/{booking_id}/confirm", headers=headers)
    assert confirm_resp.status_code == 200
    assert scheduled[-1] == (booking_id, env["tenant"].id, "upsert")

    # POST /api/bookings/{id}/reschedule -> upsert
    resched_resp = client.post(
        f"/api/bookings/{booking_id}/reschedule",
        headers=headers,
        json={
            "new_start": (start_dt + timedelta(hours=2)).isoformat(),
            "new_end": (end_dt + timedelta(hours=2)).isoformat(),
        },
    )
    assert resched_resp.status_code == 200
    assert scheduled[-1] == (booking_id, env["tenant"].id, "upsert")

    # PATCH /api/bookings/{id}/admin-status (arrived -> upsert, then no_show -> delete)
    arrived_status_resp = client.patch(
        f"/api/bookings/{booking_id}/admin-status",
        headers=headers,
        json={"status": "arrived"},
    )
    assert arrived_status_resp.status_code == 200
    assert scheduled[-1] == (booking_id, env["tenant"].id, "upsert")

    admin_status_resp = client.patch(
        f"/api/bookings/{booking_id}/admin-status",
        headers=headers,
        json={"status": "no_show"},
    )
    assert admin_status_resp.status_code == 200
    assert scheduled[-1] == (booking_id, env["tenant"].id, "delete")

    # Separate booking for POST /cancel -> delete
    create_resp_cancel = client.post(
        "/api/bookings",
        headers=headers,
        json={
            "client_id": env["client"].id,
            "provider_id": env["provider"].id,
            "service_id": env["service"].id,
            "start_time": (start_dt + timedelta(days=2)).isoformat(),
            "end_time": (end_dt + timedelta(days=2)).isoformat(),
            "status": "confirmed",
        },
    )
    assert create_resp_cancel.status_code == 200
    booking_id_cancel = create_resp_cancel.json()["data"]["id"]
    cancel_resp = client.post(f"/api/bookings/{booking_id_cancel}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert scheduled[-1] == (booking_id_cancel, env["tenant"].id, "delete")

    # Separate booking for POST /noshow -> delete
    create_resp2 = client.post(
        "/api/bookings",
        headers=headers,
        json={
            "client_id": env["client"].id,
            "provider_id": env["provider"].id,
            "service_id": env["service"].id,
            "start_time": (start_dt + timedelta(days=1)).isoformat(),
            "end_time": (end_dt + timedelta(days=1)).isoformat(),
            "status": "confirmed",
        },
    )
    assert create_resp2.status_code == 200
    booking_id2 = create_resp2.json()["data"]["id"]
    confirm_resp2 = client.post(f"/api/bookings/{booking_id2}/confirm", headers=headers)
    assert confirm_resp2.status_code == 200
    noshow_resp = client.post(f"/api/bookings/{booking_id2}/noshow", headers=headers)
    assert noshow_resp.status_code == 200
    assert scheduled[-1] == (booking_id2, env["tenant"].id, "delete")


# ---------------------------------------------------------------------------
# 5. Inbound incremental syncToken pull, 410 Gone, echo-loop, transparent,
#    all-day timezone parsing, zero-PII summary, and sync_locked_until lease
# ---------------------------------------------------------------------------


def test_inbound_pull_incremental_410_filtering_all_day_zero_pii_and_lease(
    db_session: Session,
    configured_gcal,
):
    env = _seed_tenant_env(db_session, "gcal-inbound", tz_name="Australia/Hobart")
    db_session.commit()
    conn = _create_connection(db_session, env["tenant"].id)

    hobart_tz = ZoneInfo("Australia/Hobart")
    all_day_start = date(2026, 11, 15)
    all_day_end = date(2026, 11, 16)
    expected_all_day_start_utc = datetime(2026, 11, 15, 0, 0, tzinfo=hobart_tz).astimezone(timezone.utc)
    expected_all_day_end_utc = datetime(2026, 11, 16, 0, 0, tzinfo=hobart_tz).astimezone(timezone.utc)

    # Step A: Initial full pull
    initial_requests: list[dict[str, str]] = []

    def _initial_handler(request: httpx.Request) -> httpx.Response:
        initial_requests.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "nextSyncToken": "sync-token-1",
                "items": [
                    # Normal opaque event with sensitive PII summary -> stored as fixed safe summary
                    {
                        "id": "ext-busy-1",
                        "status": "confirmed",
                        "summary": "CONFIDENTIAL: Dr. Smith Oncology Visit - Jane Doe 0412345678",
                        "start": {"dateTime": "2026-11-14T10:00:00+11:00"},
                        "end": {"dateTime": "2026-11-14T11:30:00+11:00"},
                    },
                    # Echo-loop event pushed by FastAPI Bookings -> must be skipped
                    {
                        "id": "fb-echo-1",
                        "status": "confirmed",
                        "summary": "Booking #99",
                        "start": {"dateTime": "2026-11-14T12:00:00+11:00"},
                        "end": {"dateTime": "2026-11-14T13:00:00+11:00"},
                        "extendedProperties": {"private": {"fb_booking_id": "99"}},
                    },
                    # Transparent ("free") event -> must be skipped
                    {
                        "id": "ext-free-1",
                        "status": "confirmed",
                        "transparency": "transparent",
                        "summary": "Reminder only",
                        "start": {"dateTime": "2026-11-14T14:00:00+11:00"},
                        "end": {"dateTime": "2026-11-14T15:00:00+11:00"},
                    },
                    # All-day event -> parsed in tenant timezone (Australia/Hobart) to UTC
                    {
                        "id": "ext-allday-1",
                        "status": "confirmed",
                        "summary": "Personal Holiday PII",
                        "start": {"date": all_day_start.isoformat()},
                        "end": {"date": all_day_end.isoformat()},
                    },
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_initial_handler)) as mock_client:
        res1 = gcal_svc.pull_google_calendar_busy_blocks(db_session, conn, http_client=mock_client)

    assert res1["full_resync"] is True
    assert res1["pulled"] == 2
    assert res1["skipped_locked"] is False
    assert "timeMin" in initial_requests[0]
    assert "syncToken" not in initial_requests[0]

    db_session.refresh(conn)
    assert conn.sync_token == "sync-token-1"
    assert conn.sync_locked_until is None  # lease released

    blocks = (
        db_session.query(GoogleCalendarBusyBlock)
        .filter(GoogleCalendarBusyBlock.connection_id == conn.id)
        .order_by(GoogleCalendarBusyBlock.google_event_id.asc())
        .all()
    )
    assert [b.google_event_id for b in blocks] == ["ext-allday-1", "ext-busy-1"]
    for b in blocks:
        assert b.summary == gcal_svc.GCAL_BUSY_SUMMARY
        assert "CONFIDENTIAL" not in (b.summary or "")
        assert "Personal Holiday" not in (b.summary or "")

    allday_block = blocks[0]
    assert allday_block.is_all_day is True
    assert allday_block.start_time.replace(tzinfo=timezone.utc) == expected_all_day_start_utc
    assert allday_block.end_time.replace(tzinfo=timezone.utc) == expected_all_day_end_utc

    # Step B: Incremental pull using syncToken -> cancels ext-busy-1
    inc_params: list[dict[str, str]] = []

    def _incremental_handler(request: httpx.Request) -> httpx.Response:
        inc_params.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "nextSyncToken": "sync-token-2",
                "items": [{"id": "ext-busy-1", "status": "cancelled"}],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_incremental_handler)) as mock_client:
        res2 = gcal_svc.pull_google_calendar_busy_blocks(db_session, conn, http_client=mock_client)

    assert res2["full_resync"] is False
    assert res2["deleted"] == 1
    assert inc_params[0].get("syncToken") == "sync-token-1"
    db_session.refresh(conn)
    assert conn.sync_token == "sync-token-2"
    remaining_ids = [
        b.google_event_id
        for b in db_session.query(GoogleCalendarBusyBlock)
        .filter(GoogleCalendarBusyBlock.connection_id == conn.id)
        .all()
    ]
    assert remaining_ids == ["ext-allday-1"]

    # Step C: 410 Gone -> clears stale blocks and performs full resync
    call_count_410 = 0

    def _gone_then_full_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count_410
        call_count_410 += 1
        if request.url.params.get("syncToken") == "sync-token-2":
            return httpx.Response(410, json={"error": {"code": 410, "message": "Sync token expired"}})
        return httpx.Response(
            200,
            json={
                "nextSyncToken": "sync-token-3",
                "items": [
                    {
                        "id": "ext-fresh-after-410",
                        "status": "confirmed",
                        "summary": "Fresh Event",
                        "start": {"dateTime": "2026-11-20T09:00:00Z"},
                        "end": {"dateTime": "2026-11-20T10:00:00Z"},
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(_gone_then_full_handler)) as mock_client:
        res3 = gcal_svc.pull_google_calendar_busy_blocks(db_session, conn, http_client=mock_client)

    assert call_count_410 == 2
    assert res3["full_resync"] is True
    assert res3["pulled"] == 1
    db_session.refresh(conn)
    assert conn.sync_token == "sync-token-3"
    remaining_after_410 = [
        b.google_event_id
        for b in db_session.query(GoogleCalendarBusyBlock)
        .filter(GoogleCalendarBusyBlock.connection_id == conn.id)
        .all()
    ]
    assert remaining_after_410 == ["ext-fresh-after-410"]

    # Step D: Concurrent lease lock prevents overlapping pull
    conn.sync_locked_until = datetime.now(timezone.utc) + timedelta(seconds=90)
    db_session.commit()

    def _should_not_be_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Google API must not be called while sync_locked_until lease is active")

    with httpx.Client(transport=httpx.MockTransport(_should_not_be_called)) as mock_client:
        res_locked = gcal_svc.pull_google_calendar_busy_blocks(db_session, conn, http_client=mock_client)

    assert res_locked["skipped_locked"] is True
    assert res_locked["pulled"] == 0


# ---------------------------------------------------------------------------
# 6. Availability integration + sync_enabled toggle + strict tenant isolation
# ---------------------------------------------------------------------------


def test_availability_blocks_google_calendar_busy_and_enforces_tenant_isolation(
    client: TestClient,
    db_session: Session,
):
    env_a = _seed_tenant_env(db_session, "gcal-avail-a", tz_name="UTC")
    env_b = _seed_tenant_env(db_session, "gcal-avail-b", tz_name="UTC")

    target_date = (datetime.now(timezone.utc) + timedelta(days=10)).date()
    for env in (env_a, env_b):
        db_session.add(
            ProviderWorkDay(
                tenant_id=env["tenant"].id,
                provider_id=env["provider"].id,
                weekday=target_date.weekday(),
                start_time="09:00",
                end_time="12:00",
                is_working=True,
            )
        )
    db_session.commit()

    window_start = datetime(target_date.year, target_date.month, target_date.day, 0, 0, tzinfo=timezone.utc)
    window_end = window_start + timedelta(days=1)

    # Baseline: 09:00, 10:00, 11:00 available for both tenants
    baseline_a = scheduling_service.compute_availability(
        db_session,
        service=env_a["service"],
        provider=env_a["provider"],
        start_time=window_start,
        end_time=window_end,
    )
    baseline_hours_a = {datetime.fromisoformat(s["start_time"]).hour for s in baseline_a}
    assert {9, 10, 11}.issubset(baseline_hours_a)

    # Add busy block 10:00-11:00 UTC for Tenant A
    conn_a = _create_connection(db_session, env_a["tenant"].id, sync_enabled=True)
    block_a = GoogleCalendarBusyBlock(
        tenant_id=env_a["tenant"].id,
        connection_id=conn_a.id,
        provider_id=None,
        google_event_id="busy-10am-a",
        summary=gcal_svc.GCAL_BUSY_SUMMARY,
        start_time=datetime(target_date.year, target_date.month, target_date.day, 10, 0, tzinfo=timezone.utc),
        end_time=datetime(target_date.year, target_date.month, target_date.day, 11, 0, tzinfo=timezone.utc),
        is_all_day=False,
    )
    db_session.add(block_a)
    db_session.commit()

    # Tenant A: 10:00 slot is now blocked
    blocked_a = scheduling_service.compute_availability(
        db_session,
        service=env_a["service"],
        provider=env_a["provider"],
        start_time=window_start,
        end_time=window_end,
    )
    blocked_hours_a = {datetime.fromisoformat(s["start_time"]).hour for s in blocked_a}
    assert 10 not in blocked_hours_a
    assert 9 in blocked_hours_a
    assert 11 in blocked_hours_a

    # Tenant B: completely unaffected (strict tenant isolation)
    avail_b = scheduling_service.compute_availability(
        db_session,
        service=env_b["service"],
        provider=env_b["provider"],
        start_time=window_start,
        end_time=window_end,
    )
    hours_b = {datetime.fromisoformat(s["start_time"]).hour for s in avail_b}
    assert {9, 10, 11}.issubset(hours_b)

    # Admin busy-blocks API enforces tenant isolation
    resp_blocks_a = client.get(
        "/api/admin/integrations/google-calendar/busy-blocks",
        headers=_auth_headers(env_a["tenant"], env_a["admin"]),
    )
    assert resp_blocks_a.status_code == 200
    assert len(resp_blocks_a.json()["data"]) == 1

    resp_blocks_b = client.get(
        "/api/admin/integrations/google-calendar/busy-blocks",
        headers=_auth_headers(env_b["tenant"], env_b["admin"]),
    )
    assert resp_blocks_b.status_code == 200
    assert resp_blocks_b.json()["data"] == []

    # Disabling sync_enabled ignores busy blocks in availability & busy-blocks endpoint
    conn_a.sync_enabled = False
    db_session.commit()

    restored_a = scheduling_service.compute_availability(
        db_session,
        service=env_a["service"],
        provider=env_a["provider"],
        start_time=window_start,
        end_time=window_end,
    )
    restored_hours_a = {datetime.fromisoformat(s["start_time"]).hour for s in restored_a}
    assert 10 in restored_hours_a

    resp_blocks_disabled = client.get(
        "/api/admin/integrations/google-calendar/busy-blocks",
        headers=_auth_headers(env_a["tenant"], env_a["admin"]),
    )
    assert resp_blocks_disabled.status_code == 200
    assert resp_blocks_disabled.json()["data"] == []


# ---------------------------------------------------------------------------
# 7. Disconnect cascade cleanup
# ---------------------------------------------------------------------------


def test_disconnect_revokes_and_cascades_cleanup(
    db_session: Session,
    configured_gcal,
):
    env = _seed_tenant_env(db_session, "gcal-disconnect")
    db_session.commit()

    conn = _create_connection(db_session, env["tenant"].id, refresh_token="revoke-me-refresh-token")
    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime.now(timezone.utc) + timedelta(days=2),
        end_time=datetime.now(timezone.utc) + timedelta(days=2, hours=1),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.flush()

    db_session.add(
        GoogleCalendarEventLink(
            tenant_id=env["tenant"].id,
            connection_id=conn.id,
            booking_id=booking.id,
            google_event_id="evt-cascade-1",
            google_calendar_id="primary",
        )
    )
    db_session.add(
        GoogleCalendarBusyBlock(
            tenant_id=env["tenant"].id,
            connection_id=conn.id,
            provider_id=None,
            google_event_id="busy-cascade-1",
            summary=gcal_svc.GCAL_BUSY_SUMMARY,
            start_time=datetime.now(timezone.utc) + timedelta(days=2),
            end_time=datetime.now(timezone.utc) + timedelta(days=2, hours=1),
            is_all_day=False,
        )
    )
    db_session.commit()

    revoked_tokens: list[str] = []

    def _revoke_handler(request: httpx.Request) -> httpx.Response:
        revoked_tokens.append(request.content.decode("utf-8"))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(_revoke_handler)) as mock_client:
        gcal_svc.disconnect_google_calendar_connection(db_session, conn, http_client=mock_client)

    assert len(revoked_tokens) == 1
    assert "revoke-me-refresh-token" in revoked_tokens[0]
    assert db_session.query(GoogleCalendarConnection).filter_by(tenant_id=env["tenant"].id).count() == 0
    assert db_session.query(GoogleCalendarEventLink).filter_by(tenant_id=env["tenant"].id).count() == 0
    assert db_session.query(GoogleCalendarBusyBlock).filter_by(tenant_id=env["tenant"].id).count() == 0
