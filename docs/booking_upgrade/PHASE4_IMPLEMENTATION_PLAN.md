# Phase 4 Implementation Plan: Multi-Booking Disruption Engine & Operations Policy

## 1. Objective

Deliver a durable, policy-driven, multi-booking disruption engine and centralized operations policy layer on top of Phase 1–3 (`BookingCommandService`, `slot_allocation_service.py`, `itinerary_service.py`, and read-only `schedule_projection_service.py`), implementing:
1. **Additive Alembic migration** (`v7f8a9b0c127`) off `u6e7f8a9b026` + ORM models in `app/models/disruption.py` (imported in `app/models/__init__.py` for `alembic/env.py` `Base.metadata` parity).
2. **Central Operations Policy Service** (`app/services/booking/operations_policy_service.py`) persisting all owner-approved conservative stack defaults in `booking_operations_policies` with provider-override -> tenant-default -> stack-default resolution and monotonic `policy_version`.
3. **Multi-Booking Disruption Engine** (`app/services/booking/disruption_engine.py`) with:
   - `detect_or_update_disruption(...)` merging converging disruptions into one active case per `(tenant_id, provider_id, target_local_date)`.
   - Deterministic candidate generator & lexicographic scorer (`evaluate_and_rank_candidate_plans`) rejecting any hard-constraint violation.
   - Strictly read-only `preview_disruption_impact(...)` (zero DB writes, zero SMS).
   - Atomic, swap-safe multi-booking `commit_disruption_plan(...)` with deterministic sorted locks (`Provider -> Resource(s) -> Bookings`) and full rollback on collision.
   - `pause_disruption_case`, `resume_disruption_case` (re-evaluating live state on resume), `escalate_disruption_case`, and `close_disruption_case`.
4. **Admin REST API** (`app/api/routers/booking_operations.py`, registered in `app/main.py`) exposing policy management, disruption inspection, side-effect-free preview, and operator case actions.

---

## 2. Additive Alembic Migration (Off `u6e7f8a9b026`) & ORM Models

**Revision file:** `alembic/versions/v7f8a9b0c127_add_disruption_engine_and_operations_policy.py` (`down_revision = "u6e7f8a9b026"`).
**ORM file:** `app/models/disruption.py`, imported and exported in `app/models/__init__.py` so `alembic/env.py` (`target_metadata = Base.metadata`) creates identical tables on both incremental `alembic upgrade head` and empty-DB `Base.metadata.create_all()` bootstrap.

