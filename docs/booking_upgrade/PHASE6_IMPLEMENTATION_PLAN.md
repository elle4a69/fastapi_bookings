# Phase 6 Implementation Plan: Arrival, Service Lifecycle, Retrospective Corrections & Durable Scheduled Actions

## 1. Objective & Scope

Deliver Phase 6 of the FastAPI Bookings Upgrade (**`R-07`**, **`R-13`**, **`R-14`**, Spec §§5.3, 8.2–8.4, 8.6) on top of Phases 1–5 (`BookingCommandService`, `arrival_service.py`, `outbox_worker.py`, `operations_policy_service.py`, `disruption_engine.py`, `negotiation_service.py`), implementing:

1. **Additive Alembic Migration (`x9b0c1d2e329`) off `w8a9b0c1d228`** + `BookingLifecycleCorrection` (`booking_lifecycle_corrections`) and `OperatorScheduledAction` (`operator_scheduled_actions`) ORM models in `app/models/disruption.py` (exported in `app/models/__init__.py`).
2. **Lifecycle Correction Service (`app/services/booking/lifecycle_correction_service.py`)**:
   - `record_lifecycle_correction(...)`: Records or corrects `actual_arrival_time`, `actual_start_time`, and `actual_end_time` with explicit `effective_at` vs `recorded_at`, `(tenant_id, idempotency_key)` deduplication, chronological validation (`actual_arrival_time <= actual_start_time <= actual_end_time`, returning `422` on conflict), `booking.version` increment, active-only `SmsArrivalSession` timer updates (never replaying historical alerts and never auto-reopening `COMPLETED`/`CANCELLED`/`NO_SHOW` bookings — `T-15`, `T-16`), and atomic `BookingEvent` + `OutboxEvent` emission.
3. **Arrival Service Room-End & Readiness Fix (`app/services/sms/arrival_service.py`, `R-07`)**:
   - Update `_effective_room_end(db, session, booking)` to return `booking.actual_end_time` directly when recorded, otherwise prefer `booking.actual_start_time` over `session.room_details_sent_at`, keeping `room_details_sent_at` only as a legacy fallback when `actual_start_time` is `None` (`T-12`, `T-13`, `T-14`, `T-56`).
   - Suppress stale pending wait messages and follow-up/end-warning alarms when `actual_start_time` / `actual_end_time` / readiness is established.
4. **Durable Scheduled Action Service (`app/services/booking/scheduled_action_service.py`, `R-13`, `R-14`)**:
   - `create_scheduled_action(...)`: Validates `due_at - now` against `policy.scheduled_action_min_seconds` (`30s`) .. `policy.scheduled_action_max_days` (`7d`), validates restricted typed `preconditions_json` (zero arbitrary scripts), and enforces explicit authority (`policy.allow_no_show_auto_cancel` or explicit staff `owner`/`admin`/`manager` authorization) for `cancel_booking` (`T-23`).
   - `list_scheduled_actions(...)` and `cancel_scheduled_action(...)`.
   - `process_due_scheduled_actions(db, *, now=..., worker_id=...)`: Claims due rows via atomic lease (`lease_token`, `lease_owner`, `lease_expires_at` — preventing stale workers from mutating state — `T-37`), re-evaluates preconditions against live DB state at execution time, transitions to `skipped` with explicit `skip_or_error_reason` if invalidated (`T-23`), or executes deterministically via `BookingCommandService` / `disruption_engine` / `negotiation_service`.
   - Wire `process_due_scheduled_actions` as a throttled subtick in `app/services/sms/outbox_worker.py`.
5. **Admin REST Endpoints & Schemas (`app/schemas/booking_operations.py`, `app/api/routers/booking_operations.py`)**:
   - `POST /api/admin/booking-operations/bookings/{booking_id}/lifecycle-corrections`
   - `GET /api/admin/booking-operations/scheduled-actions`
   - `POST /api/admin/booking-operations/scheduled-actions`
   - `DELETE /api/admin/booking-operations/scheduled-actions/{action_id}`

---

## 2. Additive Alembic Migration (Off `w8a9b0c1d228`) & ORM Models

**Revision file:** `alembic/versions/x9b0c1d2e329_add_lifecycle_corrections_and_scheduled_actions.py` (`down_revision = "w8a9b0c1d228"`).  
**ORM file:** `app/models/disruption.py`, imported and exported in `app/models/__init__.py` so `alembic/env.py` (`target_metadata = Base.metadata`) produces identical schema on both `alembic upgrade head` and empty-DB `Base.metadata.create_all()`.

