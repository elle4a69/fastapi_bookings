"""Historical SMS Q&A Pair Miner for Knowledge Curator (Port 4A).

Extracts reusable, PII-scrubbed, non-dynamic business knowledge candidates from
historical inbound customer + outbound staff SMS pairs. Fails closed when OpenAI
is unconfigured or returns an upstream error.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.curated_memory import CuratedMemory, KnowledgeProposal
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.services.curation.pii_scrubber import scrub_pii
from app.services.knowledge.classifier import (
    ClassificationCategory,
    classify_curated_memory_candidate,
    classify_style_example,
    classify_text,
)
from app.services.knowledge.embeddings import is_embeddings_configured
from app.services.knowledge.policy import (
    is_dynamic_operational_data,
    is_system_safety_violation,
)

logger = logging.getLogger(__name__)

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"

_TRIVIAL_RE = re.compile(
    r"^(?:hi|hello|hey|ok|okay|yes|no|thanks|thank you|cheers|bye|thx|yep|nope|k|np|sure|great|cool)[\s!.?]*$",
    re.IGNORECASE,
)


class SmsPairMiningUnavailableError(RuntimeError):
    """Raised when OpenAI is not configured for SMS pair mining."""


class SmsPairMiningUpstreamError(RuntimeError):
    """Raised when the upstream OpenAI extraction call fails."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_text(text: str) -> str:
    return " ".join((text or "").strip().lower().split())


def compute_sms_pair_fingerprint(
    tenant_id: int,
    provider_id: Optional[int],
    user_query: str,
    proposed_response: str,
) -> str:
    raw = (
        f"sms_mine:{tenant_id}:{provider_id or 'shared'}:"
        f"{_normalize_text(user_query)}:{_normalize_text(proposed_response)}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _collect_raw_sms_pairs(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    lookback_days: int = 90,
    max_pairs: int = 40,
) -> List[Tuple[str, str]]:
    """Collect scrubbed, non-trivial (customer_msg, staff_reply) pairs in tenant scope."""
    cutoff = _utc_now() - timedelta(days=max(1, min(lookback_days, 365)))
    q = (
        db.query(SmsMessage)
        .join(SmsConversation, SmsMessage.conversation_id == SmsConversation.id)
        .filter(
            SmsMessage.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsMessage.occurred_at >= cutoff,
        )
    )
    if provider_id is not None:
        q = q.filter(SmsMessage.provider_id == provider_id)

    messages = (
        q.order_by(SmsMessage.conversation_id.asc(), SmsMessage.occurred_at.asc(), SmsMessage.id.asc())
        .limit(max_pairs * 12)
        .all()
    )

    pairs: List[Tuple[str, str]] = []
    seen_local: set[Tuple[str, str]] = set()
    by_conv: Dict[int, List[SmsMessage]] = {}
    for msg in messages:
        by_conv.setdefault(msg.conversation_id, []).append(msg)

    for _conv_id, conv_msgs in by_conv.items():
        i = 0
        while i < len(conv_msgs) and len(pairs) < max_pairs:
            m = conv_msgs[i]
            if m.direction == "inbound" and m.author_type == "customer":
                customer_texts = [m.body or ""]
                j = i + 1
                while (
                    j < len(conv_msgs)
                    and conv_msgs[j].direction == "inbound"
                    and conv_msgs[j].author_type == "customer"
                ):
                    customer_texts.append(conv_msgs[j].body or "")
                    j += 1

                staff_texts: List[str] = []
                while (
                    j < len(conv_msgs)
                    and conv_msgs[j].direction == "outbound"
                    and conv_msgs[j].author_type == "staff"
                ):
                    staff_texts.append(conv_msgs[j].body or "")
                    j += 1

                if staff_texts:
                    raw_q = " ".join(t.strip() for t in customer_texts if t.strip()).strip()
                    raw_a = " ".join(t.strip() for t in staff_texts if t.strip()).strip()
                    if (
                        len(raw_q) >= 8
                        and len(raw_a) >= 12
                        and not _TRIVIAL_RE.match(raw_q)
                    ):
                        clean_q = scrub_pii(raw_q).strip()
                        clean_a = scrub_pii(raw_a).strip()
                        if (
                            clean_q
                            and clean_a
                            and not is_dynamic_operational_data(clean_q)
                            and not is_dynamic_operational_data(clean_a)
                            and not is_system_safety_violation(clean_q)
                            and not is_system_safety_violation(clean_a)
                        ):
                            key = (_normalize_text(clean_q), _normalize_text(clean_a))
                            if key not in seen_local:
                                seen_local.add(key)
                                pairs.append((clean_q, clean_a))
                i = j
            else:
                i += 1
    return pairs


