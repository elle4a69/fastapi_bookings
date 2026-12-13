"""Tests for background memory curator following the Mem0 pattern (Track 4)."""

import pytest
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.database import Base
from app.models.tenant import Tenant
from app.models.provider import Provider
from app.models.curated_memory import CuratedMemory, KnowledgeProposal
from app.services.curation.memory_curator import (
    CuratorDecision,
    compute_embedding,
    curate_conversation,
    extract_qa_candidates,
    is_valuable_qa,
    compute_cosine_distance,
)


import pytest_asyncio
from sqlalchemy.pool import StaticPool
from app.core.config import settings

@pytest_asyncio.fixture
async def async_test_db(monkeypatch):
    """Create in-memory SQLite async engine and session for curation tests."""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        # Create relevant tables
        await conn.run_sync(Base.metadata.create_all)

    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        # Seed test tenant and provider
        tenant = Tenant(
            name="Curator Test Clinic",
            subdomain="curator-test",
        )
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)

        provider = Provider(
            tenant_id=tenant.id,
            name="Dr. Alex Specialist",
            email="alex@curatortest.com",
        )
        session.add(provider)
        await session.commit()
        await session.refresh(provider)

        yield session, tenant.id, provider.id

    await engine.dispose()


def test_curator_decision_schema():
    """Verify CuratorDecision Pydantic schema validation."""
    decision = CuratorDecision(
        action="ADD",
        target_memory_id=None,
        ideal_response="You can cancel up to 24 hours in advance.",
        category="policy",
        rationale="New cancellation policy identified",
    )
    assert decision.action == "ADD"
    assert decision.category == "policy"
    assert decision.target_memory_id is None

    # Invalid action should fail validation
    with pytest.raises(Exception):
        CuratorDecision(
            action="INVALID_ACTION",  # type: ignore
            rationale="Invalid",
        )


def test_extract_qa_candidates():
    """Verify transcript parsing extracts user queries and assistant responses."""
    transcript = [
        {"role": "user", "content": "What are your opening hours?"},
        {"role": "assistant", "content": "We are open Monday to Friday from 9am to 5pm."},
        {"role": "user", "content": "Do you have weekend slots?"},
        {"role": "assistant", "content": "Yes, Saturday morning from 9am to 1pm."},
    ]
    candidates = extract_qa_candidates(transcript)
    assert len(candidates) == 2
    assert candidates[0][0] == "What are your opening hours?"
    assert "9am to 5pm" in candidates[0][1]
    assert candidates[1][0] == "Do you have weekend slots?"


def test_is_valuable_qa():
    """Verify trivial chit-chat and greetings are excluded from curation."""
    assert is_valuable_qa("Hi", "Hello! How can I help you today?") is False
    assert is_valuable_qa("thanks", "You're welcome!") is False
    assert is_valuable_qa("speak to a human please", "Transferring you to an agent.") is False
    assert is_valuable_qa(
        "What is your cancellation policy?",
        "Cancellations require at least 24 hours notice for a full refund.",
    ) is True


@pytest.mark.asyncio
async def test_compute_embedding_honest_none_when_unconfigured(monkeypatch):
    """Verify compute_embedding returns None honestly when OPENAI_API_KEY is unset (no Gaussian noise)."""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    vec = await compute_embedding("What is the cancellation policy?")
    assert vec is None

    # Cosine distance sanity check on real normalized vectors
    unit_a = [1.0] + [0.0] * 1535
    unit_b = [0.0, 1.0] + [0.0] * 1534
    assert compute_cosine_distance(unit_a, unit_a) < 1e-5
    assert abs(compute_cosine_distance(unit_a, unit_b) - 1.0) < 1e-5


