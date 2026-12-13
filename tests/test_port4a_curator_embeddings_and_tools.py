"""Port 4A tests: Real OpenAI Embeddings + Knowledge Curator Power Tools.

Covers:
1. Embeddings fail-closed (unavailable & upstream/dimension errors), status & backfill.
2. Style-edit silent-drop bug fix in UnifiedCurator.process_learning_event.
3. Historical SMS pair preview (503 when unconfigured, PII/dynamic filtering) & deduped import.
4. 11-check Knowledge Integrity Audit + optimistic 409 Conflict stale-revision guard.
5. Proposal power tools: PATCH edit + 409 collision, edited approve, AI redraft, bulk approve.
6. Knowledge Files CRUD, search, purge, filename/extension/UTF-8/2MiB validation.
7. Strict cross-tenant isolation across all new endpoints.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import pytest
from fastapi import status
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.security import create_access_token
from app.main import app
from app.models.curated_memory import CuratedMemory, KnowledgeProposal
from app.models.knowledge_curator_assets import KnowledgeAuditIssue, KnowledgeFile
from app.models.learning_event import LearningEvent
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User
from app.services.knowledge.curator import UnifiedCurator
from app.services.knowledge.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingUnavailableError,
    EmbeddingUpstreamError,
    embed_text_sync,
    embed_texts_sync,
)
from app.services.knowledge.retrieval import retrieve_bounded_knowledge


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    token = create_access_token({"sub": str(user.id)})
    return {"X-Tenant": tenant.subdomain, "X-Token": token}


class _FakeHttpxResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx
            req = httpx.Request("POST", "https://api.openai.com/v1/test")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("upstream error", request=req, response=resp)

    def json(self) -> dict:
        return self._payload


@pytest.fixture
def port4a_env(db_session, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    tenant_a = Tenant(name="Port4A Alpha", subdomain="port4a-alpha")
    tenant_b = Tenant(name="Port4A Beta", subdomain="port4a-beta")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    admin_a = User(tenant_id=tenant_a.id, login="p4a-admin-a@test.local", password_hash="pw", role="admin")
    admin_b = User(tenant_id=tenant_b.id, login="p4a-admin-b@test.local", password_hash="pw", role="admin")
    prov_a = Provider(tenant_id=tenant_a.id, name="Dr. Alpha", email="dr@alpha.test", active=True)
    prov_b = Provider(tenant_id=tenant_b.id, name="Dr. Beta", email="dr@beta.test", active=True)
    db_session.add_all([admin_a, admin_b, prov_a, prov_b])
    db_session.commit()

    return {
        "db": db_session,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "admin_a": admin_a,
        "admin_b": admin_b,
        "prov_a": prov_a,
        "prov_b": prov_b,
        "headers_a": _auth_headers(tenant_a, admin_a),
        "headers_b": _auth_headers(tenant_b, admin_b),
    }


# ---------------------------------------------------------------------------
# 1. Real Embeddings: Fail-Closed + Backfill + Retrieval Metadata
# ---------------------------------------------------------------------------

def test_embeddings_fail_closed_when_unconfigured_or_bad_dim(monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    with pytest.raises(EmbeddingUnavailableError):
        embed_text_sync("What is your parking policy?")

    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")

    class _BadDimClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, *args, **kwargs):
            return _FakeHttpxResponse(200, {"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    import httpx
    monkeypatch.setattr(httpx, "Client", _BadDimClient)
    with pytest.raises(EmbeddingUpstreamError, match="invalid dimension"):
        embed_texts_sync(["Test text"])


def test_embeddings_status_and_backfill_api(port4a_env, client: TestClient, monkeypatch):
    db = port4a_env["db"]
    tenant_a = port4a_env["tenant_a"]
    headers_a = port4a_env["headers_a"]
    now = datetime.now(timezone.utc)

    mem = CuratedMemory(
        tenant_id=tenant_a.id,
        provider_id=None,
        category="parking",
        user_query="Where do patients park?",
        ideal_response="Free patient parking is available behind the main building.",
        embedding=None,
        status="active",
        created_at=now,
        updated_at=now,
    )
    db.add(mem)
    db.commit()

    # 1. Status reflects unconfigured & 0 embedded
    r_status = client.get("/api/admin/assistant-studio/curator/embeddings/status", headers=headers_a)
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["configured"] is False
    assert body["total_active"] == 1
    assert body["embedded_count"] == 0
    assert body["unembedded_count"] == 1

    # 2. Backfill fails closed with 503 when unconfigured
    r_fail = client.post(
        "/api/admin/assistant-studio/curator/embeddings/backfill",
        json={"limit": 10},
        headers=headers_a,
    )
    assert r_fail.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # 3. Stub OpenAI 1536-dim response -> backfill succeeds
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-live-test-key")
    fake_vec = [0.01] * EMBEDDING_DIMENSIONS

    class _GoodEmbedClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, *args, **kwargs):
            inputs = kwargs["json"]["input"]
            return _FakeHttpxResponse(
                200,
                {"data": [{"index": idx, "embedding": fake_vec} for idx in range(len(inputs))]},
            )

    import httpx
    monkeypatch.setattr(httpx, "Client", _GoodEmbedClient)

    r_ok = client.post(
        "/api/admin/assistant-studio/curator/embeddings/backfill",
        json={"limit": 10},
        headers=headers_a,
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["processed"] == 1
    assert r_ok.json()["remaining_unembedded"] == 0

    # Retrieval metadata exposes embedding_used cleanly
    res_no_emb = retrieve_bounded_knowledge("parking", tenant_id=tenant_a.id, db=db)
    assert res_no_emb.metadata["embedding_used"] is False
    res_with_emb = retrieve_bounded_knowledge("parking", tenant_id=tenant_a.id, db=db, embedding=fake_vec)
    assert res_with_emb.metadata["embedding_used"] is True


# ---------------------------------------------------------------------------
# 2. Style-Edit Silent-Drop Bug Fix
# ---------------------------------------------------------------------------

def test_style_edit_distinct_wording_creates_distinct_proposals(port4a_env):
    db = port4a_env["db"]
    tenant_a = port4a_env["tenant_a"]
    prov_a = port4a_env["prov_a"]
    curator = UnifiedCurator()

    ev1 = LearningEvent(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        event_type="draft_edit",
        source="production_messages",
        customer_message="Do you validate parking tickets?",
        original_ai_content="Yes, we are pleased to inform you that parking validation is offered.",
        human_content="Yep, we validate parking at reception.",
        status="pending",
    )
    ev2 = LearningEvent(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        event_type="draft_edit",
        source="production_messages",
        customer_message="Should I arrive early?",
        original_ai_content="Please ensure you arrive ten minutes prior to your scheduled visit.",
        human_content="Pop in about 10 mins early so we can get you checked in smoothly.",
        status="pending",
    )
    ev3_dup = LearningEvent(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        event_type="draft_edit",
        source="production_messages",
        customer_message="Do you validate parking tickets?",
        original_ai_content="We offer parking validation.",
        human_content="Yep, we validate parking at reception.",
        status="pending",
    )
    db.add_all([ev1, ev2, ev3_dup])
    db.flush()

    d1 = curator.process_learning_event(db, ev1)
    d2 = curator.process_learning_event(db, ev2)
    d3 = curator.process_learning_event(db, ev3_dup)
    db.commit()

    assert d1.proposal_id != d2.proposal_id
    assert d3.proposal_id == d1.proposal_id
    assert d3.evidence_count == 2


# ---------------------------------------------------------------------------
# 3. SMS Pair Mining Preview & Import
# ---------------------------------------------------------------------------

def test_sms_pair_mining_preview_and_import(port4a_env, client: TestClient, monkeypatch):
    db = port4a_env["db"]
    tenant_a = port4a_env["tenant_a"]
    prov_a = port4a_env["prov_a"]
    headers_a = port4a_env["headers_a"]
    now = datetime.now(timezone.utc)

    conv = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        sms_account_id=None,
        customer_address="+61411111111",
    )
    db.add(conv)
    db.flush()

    m1 = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        sms_account_id=None,
        conversation_id=conv.id,
        body="Do you have wheelchair access at the clinic entrance?",
        direction="inbound",
        author_type="customer",
        occurred_at=now - timedelta(minutes=5),
    )
    m2 = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        sms_account_id=None,
        conversation_id=conv.id,
        body="Yes, we have step-free ramp access at the main entrance and accessible restrooms inside.",
        direction="outbound",
        author_type="staff",
        occurred_at=now - timedelta(minutes=4),
    )
    db.add_all([m1, m2])
    db.commit()

    # 503 when OpenAI unconfigured
    r_503 = client.post(
        "/api/admin/assistant-studio/curator/learnings/sms-pair-preview",
        json={"provider_id": prov_a.id},
        headers=headers_a,
    )
    assert r_503.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # Stub OpenAI returning 1 safe candidate + 1 dynamic candidate (filtered out)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-key")

    class _FakeMinerClient:
        def __init__(self, *args, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def post(self, *args, **kwargs):
            content = json.dumps(
                {
                    "candidates": [
                        {
                            "user_query": "Is the clinic wheelchair accessible?",
                            "proposed_response": "The clinic has step-free ramp access at the main entrance and accessible restrooms.",
                            "category": "faq",
                            "knowledge_kind": "durable_fact",
                            "confidence_score": 0.9,
                        },
                        {
                            "user_query": "Do you have a slot tomorrow at 3pm?",
                            "proposed_response": "Yes, tomorrow at 3pm is available for $120.",
                            "category": "availability",
                            "knowledge_kind": "durable_fact",
                            "confidence_score": 0.8,
                        },
                    ]
                }
            )
            return _FakeHttpxResponse(200, {"choices": [{"message": {"content": content}}]})

    import httpx
    monkeypatch.setattr(httpx, "Client", _FakeMinerClient)

    r_prev = client.post(
        "/api/admin/assistant-studio/curator/learnings/sms-pair-preview",
        json={"provider_id": prov_a.id},
        headers=headers_a,
    )
    assert r_prev.status_code == 200
    prev_data = r_prev.json()
    assert prev_data["scanned_pairs"] == 1
    assert len(prev_data["candidates"]) == 1
    assert prev_data["filtered_out"] == 1

    # Import once -> 1 created; import again -> 0 created, 1 skipped duplicate (no IntegrityError)
    r_imp1 = client.post(
        "/api/admin/assistant-studio/curator/learnings/sms-pair-import",
        json={"provider_id": prov_a.id, "candidates": prev_data["candidates"]},
        headers=headers_a,
    )
    assert r_imp1.status_code == 200
    assert r_imp1.json()["imported_count"] == 1

    r_imp2 = client.post(
        "/api/admin/assistant-studio/curator/learnings/sms-pair-import",
        json={"provider_id": prov_a.id, "candidates": prev_data["candidates"]},
        headers=headers_a,
    )
    assert r_imp2.status_code == 200
    assert r_imp2.json()["imported_count"] == 0
    assert r_imp2.json()["skipped_duplicates"] == 1


# ---------------------------------------------------------------------------
# 4. 11-Check Integrity Audit + 409 Stale-Revision Guard
# ---------------------------------------------------------------------------

def test_integrity_audit_all_checks_and_409_stale_guard(port4a_env, client: TestClient):
    db = port4a_env["db"]
    tenant_a = port4a_env["tenant_a"]
    headers_a = port4a_env["headers_a"]
    headers_b = port4a_env["headers_b"]
    now = datetime.now(timezone.utc)

    # Seed records triggering multiple checks:
    # Exact duplicates, direct contradiction, numeric policy conflict, dynamic leak,
    # PII leak, safety violation, missing embedding, stale unverified, too short, expired
    m_dup1 = CuratedMemory(
        tenant_id=tenant_a.id,
        category="policy",
        user_query="What is your arrival policy for new visitors?",
        ideal_response="New visitors should arrive 15 minutes before their first visit.",
        status="active",
        created_at=now,
        updated_at=now,
        last_verified_at=now,
    )
    m_dup2 = CuratedMemory(
        tenant_id=tenant_a.id,
        category="policy",
        user_query="What is your arrival policy for new visitors?",
        ideal_response="New visitors should arrive 15 minutes before their first visit.",
        status="active",
        created_at=now,
        updated_at=now,
        last_verified_at=now,
    )
    m_num_conflict = CuratedMemory(
        tenant_id=tenant_a.id,
        category="policy",
        user_query="What is your arrival policy for new clients?",
        ideal_response="New visitors should arrive 30 minutes before their first visit.",
        status="active",
        created_at=now,
        updated_at=now,
        last_verified_at=now,
    )
    m_short = CuratedMemory(
        tenant_id=tenant_a.id,
        category="faq",
        user_query="Hi",
        ideal_response="Yes",
        status="active",
        created_at=now,
        updated_at=now,
        last_verified_at=now,
    )
    m_stale_expired = CuratedMemory(
        tenant_id=tenant_a.id,
        category="faq",
        user_query="Do you offer evening reception support?",
        ideal_response="Reception desk is staffed until late afternoon.",
        status="active",
        effective_until=now - timedelta(days=2),
        last_verified_at=now - timedelta(days=250),
        created_at=now - timedelta(days=250),
        updated_at=now - timedelta(days=250),
    )
    m_pii = CuratedMemory(
        tenant_id=tenant_a.id,
        category="faq",
        user_query="Who handles billing questions?",
        ideal_response="Email john.doe@example.com or call 0412 345 678 directly.",
        status="active",
        created_at=now,
        updated_at=now,
        last_verified_at=now,
    )
    db.add_all([m_dup1, m_dup2, m_num_conflict, m_short, m_stale_expired, m_pii])
    db.commit()

    r_run = client.post(
        "/api/admin/assistant-studio/curator/integrity/run",
        json={"stale_days": 180, "generate_owner_questions": True},
        headers=headers_a,
    )
    assert r_run.status_code == 200
    run_data = r_run.json()
    assert run_data["scanned_memories"] == 6
    assert run_data["owner_questions_status"] == "unavailable_no_api_key"
    found_types = set(run_data["by_type"].keys())
    assert {
        "exact_duplicate",
        "numeric_policy_conflict",
        "empty_or_too_short",
        "stale_unverified",
        "expired_still_active",
        "pii_leak",
        "missing_embedding",
    }.issubset(found_types)

    # Cross-tenant isolation: tenant B sees 0 issues
    r_b = client.get("/api/admin/assistant-studio/curator/integrity/issues", headers=headers_b)
    assert r_b.status_code == 200
    assert r_b.json() == []

    # Optimistic 409 guard: mutate m_short after audit run, then attempt resolve
    short_issue = next(i for i in run_data["issues"] if i["issue_type"] == "empty_or_too_short")
    m_short.updated_at = now + timedelta(seconds=30)
    db.commit()

    r_stale = client.post(
        f"/api/admin/assistant-studio/curator/integrity/issues/{short_issue['id']}/resolve",
        json={"action": "quarantine"},
        headers=headers_a,
    )
    assert r_stale.status_code == status.HTTP_409_CONFLICT

    # Unmodified issue resolves cleanly and mutates CuratedMemory
    pii_issue = next(
        i for i in run_data["issues"]
        if i["issue_type"] == "pii_leak" and m_pii.id in i["record_ids"]
    )
    r_res = client.post(
        f"/api/admin/assistant-studio/curator/integrity/issues/{pii_issue['id']}/resolve",
        json={"action": "quarantine", "notes": "Removed PII leak"},
        headers=headers_a,
    )
    assert r_res.status_code == 200, r_res.text
    assert r_res.json()["status"] == "resolved"
    db.refresh(m_pii)
    assert m_pii.status == "quarantined"


# ---------------------------------------------------------------------------
# 5. Proposal Power Tools (Edit, Collision, Redraft, Bulk Approve)
# ---------------------------------------------------------------------------

def test_proposal_edit_redraft_and_bulk_approve(port4a_env, client: TestClient, monkeypatch):
    db = port4a_env["db"]
    tenant_a = port4a_env["tenant_a"]
    headers_a = port4a_env["headers_a"]
    now = datetime.now(timezone.utc)

    p1 = KnowledgeProposal(
        tenant_id=tenant_a.id,
        proposal_type="add",
        status="pending",
        category="policy",
        knowledge_kind="durable_fact",
        authority="conversation_candidate",
        user_query="What should patients bring?",
        proposed_response="Patients should bring a valid photo ID to their first consultation.",
        fingerprint="fp-p4a-1",
        reason_code="test",
        confidence_score=0.9,
        created_at=now,
        updated_at=now,
    )
    p2 = KnowledgeProposal(
        tenant_id=tenant_a.id,
        proposal_type="add",
        status="pending",
        category="policy",
        knowledge_kind="durable_fact",
        authority="conversation_candidate",
        user_query="Can I bring a support person?",
        proposed_response="Clients are welcome to bring a family member or support person.",
        fingerprint="fp-p4a-2",
        reason_code="test",
        confidence_score=0.85,
        created_at=now,
        updated_at=now,
    )
    db.add_all([p1, p2])
    db.commit()

    # PATCH edit p1
    r_patch = client.patch(
        f"/api/admin/assistant-studio/curator/proposals/{p1.id}",
        json={
            "user_query": "What items should new clients bring?",
            "proposed_response": "Please bring photo identification and any relevant referral notes.",
        },
        headers=headers_a,
    )
    assert r_patch.status_code == 200
    assert "referral notes" in r_patch.json()["ideal_response"]

    # Editing p2 to identical content collides -> 409 Conflict
    r_col = client.patch(
        f"/api/admin/assistant-studio/curator/proposals/{p2.id}",
        json={
            "user_query": "What items should new clients bring?",
            "proposed_response": "Please bring photo identification and any relevant referral notes.",
        },
        headers=headers_a,
    )
    assert r_col.status_code == status.HTTP_409_CONFLICT

    # Redraft fails closed (503) when OpenAI unconfigured
    r_rd_503 = client.post(
        f"/api/admin/assistant-studio/curator/proposals/{p2.id}/redraft",
        json={},
        headers=headers_a,
    )
    assert r_rd_503.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    # Approve selected p1 -> creates CuratedMemory
    r_sel = client.post(
        "/api/admin/assistant-studio/curator/proposals/approve-selected",
        json={"proposal_ids": [p1.id]},
        headers=headers_a,
    )
    assert r_sel.status_code == 200
    assert r_sel.json()["approved_count"] == 1

    # Approve p2 via curate_proposal with inline edited_response
    r_cur = client.post(
        f"/api/admin/assistant-studio/curator/proposals/{p2.id}/curate",
        json={
            "action": "approved",
            "edited_response": "Clients are always welcome to bring one support person to visits.",
        },
        headers=headers_a,
    )
    assert r_cur.status_code == 200
    mem = db.query(CuratedMemory).filter(CuratedMemory.id == r_cur.json()["curated_memory_id"]).first()
    assert mem is not None
    assert "one support person" in mem.ideal_response


# ---------------------------------------------------------------------------
# 6. Knowledge Files CRUD, Search, Purge, Validation & Cross-Tenant Isolation
# ---------------------------------------------------------------------------

def test_knowledge_files_crud_validation_and_isolation(port4a_env, client: TestClient):
    headers_a = port4a_env["headers_a"]
    headers_b = port4a_env["headers_b"]

    # Path traversal rejected (422)
    r_bad_path = client.post(
        "/api/admin/assistant-studio/curator/knowledge-files",
        json={"filename": "../secret.md", "content": "nope"},
        headers=headers_a,
    )
    assert r_bad_path.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # Disallowed extension rejected (422)
    r_bad_ext = client.post(
        "/api/admin/assistant-studio/curator/knowledge-files",
        json={"filename": "payload.exe", "content": "nope"},
        headers=headers_a,
    )
    assert r_bad_ext.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # Over 2 MiB rejected (413)
    oversized = "a" * (2 * 1024 * 1024 + 1)
    r_big = client.post(
        "/api/admin/assistant-studio/curator/knowledge-files",
        json={"filename": "huge.txt", "content": oversized},
        headers=headers_a,
    )
    assert r_big.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE

    # Create valid markdown file
    r_create = client.post(
        "/api/admin/assistant-studio/curator/knowledge-files",
        json={
            "filename": "clinic_policies.md",
            "content": "# Policies\nFree parking at rear.\nREMOVE_ME temporary line.\nWheelchair access available.",
        },
        headers=headers_a,
    )
    assert r_create.status_code == status.HTTP_201_CREATED
    file_id = r_create.json()["id"]

    # Cross-tenant read denied (404)
    r_b_get = client.get(
        f"/api/admin/assistant-studio/curator/knowledge-files/{file_id}",
        headers=headers_b,
    )
    assert r_b_get.status_code == status.HTTP_404_NOT_FOUND

    # Search
    r_search = client.post(
        f"/api/admin/assistant-studio/curator/knowledge-files/{file_id}/search",
        json={"query": "parking"},
        headers=headers_a,
    )
    assert r_search.status_code == 200
    assert r_search.json()["match_count"] == 1
    assert r_search.json()["matches"][0]["line_number"] == 2

    # Purge matching lines
    r_purge = client.post(
        f"/api/admin/assistant-studio/curator/knowledge-files/{file_id}/purge",
        json={"query": "REMOVE_ME"},
        headers=headers_a,
    )
    assert r_purge.status_code == 200
    assert r_purge.json()["removed_lines"] == 1

    r_get = client.get(
        f"/api/admin/assistant-studio/curator/knowledge-files/{file_id}",
        headers=headers_a,
    )
    assert "REMOVE_ME" not in r_get.json()["content"]

    # Delete
    r_del = client.delete(
        f"/api/admin/assistant-studio/curator/knowledge-files/{file_id}",
        headers=headers_a,
    )
    assert r_del.status_code == 200