def _call_openai_distill_pairs(
    pairs: List[Tuple[str, str]],
    *,
    model: str = "gpt-4o-mini",
    timeout: float = 25.0,
) -> List[Dict[str, Any]]:
    """Use OpenAI Chat Completions (JSON object) to distill reusable Q&A candidates."""
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not api_key or api_key.lower().startswith("mock"):
        raise SmsPairMiningUnavailableError(
            "SMS pair mining requires OPENAI_API_KEY to be configured."
        )

    formatted_pairs = [
        {"index": idx, "customer": q, "staff": a}
        for idx, (q, a) in enumerate(pairs)
    ]
    system_prompt = (
        "You are a strict Knowledge Curator extracting ONLY durable, reusable business "
        "knowledge (FAQs, policies, preparation guidance, general service info, or tone/style examples) "
        "from scrubbed customer-staff SMS pairs. "
        "NEVER include customer names, phone numbers, addresses, exact dates/times, live availability, "
        "one-off quotes, booking IDs, or payment links. "
        "Return a JSON object with a single key 'candidates' containing a list of objects, each with: "
        "'user_query' (generalized customer question), 'proposed_response' (reusable answer), "
        "'category' (one of: faq, policy, service_info, preparation, style), "
        "'knowledge_kind' ('durable_fact' or 'style_example'), "
        "'confidence_score' (float 0.5-1.0), and 'rationale' (brief reason). "
        "Skip any pair that is one-off, dynamic, or contains personal data."
    )
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps({"pairs": formatted_pairs})},
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(OPENAI_CHAT_URL, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            candidates = parsed.get("candidates")
            if not isinstance(candidates, list):
                raise SmsPairMiningUpstreamError("OpenAI response missing 'candidates' list")
            return candidates
    except (SmsPairMiningUnavailableError, SmsPairMiningUpstreamError):
        raise
    except httpx.HTTPStatusError as exc:
        raise SmsPairMiningUpstreamError(
            f"OpenAI SMS pair mining returned HTTP {exc.response.status_code}"
        ) from exc
    except Exception as exc:
        raise SmsPairMiningUpstreamError(f"OpenAI SMS pair mining failed: {exc}") from exc


def _validate_candidate(
    raw: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Scrub and safety-screen an LLM-distilled candidate before preview or import."""
    q = scrub_pii(str(raw.get("user_query") or "")).strip()
    a = scrub_pii(str(raw.get("proposed_response") or "")).strip()
    if len(q) < 5 or len(a) < 10:
        return None
    if "[PHONE]" in q or "[EMAIL]" in q or "[CARD]" in q or "[PHONE]" in a or "[EMAIL]" in a or "[CARD]" in a:
        return None
    if is_dynamic_operational_data(q) or is_dynamic_operational_data(a):
        return None
    if is_system_safety_violation(q) or is_system_safety_violation(a):
        return None

    category = str(raw.get("category") or "faq").strip().lower()[:64] or "faq"
    kind = str(raw.get("knowledge_kind") or "durable_fact").strip().lower()
    if kind not in ("durable_fact", "style_example"):
        kind = "style_example" if category == "style" else "durable_fact"

    if kind == "style_example" or category == "style":
        style_c = classify_style_example(q, a)
        if not style_c.is_safe:
            return None
    else:
        text_c = classify_text(a)
        if not text_c.is_safe or text_c.category in (
            ClassificationCategory.DYNAMIC_OPERATIONAL,
            ClassificationCategory.PII,
            ClassificationCategory.PROMPT_INJECTION,
        ):
            return None
        pair_c = classify_curated_memory_candidate(q, a)
        if not pair_c.is_safe:
            return None

    try:
        confidence = float(raw.get("confidence_score", 0.75))
    except (TypeError, ValueError):
        confidence = 0.75
    confidence = max(0.0, min(1.0, confidence))

    return {
        "user_query": q,
        "proposed_response": a,
        "category": category,
        "knowledge_kind": kind,
        "confidence_score": confidence,
        "rationale": str(raw.get("rationale") or "Distilled from historical staff SMS replies")[:255],
    }


def preview_sms_pairs(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    lookback_days: int = 90,
    max_pairs: int = 40,
) -> Dict[str, Any]:
    """Read-only preview of durable Q&A candidates mined from historical SMS messages.

    Fails closed (SmsPairMiningUnavailableError) when OPENAI_API_KEY is unconfigured.
    """
    if not is_embeddings_configured():
        raise SmsPairMiningUnavailableError(
            "SMS pair mining requires OPENAI_API_KEY to be configured."
        )

    raw_pairs = _collect_raw_sms_pairs(
        db,
        tenant_id=tenant_id,
        provider_id=provider_id,
        lookback_days=lookback_days,
        max_pairs=max_pairs,
    )
    if not raw_pairs:
        return {
            "ok": True,
            "scanned_pairs": 0,
            "candidates": [],
            "filtered_out": 0,
        }

    distilled = _call_openai_distill_pairs(raw_pairs)
    validated: List[Dict[str, Any]] = []
    filtered_out = 0
    seen_fps: set[str] = set()

    for raw in distilled:
        if not isinstance(raw, dict):
            filtered_out += 1
            continue
        item = _validate_candidate(raw)
        if item is None:
            filtered_out += 1
            continue
        fp = compute_sms_pair_fingerprint(
            tenant_id, provider_id, item["user_query"], item["proposed_response"]
        )
        if fp in seen_fps:
            continue
        seen_fps.add(fp)
        item["fingerprint"] = fp
        validated.append(item)

    return {
        "ok": True,
        "scanned_pairs": len(raw_pairs),
        "candidates": validated,
        "filtered_out": filtered_out,
    }


def import_sms_pairs(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int],
    candidates: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Import approved preview candidates as deduped pending KnowledgeProposal rows.

    Collision-safe against ``uq_knowledge_proposal_tenant_fingerprint_status``.
    """
    now = _utc_now()
    created_ids: List[int] = []
    skipped_duplicates = 0
    rejected_unsafe = 0

    # Preload active CuratedMemory normalized pairs for dedupe
    existing_mem_q = db.query(CuratedMemory).filter(
        CuratedMemory.tenant_id == tenant_id,
        CuratedMemory.status == "active",
    )
    if provider_id is not None:
        existing_mem_q = existing_mem_q.filter(CuratedMemory.provider_id == provider_id)
    else:
        existing_mem_q = existing_mem_q.filter(CuratedMemory.provider_id.is_(None))
    existing_mem_keys = {
        (_normalize_text(m.user_query or ""), _normalize_text(m.ideal_response or ""))
        for m in existing_mem_q.all()
    }

    for raw in candidates:
        item = _validate_candidate(raw)
        if item is None:
            rejected_unsafe += 1
            continue

        mem_key = (
            _normalize_text(item["user_query"]),
            _normalize_text(item["proposed_response"]),
        )
        if mem_key in existing_mem_keys:
            skipped_duplicates += 1
            continue

        fp = compute_sms_pair_fingerprint(
            tenant_id, provider_id, item["user_query"], item["proposed_response"]
        )
        existing_prop = (
            db.query(KnowledgeProposal)
            .filter(
                KnowledgeProposal.tenant_id == tenant_id,
                KnowledgeProposal.fingerprint == fp,
                KnowledgeProposal.status == "pending",
            )
            .first()
        )
        if existing_prop is not None:
            existing_prop.evidence_count += 1
            existing_prop.updated_at = now
            skipped_duplicates += 1
            continue

        prop = KnowledgeProposal(
            tenant_id=tenant_id,
            provider_id=provider_id,
            proposal_type="add",
            status="pending",
            category=item["category"],
            knowledge_kind=item["knowledge_kind"],
            authority="conversation_candidate",
            user_query=item["user_query"],
            proposed_response=item["proposed_response"],
            fingerprint=fp,
            reason_code="sms_pair_miner",
            confidence_score=item["confidence_score"],
            contains_dynamic_fact=False,
            requires_review=True,
            evidence_count=1,
            created_at=now,
            updated_at=now,
        )
        db.add(prop)
        db.flush()
        created_ids.append(prop.id)

    db.commit()
    return {
        "ok": True,
        "imported_count": len(created_ids),
        "proposal_ids": created_ids,
        "skipped_duplicates": skipped_duplicates,
        "rejected_unsafe": rejected_unsafe,
    }
