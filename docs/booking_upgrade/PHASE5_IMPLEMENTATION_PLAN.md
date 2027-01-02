# Phase 5 Implementation Plan: Autonomous Client Negotiation & Commitment Ledger

## 1. Objective & Scope

Deliver Phase 5 of the FastAPI Bookings Upgrade (**`R-04`**, **`R-15`**, **`R-17`**, Spec §§6.5, 7.4, 8.5) on top of Phases 1–4 (`BookingCommandService`, `communication_arbiter.py`, `outbound_service.py`, `operations_policy_service.py`, `disruption_engine.py`), implementing:

1. **Additive Alembic migration (`w8a9b0c1d228`) off `v7f8a9b0c127`** + `ClientCommitment` (`client_commitments`) ORM model in `app/models/disruption.py` (exported in `app/models/__init__.py`).
2. **Negotiation & Commitment Service (`app/services/booking/negotiation_service.py`)**:
   - `request_downstream_eta_or_pushback(...)`: Policy-gated outbound ETA/pushback negotiation with `eta_cooldown_minutes` suppression (`T-04`), zero cross-client disclosure, transactional `SmsMessage` + `SmsOutboundJob` enqueueing via `outbound_service.enqueue_outbound_message_transactional` with typed `intent_type` and `expected_booking_*` fencing for `communication_arbiter.py`, and atomic `ClientCommitment` + `DisruptionParticipant` + `OutboxEvent` persistence.
   - `record_client_negotiation_response(...)`: Deterministic lock-ordered (`Provider -> DisruptionCase -> Bookings -> ClientCommitments`) processing of `accept` (`T-28` stale-offer rejection & re-evaluation), `decline` (`T-05` punctual-slot protection & replan/escalation), `eta_report` (`T-06` ETA-only without implicit move consent), early-arrival/booking-change invalidation (`T-10`, `T-11`), post-cancellation reply safety (`T-26`), and `R-15` conservative no-show staff escalation (`allow_no_show_auto_cancel=False`, `T-25`).
3. **Row-Lock Gap Remediation (`R-17`)** in `app/api/routers/public_arrival.py` (`public_mark_arrived`) and `app/services/sms/arrival_service.py`: Acquire `.with_for_update(of=[SmsArrivalSession, Booking])` on `SmsArrivalSession` (matching `_mark_customer_arrived_for_conversation`) so concurrent web check-in and SMS tunnel check-in serialize cleanly.
4. **Admin REST Endpoints & Schemas** in `app/schemas/booking_operations.py` and `app/api/routers/booking_operations.py`:
   - `GET /api/admin/booking-operations/disruptions/{case_id}/commitments`
   - `POST /api/admin/booking-operations/disruptions/{case_id}/negotiate`
   - `POST /api/admin/booking-operations/disruptions/{case_id}/commitments/{commitment_id}/respond`

---

## 2. Additive Alembic Migration (Off `v7f8a9b0c127`) & ORM Model

**Revision file:** `alembic/versions/w8a9b0c1d228_add_negotiation_and_commitment_ledger.py` (`down_revision = "v7f8a9b0c127"`).  
**ORM file:** `app/models/disruption.py`, imported and exported in `app/models/__init__.py` so `alembic/env.py` (`target_metadata = Base.metadata`) creates identical tables and indexes on both `alembic upgrade head` and empty-DB `Base.metadata.create_all()`.

### 2.1 `client_commitments` (`ClientCommitment`)

