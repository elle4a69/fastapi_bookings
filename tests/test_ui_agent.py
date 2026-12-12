"""Tests for the tenant-isolated UI Agent router and SSE stream."""

import json
from unittest.mock import patch

from app.core.security import create_access_token
from app.models.tenant import Tenant
from app.models.user import User


def _owner(db_session, suffix: str) -> tuple[Tenant, User]:
    tenant = Tenant(name=f"UI Agent Tenant {suffix}", subdomain=f"ui-agent-{suffix}")
    db_session.add(tenant)
    db_session.flush()
    user = User(
        tenant_id=tenant.id,
        login=f"ui-agent-owner-{suffix}",
        password_hash="test",
        role="owner",
    )
    db_session.add(user)
    db_session.commit()
    return tenant, user


def _headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def test_ui_agent_requires_authenticated_tenant_user(client, db_session):
    # Missing tenant header entirely -> 400
    res_no_tenant = client.post(
        "/api/admin/ui-agent/chat",
        json={
            "session_id": "test-session-1",
            "message": "Click button",
            "page_state": {"path": "/admin/catalog/services", "elements": []},
        },
    )
    assert res_no_tenant.status_code == 400

    # With tenant header but missing auth token -> 401
    tenant, _ = _owner(db_session, "auth-check")
    res_no_token = client.post(
        "/api/admin/ui-agent/chat",
        headers={"X-Tenant": tenant.subdomain},
        json={
            "session_id": "test-session-1",
            "message": "Click button",
            "page_state": {"path": "/admin/catalog/services", "elements": []},
        },
    )
    assert res_no_token.status_code == 401


def _mock_stream_llm_factory(payload_dict: dict):
    async def _fake_stream_llm(messages):
        yield json.dumps(payload_dict)
    return _fake_stream_llm


def test_ui_agent_sync_chat_execution(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-ui-agent")
    monkeypatch.setattr(
        "app.api.routers.ui_agent.stream_llm",
        _mock_stream_llm_factory({
            "say": "Navigating to /admin/catalog/services",
            "actions": [{"type": "navigate", "path": "/admin/catalog/services"}],
            "continue": False,
        }),
    )

    tenant, user = _owner(db_session, "sync")
    headers = _headers(tenant, user)

    payload = {
        "session_id": "test-sync-1",
        "message": "Please navigate to /admin/catalog/services",
        "page_state": {
            "path": "/admin/dashboard",
            "title": "Dashboard",
            "routes": ["/admin/catalog/services"],
            "elements": [
                {"ref": "btn-services", "tag": "button", "label": "Services"},
            ],
        },
    }

    res = client.post("/api/admin/ui-agent/chat", headers=headers, json=payload)
    assert res.status_code == 200
    data = res.json()
    assert "say" in data
    assert "actions" in data
    assert isinstance(data["actions"], list)


def test_ui_agent_sse_stream_chat(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-ui-agent")
    monkeypatch.setattr(
        "app.api.routers.ui_agent.stream_llm",
        _mock_stream_llm_factory({
            "say": "Clicking the add service button",
            "actions": [{"type": "click", "ref": "add-srv-btn"}],
            "continue": False,
        }),
    )

    tenant, user = _owner(db_session, "stream")
    headers = _headers(tenant, user)

    payload = {
        "session_id": "test-stream-1",
        "message": "Click the add service button",
        "page_state": {
            "path": "/admin/catalog/services",
            "title": "Services",
            "elements": [
                {"ref": "add-srv-btn", "tag": "button", "label": "Add Service"},
            ],
        },
    }

    res = client.post("/api/admin/ui-agent/chat/stream", headers=headers, json=payload)
    assert res.status_code == 200
    assert "text/event-stream" in res.headers.get("content-type", "")

    # Parse SSE stream chunks
    lines = res.text.strip().split("\n\n")
    events = []
    for chunk in lines:
        for line in chunk.split("\n"):
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))

    assert any(ev.get("type") in ("delta", "result") for ev in events)
    result_ev = next((ev for ev in events if ev.get("type") == "result"), None)
    assert result_ev is not None
    assert "say" in result_ev
    assert "actions" in result_ev


