# Phase 3 Implementation Plan: Schedule & Itinerary Correctness (`R-05`, `R-06`, `R-10`, `R-14`, `R-16`)

## 1. Objective

Eliminate schedule, timezone, buffer-override, and worker-topology defects across the booking itinerary and operational projection layer by delivering:
1. **Additive Alembic migration** (`u6e7f8a9b026`) off `t5d6e7f8a925` adding `ignore_buffers`, `forecast_arrival_time`, `forecast_start_time`, and `forecast_end_time` to `bookings`.
2. **Complete tenant-local date resolution (`R-05`)** via `resolve_tenant_local_date(db, tenant_id, dt)` in `itinerary_service.py` and fixing all remaining UTC `.date()` callers in `itinerary_service.py`, `booking_command_service.py`, and `availability_service.py`.
3. **Savepoint-safe itinerary recalculation, `NO_SHOW` exclusion, and surfaced conflicts (`R-16`)**: replace hidden `db.rollback()` in `itinerary_service.py` with `with db.begin_nested():`, exclude `BookingStatus.NO_SHOW` alongside `BookingStatus.CANCELLED`, and surface `itinerary_conflicts` on `BookingMutationResult` in `BookingCommandService`.
4. **Persisted in-call buffer override & full `new_date` reconciliation (`R-06`)**: persist `booking.ignore_buffers` for `in_call` bookings, respect `(0, 0)` buffers in `itinerary_service.py`, route `apply_buffer_override=True` in `appointment_workflow_service.py` (`reschedule_booking_atomically`) cleanly through `BookingCommandService.reschedule_booking`, and always recalculate `new_local_date`.
5. **Minute-level forecast projection & read-only impact solver (`R-10`)**: create `app/services/booking/schedule_projection_service.py` (strictly read-only, zero DB writes, zero SMS) for exact minute-level projections and what-if impact simulation.
6. **Arrival alert polling deduplication & worker topology hygiene (`R-14`)**: add `WEB_ARRIVAL_ALERT_LOOP_ENABLED: bool = False` in `app/core/config.py`, gate `start_arrival_alert_worker_loop` in `app/main.py`, and add `generic-outbox-worker` (`python -m app.worker generic`) to `docker-compose.prod.yml`.

---

## 2. Additive Alembic Migration (Off `t5d6e7f8a925`)

**Revision file:** `alembic/versions/u6e7f8a9b026_add_booking_buffer_override_and_forecast_fields.py` (`down_revision = "t5d6e7f8a925"`).

### Schema Additions on `bookings` (`app/models/booking.py`)
- `ignore_buffers = Column(Boolean, nullable=False, default=False, server_default=sa.false())`
- `forecast_arrival_time = Column(DateTime(timezone=True), nullable=True)`
- `forecast_start_time = Column(DateTime(timezone=True), nullable=True)`
- `forecast_end_time = Column(DateTime(timezone=True), nullable=True)`

### `alembic/env.py` Bootstrap & PostgreSQL / SQLite Parity
- Update `app/models/booking.py` **in lockstep** with the migration so `alembic/env.py` empty-database bootstrap (`Base.metadata.create_all()` + 4 legacy revisions + `stamp(head)`) produces the exact same schema as incremental `alembic upgrade head` from `t5d6e7f8a925`.
- Use `op.add_column("bookings", sa.Column("ignore_buffers", sa.Boolean(), nullable=False, server_default=sa.false()))` so both SQLite `ALTER TABLE` and PostgreSQL `ALTER TABLE` succeed cleanly without table rewrites or `NOT NULL` backfill errors.
- `downgrade()` cleanly drops `forecast_end_time`, `forecast_start_time`, `forecast_arrival_time`, and `ignore_buffers` from `bookings` in reverse order.

---

## 3. Complete Tenant-Local Date Fix (`R-05`)

