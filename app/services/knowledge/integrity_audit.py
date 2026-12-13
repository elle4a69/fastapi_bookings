"""11-Check Knowledge Integrity Audit Engine with Optimistic Concurrency Guard (Port 4A).

Runs deterministic structural, safety, contradiction, duplication, staleness, and
embedding-coverage checks over active CuratedMemory rows, persists findings into
``knowledge_audit_issues`` with ``record_revisions_json`` snapshots, and enforces
HTTP 409 Conflict when any referenced memory was modified or deleted before resolution.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import difflib
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.curated_memory import CuratedMemory
from app.models.knowledge_curator_assets import KnowledgeAuditIssue
from app.services.curation.pii_scrubber import scrub_pii
from app.services.knowledge.classifier import ClassificationCategory, classify_text
from app.services.knowledge.embeddings import is_embeddings_configured
from app.services.knowledge.gateway import knowledge_gateway
from app.services.knowledge.policy import (
    is_dynamic_operational_data,
    is_system_safety_violation,
)

logger = logging.getLogger(__name__)

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"

_NUMERIC_POLICY_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(hours?|hrs?|days?|minutes?|mins?|weeks?|months?|%|percent)\b",
    re.IGNORECASE,
)


class AuditIssueStaleConflictError(RuntimeError):
    """Raised when a referenced CuratedMemory changed or was deleted since audit run."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _memory_revision(mem: CuratedMemory) -> str:
    ts = mem.updated_at or mem.created_at
    if ts is None:
        return "none"
    return _ensure_aware(ts).isoformat()  # type: ignore[union-attr]


def _norm(text: Optional[str]) -> str:
    return " ".join((text or "").strip().lower().split())


def _similarity(left: str, right: str) -> float:
    a = _norm(left)
    b = _norm(right)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _extract_numeric_policies(text: str) -> Dict[str, set[str]]:
    """Map normalized unit family -> set of numeric values found in text."""
    found: Dict[str, set[str]] = {}
    for num, unit in _NUMERIC_POLICY_RE.findall(text or ""):
        u = unit.lower().rstrip("s")
        if u in ("hr",):
            u = "hour"
        elif u in ("min",):
            u = "minute"
        elif u in ("%", "percent"):
            u = "percent"
        found.setdefault(u, set()).add(num)
    return found


def _build_issue_payload(
    *,
    issue_type: str,
    severity: str,
    title: str,
    description: str,
    memories: List[CuratedMemory],
    recommended_action: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    ordered = sorted(memories, key=lambda m: m.id)
    return {
        "issue_type": issue_type,
        "severity": severity,
        "title": title[:255],
        "description": description,
        "record_ids": [m.id for m in ordered],
        "record_revisions": {str(m.id): _memory_revision(m) for m in ordered},
        "recommended_action": recommended_action,
        "metadata": metadata or {},
    }


def _generate_owner_questions_llm(
    issues: List[KnowledgeAuditIssue],
    memories_by_id: Dict[int, CuratedMemory],
) -> Tuple[str, Optional[str]]:
    """Optionally draft concise owner questions for high/critical issues via OpenAI.

    Returns (status_code, error_detail). Never silently pretends success on error.
    """
    eligible = [
        iss for iss in issues
        if iss.severity in ("high", "critical")
        and iss.issue_type in ("direct_contradiction", "numeric_policy_conflict", "dynamic_operational_leak")
    ][:10]
    if not eligible:
        return ("no_eligible_issues", None)

    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not api_key or api_key.lower().startswith("mock"):
        return ("unavailable_no_api_key", "OPENAI_API_KEY is not configured")

    items_payload = []
    for iss in eligible:
        snippets = []
        for mid in (iss.record_ids_json or []):
            m = memories_by_id.get(int(mid))
            if m:
                snippets.append(
                    {
                        "id": m.id,
                        "category": m.category,
                        "query": scrub_pii(m.user_query or "")[:160],
                        "response": scrub_pii(m.ideal_response or "")[:240],
                    }
                )
        items_payload.append(
            {
                "issue_id": iss.id,
                "issue_type": iss.issue_type,
                "title": iss.title,
                "records": snippets,
            }
        )

    payload = {
        "model": "gpt-4o-mini",
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "For each knowledge audit issue, write one concise, direct question "
                    "asking the business owner which rule or wording is authoritative. "
                    "Return JSON: {\"questions\": {\"<issue_id>\": \"<question>\"}}."
                ),
            },
            {"role": "user", "content": json.dumps({"issues": items_payload})},
        ],
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(OPENAI_CHAT_URL, json=payload, headers=headers)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            questions = parsed.get("questions")
            if not isinstance(questions, dict):
                return ("error", "OpenAI response missing 'questions' dict")
            for iss in eligible:
                q_text = questions.get(str(iss.id))
                if isinstance(q_text, str) and q_text.strip():
                    iss.owner_question = q_text.strip()[:500]
            return ("generated", None)
    except Exception as exc:
        logger.warning("Owner question generation failed: %s", exc)
        return ("error", str(exc))