### 2.1 `booking_operations_policies`
- **Columns**:
  - `id`: `Integer`, PK, indexed.
  - `tenant_id`: `Integer`, `ForeignKey("tenants.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `provider_id`: `Integer`, `ForeignKey("providers.id", ondelete="CASCADE")`, `nullable=True`, `index=True`.
  - `policy_version`: `Integer`, `nullable=False`, `default=1`, `server_default=sa.text("1")`.
  - **Conservative Stack Defaults** (all with both ORM `default=` and SQL `server_default=`):
    - `autonomy_level`: `String(32)`, `nullable=False`, `default="observe"`, `server_default=sa.text("'observe'")`
    - `delay_intervention_threshold_minutes`: `Integer`, `nullable=False`, `default=15`, `server_default=sa.text("15")`
    - `delay_threshold_strict_gt`: `Boolean`, `nullable=False`, `default=True`, `server_default=sa.true()`
    - `max_auto_pushback_minutes`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `max_affected_bookings`: `Integer`, `nullable=False`, `default=3`, `server_default=sa.text("3")`
    - `planning_horizon_scope`: `String(32)`, `nullable=False`, `default="local_day"`, `server_default=sa.text("'local_day'")`
    - `require_explicit_client_consent`: `Boolean`, `nullable=False`, `default=True`, `server_default=sa.true()`
    - `allow_no_show_auto_cancel`: `Boolean`, `nullable=False`, `default=False`, `server_default=sa.false()`
    - `allow_shortened_service`: `Boolean`, `nullable=False`, `default=False`, `server_default=sa.false()`
    - `allow_provider_reassignment`: `Boolean`, `nullable=False`, `default=False`, `server_default=sa.false()`
    - `eta_cooldown_minutes`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `checkin_window_before_minutes`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `checkin_window_after_minutes`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `no_show_threshold_minutes`: `Integer`, `nullable=False`, `default=25`, `server_default=sa.text("25")`
    - `wait_initial_debounce_seconds`: `Integer`, `nullable=False`, `default=60`, `server_default=sa.text("60")`
    - `wait_followup_debounce_seconds`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `arrival_followup_minutes`: `Integer`, `nullable=False`, `default=2`, `server_default=sa.text("2")`
    - `service_end_warning_minutes`: `Integer`, `nullable=False`, `default=5`, `server_default=sa.text("5")`
    - `manual_takeover_minutes`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `scheduled_action_min_seconds`: `Integer`, `nullable=False`, `default=30`, `server_default=sa.text("30")`
    - `scheduled_action_max_days`: `Integer`, `nullable=False`, `default=7`, `server_default=sa.text("7")`
  - `updated_by_user_id`: `Integer`, `ForeignKey("users.id", ondelete="SET NULL")`, `nullable=True`.
  - `created_at`, `updated_at`: `DateTime(timezone=True)`, `nullable=False`.
- **PostgreSQL + SQLite `provider_id=NULL` Uniqueness & Bootstrap Parity**:
  - A plain `UniqueConstraint("tenant_id", "provider_id")` allows duplicate `(tenant_id, NULL)` rows in both SQLite and PostgreSQL.
  - Enforce uniqueness across both engines via two partial unique indexes, declared **in lockstep** in both migration `v7f8a9b0c127` and `BookingOperationsPolicy.__table_args__` in `app/models/disruption.py` (`Index(..., unique=True, sqlite_where=..., postgresql_where=...)`) so `alembic/env.py` `Base.metadata.create_all()` produces the exact same indexes as `alembic upgrade head`:
    1. `uq_booking_ops_policy_tenant_default` on `("tenant_id",)` with `unique=True`, `sqlite_where=sa.text("provider_id IS NULL")`, `postgresql_where=sa.text("provider_id IS NULL")`.
    2. `uq_booking_ops_policy_tenant_provider` on `("tenant_id", "provider_id")` with `unique=True`, `sqlite_where=sa.text("provider_id IS NOT NULL")`, `postgresql_where=sa.text("provider_id IS NOT NULL")`.

### 2.2 `disruption_cases`
- **Columns**:
  - `id`: `Integer`, PK, indexed.
  - `tenant_id`: `Integer`, `ForeignKey("tenants.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `provider_id`: `Integer`, `ForeignKey("providers.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `target_local_date`: `Date`, `nullable=False`, `index=True` (tenant-local calendar date from `resolve_tenant_local_date`).
  - `state`: `String(32)`, `nullable=False`, `default="open"`, `server_default=sa.text("'open'")`, `index=True`. Allowed states: `"open"`, `"proposed"`, `"awaiting_consent"`, `"executing"`, `"paused"`, `"escalated"`, `"resolved"`, `"closed"`.
  - `trigger_source`: `String(64)`, `nullable=False`.
  - `correlation_id`: `String(128)`, `nullable=True`, `index=True`.
  - `policy_version`: `Integer`, `nullable=False`, `default=1`, `server_default=sa.text("1")`.
  - `schedule_version_snapshot`: `String(128)`, `nullable=True` (deterministic SHA-256 prefix over sorted `(booking_id, version, start_time, end_time, status)` for the provider's day).
  - `escalation_reason`: `String(255)`, `nullable=True`.
  - `paused_at`: `DateTime(timezone=True)`, `nullable=True`.
  - `paused_by_user_id`: `Integer`, `ForeignKey("users.id", ondelete="SET NULL")`, `nullable=True`.
  - `next_evaluation_at`: `DateTime(timezone=True)`, `nullable=True`, `index=True`.
  - `resolved_at`: `DateTime(timezone=True)`, `nullable=True`.
  - `created_at`, `updated_at`: `DateTime(timezone=True)`, `nullable=False`.
- **Partial Unique Active Case Guard (PostgreSQL + SQLite & Bootstrap Parity)**:
  - `uq_disruption_cases_active_provider_day` on `("tenant_id", "provider_id", "target_local_date")` with `unique=True`, `sqlite_where=sa.text("state NOT IN ('resolved', 'closed')")`, `postgresql_where=sa.text("state NOT IN ('resolved', 'closed')")`, declared **in lockstep** in both migration `v7f8a9b0c127` and `DisruptionCase.__table_args__` in `app/models/disruption.py`.
  - Ensures at most one active disruption case exists per `(tenant_id, provider_id, target_local_date)` and forces concurrent/converging disruptions to merge into the active case.

### 2.3 `disruption_participants`
- **Columns**:
  - `id`: `Integer`, PK, indexed.
  - `case_id`: `Integer`, `ForeignKey("disruption_cases.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `booking_id`: `Integer`, `ForeignKey("bookings.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `booking_version_snapshot`: `Integer`, `nullable=False`.
  - `role`: `String(32)`, `nullable=False` (`"trigger"`, `"downstream"`, `"protected"`).
  - `original_start_time`: `DateTime(timezone=True)`, `nullable=False`.
  - `original_end_time`: `DateTime(timezone=True)`, `nullable=False`.
  - `projected_start_time`: `DateTime(timezone=True)`, `nullable=False`.
  - `projected_end_time`: `DateTime(timezone=True)`, `nullable=False`.
  - `predicted_wait_minutes`: `Integer`, `nullable=False`, `default=0`, `server_default=sa.text("0")`.
  - `proposed_start_time`: `DateTime(timezone=True)`, `nullable=True`.
  - `proposed_end_time`: `DateTime(timezone=True)`, `nullable=True`.
  - `consent_status`: `String(32)`, `nullable=False`, `default="not_requested"`, `server_default=sa.text("'not_requested'")` (`"not_requested"`, `"pending"`, `"granted"`, `"declined"`, `"not_required"`).
  - `consent_recorded_at`: `DateTime(timezone=True)`, `nullable=True`.
  - `consent_evidence_ref`: `String(255)`, `nullable=True`.
- **Constraint**: `UniqueConstraint("case_id", "booking_id", name="uq_disruption_participants_case_booking")`.

### 2.4 `disruption_plans`
- **Columns**:
  - `id`: `Integer`, PK, indexed.
  - `case_id`: `Integer`, `ForeignKey("disruption_cases.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `plan_version`: `Integer`, `nullable=False`.
  - `feasible`: `Boolean`, `nullable=False`, `default=False`, `server_default=sa.false()`.
  - `hard_constraint_violations_json`: `JSON`, `nullable=False`, `default=list`.
  - `score_tuple_json`: `JSON`, `nullable=False`, `default=list`.
  - `rationale`: `Text`, `nullable=False`, `default=""`.
  - `steps_json`: `JSON`, `nullable=False`, `default=list`.
  - `status`: `String(32)`, `nullable=False`, `default="candidate"`, `server_default=sa.text("'candidate'")` (`"candidate"`, `"selected"`, `"approved"`, `"executed"`, `"rejected"`, `"superseded"`, `"failed"`).
  - `created_at`: `DateTime(timezone=True)`, `nullable=False`.
- **Constraint**: `UniqueConstraint("case_id", "plan_version", name="uq_disruption_plans_case_version")`.

### 2.5 `downgrade()`
- Drop `disruption_plans`, `disruption_participants`, `disruption_cases` (including `uq_disruption_cases_active_provider_day`), and `booking_operations_policies` (including both partial unique indexes) in reverse dependency order.

---

## 3. Central Operations Policy Service (`app/services/booking/operations_policy_service.py`)

### 3.1 Contracts & Defaults
- `CONSERVATIVE_POLICY_DEFAULTS`: canonical dictionary of all 21 policy knobs matching the owner-approved defaults in `POLICY_DECISION_LOG.md`.
- `EffectiveOperationsPolicy` dataclass: holds `tenant_id`, `provider_id`, `policy_version`, `source` (`"provider_override"` | `"tenant_default"` | `"stack_default"`), and all 21 policy fields.
- `PolicyValidationError(Exception)` (HTTP 422) and `PolicyNotFoundError(Exception)` (HTTP 404).

### 3.2 `get_effective_policy(db: Session, *, tenant_id: int, provider_id: Optional[int] = None) -> EffectiveOperationsPolicy`
- Strictly read-only (zero DB writes on read).
- Resolution precedence:
  1. If `provider_id is not None`: query `BookingOperationsPolicy` for `(tenant_id, provider_id)`. If found, return with `source="provider_override"`.
  2. Query `BookingOperationsPolicy` for `(tenant_id, provider_id IS NULL)`. If found, return with `source="tenant_default"`.
  3. Return `CONSERVATIVE_POLICY_DEFAULTS` with `policy_version=0`, `source="stack_default"`.

### 3.3 `upsert_policy(db: Session, *, tenant_id: int, provider_id: Optional[int] = None, updates: Dict[str, Any], actor_user_id: Optional[int] = None) -> BookingOperationsPolicy`
- If `provider_id is not None`, verify `Provider` exists with `Provider.tenant_id == tenant_id` and `Provider.deleted_at.is_(None)` (raise `PolicyNotFoundError` otherwise).
- Validate all provided fields strictly against allowed enums/bounds:
  - `autonomy_level` in `{"observe", "propose", "auto_notify", "auto_reschedule_with_consent"}`
  - `planning_horizon_scope` in `{"local_day"}`
  - `delay_intervention_threshold_minutes` in `[1, 180]`
  - `max_auto_pushback_minutes` in `[0, 240]`
  - `max_affected_bookings` in `[1, 20]`
  - `eta_cooldown_minutes` in `[1, 240]`
  - `checkin_window_before_minutes`, `checkin_window_after_minutes` in `[0, 240]`
  - `no_show_threshold_minutes` in `[5, 240]`
  - `wait_initial_debounce_seconds`, `wait_followup_debounce_seconds` in `[0, 600]`
  - `arrival_followup_minutes`, `service_end_warning_minutes` in `[0, 60]`
  - `manual_takeover_minutes` in `[1, 480]`
  - `scheduled_action_min_seconds` in `[5, 3600]`
  - `scheduled_action_max_days` in `[1, 30]`
  - Reject unknown keys or non-finite/out-of-range values with `PolicyValidationError`.
- Lock existing row (`with_for_update()`) matching `(tenant_id, provider_id)` (or `provider_id IS NULL`):
  - If absent: create `BookingOperationsPolicy` seeded with `CONSERVATIVE_POLICY_DEFAULTS` + `updates`, `policy_version=1`, `updated_by_user_id=actor_user_id`.
  - If present: apply `updates`, increment `policy_version = (existing.policy_version or 1) + 1`, set `updated_by_user_id=actor_user_id`.
- Flush-only (`db.flush()`), allowing the caller/router to commit cleanly.

---

## 4. Multi-Booking Disruption Engine (`app/services/booking/disruption_engine.py`)

### 4.1 Domain Exceptions & Result Types
- `DisruptionError` (base), `DisruptionNotFoundError` (404), `DisruptionValidationError` (422), `DisruptionConflictError` (409), `DisruptionAuthorityError` (403).
- `CandidatePlanEvaluation` dataclass: `plan_key`, `feasible`, `hard_constraint_violations`, `score_tuple`, `rationale`, `steps` (list of `{booking_id, action, original_start, original_end, proposed_start, proposed_end, pushback_minutes, ignore_buffers}`).

### 4.2 `detect_or_update_disruption(...) -> Optional[DisruptionCase]`
- Inputs: `db`, `tenant_id`, `provider_id`, `target_local_date` (or `now_utc`), `trigger_source`, `correlation_id=None`, `now=None`.
- Steps:
  1. Load `effective_policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=provider_id)`.
  2. Call Phase 3's read-only `project_provider_schedule(db, provider_id=provider_id, target_date=target_local_date, now=now)`.
  3. Identify disrupted appointments where:
     - `overlaps_previous` or `overlaps_shift`, OR
     - `(appt.predicted_wait_minutes > effective_policy.delay_intervention_threshold_minutes)` if `delay_threshold_strict_gt` else `(appt.predicted_wait_minutes >= effective_policy.delay_intervention_threshold_minutes)`.
  4. Look up existing active `DisruptionCase` for `(tenant_id, provider_id, target_local_date)` where `state NOT IN ('resolved', 'closed')` (`with_for_update()`).
     - If no disrupted appointments exist and no active case exists: return `None` (no DB writes).
     - If no disrupted appointments exist and an active case exists (e.g., disruption cleared externally): transition case to `"resolved"`, `resolved_at = now_utc`, and return it.
     - If active case is `"paused"`: update `schedule_version_snapshot` / participant projections for visibility only, do **not** unpause or execute.
  5. Otherwise, create or update the single active `DisruptionCase` (catching `IntegrityError` on `uq_disruption_cases_active_provider_day` if raced and re-querying the winner), upsert `DisruptionParticipant` rows (preserving existing `consent_status` when `booking_version_snapshot` is unchanged; resetting to `"not_requested"` if booking mutated externally), and run `evaluate_and_rank_candidate_plans(...)` to persist the next `DisruptionPlan` (`plan_version += 1`, superseding prior `"candidate"`/`"selected"` plans).
  6. If affected count > `effective_policy.max_affected_bookings` or no feasible plan exists, set `state="escalated"` with `escalation_reason` (never silently degrade).

### 4.3 Deterministic Candidate Generator & Lexicographic Scorer (`evaluate_and_rank_candidate_plans`)
- **Pure evaluation** against `ScheduleProjection`, `BlockedTime`, `ProviderWorkDay`/`ProviderSpecialDay`, `Resource` capacity, and `EffectiveOperationsPolicy`.
- **Candidate generation**:
  - `observe_only`: zero schedule moves; records wait impact and notifies only if `autonomy_level != "observe"`.
  - `push_downstream_cascade`: shifts affected downstream bookings forward by the minimum integer minutes required to eliminate overlaps (bounded by `max_auto_pushback_minutes`), preserving `service.duration` (`allow_shortened_service=False`) and `provider_id` (`allow_provider_reassignment=False`). For `out_call` bookings, preserves inbound/onward travel; `ignore_buffers` is never enabled for `out_call`.
  - `push_with_in_call_buffer_trim` (only if `in_call` and needed to stay within `max_auto_pushback_minutes` / shift end): tests `ignore_buffers=True` on affected `in_call` bookings.
- **Hard-constraint checks** (any violation -> `feasible = False`, recorded in `hard_constraint_violations`):
  - `EXCEEDS_MAX_PUSHBACK`: any step `pushback_minutes > policy.max_auto_pushback_minutes`.
  - `EXCEEDS_MAX_AFFECTED_BOOKINGS`: moved/affected count `> policy.max_affected_bookings`.
  - `OUTSIDE_PROVIDER_SHIFT`: any moved appointment's operational window falls outside `shift_start..shift_end` or non-working day.
  - `BLOCKED_TIME_CONFLICT`: any moved appointment's operational window overlaps an active `BlockedTime`.
  - `SLOT_CAPACITY_CONFLICT`: any moved appointment collides with a non-moved booking's `BookingSlotAllocation` or `Resource` capacity.
  - `SHORTENED_SERVICE_FORBIDDEN`: duration reduced while `policy.allow_shortened_service is False`.
  - `PROVIDER_REASSIGNMENT_FORBIDDEN`: provider changed while `policy.allow_provider_reassignment is False`.
  - `MISSING_CLIENT_CONSENT`: `policy.require_explicit_client_consent is True` and any moved booking lacks `consent_status == "granted"` (for `"propose"` / preview, missing consent is surfaced so the operator sees consent is required before commit).
- **Lexicographic score tuple** (`score_tuple_json`, ascending = better):
  `[0 if feasible else 1, total_added_wait_minutes, num_moved_bookings, max_pushback_minutes, total_shift_minutes, candidate_kind_rank]`

### 4.4 Read-Only `preview_disruption_impact(...)`
- Strictly read-only (zero `db.add`, `db.delete`, `db.flush`, `db.commit`, `db.rollback`, zero SMS/outbox).
- Simulates `project_provider_schedule` (operating on detached `SimpleNamespace` / `ProjectedAppointment` copies when applying a hypothetical delay on `trigger_booking_id` or `simulated_delay_minutes`, never mutating attached SQLAlchemy `Booking` instances so dirty-tracking cannot flush simulated values) + `evaluate_and_rank_candidate_plans`, returning structured projection, affected bookings, ranked candidate plans, and constraint violations.

### 4.5 Atomic Multi-Booking `commit_disruption_plan(...)`
- Inputs: `db`, `tenant_id`, `case_id`, `expected_plan_version`, `plan_id=None`, `actor_user_id=None`, `is_autonomous=False`.
- **Pre-lock & Authority Checks**:
  1. Load `DisruptionCase` (`tenant_id == tenant_id`, `id == case_id`). Reject if `state in {"paused", "resolved", "closed"}`.
  2. Load target `DisruptionPlan` (`plan_version == expected_plan_version`). Reject with `DisruptionConflictError` (409) on version mismatch or if `plan.feasible is False`.
  3. Load `effective_policy`: if `is_autonomous` and `effective_policy.autonomy_level != "auto_reschedule_with_consent"`, raise `DisruptionAuthorityError` (403).
- **Deterministic Sorted Lock Acquisition**:
  1. Lock `Provider` (`Booking.provider_id`, ascending `id`, `FOR UPDATE`).
  2. Collect all required `resource_type` / `location_id` pairs across all moved bookings and issue a **single** `Resource.id.asc()` `FOR UPDATE` query (never a per-booking lock loop).
  3. Lock `DisruptionCase` (`FOR UPDATE`) and all involved `Booking` rows (`sorted` ascending `Booking.id`, `FOR UPDATE`).
- **Post-Lock Re-Verification**:
  - Re-load `effective_policy` after acquiring locks, verify `effective_policy.policy_version == case.policy_version` (raising `DisruptionConflictError`, 409, on mismatch), and re-check `is_autonomous` against the fresh policy (`autonomy_level == "auto_reschedule_with_consent"`).
  - Re-verify `case.state` not in `{"paused", "resolved", "closed"}` and `plan.plan_version == expected_plan_version`.
  - For every moved booking step:
    - Verify `booking.version == participant.booking_version_snapshot` (else raise `DisruptionConflictError`, 409).
    - Verify `booking.status not in TERMINAL_BOOKING_STATUSES`.
    - If `effective_policy.require_explicit_client_consent`: verify `participant.consent_status == "granted"` (else raise `DisruptionValidationError` / `DisruptionConflictError`).
    - Verify no `BlockedTime` overlaps `[proposed_start, proposed_end]`.
- **Swap-Safe Multi-Booking Slot & Resource Execution (Single Transaction)**:
  - Inside `with db.begin_nested():` (full rollback on any `IntegrityError`, `DisruptionConflictError`, or `BookingCommandError`):
    1. **Phase A (Release All)**: For every moved booking in sorted `booking_id` order, release `BookingResourceAllocation` (`resource_service.release_resources(db, booking=booking, commit=False)`) and `BookingSlotAllocation` (`slot_allocation_service.release_allocations_for_booking(db, booking.id)`), then `db.flush()`. This prevents transient self-collisions when swapping or cascading adjacent bookings (e.g., A: 10:00->10:30, B: 10:30->11:00).
    2. **Phase B (Reallocate & Update All)**: For every moved booking in sorted `booking_id` order:
       - Update `booking.start_time`, `booking.end_time`, `booking.ignore_buffers` (`False` for `out_call`), `booking.version += 1`.
       - For `in_call` bookings with `ignore_buffers=False`, explicitly resolve `buffer_before, buffer_after = resolve_effective_buffers(service_obj, mode_str)` and pass them to `slot_allocation_service.create_allocations_for_booking(...)` (for `ignore_buffers=True` on `in_call`, pass `buffer_before=0, buffer_after=0` and `operational_window_start`/`operational_window_end`).
       - Call `resource_service.allocate_resources(db, booking=booking, commit=False)`, translating any `HTTPException(status_code=409)` into `DisruptionConflictError`.
       - Reconcile `AppointmentWorkflowCase`, `SmsArrivalSession` (`_reconcile_reschedule_side_effects`), record `BookingEvent(UPDATED)`, and enqueue `OutboxEvent("booking.rescheduled")` via `create_outbox_event`.
       - `db.flush()`.
    3. **Phase C (Itinerary Recalculation)**: Call `recalculate_provider_itinerary` once per affected `(provider_id, target_local_date)`. Check `res.has_conflicts` (not only `SLOT_COLLISION`) so **any** post-move itinerary conflict raises `DisruptionConflictError` and rolls back the savepoint atomically without partial mutations.
    4. **Phase D (Finalize Case & Plan)**: Set `plan.status = "executed"`, `case.state = "resolved"`, `case.resolved_at = now_utc`, `case.next_evaluation_at = None`.

### 4.6 Lifecycle Controls
- `pause_disruption_case`: sets `state="paused"`, `paused_at=now_utc`, `paused_by_user_id=actor_user_id`, `next_evaluation_at=None`.
- `resume_disruption_case`: clears `paused_at` / `paused_by_user_id`, sets `state="open"`, and immediately calls `detect_or_update_disruption` to **re-evaluate live schedule state** rather than executing a stale pre-pause plan.
- `escalate_disruption_case`: sets `state="escalated"`, `escalation_reason=reason`.
- `close_disruption_case`: sets `state="closed"`, `resolved_at=now_utc`, `next_evaluation_at=None`.

---

## 5. Admin REST API (`app/api/routers/booking_operations.py`)

Register `booking_operations.router` in `app/main.py` (`app.include_router(booking_operations.router)`).
- **Router prefix**: `/api/admin/booking-operations`, **tags**: `["booking-operations"]`.
- **RBAC**: `require_role(["owner", "admin", "manager"])` + `get_current_tenant`.
- **Endpoints**:
  1. `GET /api/admin/booking-operations/policy`: optional `provider_id: Optional[int] = Query(None, ge=1)`. Explicitly validates `Provider.tenant_id == tenant.id` (and `Provider.deleted_at.is_(None)`) when `provider_id` is supplied, returning `404` for cross-tenant or nonexistent IDs. Returns `EffectiveOperationsPolicy` serialized with `source`, `policy_version`, and all 21 fields.
  2. `PUT /api/admin/booking-operations/policy`: body `OperationsPolicyUpdateRequest` (optional `provider_id` + validated policy fields). Calls `upsert_policy`, commits, returns updated `EffectiveOperationsPolicy`.
  3. `GET /api/admin/booking-operations/disruptions`: optional filters `state`, `provider_id`, `target_local_date`, `limit` (1..100), `offset` (>=0). Tenant-scoped list of `DisruptionCase` summaries.
  4. `POST /api/admin/booking-operations/disruptions/preview`: body `DisruptionPreviewRequest` (`provider_id`, `target_local_date`, optional `trigger_booking_id`, optional `simulated_delay_minutes`). Explicitly validates `Provider.tenant_id == tenant.id` (and `Booking.tenant_id == tenant.id` when `trigger_booking_id` is supplied), returning `404` for cross-tenant or nonexistent IDs. Strictly side-effect-free; returns `preview_disruption_impact` result. (Declared before `/{case_id}` routes.)
  5. `GET /api/admin/booking-operations/disruptions/{case_id}`: returns full `DisruptionCase` detail including `participants` and `plans`.
  6. `POST /api/admin/booking-operations/disruptions/{case_id}/actions`: body `DisruptionCaseActionRequest` (`action` in `{"approve", "reject", "replan", "pause", "resume", "escalate", "close"}`, optional `expected_plan_version`, optional `plan_id`, optional `reason`, optional `consent_updates`). Commits on success; maps domain errors to HTTP `403`/`404`/`409`/`422`.

---

## 6. Phase 4 File Allowlist

- `alembic/versions/v7f8a9b0c127_add_disruption_engine_and_operations_policy.py` (new migration off `u6e7f8a9b026`)
- `app/models/disruption.py` (new)
- `app/models/__init__.py` (import & export `BookingOperationsPolicy`, `DisruptionCase`, `DisruptionParticipant`, `DisruptionPlan`)
- `app/services/booking/operations_policy_service.py` (new)
- `app/services/booking/disruption_engine.py` (new)
- `app/schemas/booking_operations.py` (new)
- `app/api/routers/booking_operations.py` (new)
- `app/main.py` (register `booking_operations.router`)
- `app/services/booking/README.md`, `docs/booking_upgrade/README.md` (Rule 10 living docs updates)
- `tests/` (Phase 4 unit & integration tests: Alembic `u6e7f8a9b026 <-> v7f8a9b0c127` up/down parity, `provider_id=NULL` uniqueness, `uq_disruption_cases_active_provider_day` convergence, policy resolution & monotonic `policy_version`, hard-constraint rejection & lexicographic scoring, read-only preview, swap-safe atomic multi-booking commit + collision rollback, pause/resume live re-evaluation, and `/api/admin/booking-operations/*` RBAC/tenant isolation/contracts)

---

## 7. Backwards Compatibility & Rollback Plan

- **Backwards Compatibility**:
  - All 4 new tables are additive; zero existing tables or columns are modified.
  - Default `autonomy_level="observe"` ensures zero autonomous schedule mutations occur unless explicitly opted in and client consent is granted.
  - Existing `BookingCommandService` and `appointment_workflow_service.py` callers remain untouched in Phase 4.
- **Rollback Plan**:
  - Schema: `alembic downgrade u6e7f8a9b026` drops `disruption_plans`, `disruption_participants`, `disruption_cases`, and `booking_operations_policies` cleanly without touching any existing booking data.
  - Application: remove `booking_operations.router` from `app/main.py`; `disruption_engine.py` and `operations_policy_service.py` are self-contained.

---

## 8. Verification & Testing Commands

```powershell
# 1. Verify Alembic migration up/down parity
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 4 policy, disruption engine, and API tests
.\.venv\Scripts\python.exe -m pytest `
  tests/test_operations_policy_service.py `
  tests/test_disruption_engine.py `
  tests/test_booking_operations_api.py -v

# 3. Run regression check on Phase 1-3 booking services
.\.venv\Scripts\python.exe -m pytest `
  tests/test_booking_command_service.py `
  tests/test_schedule_projection_service.py `
  tests/test_itinerary_service.py -v

# 4. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/booking/README.md
```