### Shared Helper in `app/services/booking/itinerary_service.py`
- Add `resolve_tenant_local_date(db: Session, tenant_id: int, dt: datetime) -> date`:
  - Loads `Tenant` by `id == tenant_id` (or `Tenant.timezone`), resolves `tz = resolve_tenant_timezone(tenant)` (which falls back safely to `timezone.utc` when `Tenant.timezone` is unset or invalid), and returns `normalize_to_utc(dt).astimezone(tz).date()`.

### Caller & Query Fixes
1. **`app/services/booking/booking_command_service.py`**:
   - Replace `_local_date(db, tenant_id, dt)` implementation with a direct call to `resolve_tenant_local_date(db, tenant_id, dt)` so `_recalculate_affected_itineraries` uses the single canonical helper.
2. **`app/services/booking/itinerary_service.py` (`get_provider_itinerary_conflicts`)**:
   - Resolve `tenant_tz` when `tenant_id is not None` (via `Tenant` + `resolve_tenant_timezone`), and when `tenant_id is None and provider_id is not None`, resolve `tenant_tz` via `_resolve_provider_timezone` (loading the `Provider` first) so provider-scoped queries without `tenant_id` still use the provider's tenant timezone.
   - For `date_from` / `date_to`:
     - If `isinstance(date_from, datetime)`: convert via `normalize_to_utc(date_from).astimezone(tenant_tz).date()` (or `resolve_tenant_local_date` when `tenant_id` is set) instead of raw `date_from.date()`.
     - Build `start_utc = datetime.combine(d_from, time.min, tzinfo=tenant_tz).astimezone(timezone.utc)` and `end_utc = datetime.combine(d_to, time.max, tzinfo=tenant_tz).astimezone(timezone.utc)` instead of `.replace(tzinfo=timezone.utc)` at UTC midnight.
   - For each flagged booking `b`: compute `b_date = resolve_tenant_local_date(db, b.tenant_id, b.start_time).isoformat()` instead of `normalize_to_utc(b.start_time).date().isoformat()`.
3. **`app/services/booking/availability_service.py` (line 313)**:
   - Fix `if isinstance(date, datetime): target_local_date = normalize_to_utc(date).astimezone(tenant_tz).date()` (currently uses `date.date()` before applying `tenant_tz`).

---

## 4. Savepoint-Safe Recalculation, `NO_SHOW` Exclusion & Surfaced Conflicts (`R-16`)

### Remove Hidden `db.rollback()` in `app/services/booking/itinerary_service.py`
- Currently, the out-call branch (lines 381–402) catches `IntegrityError` and calls `db.rollback()`, which silently destroys the caller's outer transaction (booking insert/update, outbox events, workflow state), while the in-call branch (lines 525–528) has no savepoint or `IntegrityError` guard at all.
- **Fix**: Wrap `_synchronize_booking_slot_allocations(db, booking, operational_window_start, operational_window_end)` in **both** the out-call and in-call branches inside `with db.begin_nested():`:
  ```python
  try:
      with db.begin_nested():
          count = _synchronize_booking_slot_allocations(
              db, booking, operational_window_start, operational_window_end
          )
      total_allocations_synced += count
  except IntegrityError as exc:
      if not is_slot_allocation_conflict(exc):
          raise
      booking.has_itinerary_conflict = True
      booking.itinerary_conflict = "Itinerary conflict: slot allocation unique constraint collision"
      conflicts.append(
          ItineraryConflict(
              booking_id=booking.id,
              provider_id=provider.id,
              target_date=d_date_str,
              conflict_type="SLOT_COLLISION",
              reason=booking.itinerary_conflict,
              required_start=operational_window_start,
              available_start=None,
          )
      )
  ```
- **Invariant**: `itinerary_service.py` must **never** call `db.rollback()`. Any non-collision `IntegrityError` re-raises after the savepoint rolls back.

### Exclude `BookingStatus.NO_SHOW` Alongside `BookingStatus.CANCELLED`
- **`recalculate_provider_itinerary`**:
  - SQL filter: `Booking.status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW])`.
  - In-session filter: exclude `(BookingStatus.CANCELLED, "CANCELLED", "cancelled", BookingStatus.NO_SHOW, "NO_SHOW", "no_show")`.