def test_ui_agent_fails_closed_when_unconfigured_or_upstream_errors(client, db_session, monkeypatch):
    from app.core.config import settings

    tenant, user = _owner(db_session, "fail-closed")
    headers = _headers(tenant, user)
    payload = {
        "session_id": "test-fail-closed-1",
        "message": "Navigate to /admin",
        "page_state": {"path": "/admin/dashboard", "elements": []},
    }

    # 1. Missing API key -> HTTP 503 for both /chat and /chat/stream
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    res_chat_503 = client.post("/api/admin/ui-agent/chat", headers=headers, json=payload)
    assert res_chat_503.status_code == 503

    res_stream_503 = client.post("/api/admin/ui-agent/chat/stream", headers=headers, json=payload)
    assert res_stream_503.status_code == 503

    # 2. Upstream failure on /chat -> HTTP 502
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-ui-agent")

    async def _failing_stream(messages):
        raise RuntimeError("OpenAI upstream timeout")
        yield ""  # pragma: no cover

    monkeypatch.setattr("app.api.routers.ui_agent.stream_llm", _failing_stream)

    res_chat_502 = client.post("/api/admin/ui-agent/chat", headers=headers, json=payload)
    assert res_chat_502.status_code == 502

    # 3. Mid-stream failure on /chat/stream -> SSE error event
    res_stream_err = client.post("/api/admin/ui-agent/chat/stream", headers=headers, json=payload)
    assert res_stream_err.status_code == 200
    events = [
        json.loads(line[6:])
        for chunk in res_stream_err.text.strip().split("\n\n")
        for line in chunk.split("\n")
        if line.startswith("data: ")
    ]
    error_ev = next((ev for ev in events if ev.get("type") == "error"), None)
    assert error_ev is not None
    assert "OpenAI upstream timeout" in error_ev.get("detail", "")