def run_integrity_audit(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    stale_days: int = 180,
    generate_owner_questions: bool = False,
) -> Dict[str, Any]:
    """Run all 11 deterministic integrity checks over active CuratedMemory records."""
    now = _utc_now()
    run_id = f"audit_{uuid.uuid4().hex[:12]}"

    mem_q = db.query(CuratedMemory).filter(
        CuratedMemory.tenant_id == tenant_id,
        CuratedMemory.status == "active",
    )
    if provider_id is not None:
        mem_q = mem_q.filter(
            or_(CuratedMemory.provider_id == provider_id, CuratedMemory.provider_id.is_(None))
        )
    else:
        mem_q = mem_q.filter(CuratedMemory.provider_id.is_(None))

    memories = mem_q.order_by(CuratedMemory.id.asc()).all()
    memories_by_id = {m.id: m for m in memories}

    findings: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Single-record checks (Checks 5, 6, 7, 8, 9, 10, 11)
    # ------------------------------------------------------------------
    stale_cutoff = now - timedelta(days=max(1, stale_days))
    for m in memories:
        q_text = (m.user_query or "").strip()
        a_text = (m.ideal_response or "").strip()
        combined = f"{q_text} {a_text}".strip()

        # Check 10: empty_or_too_short
        if len(q_text) < 8 or len(a_text) < 8:
            findings.append(
                _build_issue_payload(
                    issue_type="empty_or_too_short",
                    severity="medium",
                    title=f"Memory #{m.id} has empty or trivially short text",
                    description="Active memory has fewer than 8 characters in query or response and will not ground answers reliably.",
                    memories=[m],
                    recommended_action="quarantine",
                )
            )

        # Check 5: dynamic_operational_leak
        if is_dynamic_operational_data(combined):
            findings.append(
                _build_issue_payload(
                    issue_type="dynamic_operational_leak",
                    severity="critical",
                    title=f"Memory #{m.id} contains dynamic operational data",
                    description="Active memory appears to store dynamic operational data (live pricing, availability, booking state, or payment URL) that must come from live tools.",
                    memories=[m],
                    recommended_action="quarantine",
                )
            )

        # Check 6: pii_leak
        text_cls = classify_text(combined)
        scrubbed_combined = scrub_pii(combined)
        if text_cls.category == ClassificationCategory.PII or scrubbed_combined != combined:
            findings.append(
                _build_issue_payload(
                    issue_type="pii_leak",
                    severity="critical",
                    title=f"Memory #{m.id} contains potential PII",
                    description="Active memory contains personal identifiable information (phone, email, card, or address pattern) that must be scrubbed or quarantined.",
                    memories=[m],
                    recommended_action="quarantine",
                )
            )

        # Check 7: safety_violation
        if is_system_safety_violation(combined) or text_cls.category == ClassificationCategory.PROMPT_INJECTION:
            findings.append(
                _build_issue_payload(
                    issue_type="safety_violation",
                    severity="critical",
                    title=f"Memory #{m.id} triggers safety/injection guard",
                    description="Active memory violates system safety or prompt-injection boundaries and must be quarantined immediately.",
                    memories=[m],
                    recommended_action="quarantine",
                )
            )

        # Check 8: missing_embedding
        if m.embedding is None:
            findings.append(
                _build_issue_payload(
                    issue_type="missing_embedding",
                    severity="low",
                    title=f"Memory #{m.id} is missing a semantic embedding vector",
                    description="This active memory has no 1536-dim pgvector embedding and is excluded from vector similarity ranking until backfilled.",
                    memories=[m],
                    recommended_action="re_embed",
                )
            )

        # Check 9: stale_unverified
        verified_at = _ensure_aware(m.last_verified_at or m.updated_at or m.created_at)
        if verified_at is not None and verified_at < stale_cutoff:
            findings.append(
                _build_issue_payload(
                    issue_type="stale_unverified",
                    severity="low",
                    title=f"Memory #{m.id} has not been verified in over {stale_days} days",
                    description=f"Last verified at {verified_at.date().isoformat()}. Review and confirm it is still accurate or retract it.",
                    memories=[m],
                    recommended_action="mark_verified",
                    metadata={"last_verified_at": verified_at.isoformat()},
                )
            )

        # Check 11: expired_still_active
        eff_until = _ensure_aware(m.effective_until)
        if eff_until is not None and eff_until < now:
            findings.append(
                _build_issue_payload(
                    issue_type="expired_still_active",
                    severity="medium",
                    title=f"Memory #{m.id} is past effective_until but still active",
                    description=f"Memory expired at {eff_until.isoformat()} yet remains marked status='active'.",
                    memories=[m],
                    recommended_action="retract",
                    metadata={"effective_until": eff_until.isoformat()},
                )
            )

    # ------------------------------------------------------------------
    # Pairwise checks (Checks 1, 2, 3, 4)
    # ------------------------------------------------------------------
    exact_groups: Dict[Tuple[Optional[int], str, str], List[CuratedMemory]] = {}
    for m in memories:
        key = (m.provider_id, _norm(m.user_query), _norm(m.ideal_response))
        exact_groups.setdefault(key, []).append(m)

    exact_dup_pairs: set[Tuple[int, int]] = set()
    for (_prov, nq, na), group in exact_groups.items():
        if len(group) > 1 and nq and na:
            findings.append(
                _build_issue_payload(
                    issue_type="exact_duplicate",
                    severity="medium",
                    title=f"Exact duplicate memories ({', '.join(f'#{m.id}' for m in group)})",
                    description="Multiple active memories contain identical query and response text in the same scope.",
                    memories=group,
                    recommended_action="keep_newest",
                )
            )
            for idx_i in range(len(group)):
                for idx_j in range(idx_i + 1, len(group)):
                    a_id, b_id = sorted((group[idx_i].id, group[idx_j].id))
                    exact_dup_pairs.add((a_id, b_id))

    for i in range(len(memories)):
        for j in range(i + 1, len(memories)):
            m1, m2 = memories[i], memories[j]
            if m1.provider_id != m2.provider_id:
                continue
            pair_key = (min(m1.id, m2.id), max(m1.id, m2.id))
            if pair_key in exact_dup_pairs:
                continue

            q_sim = _similarity(m1.user_query or "", m2.user_query or "")
            a_sim = _similarity(m1.ideal_response or "", m2.ideal_response or "")

            # Check 4: numeric_policy_conflict (must run BEFORE near_duplicate so
            # e.g. "15 minutes" vs "30 minutes" is flagged as a conflict, not a duplicate!)
            same_topic = q_sim >= 0.55 or (
                (m1.category or "").lower() == (m2.category or "").lower()
                and q_sim >= 0.35
            )
            if same_topic:
                nums1 = _extract_numeric_policies(m1.ideal_response or "")
                nums2 = _extract_numeric_policies(m2.ideal_response or "")
                conflicting_units = [
                    unit
                    for unit in (set(nums1.keys()) & set(nums2.keys()))
                    if nums1[unit] != nums2[unit]
                ]
                if conflicting_units:
                    findings.append(
                        _build_issue_payload(
                            issue_type="numeric_policy_conflict",
                            severity="high",
                            title=f"Numeric policy conflict between #{m1.id} and #{m2.id} ({', '.join(sorted(conflicting_units))})",
                            description=(
                                f"Memories #{m1.id} and #{m2.id} cite conflicting numeric values for "
                                f"{', '.join(sorted(conflicting_units))} on a related topic."
                            ),
                            memories=[m1, m2],
                            recommended_action="supersede_older",
                            metadata={"conflicting_units": sorted(conflicting_units)},
                        )
                    )
                    continue

            # Check 2: near_duplicate
            if q_sim >= 0.85 and a_sim >= 0.85:
                findings.append(
                    _build_issue_payload(
                        issue_type="near_duplicate",
                        severity="medium",
                        title=f"Near-duplicate memories #{m1.id} and #{m2.id}",
                        description=f"Memories #{m1.id} and #{m2.id} overlap heavily (query similarity {q_sim:.0%}, answer similarity {a_sim:.0%}).",
                        memories=[m1, m2],
                        recommended_action="keep_newest",
                        metadata={"query_similarity": round(q_sim, 3), "answer_similarity": round(a_sim, 3)},
                    )
                )
                continue

            # Check 3: direct_contradiction
            if q_sim >= 0.78 and a_sim < 0.45:
                findings.append(
                    _build_issue_payload(
                        issue_type="direct_contradiction",
                        severity="high",
                        title=f"Conflicting answers for similar query (#{m1.id} vs #{m2.id})",
                        description=f"Memories #{m1.id} and #{m2.id} answer nearly the same question ({q_sim:.0%} match) with divergent responses ({a_sim:.0%} match).",
                        memories=[m1, m2],
                        recommended_action="supersede_older",
                        metadata={"query_similarity": round(q_sim, 3), "answer_similarity": round(a_sim, 3)},
                    )
                )
                continue

    # Dismiss previous open issues for this scope so the latest run is authoritative
    prev_q = db.query(KnowledgeAuditIssue).filter(
        KnowledgeAuditIssue.tenant_id == tenant_id,
        KnowledgeAuditIssue.status == "open",
    )
    if provider_id is not None:
        prev_q = prev_q.filter(KnowledgeAuditIssue.provider_id == provider_id)
    else:
        prev_q = prev_q.filter(KnowledgeAuditIssue.provider_id.is_(None))
    for old_iss in prev_q.all():
        old_iss.status = "dismissed"
        old_iss.resolution_action = "superseded_by_new_audit_run"
        old_iss.resolved_at = now
        old_iss.updated_at = now

    created_issues: List[KnowledgeAuditIssue] = []
    for f in findings:
        iss = KnowledgeAuditIssue(
            tenant_id=tenant_id,
            provider_id=provider_id,
            run_id=run_id,
            issue_type=f["issue_type"],
            severity=f["severity"],
            status="open",
            title=f["title"],
            description=f["description"],
            record_ids_json=f["record_ids"],
            record_revisions_json=f["record_revisions"],
            recommended_action=f["recommended_action"],
            metadata_json=f["metadata"],
            created_at=now,
            updated_at=now,
        )
        db.add(iss)
        created_issues.append(iss)

    db.flush()

    owner_q_status = "skipped_not_requested"
    owner_q_error: Optional[str] = None
    if generate_owner_questions:
        owner_q_status, owner_q_error = _generate_owner_questions_llm(
            created_issues, memories_by_id
        )

    db.commit()
    for iss in created_issues:
        db.refresh(iss)

    by_type: Dict[str, int] = {}
    by_severity: Dict[str, int] = {}
    for iss in created_issues:
        by_type[iss.issue_type] = by_type.get(iss.issue_type, 0) + 1
        by_severity[iss.severity] = by_severity.get(iss.severity, 0) + 1

    return {
        "ok": True,
        "run_id": run_id,
        "scanned_memories": len(memories),
        "issues_found": len(created_issues),
        "by_type": by_type,
        "by_severity": by_severity,
        "owner_questions_status": owner_q_status,
        "owner_questions_error": owner_q_error,
        "issues": created_issues,
    }