- **`get_provider_itinerary_conflicts`**:
  - SQL filter: `Booking.status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW])`.

### Surface `itinerary_conflicts` on `BookingMutationResult` in `BookingCommandService`
- Define in `app/services/booking/booking_command_service.py`:
  ```python
  @dataclass
  class BookingMutationResult:
      booking: Booking
      itinerary_conflicts: List[ItineraryConflict] = field(default_factory=list)

      @property
      def has_itinerary_conflicts(self) -> bool:
          return bool(self.itinerary_conflicts)
  ```
- Update `_recalculate_affected_itineraries(...) -> List[ItineraryConflict]` to collect and return all `res.conflicts` from every `recalculate_provider_itinerary` call.
- Add `return_result: bool = False` on `create_booking`, `transition_status`, `reschedule_booking`, and `update_booking_details`:
  - When `return_result=True`, return `BookingMutationResult(booking=booking, itinerary_conflicts=conflicts)`.
  - When `return_result=False` (default), return `booking` directly so all 9 existing callers and Phase 1/2 tests remain 100% backwards-compatible without breaking attribute access.
  - Callers that inspect or surface conflicts (e.g., `appointment_workflow_service.py`, `bookings.py` if extended) pass `return_result=True`.

---

## 5. Persisted In-Call Buffer Override & Full `new_date` Reconciliation (`R-06`)

### `app/services/booking/itinerary_service.py`
- In the in-call branch of `recalculate_provider_itinerary`:
  - Check `if getattr(booking, "ignore_buffers", False): pre_buf, post_buf = 0, 0`
  - Else: `pre_buf, post_buf = resolve_effective_buffers(booking.service, "in_call")`
- Out-call bookings always preserve travel and out-call buffers regardless of `ignore_buffers`.

### `app/services/booking/booking_command_service.py`
- In `create_booking` (line 473): compute `is_outcall = service_mode == ServiceMode.OUT_CALL.value` and persist `ignore_buffers = bool(ignore_buffers) and not is_outcall` onto `Booking(...)` (gating both buffer zeroing and `operational_window_start`/`operational_window_end` overrides on `not is_outcall`).
- In `reschedule_booking` (lines 801–817):
  - Determine `is_outcall = getattr(booking, "service_mode", ServiceMode.IN_CALL.value) == ServiceMode.OUT_CALL.value`.
  - Persist `booking.ignore_buffers = bool(ignore_buffers) and not is_outcall` (so enabling an override persists it for subsequent itinerary recalculations, and a later standard reschedule with `ignore_buffers=False` resets `booking.ignore_buffers = False`).
  - Gate **both** `buf_before, buf_after = 0, 0` AND `operational_window_start`/`operational_window_end` overrides on `booking.ignore_buffers` (`bool(ignore_buffers) and not is_outcall`).
- In `update_booking_details`: if `service_mode` transitions to `out_call`, force `booking.ignore_buffers = False`; when reallocating buffers for an existing `in_call` booking, respect `getattr(booking, "ignore_buffers", False)`.
- **Known Follow-Up**: `slot_allocation_service.py:344-381` (`audit_and_repair_slot_allocations`) should also select `b.ignore_buffers` in a follow-up pass so repair sweeps preserve persisted in-call buffer overrides.

### `app/services/booking/appointment_workflow_service.py` (`reschedule_booking_atomically`, lines 4041–4104)
- Remove both the duplicated `else:` branch (lines 4048–4104) that bypassed `BookingCommandService` and skipped `recalculate_provider_itinerary` on `new_local_date`, AND the redundant `recalculate_provider_itinerary` calls after `BookingCommandService.reschedule_booking` (lines 4041–4047) since `BookingCommandService` already calls `_recalculate_affected_itineraries`.
- Route **both** `apply_buffer_override=False` and `apply_buffer_override=True` through:
  ```python
  mutation_result = BookingCommandService.reschedule_booking(
      db,
      tenant_id=tenant_id,
      booking_id=booking_id,
      new_start=new_start_utc,
      new_end=new_end_utc,
      scoped_provider_id=provider_id,
      preserve_confirmed_or_pending=False,
      target_status=BookingStatus.CONFIRMED,
      check_blocked_time=True,
      ignore_buffers=apply_buffer_override,
      actor_user_id=actor_user_id,
      source=f"workflow_{actor_type}",
      return_result=True,
  )
  booking = mutation_result.booking
  ```