- **Columns**:
  - `id`: `Integer`, PK, indexed.
  - `tenant_id`: `Integer`, `ForeignKey("tenants.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `provider_id`: `Integer`, `ForeignKey("providers.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `client_id`: `Integer`, `ForeignKey("clients.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `booking_id`: `Integer`, `ForeignKey("bookings.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `disruption_case_id`: `Integer`, `ForeignKey("disruption_cases.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `commitment_type`: `String(32)`, `nullable=False`, `index=True`. Allowed values: `"eta_request"`, `"pushback_offer"`, `"consent_recorded"`, `"decline_recorded"`, `"eta_reported"`.
  - `proposed_value_json`: `JSON`, `nullable=True`.
  - `agreed_value_json`: `JSON`, `nullable=True`.
  - `status`: `String(32)`, `nullable=False`, `default="pending"`, `server_default=sa.text("'pending'")`, `index=True`. Allowed values: `"pending"`, `"accepted"`, `"declined"`, `"expired"`, `"superseded"`, `"cancelled"`.
  - `booking_version`: `Integer`, `nullable=False`.
  - `plan_version`: `Integer`, `nullable=True`.
  - `source_channel`: `String(32)`, `nullable=False`, `default="sms"`, `server_default=sa.text("'sms'")` (`"sms"`, `"admin"`, `"arrival_web"`, `"system"`).
  - `source_message_id`: `Integer`, `ForeignKey("sms_messages.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `expires_at`: `DateTime(timezone=True)`, `nullable=True`, `index=True`.
  - `recorded_at`: `DateTime(timezone=True)`, `nullable=False`, `default=lambda: datetime.now(timezone.utc)`, `server_default=func.now()`.
  - `updated_at`: `DateTime(timezone=True)`, `nullable=False`, `default=lambda: datetime.now(timezone.utc)`, `onupdate=lambda: datetime.now(timezone.utc)`, `server_default=func.now()`.
- **Indexes**:
  - `ix_client_commitments_case_booking_status` on `("disruption_case_id", "booking_id", "status")`.
  - `ix_client_commitments_booking_type_recorded` on `("booking_id", "commitment_type", "recorded_at")`.
- **Relationships**:
  - `DisruptionCase.commitments = relationship("ClientCommitment", back_populates="disruption_case", order_by="ClientCommitment.recorded_at.desc()")`
  - `ClientCommitment.disruption_case = relationship("DisruptionCase", back_populates="commitments")`
- **Model Export**:
  - Export `ClientCommitment` in `app/models/__init__.py` alongside `BookingOperationsPolicy`, `DisruptionCase`, `DisruptionParticipant`, `DisruptionPlan`.

### 2.2 `downgrade()`

- Explicitly drop all composite and single-column `op.f("ix_client_commitments_*")` indexes (`ix_client_commitments_booking_type_recorded`, `ix_client_commitments_case_booking_status`, `op.f("ix_client_commitments_id")`, `op.f("ix_client_commitments_tenant_id")`, `op.f("ix_client_commitments_provider_id")`, `op.f("ix_client_commitments_client_id")`, `op.f("ix_client_commitments_booking_id")`, `op.f("ix_client_commitments_disruption_case_id")`, `op.f("ix_client_commitments_commitment_type")`, `op.f("ix_client_commitments_status")`, `op.f("ix_client_commitments_source_message_id")`, `op.f("ix_client_commitments_expires_at")`), then `op.drop_table("client_commitments")`.

---

## 3. Negotiation & Commitment Service (`app/services/booking/negotiation_service.py`)

### 3.1 Custom Exceptions (Mapped via `_map_disruption_error` / HTTP Statuses)

Reuse the `DisruptionError` hierarchy from `app/services/booking/disruption_engine.py`:
- `DisruptionNotFoundError` -> HTTP `404`
- `DisruptionAuthorityError` -> HTTP `403`
- `DisruptionConflictError` -> HTTP `409`
- `DisruptionValidationError` -> HTTP `422`

### 3.2 `request_downstream_eta_or_pushback(...)`

Signature:
```python
def request_downstream_eta_or_pushback(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    booking_id: int,
    negotiation_type: Literal["eta_request", "pushback_offer"],
    proposed_start: Optional[datetime] = None,
    proposed_end: Optional[datetime] = None,
    plan_version: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    operator_triggered: bool = False,
    actor_user_id: Optional[int] = None,
    correlation_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ClientCommitment
```

Execution contract (single atomic transaction, flush-only; caller commits):

1. **Canonical Deterministic Lock Order (`Provider -> DisruptionCase -> Booking`)**:
   - First perform an unlocked read of `DisruptionCase.provider_id` (`404 DisruptionNotFoundError` if missing).
   - Then acquire locks in canonical order: **`Provider` (`id=provider_id`, `ORDER BY Provider.id ASC`) -> `DisruptionCase` (`id=case_id`, `tenant_id=tenant_id`) -> `Booking` (`id=booking_id`, `tenant_id=tenant_id`)** (never `DisruptionCase -> Provider`).
   - Validate `case.state not in {"paused", "resolved", "closed"}` (else `409 DisruptionConflictError`).
   - Validate `booking` is not in `TERMINAL_BOOKING_STATUSES` (`CANCELLED`, `NO_SHOW`, `COMPLETED`) (else `409 DisruptionConflictError`).
   - Validate `DisruptionParticipant` exists for `(case.id, booking.id)` (else `404 DisruptionNotFoundError`).
2. **Policy Autonomy Gate (`autonomy_level`)**:
   - Resolve `policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)`.
   - When `not operator_triggered` (autonomous dispatch):
     - If `policy.autonomy_level in {"observe", "propose", "suggest"}` (i.e. `policy.autonomy_level not in {"auto_notify", "auto_reschedule_with_consent"}`), **fail closed** with `DisruptionAuthorityError` (HTTP `403`).
   - When `operator_triggered=True`: allowed for explicit admin/operator dispatch even under `"observe"` / `"propose"`.
3. **ETA Cooldown & Duplicate Suppression (`T-04`)**:
   - For `negotiation_type == "eta_request"`:
     - Compute `cooldown_cutoff = now_utc - timedelta(minutes=policy.eta_cooldown_minutes)`.
     - Check if there is an existing `ClientCommitment` for `(booking_id=booking.id)` with:
       - `ClientCommitment.commitment_type.in_(["eta_request", "eta_reported"])`,
       - `ClientCommitment.status.in_(["pending", "accepted"])`, and
       - `ClientCommitment.recorded_at >= cooldown_cutoff`.
     - Also check if `SmsArrivalSession` for `booking.id` already has `arrived_at is not None` (client already arrived -> raise `DisruptionConflictError`).
     - If within cooldown, raise `DisruptionConflictError("ETA request suppressed by eta_cooldown_minutes.")` so callers never send duplicate ETA SMS.
4. **Pushback Proposal Validation & Superseding**:
   - For `negotiation_type == "pushback_offer"`:
     - Require `proposed_start` and `proposed_end` (normalized UTC, `proposed_end > proposed_start`), or derive from the case's active `DisruptionPlan` (`plan_version` or latest feasible/awaiting-consent plan) step for `booking_id`.
     - Enforce `pushback_minutes <= policy.max_auto_pushback_minutes` when `not operator_triggered`.
     - Supersede any prior `pending` `pushback_offer` commitments for `(disruption_case_id=case.id, booking_id=booking.id)` by setting `status="superseded"`, `updated_at=now_utc`.
5. **Zero Cross-Client Disclosure SMS Construction**:
   - Compose SMS body using only the target client's own appointment details (e.g., first name if available, service/time, or proposed new time window) — **never** mention any other client's name, delay reason, or schedule details.
   - Examples:
     - `eta_request`: `"Hi {first_name}, your {service_name} appointment is coming up at {local_start}. Could you please reply with your estimated arrival time?"`
     - `pushback_offer`: `"Hi {first_name}, we have an opening to move your {service_name} appointment from {orig_local_start} to {prop_local_start}. Please reply YES to confirm or NO to keep your original time."`
6. **Transactional Outbound SMS Enqueue with Phase 2 Arbiter Fencing**:
   - Resolve active `SmsAccount`: prefer `SmsAccount.provider_id == case.provider_id` (`tenant_id=tenant_id`, `is_enabled=True`) and fall back to tenant-default `SmsAccount.provider_id.is_(None)` (`tenant_id=tenant_id`, `is_enabled=True`).
   - Resolve `SmsConversation` for `(tenant_id=tenant_id, provider_id=account.provider_id or case.provider_id, sms_account_id=account.id, client_id=booking.client_id)` with `SmsConversation.deleted_at.is_(None)`.
   - Check opt-out / blocked state (`conversation.is_blocked` or opted-out): if no active SMS channel/conversation exists or delivery is blocked/opted-out, **fail closed** with `DisruptionConflictError` (never silently pretend SMS was sent).
   - Add `"disruption_eta_request"` and `"disruption_pushback_offer"` to `AI_AUTOMATED_INTENTS` in `app/services/sms/communication_arbiter.py` so manual takeover and newer staff reply checks (`T-21`) apply to autonomous negotiation SMS.
   - Call `enqueue_outbound_message_transactional(...)` with:
     - `commit_metering=False`
     - `author_type="staff"` if `operator_triggered` else `"ai"`
     - `author_id=actor_user_id`
     - `intent_type="disruption_eta_request"` or `"disruption_pushback_offer"`
     - `expected_booking_id=booking.id`
     - `expected_booking_version=booking.version`
     - `expected_booking_status=booking_status_str`
     - `expected_booking_start_at=booking.start_time`
     - `correlation_id=correlation_id or case.correlation_id`
     - `client_request_id=f"disruption:{case.id}:b:{booking.id}:{negotiation_type}:v{booking.version}:{int(now_utc.timestamp())}"`
     - `ai_metadata={"disruption_case_id": case.id, "negotiation_type": negotiation_type, "plan_version": plan_version}`
   - Phase 2's `communication_arbiter.evaluate_outbound_dispatch` will automatically suppress dispatch if the booking version, status, or start time mutates before the worker sends.
7. **Atomic `ClientCommitment`, `DisruptionParticipant`, and `OutboxEvent` Persistence**:
   - Insert `ClientCommitment`:
     - `tenant_id`, `provider_id=case.provider_id`, `client_id=booking.client_id`, `booking_id=booking.id`, `disruption_case_id=case.id`
     - `commitment_type=negotiation_type`
     - `proposed_value_json={"proposed_start": ..., "proposed_end": ...}` (for `pushback_offer`) or `{"requested_at": now_utc.isoformat()}` (for `eta_request`)
     - `status="pending"`
     - `booking_version=int(booking.version or 1)`
     - `plan_version=plan_version`
     - `source_channel="admin" if operator_triggered else "sms"`
     - `source_message_id=sms_message.id`
     - `expires_at=expires_at`
   - For `pushback_offer`, update `DisruptionParticipant`:
     - `consent_status = "pending"`
     - `proposed_start_time = proposed_start`, `proposed_end_time = proposed_end`
     - If `case.state in {"open", "proposed"}`: `case.state = "awaiting_consent"`
   - Emit `OutboxEvent` (`"disruption.negotiation_requested"`) with structural, PII-free payload (`case_id`, `commitment_id`, `booking_id`, `commitment_type`, `plan_version`).

### 3.3 `record_client_negotiation_response(...)`

Signature:
```python
@dataclass(frozen=True)
class NegotiationResponseResult:
    commitment: ClientCommitment
    outcome: str  # "accepted" | "declined" | "eta_recorded" | "stale_superseded" | "post_cancellation_escalated"
    re_evaluated_case_id: Optional[int] = None
    detail: Optional[str] = None


def record_client_negotiation_response(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    commitment_id: int,
    outcome: Literal["accept", "decline", "eta_report"],
    eta_minutes: Optional[int] = None,
    reported_eta_at: Optional[datetime] = None,
    source_channel: str = "sms",
    source_message_id: Optional[int] = None,
    evidence_ref: Optional[str] = None,
    now: Optional[datetime] = None,
) -> NegotiationResponseResult
```

Execution contract:

1. **Canonical Deterministic Lock Order (`Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant`)**:
   - Perform an unlocked read of `DisruptionCase.provider_id` and `ClientCommitment.booking_id` (`404` if missing).
   - When `outcome == "accept"` may trigger `commit_disruption_plan`, pre-lock all `Resource` rows via `_lock_resources_for_bookings` **after** `Provider` and **before** `DisruptionCase` / `Booking` (or keep `record_client_negotiation_response` strictly responsible for recording consent/replanning and invoke `commit_disruption_plan` in a separate unit after releasing/committing or with `Resource` already pre-locked in canonical order).
   - Acquire locks in canonical order: **`Provider` -> `Resource(s)` (if applicable) -> `DisruptionCase` (`case_id`, `tenant_id`) -> `Booking` (`booking_id`, `tenant_id`) -> `ClientCommitment` (`commitment_id`, `tenant_id`) -> `DisruptionParticipant`**.
   - Check `case.state in {"paused", "resolved", "closed"}` -> raise `409 DisruptionConflictError` (`"Cannot record negotiation response while disruption case is in state '{case.state}'."`).
   - **Commitment Type vs. Outcome Validation (`T-06`)**:
     - If `commitment.commitment_type == "eta_request"` and `outcome in {"accept", "decline"}`: raise `422 DisruptionValidationError("ETA request commitments only accept 'eta_report' outcomes.")`.
2. **Post-Cancellation Safety (`T-26`)**:
   - If `booking.status == BookingStatus.CANCELLED`:
     - **Never** silently restore or un-cancel the booking.
     - Mark the commitment `status = "cancelled"`, `agreed_value_json = {"post_cancellation_reply": True, "outcome": outcome}`, `updated_at = now_utc`.
     - Escalate the `DisruptionCase` (`state = "escalated"`, `escalation_reason = "post_cancellation_client_reply"`) if not already terminal, and emit `OutboxEvent("disruption.post_cancellation_reply_escalated", ...)`.
     - Return `NegotiationResponseResult(commitment=commitment, outcome="post_cancellation_escalated", re_evaluated_case_id=case.id)` (caller commits; no booking resurrection).
3. **Early Arrival / Booking Change Invalidation (`T-10`, `T-11`)**:
   - Check if `SmsArrivalSession` for `booking.id` has `arrived_at is not None` or `booking.status == BookingStatus.IN_PROGRESS`, OR if `commitment.status != "pending"` or `commitment.expires_at is not None and commitment.expires_at <= now_utc`:
     - Mark commitment `status = "expired" if expired else "superseded"`.
     - Reset any `"pending"` `DisruptionParticipant.consent_status` for that booking to `"not_requested"` and clear `proposed_start_time` / `proposed_end_time` if invalidated.
     - Raise `DisruptionConflictError` (or trigger `detect_or_update_disruption` re-evaluation when booking arrived early).
4. **Outcome `"accept"` (`T-28` Stale-Offer Guard & Preserved Supersession)**:
   - Verify `int(booking.version or 1) == int(commitment.booking_version)`.
   - If `commitment.plan_version is not None`, verify the case's latest active `DisruptionPlan` (`status in {"candidate", "selected", "approved"}`) has `plan_version == commitment.plan_version`.
   - **If either version mismatches (stale offer)**:
     - Mark `commitment.status = "superseded"`, `commitment.agreed_value_json = {"stale_rejected": True, "booking_version": booking.version}`, `commitment.updated_at = now_utc`.
     - Trigger `detect_or_update_disruption(...)` to re-evaluate live state.
     - Flush and **return `NegotiationResponseResult(commitment=commitment, outcome="stale_superseded", re_evaluated_case_id=case.id, detail="Negotiation offer is stale; schedule has changed and case was re-evaluated.")`** (do **not** raise an exception that would trigger `db.rollback()` in the router—the router calls `db.commit()` first so the `"superseded"` commitment and re-evaluated plan survive, then returns HTTP `409`).
   - **If versions match**:
     - Mark `commitment.status = "accepted"`, `commitment.agreed_value_json = commitment.proposed_value_json`, `commitment.source_channel = source_channel`, `commitment.source_message_id = source_message_id`, `commitment.updated_at = now_utc`.
     - Update `DisruptionParticipant`: `consent_status = "granted"`, `consent_recorded_at = now_utc`, `consent_evidence_ref = evidence_ref or f"commitment:{commitment.id}"`.
     - Refresh `DisruptionPlan` feasibility (clear `"MISSING_CLIENT_CONSENT"` if all steps now have `consent_status == "granted"`).
     - Emit `OutboxEvent("disruption.consent_granted", ...)`. If `policy.autonomy_level == "auto_reschedule_with_consent"` and target plan is now feasible, invoke `commit_disruption_plan(..., is_autonomous=True)` (safe because `Provider` and `Resource(s)` were already locked in canonical order before `DisruptionCase`/`Booking`).
     - Return `NegotiationResponseResult(commitment=commitment, outcome="accepted", re_evaluated_case_id=case.id)`.
5. **Outcome `"decline"` (`T-05`)**:
   - Mark `commitment.status = "declined"`, `commitment.agreed_value_json = {"declined": True}`, `commitment.updated_at = now_utc`.
   - Update `DisruptionParticipant`: `consent_status = "declined"`, `consent_recorded_at = now_utc`, `consent_evidence_ref = evidence_ref or f"commitment:{commitment.id}"`, `proposed_start_time = None`, `proposed_end_time = None`.
   - Protect the punctual client's slot: do not mutate `booking.start_time` / `booking.end_time`.
   - Trigger `detect_or_update_disruption(...)` for replanning; if no feasible alternative plan exists without moving the declined client, escalate `case.state = "escalated"`, `case.escalation_reason = "client_declined_pushback"`.
   - Return `NegotiationResponseResult(commitment=commitment, outcome="declined", re_evaluated_case_id=case.id)`.
6. **Outcome `"eta_report"` (`T-06`)**:
   - Require `eta_minutes is not None` or `reported_eta_at is not None` (else `422 DisruptionValidationError`).
   - Update the `eta_request` commitment `status = "accepted"` with `agreed_value_json = {"eta_minutes": eta_minutes, "reported_eta_at": ...}` **and** insert an `"eta_reported"` `ClientCommitment` ledger row (`status="accepted"`, `recorded_at=now_utc`, `agreed_value_json={...}`) so `eta_cooldown_minutes` (`T-04`) always sees fresh ETAs.
   - **Never** set `DisruptionParticipant.consent_status = "granted"` from an ETA report alone (`T-06`: ETA is informational only, not consent to move a confirmed appointment).
   - Emit `OutboxEvent("disruption.eta_reported", ...)`.
   - Return `NegotiationResponseResult(commitment=commitment, outcome="eta_recorded", re_evaluated_case_id=case.id)`.

### 3.4 Early-Arrival / Booking-Change Invalidation Helper (`T-10`, `T-11`)

Add `invalidate_pending_commitments_for_booking(db, *, tenant_id, booking_id, reason, now_utc)`:
- Locks pending `ClientCommitment` rows for `booking_id` (`status == "pending"`) and transitions them to `status = "superseded"` with `agreed_value_json = {"invalidation_reason": reason}`.
- Called from `negotiation_service.py` and wired into arrival/booking mutation hooks where appropriate so a client who arrives early (`T-10`) or whose booking changes (`T-11`) has all pending pushback offers invalidated.

### 3.5 `R-15` Conservative No-Show Staff Escalation (`T-25`)

- `BookingOperationsPolicy.allow_no_show_auto_cancel` defaults to `False`.
- Add `handle_no_show_threshold_breach(db, *, tenant_id, case_id, booking_id, now_utc)` in `negotiation_service.py`:
  - Reads `policy = get_effective_policy(...)`.
  - When `policy.allow_no_show_auto_cancel is False` (the default), **never** cancels the booking (`Booking.status` remains unchanged); instead escalates the `DisruptionCase` (`state = "escalated"`, `escalation_reason = "no_show_threshold_exceeded_staff_review"`) and emits `OutboxEvent("disruption.no_show_staff_escalation", ...)`.

---

## 4. Fix `R-17` Row-Lock Gap (`app/api/routers/public_arrival.py` & `app/services/sms/arrival_service.py`)

Currently:
- `arrival_service.py:_mark_customer_arrived_for_conversation` (line 679) uses `.with_for_update(of=[SmsArrivalSession, Booking])`.
- `arrival_service.py:resolve_arrival_token` (line 405) and `mark_customer_arrived` (line 639), called by `public_arrival.py:public_mark_arrived` (line 250), query `SmsArrivalSession` + `Booking` **without** `.with_for_update()`.

**Fix**:
1. Add `lock_for_update: bool = False` parameter to `resolve_arrival_token` and `mark_customer_arrived` in `app/services/sms/arrival_service.py`. When `lock_for_update=True`, apply `.with_for_update(of=[SmsArrivalSession, Booking])` on the `_scoped_query(db)` before `.first()` (matching `_mark_customer_arrived_for_conversation`).
2. In `app/api/routers/public_arrival.py:public_mark_arrived`:
   - Acquire `.with_for_update()` on `SmsArrivalSession` (and `Booking` via `mark_customer_arrived(db, token, lock_for_update=True)`), serializing concurrent web check-in (`POST /api/public/arrival/arrive`) and SMS tunnel check-in (`_mark_customer_arrived_for_conversation`).
   - On arrival (`mutation.changed` is True), call `invalidate_pending_commitments_for_booking(db, tenant_id=mutation.scoped.booking.tenant_id, booking_id=mutation.scoped.booking.id, reason="client_arrived", now_utc=mutation.scoped.session.arrived_at)` inside the same transaction before `db.commit()` (`T-10`).

---

## 5. Schemas & Admin REST Endpoints

### 5.1 `app/schemas/booking_operations.py`

Add:
- `NegotiationType = Literal["eta_request", "pushback_offer"]`
- `NegotiationResponseOutcome = Literal["accept", "decline", "eta_report"]`
- `ClientCommitmentResponse(BaseModel)` (`model_config = ConfigDict(from_attributes=True)`):
  - `id`, `tenant_id`, `provider_id`, `client_id`, `booking_id`, `disruption_case_id`, `commitment_type`, `proposed_value_json`, `agreed_value_json`, `status`, `booking_version`, `plan_version`, `source_channel`, `source_message_id`, `expires_at`, `recorded_at`, `updated_at`.
- `ClientCommitmentListResponse(BaseModel)`:
  - `items: List[ClientCommitmentResponse]`, `total: int = 0`.
- `DisruptionNegotiateRequest(BaseModel)`:
  - `booking_id: int = Field(..., ge=1)`
  - `negotiation_type: NegotiationType`
  - `proposed_start: Optional[datetime] = None`
  - `proposed_end: Optional[datetime] = None`
  - `plan_version: Optional[int] = Field(None, ge=1)`
  - `expires_at: Optional[datetime] = None`
- `CommitmentRespondRequest(BaseModel)`:
  - `outcome: NegotiationResponseOutcome`
  - `eta_minutes: Optional[int] = Field(None, ge=0, le=240)`
  - `reported_eta_at: Optional[datetime] = None`
  - `source_channel: Literal["sms", "admin", "arrival_web", "system"] = "admin"`
  - `source_message_id: Optional[int] = Field(None, ge=1)`
  - `evidence_ref: Optional[str] = Field(None, max_length=255)`

### 5.2 `app/api/routers/booking_operations.py`

Add 3 tenant-scoped, role-guarded (`require_role(["owner", "admin", "manager"])`) endpoints, each calling `_assert_user_tenant(current_user, tenant)` at entry:
1. `GET /api/admin/booking-operations/disruptions/{case_id}/commitments` -> `ClientCommitmentListResponse`
   - Calls `_assert_user_tenant(current_user, tenant)`, verifies `DisruptionCase` belongs to `tenant.id` (`404` if missing), returns commitments ordered by `recorded_at.desc(), id.desc()`.
2. `POST /api/admin/booking-operations/disruptions/{case_id}/negotiate` -> `ClientCommitmentResponse` (`201 Created`)
   - Calls `_assert_user_tenant(current_user, tenant)`, invokes `request_downstream_eta_or_pushback(..., operator_triggered=True, actor_user_id=current_user.id)`, commits, refreshes, and returns `ClientCommitmentResponse`. Maps `DisruptionError` via `_map_disruption_error`.
3. `POST /api/admin/booking-operations/disruptions/{case_id}/commitments/{commitment_id}/respond` -> `ClientCommitmentResponse` (`200 OK`, or `409 Conflict` when `outcome == "stale_superseded"`)
   - Calls `_assert_user_tenant(current_user, tenant)`, invokes `record_client_negotiation_response(...)`, commits (`db.commit(); db.refresh(result.commitment)`), and if `result.outcome == "stale_superseded"` returns `JSONResponse(status_code=409, content={"detail": result.detail, "outcome": result.outcome, "commitment": ClientCommitmentResponse.model_validate(result.commitment).model_dump(mode="json")})` so both the `"superseded"` ledger row and re-evaluated plan persist while still surfacing HTTP `409 Conflict`. Maps `DisruptionError` via `_map_disruption_error`.

---

## 6. Exact Phase 5 File Allowlist

| File | Action | Purpose |
| :--- | :--- | :--- |
| `alembic/versions/w8a9b0c1d228_add_negotiation_and_commitment_ledger.py` | Create | Additive migration off `v7f8a9b0c127` adding `client_commitments` |
| `app/models/disruption.py` | Modify | Add `ClientCommitment` ORM model and `DisruptionCase.commitments` relationship |
| `app/models/__init__.py` | Modify | Export `ClientCommitment` for `Base.metadata` parity |
| `app/services/booking/negotiation_service.py` | Create | Autonomous & operator negotiation, cooldowns, response handling, `R-15` escalation |
| `app/services/sms/communication_arbiter.py` | Modify | Add `"disruption_eta_request"` and `"disruption_pushback_offer"` to `AI_AUTOMATED_INTENTS` |
| `app/services/sms/arrival_service.py` | Modify | Add `lock_for_update` support to `resolve_arrival_token` & `mark_customer_arrived` |
| `app/api/routers/public_arrival.py` | Modify | Enforce `lock_for_update=True` in `public_mark_arrived` (`R-17`) & invalidate pending commitments on arrival (`T-10`) |
| `app/schemas/booking_operations.py` | Modify | Add negotiation & commitment Pydantic schemas |
| `app/api/routers/booking_operations.py` | Modify | Add `/commitments`, `/negotiate`, and `/commitments/{commitment_id}/respond` routes |
| `tests/test_negotiation_service.py` | Create | Tests for `T-04`, `T-05`, `T-06`, `T-10`, `T-11`, `T-25`, `T-26`, `T-28`, `R-04`, `R-15`, `R-17`, and REST endpoints |
| `docs/booking_upgrade/README.md` | Modify | Update living documentation for Phase 5 |
| `docs/booking_upgrade/PHASE5_IMPLEMENTATION_PLAN.md` | Create | This plan |

---

## 7. Backwards Compatibility, Rollback & Verification

- **Backwards Compatibility**:
  - Purely additive table (`client_commitments`), additive optional `lock_for_update: bool = False` parameter on `resolve_arrival_token` / `mark_customer_arrived`, and new endpoints under `/api/admin/booking-operations/disruptions/{case_id}/*`. Existing Phase 1–4 flows and endpoints remain untouched.
- **Rollback**:
  - Application rollback: revert Phase 5 commits; `client_commitments` table is unused by Phase 1–4 code.
  - Database rollback: `alembic downgrade v7f8a9b0c127` cleanly drops `client_commitments` and its indexes.
- **Verification Commands**:
  ```powershell
  .\.venv\Scripts\python.exe -m alembic heads
  .\.venv\Scripts\python.exe -m pytest tests/test_negotiation_service.py tests/test_disruption_engine.py tests/test_operations_policy.py tests/test_public_arrival.py -v
  .\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
  ```