def resolve_audit_issue(
    db: Session,
    *,
    tenant_id: int,
    issue_id: int,
    action: str,
    actor_user_id: int,
    notes: Optional[str] = None,
    keep_memory_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolve an open KnowledgeAuditIssue with strict optimistic revision verification."""
    issue = (
        db.query(KnowledgeAuditIssue)
        .filter(
            KnowledgeAuditIssue.id == issue_id,
            KnowledgeAuditIssue.tenant_id == tenant_id,
        )
        .first()
    )
    if issue is None:
        raise LookupError("Knowledge audit issue not found")
    if issue.status != "open":
        raise ValueError(f"Audit issue #{issue.id} is already {issue.status}")

    valid_actions = {
        "dismiss",
        "quarantine",
        "retract",
        "keep_newest",
        "supersede_older",
        "keep_first",
        "mark_verified",
        "acknowledge",
    }
    norm_action = (action or "").strip().lower()
    if norm_action not in valid_actions:
        raise ValueError(f"Unsupported audit resolution action: {action}")

    # Optimistic concurrency guard: verify EVERY referenced memory revision matches snapshot
    expected_revisions: Dict[str, str] = dict(issue.record_revisions_json or {})
    referenced_memories: List[CuratedMemory] = []
    for mid_str, expected_rev in expected_revisions.items():
        try:
            mid = int(mid_str)
        except (TypeError, ValueError):
            raise AuditIssueStaleConflictError(f"Invalid record ID in issue snapshot: {mid_str}")
        mem = (
            db.query(CuratedMemory)
            .filter(CuratedMemory.id == mid, CuratedMemory.tenant_id == tenant_id)
            .first()
        )
        if mem is None:
            raise AuditIssueStaleConflictError(
                f"Referenced memory #{mid} was deleted after audit run {issue.run_id}; re-run integrity audit."
            )
        actual_rev = _memory_revision(mem)
        if actual_rev != expected_rev:
            raise AuditIssueStaleConflictError(
                f"Referenced memory #{mid} changed since audit run {issue.run_id} "
                f"(expected {expected_rev}, actual {actual_rev}); re-run integrity audit."
            )
        referenced_memories.append(mem)

    now = _utc_now()
    mutated_ids: List[int] = []

    if norm_action == "dismiss":
        issue.status = "dismissed"
    elif norm_action == "acknowledge":
        issue.status = "resolved"
    elif norm_action == "quarantine":
        for mem in referenced_memories:
            mem.status = "quarantined"
            mem.updated_at = now
            mutated_ids.append(mem.id)
        issue.status = "resolved"
    elif norm_action == "retract":
        for mem in referenced_memories:
            mem.status = "superseded"
            mem.effective_until = now
            mem.updated_at = now
            mutated_ids.append(mem.id)
        issue.status = "resolved"
    elif norm_action == "mark_verified":
        for mem in referenced_memories:
            mem.last_verified_at = now
            mem.updated_at = now
            mutated_ids.append(mem.id)
        issue.status = "resolved"
    elif norm_action in ("keep_newest", "supersede_older", "keep_first"):
        if not referenced_memories:
            issue.status = "resolved"
        else:
            if keep_memory_id is not None:
                valid_ids = {m.id for m in referenced_memories}
                if keep_memory_id not in valid_ids:
                    raise ValueError(
                        f"keep_memory_id {keep_memory_id} is not referenced by audit issue #{issue.id}"
                    )
                keeper_id = keep_memory_id
            elif norm_action == "keep_first":
                keeper_id = sorted(referenced_memories, key=lambda m: m.id)[0].id
            else:
                keeper_id = sorted(referenced_memories, key=lambda m: m.id)[-1].id

            for mem in referenced_memories:
                if mem.id != keeper_id:
                    mem.status = "superseded"
                    mem.effective_until = now
                    mem.updated_at = now
                    mutated_ids.append(mem.id)
            issue.status = "resolved"

    issue.resolution_action = norm_action
    issue.resolution_notes = (notes or "").strip()[:1000] or None
    issue.resolved_by_user_id = actor_user_id
    issue.resolved_at = now
    issue.updated_at = now

    db.commit()
    db.refresh(issue)

    if mutated_ids:
        try:
            knowledge_gateway.invalidate(tenant_id, issue.provider_id)
        except Exception as exc:
            logger.warning("Cache invalidation after audit resolution failed: %s", exc)

    return {
        "ok": True,
        "issue_id": issue.id,
        "status": issue.status,
        "resolution_action": issue.resolution_action,
        "mutated_memory_ids": mutated_ids,
    }