- Because `BookingCommandService.reschedule_booking` persists `booking.ignore_buffers = apply_buffer_override` and calls `_recalculate_affected_itineraries` for both `new_start_utc` and `orig_start`, `new_local_date` and `orig_local_date` are always reconciled without re-expanding obsolete buffers on buffer-overridden `in_call` bookings.

---

## 6. Minute-Level Forecast Projection & Read-Only Impact Solver (`R-10`)

Create `app/services/booking/schedule_projection_service.py` with **strict read-only guarantees** (no `db.add`, `db.delete`, `db.flush`, `db.commit`, `db.rollback`, and zero SMS/outbox side effects). Extract a shared `resolve_provider_base_location(provider: Provider) -> str` helper in `itinerary_service.py` and reuse it in `schedule_projection_service.py` instead of duplicating origin resolution.

### Contracts & Functions
1. **Dataclasses**:
   - `ProjectedAppointment`: `booking_id: Optional[int]`, `client_start: datetime`, `client_end: datetime`, `service_mode: str`, `ignore_buffers: bool`, `pre_buffer_minutes: int`, `post_buffer_minutes: int`, `inbound_travel_minutes: float`, `onward_travel_minutes: float`, `forecast_arrival: datetime`, `forecast_start: datetime`, `forecast_end: datetime`, `predicted_wait_minutes: int`, `overlaps_previous: bool`, `overlaps_shift: bool`.
   - `ScheduleProjection`: `provider_id: int`, `target_date: str`, `is_working_day: bool`, `shift_start: Optional[datetime]`, `shift_end: Optional[datetime]`, `appointments: List[ProjectedAppointment]`, `forecast_overlaps: List[Dict[str, Any]]`, `total_predicted_wait_minutes: int`.
   - `BookingImpactSimulation`: `feasible: bool`, `candidate_projection: ProjectedAppointment`, `impacted_bookings: List[ProjectedAppointment]`, `forecast_overlaps: List[Dict[str, Any]]`, `total_added_wait_minutes: int`.
2. **`project_provider_schedule(db, *, provider_id, target_date, now=None, travel_calc=None) -> ScheduleProjection`**:
   - Resolves `tenant_tz` and `resolve_provider_shift(db, provider, d_date, tenant_tz=tenant_tz)`.
   - Queries active bookings (`status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW])`) on the tenant-local day.
   - Evaluates exact minute-level timelines (respecting `booking.ignore_buffers` for `in_call`, `resolve_effective_buffers` otherwise, and `travel_calc.calculate_operational_travel_sync` for `out_call`, plus `actual_start_time`/`actual_arrival_time` or `now` overrun propagation when an active earlier appointment runs past scheduled end).
   - Computes `forecast_start`, `forecast_end`, `predicted_wait_minutes`, and `forecast_overlaps` at 1-minute resolution, completely decoupled from 15-minute `BookingSlotAllocation` buckets.
3. **`simulate_booking_impact(db, *, tenant_id, provider_id, service_id, candidate_start, candidate_end, service_mode="in_call", destination=None, ignore_buffers=False, travel_calc=None) -> BookingImpactSimulation`**:
   - Runs a purely in-memory what-if projection inserting the candidate appointment into the day's timeline and comparing baseline vs. candidate `ScheduleProjection` to report newly introduced `forecast_overlaps` and `total_added_wait_minutes` without mutating any DB state.

---

## 7. Arrival Alert Polling Deduplication & Worker Topology Hygiene (`R-14`)

- **`app/core/config.py`**:
  - Add `WEB_ARRIVAL_ALERT_LOOP_ENABLED: bool = Field(False, description="Enable the background arrival alert chime loop inside web processes. Keep False in multi-worker production where sms-worker owns arrival alerts.")`.