### 2.1 `booking_lifecycle_corrections` (`BookingLifecycleCorrection`)

- **Columns**:
  - `id`: `Integer`, PK, `index=True`.
  - `tenant_id`: `Integer`, `ForeignKey("tenants.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `booking_id`: `Integer`, `ForeignKey("bookings.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `field_name`: `String(32)`, `nullable=False`, `index=True`. Allowed values: `"actual_arrival_time"`, `"actual_start_time"`, `"actual_end_time"`.
  - `previous_value`: `DateTime(timezone=True)`, `nullable=True`.
  - `corrected_value`: `DateTime(timezone=True)`, `nullable=False`.
  - `effective_at`: `DateTime(timezone=True)`, `nullable=False`.
  - `recorded_at`: `DateTime(timezone=True)`, `nullable=False`, `default=lambda: datetime.now(timezone.utc)`, `server_default=func.now()`.
  - `actor_user_id`: `Integer`, `ForeignKey("users.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `reason`: `Text`, `nullable=False`.
  - `idempotency_key`: `String(128)`, `nullable=False`.
- **Constraints & Indexes**:
  - `UniqueConstraint("tenant_id", "idempotency_key", name="uq_lifecycle_correction_tenant_idempotency")`.
  - `Index("ix_booking_lifecycle_corrections_booking_recorded", "booking_id", "recorded_at")`.

### 2.2 `operator_scheduled_actions` (`OperatorScheduledAction`)

- **Columns**:
  - `id`: `Integer`, PK, `index=True`.
  - `tenant_id`: `Integer`, `ForeignKey("tenants.id", ondelete="CASCADE")`, `nullable=False`, `index=True`.
  - `provider_id`: `Integer`, `ForeignKey("providers.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `booking_id`: `Integer`, `ForeignKey("bookings.id", ondelete="CASCADE")`, `nullable=True`, `index=True`.
  - `disruption_case_id`: `Integer`, `ForeignKey("disruption_cases.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `action_type`: `String(32)`, `nullable=False`, `index=True`. Allowed values: `"send_eta_request"`, `"send_booking_message"`, `"reevaluate_disruption"`, `"remind_operator"`, `"cancel_booking"`, `"reschedule_booking"`.
  - `due_at`: `DateTime(timezone=True)`, `nullable=False`, `index=True`.
  - `expires_at`: `DateTime(timezone=True)`, `nullable=True`, `index=True`.
  - `preconditions_json`: `JSON`, `nullable=False`, `default=dict`.
  - `payload_json`: `JSON`, `nullable=False`, `default=dict`.
  - `status`: `String(32)`, `nullable=False`, `default="pending"`, `server_default=text("'pending'")`, `index=True`. Allowed values: `"pending"`, `"processing"`, `"executed"`, `"skipped"`, `"cancelled"`, `"failed"`.
  - `expected_booking_version`: `Integer`, `nullable=True`.
  - `lease_owner`: `String(128)`, `nullable=True`.
  - `lease_token`: `String(64)`, `nullable=True`.
  - `lease_expires_at`: `DateTime(timezone=True)`, `nullable=True`.
  - `idempotency_key`: `String(128)`, `nullable=False`.
  - `skip_or_error_reason`: `Text`, `nullable=True`.
  - `created_by_user_id`: `Integer`, `ForeignKey("users.id", ondelete="SET NULL")`, `nullable=True`, `index=True`.
  - `created_at`: `DateTime(timezone=True)`, `nullable=False`, `default=lambda: datetime.now(timezone.utc)`, `server_default=func.now()`.
  - `executed_at`: `DateTime(timezone=True)`, `nullable=True`.
- **Constraints & Indexes**:
  - `UniqueConstraint("tenant_id", "idempotency_key", name="uq_scheduled_action_tenant_idempotency")`.
  - `Index("ix_operator_scheduled_actions_due_claim", "status", "due_at", "lease_expires_at")`.

### 2.3 `downgrade()`

- Explicitly drop all composite and single-column `op.f("ix_*")` indexes on `operator_scheduled_actions` and `booking_lifecycle_corrections`, then drop `operator_scheduled_actions` and `booking_lifecycle_corrections`.

---

## 3. Lifecycle Correction Service (`app/services/booking/lifecycle_correction_service.py`)

### 3.1 Constants & Exceptions

- Reuse `DisruptionError` hierarchy from `app/services/booking/disruption_engine.py`:
  - `DisruptionNotFoundError` -> HTTP `404`
  - `DisruptionConflictError` -> HTTP `409`
  - `DisruptionValidationError` -> HTTP `422`
- `ALLOWED_LIFECYCLE_CORRECTION_FIELDS = frozenset({"actual_arrival_time", "actual_start_time", "actual_end_time"})`

### 3.2 `record_lifecycle_correction(...)`

Signature:
```python
def record_lifecycle_correction(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    field_name: Literal["actual_arrival_time", "actual_start_time", "actual_end_time"],
    corrected_value: datetime,
    reason: str,
    idempotency_key: str,
    effective_at: Optional[datetime] = None,
    actor_user_id: Optional[int] = None,
    expected_version: Optional[int] = None,
    now: Optional[datetime] = None,
) -> BookingLifecycleCorrection
```

Execution contract (single atomic transaction, flush-only; caller commits):

1. **Input & Idempotency Pre-Check**:
   - Validate `field_name in ALLOWED_LIFECYCLE_CORRECTION_FIELDS`, non-empty `reason.strip()`, non-empty `idempotency_key.strip()`, and normalize `corrected_value` (and optional `effective_at`, defaulting to `corrected_value_utc`) to UTC (`DisruptionValidationError` `422` on invalid inputs).
   - Query `BookingLifecycleCorrection` by `(tenant_id, idempotency_key)`. If found:
     - If `existing.booking_id != booking_id` or `existing.field_name != field_name`: raise `DisruptionConflictError` (`409`).
     - Otherwise return `existing` idempotently without re-mutating `Booking` or emitting duplicate events.
2. **Canonical Deterministic Lock Order (`Provider -> Booking`)**:
   - Unlocked lookup of `Booking.provider_id` (`404 DisruptionNotFoundError` if missing or wrong `tenant_id`).
   - Lock `Provider` (`ORDER BY Provider.id ASC`, `with_for_update()`), then lock `Booking` (`with_for_update()`).
   - If `expected_version is not None and booking.version != expected_version`: raise `DisruptionConflictError` (`409`).
3. **Chronological Validation (`422` Fail-Closed)**:
   - Construct candidate triple `(cand_arrival, cand_start, cand_end)` from existing `booking.actual_*` values with `field_name` replaced by `corrected_value_utc`.
   - Enforce:
     - If `cand_arrival` and `cand_start`: `cand_arrival <= cand_start`.
     - If `cand_start` and `cand_end`: `cand_start <= cand_end`.
     - If `cand_arrival` and `cand_end`: `cand_arrival <= cand_end`.
   - On any violation, raise `DisruptionValidationError` (`422`) rather than corrupting state.
4. **Mutation & Version Bump (Zero Auto-Reopen)**:
   - Capture `previous_value = getattr(booking, field_name)`.
   - Set `setattr(booking, field_name, corrected_value_utc)` and `booking.version = (booking.version or 1) + 1`.
   - **Never** mutate `booking.status` or auto-reopen `COMPLETED`, `CANCELLED`, or `NO_SHOW` bookings (`T-15`, `T-16`).
5. **Active-Only `SmsArrivalSession` Timer Reconciliation**:
   - Only when `booking.status not in TERMINAL_BOOKING_STATUSES`:
     - Lock open `SmsArrivalSession` rows for `booking.id` (`status NOT IN ('closed', 'expired')`, `closed_at IS NULL`) with `.with_for_update()`.
     - When `field_name == "actual_arrival_time"`:
       - If `sess.arrived_at is None`, do not synthesize arrival check-in alerts; if already arrived, update `sess.arrived_at = corrected_value_utc` without re-arming historical `next_alert_at` or `deferred_loud_alert_at`.
     - When `field_name == "actual_start_time"`:
       - Suppress stale pending wait messages and deferred AI replies: `sess.deferred_wait_msg_due_at = None`, `sess.deferred_ai_reply_due_at = None`, `sess.deferred_loud_alert_at = None`, `sess.followup_alert_at = None`, `sess.followup_alert_active = False`.
       - If `booking.actual_end_time is None` and `sess.booking_end_alarm_acked_at is None`:
         - Compute `duration_min = _booking_duration_minutes(db, booking)` and `guard_until = max(_as_utc(booking.end_time), corrected_value_utc + timedelta(minutes=duration_min))`.
         - Update `sess.voice_guard_until = guard_until`.
         - Compute `alarm_at = guard_until - timedelta(minutes=BOOKING_END_WARNING_MINUTES)`.
         - Only set `sess.booking_end_alarm_at = alarm_at` if `alarm_at > now_utc`; if `alarm_at <= now_utc`, clear `sess.booking_end_alarm_at = None` and `sess.booking_end_alarm_active = False` so historical alerts are **never** replayed (`T-15`, `T-16`).
     - When `field_name == "actual_end_time"`:
       - Clear all pending arrival/wait/end-warning timers: `sess.deferred_wait_msg_due_at = None`, `sess.deferred_loud_alert_at = None`, `sess.followup_alert_at = None`, `sess.followup_alert_active = False`, `sess.booking_end_alarm_at = None`, `sess.booking_end_alarm_active = False`, `sess.next_alert_at = None`.
   - When `booking.status in TERMINAL_BOOKING_STATUSES`: leave `SmsArrivalSession` closed/untouched (`T-15`, `T-16`).
6. **Audit, Savepoint Idempotency & Outbox Emission**:
   - Wrap the `BookingLifecycleCorrection` insert + `db.flush()` in `with db.begin_nested():` + `except IntegrityError:` that re-queries `(tenant_id, idempotency_key)` so concurrent duplicate requests return idempotently (or raise `409 DisruptionConflictError` on `booking_id`/`field_name` mismatch).
   - Insert `BookingEvent(booking_id=booking.id, type=BookingEventType.UPDATED, data=json.dumps({...}))`.
   - Emit `OutboxEvent` via `create_outbox_event(db, event_type="booking.lifecycle_corrected", payload={...}, tenant_id=tenant_id)` (without `idempotency_key`, matching `app/services/outbox_service.py:13`).
   - `db.flush()` and return the `BookingLifecycleCorrection` row.

---

## 4. Arrival Service Room-End & Readiness Fix (`app/services/sms/arrival_service.py`, `R-07`)

### 4.1 `_effective_room_end(db, session, booking) -> datetime`

Update `app/services/sms/arrival_service.py:554-560`:
```python
def _effective_room_end(db: Session, session: SmsArrivalSession, booking: Booking) -> datetime:
    if booking.actual_end_time is not None:
        return _as_utc(booking.actual_end_time)
    duration_min = _booking_duration_minutes(db, booking)
    booking_end = _as_utc(booking.end_time)
    if booking.actual_start_time is not None:
        actual_end = _as_utc(booking.actual_start_time) + timedelta(minutes=duration_min)
        return max(booking_end, actual_end)
    if session.room_details_sent_at is not None:
        sent_end = _as_utc(session.room_details_sent_at) + timedelta(minutes=duration_min)
        return max(booking_end, sent_end)
    return booking_end
```
- When `booking.actual_end_time` is recorded, `_effective_room_end` returns it directly (immediately ending any active in-room occupancy in `find_in_room_arrival_session`).
- When `booking.actual_start_time` is recorded, it takes precedence over `session.room_details_sent_at`, so room completion estimates reflect actual service start rather than message dispatch time (`T-12`, `T-13`, `T-14`, `T-56`).
- `session.room_details_sent_at` remains only as a legacy fallback when `booking.actual_start_time` is `None`.

### 4.2 Waiting & Readiness Suppression in `process_arrival_lifecycle_tick`

- **Step 2 (`deferred_wait_msg_due_at`)**:
  - Guard dispatch with `and booking.actual_start_time is None and booking.actual_end_time is None` alongside `sess.provider_manual_reply_at is None and sess.acknowledged_at is None and sess.room_details_sent_at is None`, so if service has already started or ended, the stale wait message is cleared without sending.
- **Step 5 (`followup_alert_at`)**:
  - Guard with `and booking.actual_end_time is None` (if `booking.actual_end_time is not None`, clear `sess.followup_alert_at = None` and `sess.followup_alert_active = False`).
- **Step 6 (`booking_end_alarm_at`)**:
  - If `booking.actual_end_time is not None and _as_utc(booking.actual_end_time) <= current_time`, clear `sess.booking_end_alarm_at = None` and `sess.booking_end_alarm_active = False` instead of firing an end warning.
- **`process_repeated_arrival_alerts`**:
  - Guard repeat alert dispatch with `booking.actual_start_time is None and booking.actual_end_time is None` so bookings that have already started or ended never emit stale arrival repeat alerts.

---

## 5. Durable Scheduled Action Service (`app/services/booking/scheduled_action_service.py`, `R-13`, `R-14`)

### 5.1 Allowed Action Types & Restricted Typed Preconditions

- `ALLOWED_SCHEDULED_ACTION_TYPES = frozenset({"send_eta_request", "send_booking_message", "reevaluate_disruption", "remind_operator", "cancel_booking", "reschedule_booking"})`
- `TERMINAL_SCHEDULED_ACTION_STATUSES = frozenset({"executed", "skipped", "cancelled", "failed"})`
- Restricted typed `PreconditionsSchema` (`extra="forbid"` — zero arbitrary scripts):
  - `require_not_arrived: bool = False`
  - `require_no_fresh_eta: bool = False`
  - `require_no_active_negotiation: bool = False`
  - `require_booking_status_in: Optional[List[str]] = None` (validated against `BookingStatus` values)
  - `require_booking_version_match: bool = False`

### 5.2 `create_scheduled_action(...)`

Signature:
```python
def create_scheduled_action(
    db: Session,
    *,
    tenant_id: int,
    action_type: str,
    due_at: datetime,
    idempotency_key: str,
    provider_id: Optional[int] = None,
    booking_id: Optional[int] = None,
    disruption_case_id: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    preconditions: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    expected_booking_version: Optional[int] = None,
    created_by_user_id: Optional[int] = None,
    actor_role: Optional[str] = None,
    now: Optional[datetime] = None,
) -> OperatorScheduledAction
```

Validation & persistence contract (flush-only):
1. **Idempotency Deduplication**: If `(tenant_id, idempotency_key)` already exists, return it (raising `409 DisruptionConflictError` if `action_type` differs).
2. **Action Type & Scope Validation**:
   - Validate `action_type in ALLOWED_SCHEDULED_ACTION_TYPES` (`422` otherwise).
   - Verify `booking_id` (if provided) belongs to `tenant_id` (`404` if missing) and derive `provider_id` if omitted; verify `provider_id` / `disruption_case_id` belong to `tenant_id` (`404` if missing).
3. **Policy Window Enforcement (`scheduled_action_min_seconds` .. `scheduled_action_max_days`)**:
   - Resolve `policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=resolved_provider_id)`.
   - Compute `lead_seconds = (due_at_utc - now_utc).total_seconds()`.
   - Require `policy.scheduled_action_min_seconds <= lead_seconds <= policy.scheduled_action_max_days * 86400` (`422 DisruptionValidationError` if out of bounds).
   - If `expires_at` is provided, require `expires_at_utc > due_at_utc` (`422`).
4. **Restricted Preconditions Validation**:
   - Validate `preconditions or {}` via `ScheduledActionPreconditions` (`extra="forbid"`, `422` on unknown keys or invalid types/statuses).
   - If `require_booking_version_match` is True, require `booking_id is not None` and `expected_booking_version is not None` (defaulting to current `booking.version` if omitted when `booking_id` is set).
5. **Explicit Authority Gate for `cancel_booking` (`T-23`)**:
   - If `action_type == "cancel_booking"`:
     - Require `policy.allow_no_show_auto_cancel is True` OR explicit staff authorization (`actor_role in {"owner", "admin", "manager"}` with `created_by_user_id is not None`).
     - Otherwise fail closed with `DisruptionAuthorityError` (`403`).
6. **Persist (Savepoint Idempotency)**: Wrap the `OperatorScheduledAction(status="pending", ...)` insert + `db.flush()` in `with db.begin_nested():` + `except IntegrityError:` that re-queries `(tenant_id, idempotency_key)` so concurrent duplicate requests return idempotently (or raise `409 DisruptionConflictError` if `action_type` differs).

### 5.3 `list_scheduled_actions(...)` & `cancel_scheduled_action(...)`

- `list_scheduled_actions(db, *, tenant_id, status=None, booking_id=None, disruption_case_id=None, limit=100, offset=0)`: tenant-scoped query ordered by `due_at.asc(), id.asc()`.
- `cancel_scheduled_action(db, *, tenant_id, action_id, actor_user_id=None)`: locks row (`with_for_update()`), verifies `tenant_id` (`404` if missing), rejects terminal/processing states (`409 DisruptionConflictError` if `status != "pending"`), sets `status = "cancelled"`, `skip_or_error_reason = "cancelled_by_operator"`, `db.flush()`.

### 5.4 `process_due_scheduled_actions(...)` & Atomic Lease Claim (`T-23`, `T-37`)

Signature:
```python
def process_due_scheduled_actions(
    db: Session,
    *,
    now: Optional[datetime] = None,
    worker_id: Optional[str] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
    batch_size: int = 50,
    lease_seconds: int = 60,
) -> Dict[str, int]
```

Execution contract:
1. **Atomic Lease Claim**:
   - Query candidate IDs where:
     - `(status == "pending" and due_at <= now_utc)` OR `(status == "processing" and lease_expires_at is not None and lease_expires_at <= now_utc)`
     - Optional `tenant_id` filter and `exclude_sandbox` filter (join `Tenant` when `exclude_sandbox=True`).
   - Order by `due_at.asc(), id.asc()`, limit `batch_size`.
   - For each candidate `action_id`:
     - Generate `lease_token = str(uuid.uuid4())` and `lease_expires_at = now_utc + timedelta(seconds=lease_seconds)`.
     - Perform atomic conditional `UPDATE operator_scheduled_actions SET status='processing', lease_owner=:worker_id, lease_token=:lease_token, lease_expires_at=:lease_expires_at WHERE id=:id AND ((status='pending' AND due_at <= :now) OR (status='processing' AND lease_expires_at <= :now))`.
     - If `rowcount != 1`, another worker won the race — skip cleanly.
     - `db.commit()` the lease claim before execution so locks are not held across external/long operations.
2. **Expiry, Canonical Lock Order & Live Precondition Re-Evaluation (`T-23`)**:
   - Verify lease ownership (`action.lease_token == lease_token` and `action.status == "processing"`).
   - If `action.expires_at is not None and _as_utc(action.expires_at) <= now_utc`: mark `skipped` (`skip_or_error_reason="action_expired"`).
   - Perform an unlocked lookup of `Booking` (if `booking_id` is set) to obtain `provider_id`, `service_id`, and `location_id`.
   - Acquire locks in canonical order **`Provider -> Resource -> DisruptionCase -> Booking -> OperatorScheduledAction`**:
     1. Lock `Provider` (if `provider_id` resolved) via `_lock_providers(...)`.
     2. When `booking_id` is set, call `resource_service.lock_resources_for_service(db, tenant_id=action.tenant_id, service_id=initial.service_id, location_id=initial.location_id)` *between* `Provider` and `Booking` so `BookingCommandService` never locks `Resource` after `Booking`.
     3. Lock `DisruptionCase` (if `disruption_case_id` is set) with `with_for_update()`.
     4. Lock `Booking` (if `booking_id` is set) with `with_for_update()`.
   - Evaluate `preconditions_json` against live DB state:
     - `require_booking_version_match`: `booking.version == action.expected_booking_version` (else `skip_or_error_reason="booking_version_mismatch"`).
     - `require_booking_status_in`: `booking.status.value in allowed_statuses` (else `skip_or_error_reason="booking_status_mismatch"`).
     - `require_not_arrived`: `booking.actual_arrival_time is None` and no open `SmsArrivalSession` with `arrived_at is not None` (else `skip_or_error_reason="client_already_arrived"`).
     - `require_no_fresh_eta`: no `ClientCommitment` with `commitment_type == "eta_reported"` and `status == "accepted"` within `policy.eta_cooldown_minutes` (else `skip_or_error_reason="fresh_eta_present"`).
     - `require_no_active_negotiation`: no `ClientCommitment` with `status == "pending"` and `(expires_at is None or expires_at > now_utc)` (else `skip_or_error_reason="active_negotiation_present"`).
   - If any precondition fails: transition `status = "skipped"`, `executed_at = now_utc`, clear lease fields, `db.commit()`, increment `stats["skipped"]`.
3. **Deterministic Action Execution & Stale-Worker Lease Fence (`T-37`)**:
   - Dispatch by `action.action_type`:
     - `reevaluate_disruption`: call `detect_or_update_disruption(db, tenant_id=action.tenant_id, provider_id=..., target_local_date=..., trigger_source="scheduled_action", now=now_utc)`.
     - `send_eta_request`: call `request_downstream_eta_or_pushback(db, tenant_id=action.tenant_id, case_id=action.disruption_case_id, booking_id=action.booking_id, negotiation_type="eta_request", operator_triggered=bool(action.created_by_user_id), actor_user_id=action.created_by_user_id, now=now_utc)`.
     - `send_booking_message`: resolve active SMS account/conversation and enqueue via `enqueue_outbound_message_transactional(..., client_request_id=f"sched-action:{action.id}", commit_metering=False)` (without `commit` or `raise_on_error`, matching `app/services/sms/outbound_service.py:340`).
     - `remind_operator`: emit `OutboxEvent` (`"operations.operator_reminder"`) inside the transaction and stage an SSE payload; defer `arrival_event_broker.publish_tenant_event(...)` until **after** the stale-worker fence (`T-37`) and `db.commit()` succeed.
     - `cancel_booking`: re-verify `policy.allow_no_show_auto_cancel` OR query `User` for `action.created_by_user_id` and verify `User.role in {"owner", "admin", "manager"}` (failing closed with `DisruptionAuthorityError` if the user is missing or their staff role was revoked), then call `BookingCommandService.transition_status(db, tenant_id=action.tenant_id, booking_id=action.booking_id, target_status=BookingStatus.CANCELLED, expected_version=action.expected_booking_version, reason=..., actor_user_id=action.created_by_user_id, source="scheduled_action")`.
     - `reschedule_booking`: call `BookingCommandService.reschedule_booking(...)` using `payload_json["new_start"]` / `payload_json["new_end"]` and `expected_version=action.expected_booking_version`.
   - **Stale-Worker Fence (`T-37`)**: Before committing side effects, re-check `OperatorScheduledAction.id == action.id` with `lease_token == lease_token` and `status == "processing"` (`.with_for_update()`). If lease was stolen/expired, `db.rollback()` immediately without mutating state or broadcasting SSE!
   - On success: set `status = "executed"`, `executed_at = now_utc`, clear `lease_owner`/`lease_token`/`lease_expires_at`, `db.commit()`, and then emit any staged post-commit SSE broadcasts (`remind_operator`).
   - On exception: `db.rollback()`, re-fetch under `lease_token == lease_token`, set `status = "failed"`, `skip_or_error_reason = f"{type(exc).__name__}: {str(exc)[:500]}"`, `executed_at = now_utc`, clear lease fields, `db.commit()`.

### 5.5 Subtick Wiring in `app/services/sms/outbox_worker.py`

In `process_pending_sms_outbound_jobs(..., run_subticks=True)`:
- Add `_SCHEDULED_ACTION_POLL_INTERVAL_SECONDS = 15` and `_last_scheduled_action_check_at: datetime | None = None`.
- Add a throttled `try/except` subtick (matching `process_appointment_workflow_tick`) calling `process_due_scheduled_actions(db, now=sa_now, worker_id=_WORKER_LEASE_OWNER, tenant_id=tenant_id, exclude_sandbox=effective_exclude_sandbox)`.

---

## 6. Schemas & Admin REST Endpoints

### 6.1 `app/schemas/booking_operations.py`

Add:
- `LifecycleCorrectionField = Literal["actual_arrival_time", "actual_start_time", "actual_end_time"]`
- `ScheduledActionType = Literal["send_eta_request", "send_booking_message", "reevaluate_disruption", "remind_operator", "cancel_booking", "reschedule_booking"]`
- `ScheduledActionStatus = Literal["pending", "processing", "executed", "skipped", "cancelled", "failed"]`
- `LifecycleCorrectionCreateRequest(BaseModel)` (`extra="forbid"`):
  - `field_name: LifecycleCorrectionField`
  - `corrected_value: datetime`
  - `effective_at: Optional[datetime] = None`
  - `reason: str = Field(..., min_length=1, max_length=1000)`
  - `idempotency_key: str = Field(..., min_length=1, max_length=128)`
  - `expected_version: Optional[int] = Field(None, ge=1)`
- `LifecycleCorrectionResponse(BaseModel)` (`from_attributes=True`):
  - `id`, `tenant_id`, `booking_id`, `field_name`, `previous_value`, `corrected_value`, `effective_at`, `recorded_at`, `actor_user_id`, `reason`, `idempotency_key`.
- `ScheduledActionPreconditions(BaseModel)` (`extra="forbid"`):
  - `require_not_arrived: bool = False`
  - `require_no_fresh_eta: bool = False`
  - `require_no_active_negotiation: bool = False`
  - `require_booking_status_in: Optional[List[str]] = None`
  - `require_booking_version_match: bool = False`
- `ScheduledActionCreateRequest(BaseModel)` (`extra="forbid"`):
  - `action_type: ScheduledActionType`
  - `due_at: datetime`
  - `expires_at: Optional[datetime] = None`
  - `provider_id: Optional[int] = Field(None, ge=1)`
  - `booking_id: Optional[int] = Field(None, ge=1)`
  - `disruption_case_id: Optional[int] = Field(None, ge=1)`
  - `preconditions: ScheduledActionPreconditions = Field(default_factory=ScheduledActionPreconditions)`
  - `payload: Dict[str, Any] = Field(default_factory=dict)`
  - `expected_booking_version: Optional[int] = Field(None, ge=1)`
  - `idempotency_key: str = Field(..., min_length=1, max_length=128)`
- `ScheduledActionResponse(BaseModel)` (`from_attributes=True`):
  - `id`, `tenant_id`, `provider_id`, `booking_id`, `disruption_case_id`, `action_type`, `due_at`, `expires_at`, `preconditions_json`, `payload_json`, `status`, `expected_booking_version`, `idempotency_key`, `skip_or_error_reason`, `created_by_user_id`, `created_at`, `executed_at`.
- `ScheduledActionListResponse(BaseModel)`:
  - `items: List[ScheduledActionResponse]`, `total: int = 0`.

### 6.2 `app/api/routers/booking_operations.py`

Add 4 tenant-scoped, role-guarded (`require_role(["owner", "admin", "manager"])`) endpoints, each calling `_assert_user_tenant(current_user, tenant)` at entry and mapping `DisruptionError` via `_map_disruption_error`:
1. `POST /api/admin/booking-operations/bookings/{booking_id}/lifecycle-corrections` -> `LifecycleCorrectionResponse` (`201 Created`).
2. `GET /api/admin/booking-operations/scheduled-actions` -> `ScheduledActionListResponse` (optional query filters: `status`, `booking_id`, `disruption_case_id`, `limit`, `offset`).
3. `POST /api/admin/booking-operations/scheduled-actions` -> `ScheduledActionResponse` (`201 Created`), passing `actor_role=current_user.role` and `created_by_user_id=current_user.id`.
4. `DELETE /api/admin/booking-operations/scheduled-actions/{action_id}` -> `ScheduledActionResponse` (`200 OK`).

---

## 7. Exact Phase 6 File Allowlist

| File | Action | Purpose |
| :--- | :--- | :--- |
| `alembic/versions/x9b0c1d2e329_add_lifecycle_corrections_and_scheduled_actions.py` | Create | Additive migration off `w8a9b0c1d228` adding `booking_lifecycle_corrections` and `operator_scheduled_actions` |
| `app/models/disruption.py` | Modify | Add `BookingLifecycleCorrection` and `OperatorScheduledAction` ORM models |
| `app/models/__init__.py` | Modify | Export `BookingLifecycleCorrection` and `OperatorScheduledAction` |
| `app/services/booking/lifecycle_correction_service.py` | Create | `record_lifecycle_correction` with chronological validation, active-only timer sync, idempotency, and outbox events |
| `app/services/sms/arrival_service.py` | Modify | Update `_effective_room_end` (`R-07`) and suppress stale wait/end-warning alerts when service started/ended |
| `app/services/booking/scheduled_action_service.py` | Create | `create_scheduled_action`, `list_scheduled_actions`, `cancel_scheduled_action`, `process_due_scheduled_actions` (`R-13`, `R-14`) |
| `app/services/sms/outbox_worker.py` | Modify | Wire `process_due_scheduled_actions` subtick |
| `app/schemas/booking_operations.py` | Modify | Add lifecycle correction and scheduled action Pydantic schemas |
| `app/api/routers/booking_operations.py` | Modify | Add lifecycle-corrections and scheduled-actions endpoints |
| `tests/test_lifecycle_corrections_and_scheduled_actions.py` | Create | Tests for `R-07`, `R-13`, `R-14`, `T-12`–`T-16`, `T-23`, `T-37`, `T-56`, and REST endpoints |
| `docs/booking_upgrade/README.md` | Modify | Update living documentation for Phase 6 |
| `docs/booking_upgrade/PHASE6_IMPLEMENTATION_PLAN.md` | Create | This plan |

---

## 8. Backwards Compatibility, Rollback & Verification

- **Backwards Compatibility**:
  - Purely additive tables (`booking_lifecycle_corrections`, `operator_scheduled_actions`), backwards-compatible `_effective_room_end` fallback to `room_details_sent_at` when `actual_start_time` is `None`, and new routes under `/api/admin/booking-operations/*`. Existing Phase 1–5 flows remain untouched.
- **Rollback**:
  - Application rollback: revert Phase 6 commits; new tables are unused by Phase 1–5 code.
  - Database rollback: `alembic downgrade w8a9b0c1d228` cleanly drops `operator_scheduled_actions` and `booking_lifecycle_corrections` and their indexes.
- **Verification Commands**:
  ```powershell
  .\.venv\Scripts\python.exe -m alembic heads
  .\.venv\Scripts\python.exe -m pytest tests/test_lifecycle_corrections_and_scheduled_actions.py tests/test_public_arrival.py tests/test_negotiation_service.py tests/test_disruption_engine.py -v
  .\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
  ```