@pytest.mark.asyncio
async def test_curate_conversation_add_new_memory(async_test_db):
    """Test proposal-first curation pipeline PROPOSE_ADD for durable guidance and PII rejection."""
    session, tenant_id, provider_id = async_test_db

    # 1. Durable non-PII policy produces PROPOSE_ADD
    durable_transcript = [
        {
            "role": "user",
            "content": "What is your general communication policy?",
        },
        {
            "role": "assistant",
            "content": "Staff always communicate respectfully and explain next steps clearly.",
        },
    ]

    decisions = await curate_conversation(
        tenant_id=tenant_id,
        transcript=durable_transcript,
        db=session,
        provider_id=provider_id,
    )

    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.action == "PROPOSE_ADD"
    assert decision.proposal_id is not None

    prop = await session.get(KnowledgeProposal, decision.proposal_id)
    assert prop is not None
    assert prop.tenant_id == tenant_id
    assert prop.status == "pending"

    # 2. Transcript containing customer PII is scrubbed and rejected without retaining PII
    pii_transcript = [
        {
            "role": "user",
            "content": "Hi, my name is Alice Cooper. What is your refund policy if I get sick?",
            "sender_name": "Alice Cooper",
        },
        {
            "role": "assistant",
            "content": "Hi Alice, please contact reception to discuss options.",
        },
    ]
    pii_decisions = await curate_conversation(
        tenant_id=tenant_id,
        transcript=pii_transcript,
        db=session,
        provider_id=provider_id,
    )
    assert len(pii_decisions) == 1
    assert pii_decisions[0].action == "REJECT_DYNAMIC"
    pii_prop = await session.get(KnowledgeProposal, pii_decisions[0].proposal_id)
    assert pii_prop is not None
    assert pii_prop.user_query is None
    assert pii_prop.proposed_response is None


@pytest.mark.asyncio
async def test_curate_conversation_duplicate_for_identical_memory(async_test_db):
    """Test curation pipeline returns PROPOSE_DUPLICATE when durable knowledge already exists."""
    session, tenant_id, provider_id = async_test_db

    query = "What is your clinic communication policy?"
    answer = "Staff respond respectfully and explain every next step clearly."

    existing = CuratedMemory(
        tenant_id=tenant_id,
        provider_id=provider_id,
        category="policy",
        user_query=query,
        ideal_response=answer,
        embedding=None,
        confidence_score=1.0,
        last_verified_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(existing)
    await session.commit()
    await session.refresh(existing)

    transcript = [
        {"role": "user", "content": query},
        {"role": "assistant", "content": answer},
    ]

    decisions = await curate_conversation(
        tenant_id=tenant_id,
        transcript=transcript,
        db=session,
        provider_id=provider_id,
    )

    assert len(decisions) == 1
    assert decisions[0].action == "PROPOSE_DUPLICATE"
    assert decisions[0].target_memory_id == existing.id


@pytest.mark.asyncio
async def test_curate_conversation_conflict_for_existing_memory(async_test_db):
    """Test curation pipeline returns PROPOSE_CONFLICT when durable response details change."""
    session, tenant_id, provider_id = async_test_db

    query = "What is your clinic communication policy?"
    initial_answer = "Staff respond respectfully during clinic hours."

    existing = CuratedMemory(
        tenant_id=tenant_id,
        provider_id=provider_id,
        category="policy",
        user_query=query,
        ideal_response=initial_answer,
        embedding=None,
        confidence_score=1.0,
        last_verified_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    session.add(existing)
    await session.commit()
    await session.refresh(existing)

    updated_answer = "Staff always follow up with written summaries after every visit."
    transcript = [
        {"role": "user", "content": query},
        {"role": "assistant", "content": updated_answer},
    ]

    decisions = await curate_conversation(
        tenant_id=tenant_id,
        transcript=transcript,
        db=session,
        provider_id=provider_id,
    )

    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.action == "PROPOSE_CONFLICT"
    assert decision.target_memory_id == existing.id
    # CuratedMemory must NOT be mutated directly without review
    await session.refresh(existing)
    assert existing.ideal_response == initial_answer


@pytest.mark.asyncio
async def test_curate_conversation_empty_and_trivial(async_test_db):
    """Test curation pipeline gracefully returns empty list for empty and trivial transcripts."""
    session, tenant_id, provider_id = async_test_db

    res1 = await curate_conversation(tenant_id, [], session)
    assert res1 == []

    res2 = await curate_conversation(
        tenant_id,
        [
            {"role": "user", "content": "Hello!"},
            {"role": "assistant", "content": "Hi there! How can I help you today?"},
        ],
        session,
    )
    assert res2 == []