- **`app/main.py`** (`app_lifespan`, lines 229–240):
  - Gate `start_arrival_alert_worker_loop(...)` behind `if settings.WEB_ARRIVAL_ALERT_LOOP_ENABLED:`.
  - Prevents 4 Uvicorn web workers from duplicating `sms-worker`'s arrival alert polling loop by default.
- **`docker-compose.prod.yml`**:
  - Add `generic-outbox-worker` service (additive, preserving `web`, `sms-worker`, `arrival-stream-worker`, `sms-usage-worker`, `curator-worker`, `postgres`, `redis`) with full build/env parity with `sms-worker`:
    - `build: {context: ., dockerfile: Dockerfile}`
    - `command: ["python", "-m", "app.worker", "generic"]`
    - `restart: unless-stopped`, `stop_grace_period: 30s`
    - `env_file: [{path: .env, required: false}]`
    - `environment`: `PYTHONUNBUFFERED=1`, `APP_ENV=production`, `DATABASE_URL`, `ASYNC_DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `OTEL_EXPORTER_OTLP_ENDPOINT`
    - `networks: [fastapi_bookings_internal]`
    - `depends_on: postgres (service_healthy), redis (service_healthy)`

---

## 8. Phase 3 File Allowlist

- `alembic/versions/u6e7f8a9b026_add_booking_buffer_override_and_forecast_fields.py` (new migration off `t5d6e7f8a925`)
- `app/models/booking.py`
- `app/services/booking/itinerary_service.py`
- `app/services/booking/booking_command_service.py`
- `app/services/booking/appointment_workflow_service.py`
- `app/services/booking/availability_service.py`
- `app/services/booking/schedule_projection_service.py` (new)
- `app/core/config.py`
- `app/main.py`
- `docker-compose.prod.yml`
- `app/services/booking/README.md`, `docs/booking_upgrade/README.md` (Rule 10 living docs updates)
- `tests/` (Phase 3 unit & integration tests: Alembic up/down parity, tenant-local date resolution, savepoint-safe `IntegrityError` handling without `db.rollback()`, `NO_SHOW` exclusion, `BookingMutationResult.itinerary_conflicts`, persisted `ignore_buffers` + `new_local_date` recalculation, read-only `schedule_projection_service`, `WEB_ARRIVAL_ALERT_LOOP_ENABLED` gating, and `docker-compose.prod.yml` `generic-outbox-worker` validation)

---

## 9. Backwards Compatibility & Rollback Plan

- **Backwards Compatibility**:
  - `Booking.ignore_buffers` defaults to `False` (`server_default=sa.false()`) and `forecast_*` columns are nullable, so all existing booking rows and queries remain valid.
  - `BookingCommandService` methods default to `return_result=False` (returning `Booking`), preserving all 9 existing callers while supporting `return_result=True` -> `BookingMutationResult`.
  - `WEB_ARRIVAL_ALERT_LOOP_ENABLED` defaults to `False`; single-process local dev deployments that want the web process to run arrival alerts can set `WEB_ARRIVAL_ALERT_LOOP_ENABLED=true`.
- **Rollback Plan**:
  - Schema: strictly additive `ADD COLUMN` migration; `alembic downgrade t5d6e7f8a925` drops only the 4 new `bookings` columns without data loss.
  - Application: revert `WEB_ARRIVAL_ALERT_LOOP_ENABLED` or `schedule_projection_service.py` independently; `generic-outbox-worker` can be stopped without affecting `web` or `sms-worker`.

---

## 10. Verification & Testing Commands

```powershell
# 1. Verify Alembic migration up/down parity
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 3 itinerary, workflow, availability, and command service suites
.\.venv\Scripts\python.exe -m pytest `
  tests/test_itinerary_service.py `
  tests/test_booking_command_service.py `
  tests/test_appointment_workflow.py `
  tests/test_availability_service.py `
  tests/test_schedule_projection_service.py `
  tests/test_bookings.py -v

# 3. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/booking/README.md
```
