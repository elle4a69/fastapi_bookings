"""Port 4B regression tests: 1:1 BootCamp Runtime Unification & Zero-Mock/Fail-Closed Guarantees.

Covers:
1. generate_bootcamp_tori_reply delegates to AssistantRuntimeService.execute_turn with
   is_simulation=True, allow_booking_mutations=False, ChannelType.SIMULATED, tenant-local
   [Processing now: ...] framing, and zero Booking/BookingSlotAllocation/SmsArrivalSession mutations.
2. Fail-closed HTTP 503 on POST /runs and POST /information-request/respond when OpenAI is unconfigured.
3. Fail-closed AssistantRuntimeUnavailableError / AssistantRuntimeUpstreamError in
   generate_bootcamp_tori_reply and generate_bootcamp_persona_reply (zero canned replies).
4. Fail-closed BootcampRunner (zero hardcoded "Thank you for reaching out..." / "We will accommodate...").
5. Info-request resolution continues conversation (status="running") when current_turn < max_turns
   via thread-safe BootcampRunner.resume_conversation (fresh DB session, primitive IDs only, persona
   follow-up first), and completes (status="completed") when current_turn >= max_turns.
6. Domain-grounded opening seed rewrite in generate_bootcamp_persona_reply with strict tenant isolation.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock
import pytest
from fastapi import status
from sqlalchemy.orm import sessionmaker

from app.api.routers.sms_bootcamp import BOOTCAMP_RUNNER
from app.core.security import create_access_token
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.conversation import ChannelType
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_bootcamp import (
    SmsBootcampConversation,
    SmsBootcampMessage,
    SmsBootcampRun,
)
from app.models.tenant import Tenant
from app.models.user import User
from app.services.assistant.runtime_service import (
    AssistantRuntimeService,
    AssistantRuntimeUnavailableError,
    AssistantRuntimeUpstreamError,
)
from app.services.assistant.tools import ALLOWED_READ_ONLY_TOOL_NAMES, MUTATING_TOOL_NAMES
from app.services.sms.bootcamp import BootcampRunner, DEFAULT_STYLE_PROFILE, PERSONAS
from app.services.sms.bootcamp_service import (
    generate_bootcamp_persona_reply,
    generate_bootcamp_tori_reply,
)


def _auth_headers(tenant: Tenant, admin: User) -> dict[str, str]:
    token = create_access_token({"sub": str(admin.id)})
    return {"X-Tenant": tenant.subdomain, "X-Token": token}


@pytest.fixture
def port4b_env(db_session):
    tenant_a = Tenant(
        name="SYNTHETIC Port4B Clinic A",
        subdomain="port4b-clinic-a",
        timezone="Australia/Sydney",
    )
    tenant_b = Tenant(
        name="SYNTHETIC Port4B Clinic B",
        subdomain="port4b-clinic-b",
        timezone="Australia/Perth",
    )
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    admin_a = User(
        tenant_id=tenant_a.id,
        login="admin-port4b-a@example.com",
        password_hash="synthetic-hash-a",
        role="admin",
    )
    admin_b = User(
        tenant_id=tenant_b.id,
        login="admin-port4b-b@example.com",
        password_hash="synthetic-hash-b",
        role="admin",
    )
    db_session.add_all([admin_a, admin_b])
    db_session.flush()

    prov_a = Provider(tenant_id=tenant_a.id, name="Dr. Elena Vance", active=True)
    prov_b = Provider(tenant_id=tenant_b.id, name="Dr. Marcus Cole", active=True)
    db_session.add_all([prov_a, prov_b])
    db_session.flush()

    srv_a = Service(
        tenant_id=tenant_a.id,
        name="Lymphatic Drainage Therapy",
        price=145.0,
        duration=60,
        active=True,
    )
    srv_b = Service(
        tenant_id=tenant_b.id,
        name="Tenant B Secret Cryotherapy",
        price=299.0,
        duration=45,
        active=True,
    )
    db_session.add_all([srv_a, srv_b])
    db_session.flush()

    db_session.add_all([
        ServiceProvider(service_id=srv_a.id, provider_id=prov_a.id, tenant_id=tenant_a.id),
        ServiceProvider(service_id=srv_b.id, provider_id=prov_b.id, tenant_id=tenant_b.id),
    ])
    db_session.commit()

    return {
        "tenant_a": tenant_a,
        "admin_a": admin_a,
        "prov_a": prov_a,
        "srv_a": srv_a,
        "tenant_b": tenant_b,
        "admin_b": admin_b,
        "prov_b": prov_b,
        "srv_b": srv_b,
    }


def test_bootcamp_uses_simulation_read_only_runtime_with_zero_mutations(
    port4b_env, db_session, monkeypatch
):
    """BootCamp delegates to AssistantRuntimeService.execute_turn with is_simulation=True,
    allow_booking_mutations=False, tenant-local [Processing now: ...], and zero DB mutations.
    """
    env = port4b_env
    tenant_a = env["tenant_a"]
    prov_a = env["prov_a"]

    captured_kwargs = {}
    original_execute_turn = AssistantRuntimeService.execute_turn

    def _spy_execute_turn(*args, **kwargs):
        captured_kwargs.update(kwargs)
        return original_execute_turn(*args, **kwargs)

    monkeypatch.setattr(AssistantRuntimeService, "execute_turn", classmethod(lambda cls, *a, **kw: _spy_execute_turn(*a, **kw)))

    # Simulate the LLM trying to invoke a mutating tool (propose_booking) — must be blocked!
    mutating_call = MagicMock()
    mutating_call.id = "call_mut_1"
    mutating_call.type = "function"
    mutating_call.function.name = "propose_booking"
    mutating_call.function.arguments = json.dumps({"service_id": env["srv_a"].id})

    resp_1 = MagicMock()
    resp_1.choices = [MagicMock()]
    resp_1.choices[0].message.content = ""
    resp_1.choices[0].message.tool_calls = [mutating_call]

    resp_2 = MagicMock()
    resp_2.choices = [MagicMock()]
    resp_2.choices[0].message.content = "Lymphatic Drainage Therapy is $145 for 60 minutes. What day works for you?"
    resp_2.choices[0].message.tool_calls = None

    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = [resp_1, resp_2]
    monkeypatch.setattr("openai.OpenAI", lambda *args, **kwargs: mock_client)
    monkeypatch.setattr("app.services.sms.bootcamp_service._is_openai_available", lambda: True)
    monkeypatch.setattr("app.services.assistant.runtime_service.is_openai_available", lambda: True)

    bookings_before = db_session.query(Booking).count()
    allocs_before = db_session.query(BookingSlotAllocation).count()
    arrivals_before = db_session.query(SmsArrivalSession).count()

    reply, handoff = generate_bootcamp_tori_reply(
        history=[{"role": "persona", "text": "Can you book Lymphatic Drainage Therapy for me?"}],
        style_profile=DEFAULT_STYLE_PROFILE,
        db=db_session,
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
    )

    assert handoff is None
    assert "Lymphatic Drainage Therapy" in reply
    assert captured_kwargs["is_simulation"] is True
    assert captured_kwargs["allow_booking_mutations"] is False
    assert captured_kwargs["runtime_context"].channel_type == ChannelType.SIMULATED.value
    assert "[Processing now:" in captured_kwargs["user_message"]

    # Verify only read-only tools were exposed to OpenAI
    first_call_tools = {t["function"]["name"] for t in mock_client.chat.completions.create.call_args_list[0][1]["tools"]}
    assert first_call_tools == ALLOWED_READ_ONLY_TOOL_NAMES
    assert not (MUTATING_TOOL_NAMES & first_call_tools)

    # Verify zero mutations to Booking, BookingSlotAllocation, SmsArrivalSession
    assert db_session.query(Booking).count() == bookings_before
    assert db_session.query(BookingSlotAllocation).count() == allocs_before
    assert db_session.query(SmsArrivalSession).count() == arrivals_before


def test_fail_closed_http_503_when_openai_unconfigured(client, port4b_env, db_session, monkeypatch):
    """POST /runs and POST /information-request/respond fail closed with HTTP 503 when OpenAI is unconfigured."""
    env = port4b_env
    tenant = env["tenant_a"]
    headers = _auth_headers(tenant, env["admin_a"])

    monkeypatch.setattr("app.services.sms.bootcamp_service._is_openai_available", lambda: False)
    monkeypatch.setattr("app.services.assistant.runtime_service.is_openai_available", lambda: False)

    # 1. Start run must fail closed with HTTP 503 and create zero runs
    res_run = client.post(
        "/api/admin/sms/bootcamp/runs",
        json={"personaIds": ["cranky-carl"], "maxTurns": 3, "sync": True},
        headers=headers,
    )
    assert res_run.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "OpenAI" in res_run.json()["detail"]
    assert db_session.query(SmsBootcampRun).filter(SmsBootcampRun.tenant_id == tenant.id).count() == 0

    # 2. Information-request resolution must fail closed with HTTP 503
    run = SmsBootcampRun(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        status="paused",
        selected_personas=["cranky-carl"],
        max_turns=3,
        style_profile=DEFAULT_STYLE_PROFILE,
    )
    conv = SmsBootcampConversation(
        id=str(uuid.uuid4()),
        run_id=run.id,
        tenant_id=tenant.id,
        persona_id="cranky-carl",
        persona_name="Cranky Carl",
        status="handoff",
        current_turn=1,
        needs_handoff=True,
        handoff_reason="Policy unrecorded",
    )
    msg = SmsBootcampMessage(
        id=str(uuid.uuid4()),
        conversation_id=conv.id,
        tenant_id=tenant.id,
        role="persona",
        text="Do you allow pets?",
    )
    db_session.add_all([run, conv, msg])
    db_session.commit()

    res_info = client.post(
        f"/api/admin/sms/bootcamp/conversations/{conv.id}/information-request/respond",
        json={"information": "Service dogs only."},
        headers=headers,
    )
    assert res_info.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert "OpenAI" in res_info.json()["detail"]

    # 3. Direct service calls raise typed fail-closed errors (zero canned replies)
    with pytest.raises(AssistantRuntimeUnavailableError):
        generate_bootcamp_tori_reply(
            history=[{"role": "persona", "text": "How much is a session?"}],
            style_profile=DEFAULT_STYLE_PROFILE,
            db=db_session,
            tenant_id=tenant.id,
        )

    with pytest.raises(AssistantRuntimeUnavailableError):
        generate_bootcamp_persona_reply(
            persona=PERSONAS[0],
            history=[],
            seed="Hi, what are your rates?",
            db=db_session,
            tenant_id=tenant.id,
        )


def test_fail_closed_on_openai_upstream_error_in_persona_and_tori(port4b_env, db_session, monkeypatch):
    """Upstream OpenAI failures raise AssistantRuntimeUpstreamError instead of canned strings."""
    env = port4b_env
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = RuntimeError("Upstream 502 error")
    monkeypatch.setattr("openai.OpenAI", lambda *args, **kwargs: mock_client)
    monkeypatch.setattr("app.services.sms.bootcamp_service._is_openai_available", lambda: True)
    monkeypatch.setattr("app.services.assistant.runtime_service.is_openai_available", lambda: True)

    with pytest.raises(AssistantRuntimeUpstreamError):
        generate_bootcamp_tori_reply(
            history=[{"role": "persona", "text": "Are you open Friday?"}],
            style_profile=DEFAULT_STYLE_PROFILE,
            db=db_session,
            tenant_id=env["tenant_a"].id,
        )

    with pytest.raises(AssistantRuntimeUpstreamError):
        generate_bootcamp_persona_reply(
            persona=PERSONAS[0],
            history=[{"role": "tori", "text": "Yes, Friday at 2pm is open."}],
            seed=None,
            db=db_session,
            tenant_id=env["tenant_a"].id,
        )


def test_info_request_continues_when_turns_remain_and_completes_at_max_turns(
    client, port4b_env, db_session, monkeypatch
):
    """Answering an info request keeps conv/run 'running' and triggers resume_conversation when
    current_turn < max_turns, and marks 'completed' when current_turn >= max_turns.
    """
    env = port4b_env
    tenant = env["tenant_a"]
    headers = _auth_headers(tenant, env["admin_a"])

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock()]
    mock_resp.choices[0].message.tool_calls = None
    mock_resp.choices[0].message.content = json.dumps({
        "customer_reply": "Yes, service dogs are always welcome! What day works best for you?",
        "knowledge_summary": "Service dogs are welcome at the clinic.",
    })
    mock_client.chat.completions.create.return_value = mock_resp
    monkeypatch.setattr("openai.OpenAI", lambda *args, **kwargs: mock_client)
    monkeypatch.setattr("app.services.sms.bootcamp_service._is_openai_available", lambda: True)

    resume_calls = []
    monkeypatch.setattr(
        BOOTCAMP_RUNNER,
        "resume_conversation",
        lambda tenant_id, run_id, conv_id, **kw: resume_calls.append((tenant_id, run_id, conv_id, kw)),
    )

    # Case A: current_turn (1) < max_turns (3) -> stays running & invokes resume_conversation
    run_a = SmsBootcampRun(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        status="paused",
        selected_personas=["cranky-carl"],
        max_turns=3,
        style_profile=DEFAULT_STYLE_PROFILE,
    )
    conv_a = SmsBootcampConversation(
        id=str(uuid.uuid4()),
        run_id=run_a.id,
        tenant_id=tenant.id,
        persona_id="cranky-carl",
        persona_name="Cranky Carl",
        status="handoff",
        current_turn=1,
        needs_handoff=True,
        handoff_reason="Pet policy unrecorded",
    )
    msg_a = SmsBootcampMessage(
        id=str(uuid.uuid4()),
        conversation_id=conv_a.id,
        tenant_id=tenant.id,
        role="persona",
        text="Can I bring my service dog?",
    )
    db_session.add_all([run_a, conv_a, msg_a])
    db_session.commit()

    res_a = client.post(
        f"/api/admin/sms/bootcamp/conversations/{conv_a.id}/information-request/respond",
        json={"information": "Service dogs are always welcome."},
        headers=headers,
    )
    assert res_a.status_code == status.HTTP_200_OK
    body_a = res_a.json()
    assert body_a["conversation"]["status"] == "running"
    assert body_a["conversation"]["needsHandoff"] is False
    assert body_a["conversation"]["handoffReason"] is None
    assert len(resume_calls) == 1
    assert resume_calls[0][:3] == (tenant.id, run_a.id, conv_a.id)

    db_session.refresh(run_a)
    assert run_a.status == "running"

    # Case B: current_turn (3) >= max_turns (3) -> completes without resuming
    run_b = SmsBootcampRun(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        status="paused",
        selected_personas=["happy-harry"],
        max_turns=3,
        style_profile=DEFAULT_STYLE_PROFILE,
    )
    conv_b = SmsBootcampConversation(
        id=str(uuid.uuid4()),
        run_id=run_b.id,
        tenant_id=tenant.id,
        persona_id="happy-harry",
        persona_name="Happy Harry",
        status="handoff",
        current_turn=3,
        needs_handoff=True,
        handoff_reason="Parking policy unrecorded",
    )
    msg_b = SmsBootcampMessage(
        id=str(uuid.uuid4()),
        conversation_id=conv_b.id,
        tenant_id=tenant.id,
        role="persona",
        text="Is parking free?",
    )
    db_session.add_all([run_b, conv_b, msg_b])
    db_session.commit()

    res_b = client.post(
        f"/api/admin/sms/bootcamp/conversations/{conv_b.id}/information-request/respond",
        json={"information": "Free 2-hour parking behind the clinic."},
        headers=headers,
    )
    assert res_b.status_code == status.HTTP_200_OK
    assert res_b.json()["conversation"]["status"] == "completed"
    assert len(resume_calls) == 1  # No new resume call for Case B


def test_resume_conversation_generates_persona_followup_and_completes_turns(port4b_env, db_session):
    """BootcampRunner.resume_conversation resumes from current_turn + 1 up to max_turns,
    generating the persona's follow-up to Tori's info-request reply first.
    """
    env = port4b_env
    tenant = env["tenant_a"]

    run = SmsBootcampRun(
        id=str(uuid.uuid4()),
        tenant_id=tenant.id,
        status="running",
        selected_personas=["cranky-carl"],
        max_turns=3,
        style_profile=DEFAULT_STYLE_PROFILE,
    )
    conv = SmsBootcampConversation(
        id=str(uuid.uuid4()),
        run_id=run.id,
        tenant_id=tenant.id,
        persona_id="cranky-carl",
        persona_name="Cranky Carl",
        status="running",
        current_turn=1,
        needs_handoff=False,
    )
    m1 = SmsBootcampMessage(
        id=str(uuid.uuid4()),
        conversation_id=conv.id,
        tenant_id=tenant.id,
        role="persona",
        text="Do you allow service dogs?",
    )
    m2 = SmsBootcampMessage(
        id=str(uuid.uuid4()),
        conversation_id=conv.id,
        tenant_id=tenant.id,
        role="tori",
        text="Yes, service dogs are always welcome! What day works best?",
        meta={"source": "information-request", "status": "sent"},
    )
    db_session.add_all([run, conv, m1, m2])
    db_session.commit()

    persona_calls = []
    tori_calls = []

    def _persona_fn(persona, history, seed, **kwargs):
        persona_calls.append(len(history))
        return f"Great, can we do turn {len(persona_calls) + 1}?"

    def _tori_fn(history, profile, **kwargs):
        tori_calls.append(history[-1]["text"])
        return f"Sure thing, handled reply #{len(tori_calls)}.", None

    runner = BootcampRunner(
        generate_tori=_tori_fn,
        generate_persona=_persona_fn,
        message_delay_seconds=0.0,
    )
    runner.resume_conversation(tenant.id, run.id, conv.id, sync=True, db=db_session)

    db_session.refresh(conv)
    db_session.refresh(run)
    assert conv.status == "completed"
    assert conv.current_turn == 3
    assert run.status == "completed"
    # Turns 2 and 3 ran: 2 persona follow-ups + 2 Tori replies
    assert len(persona_calls) == 2
    assert len(tori_calls) == 2

    msgs = (
        db_session.query(SmsBootcampMessage)
        .filter(SmsBootcampMessage.conversation_id == conv.id)
        .order_by(SmsBootcampMessage.created_at)
        .all()
    )
    roles = [m.role for m in msgs]
    # Initial: persona, tori (info-req), then resumed: persona, tori, persona, tori
    assert roles == ["persona", "tori", "persona", "tori", "persona", "tori"]


def test_domain_grounded_opening_seed_rewrite_and_tenant_isolation(
    port4b_env, db_session, monkeypatch
):
    """generate_bootcamp_persona_reply rewrites seeds via OpenAI grounded in the tenant's active
    Service names (never verbatim seed, never leaking another tenant's services).
    """
    env = port4b_env
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.choices = [MagicMock()]
    mock_resp.choices[0].message.content = (
        "Look, how much is your Lymphatic Drainage Therapy and do you have slots today?"
    )
    mock_client.chat.completions.create.return_value = mock_resp
    monkeypatch.setattr("openai.OpenAI", lambda *args, **kwargs: mock_client)
    monkeypatch.setattr("app.services.sms.bootcamp_service._is_openai_available", lambda: True)

    raw_seed = "Hi, what are your rates for a one hour session?"
    rewritten = generate_bootcamp_persona_reply(
        persona=PERSONAS[0],  # Cranky Carl
        history=[],
        seed=raw_seed,
        db=db_session,
        tenant_id=env["tenant_a"].id,
        provider_id=env["prov_a"].id,
    )

    assert rewritten != raw_seed
    assert "Lymphatic Drainage Therapy" in rewritten

    # Verify prompt sent to OpenAI included Tenant A's service and excluded Tenant B's service
    call_messages = mock_client.chat.completions.create.call_args[1]["messages"]
    system_prompt = call_messages[0]["content"]
    assert "Lymphatic Drainage Therapy" in system_prompt
    assert "Tenant B Secret Cryotherapy" not in system_prompt