def test_ui_agent_session_final_and_timeline_lifecycle(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-ui-agent")
    monkeypatch.setattr(
        "app.api.routers.ui_agent.stream_llm",
        _mock_stream_llm_factory({"say": "Inspected form", "actions": [], "continue": False}),
    )

    tenant, user = _owner(db_session, "lifecycle")
    headers = _headers(tenant, user)
    session_id = "test-lifecycle-1"

    # 1. Chat turn
    client.post(
        "/api/admin/ui-agent/chat",
        headers=headers,
        json={
            "session_id": session_id,
            "message": "Inspect form",
            "page_state": {"path": "/admin/catalog/services", "elements": []},
        },
    )

    # 2. Save final execution results
    res_final = client.post(
        f"/api/admin/ui-agent/sessions/{session_id}/final",
        headers=headers,
        json={
            "results": [{"action": {"type": "click", "ref": "btn1"}, "ok": True}],
            "path": "/admin/catalog/services",
        },
    )
    assert res_final.status_code == 200
    assert res_final.json()["ok"] is True

    # 3. Retrieve timeline
    res_tl = client.get(
        f"/api/admin/ui-agent/sessions/{session_id}/timeline",
        headers=headers,
    )
    assert res_tl.status_code == 200
    tl_data = res_tl.json()
    assert tl_data["session_id"] == session_id
    assert len(tl_data["timeline"]) >= 2

    # 4. Delete session
    res_del = client.delete(
        f"/api/admin/ui-agent/sessions/{session_id}",
        headers=headers,
    )
    assert res_del.status_code == 200
    assert res_del.json()["ok"] is True


def test_ui_agent_multi_tenant_isolation(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-ui-agent")
    monkeypatch.setattr(
        "app.api.routers.ui_agent.stream_llm",
        _mock_stream_llm_factory({"say": "Handled tenant A", "actions": [], "continue": False}),
    )

    tenant_a, user_a = _owner(db_session, "tenant-a")
    tenant_b, user_b = _owner(db_session, "tenant-b")

    headers_a = _headers(tenant_a, user_a)
    headers_b = _headers(tenant_b, user_b)
    shared_session_id = "session-iso-123"

    # Tenant A chats
    client.post(
        "/api/admin/ui-agent/chat",
        headers=headers_a,
        json={
            "session_id": shared_session_id,
            "message": "Confidential Tenant A request",
            "page_state": {"path": "/admin/secret-a", "elements": []},
        },
    )

    # Tenant B inspects same session_id
    res_b = client.get(
        f"/api/admin/ui-agent/sessions/{shared_session_id}/timeline",
        headers=headers_b,
    )
    assert res_b.status_code == 200
    # Tenant B must see empty timeline due to tenant scoping
    assert res_b.json()["timeline"] == []


def test_ui_agent_voice_providers_and_session(client, db_session):
    tenant, user = _owner(db_session, "voice")
    headers = _headers(tenant, user)

    # 1. Check voice providers endpoint
    res_prov = client.get("/api/admin/ui-agent/voice/providers", headers=headers)
    assert res_prov.status_code == 200
    prov_data = res_prov.json()
    assert "openai" in prov_data
    assert "xai" in prov_data

    # 2. Check OpenAI live session rejects invalid voice
    res_bad_voice = client.post(
        "/api/admin/ui-agent/voice/openai/session",
        headers=headers,
        json={"sdp": "v=0\r\nm=audio 9 UDP\r\n", "voice": "non_existent_voice"},
    )
    assert res_bad_voice.status_code in (400, 503)

    # 3. Check xAI token endpoint requires auth
    res_unauth = client.post("/api/admin/ui-agent/voice/xai/token")
    assert res_unauth.status_code in (400, 401)


def test_ui_agent_openai_live_sdp_validation(client, db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-live-key")
    tenant, user = _owner(db_session, "sdp-test")
    headers = _headers(tenant, user)

    # 1. Missing SDP offer -> 400
    res_empty_sdp = client.post(
        "/api/admin/ui-agent/voice/openai/session",
        headers=headers,
        json={"sdp": ""},
    )
    assert res_empty_sdp.status_code == 400
    msg1 = res_empty_sdp.json().get("detail") or res_empty_sdp.json().get("error", {}).get("message", "")
    assert "Missing SDP offer" in msg1

    # 2. SDP offer without m=audio -> 400
    res_no_audio = client.post(
        "/api/admin/ui-agent/voice/openai/session",
        headers=headers,
        json={"sdp": "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=-\r\n"},
    )
    assert res_no_audio.status_code == 400
    msg2 = res_no_audio.json().get("detail") or res_no_audio.json().get("error", {}).get("message", "")
    assert "m=audio" in msg2

    # 3. Valid SDP with gpt-live-1 model
    posted_payload = {}

    class MockHttpxResponse:
        status_code = 200
        is_error = False

        def json(self):
            return {
                "session": {"id": "live_sess_123", "model": "gpt-live-1"},
                "transport": {"type": "webrtc", "sdp": "v=0\r\nm=audio 9 UDP\r\n"},
            }

    class MockHttpxClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, json=None, headers=None):
            nonlocal posted_payload
            posted_payload = json
            return MockHttpxResponse()

    monkeypatch.setattr("httpx.AsyncClient", MockHttpxClient)

    valid_sdp = "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
    res_valid = client.post(
        "/api/admin/ui-agent/voice/openai/session",
        headers=headers,
        json={"sdp": valid_sdp, "voice": "marin", "model": "gpt-live-1"},
    )
    assert res_valid.status_code == 200
    assert posted_payload["session"]["model"] == "gpt-live-1"
    assert posted_payload["transport"]["sdp"] == valid_sdp

