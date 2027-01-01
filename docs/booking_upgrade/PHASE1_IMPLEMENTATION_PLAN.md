# Phase 1 Implementation Plan: Canonical Booking Lifecycle & Mutation Contract

## 1. Objective

Eliminate concurrency races, state-machine bypasses, orphaned slot/resource allocations, and missing outbox/workflow reconciliation across all 9 booking writers by introducing:
1. An **additive Alembic migration** off `r3b4c5d6e723` adding lifecycle timestamps and monotonic optimistic-concurrency `version` columns.
2. A **canonical `BookingCommandService`** (`app/services/booking/booking_command_service.py`) enforcing deterministic lock ordering, `Resource` row locking, `is_valid_transition`, optimistic concurrency (`409 Conflict`), and atomic side-effect reconciliation.
3. **Incremental migration** of all 9 booking writers to delegate mutations to `BookingCommandService`.

## 2. Additive Alembic Migration (Off `r3b4c5d6e723`)

### Schema Additions
- **`bookings` table (`app/models/booking.py`)**:
  - `version`: `Integer`, `nullable=False`, `default=1`, `server_default=text("1")` (monotonic counter incremented on every state/time/provider/resource mutation; `default=1` ensures in-memory ORM defaults match DB `server_default=text("1")` prior to flush).
  - `actual_arrival_time`: `DateTime(timezone=True)`, `nullable=True`
  - `actual_start_time`: `DateTime(timezone=True)`, `nullable=True`
  - `actual_end_time`: `DateTime(timezone=True)`, `nullable=True`
  - `cancelled_at`: `DateTime(timezone=True)`, `nullable=True`
  - `completed_at`: `DateTime(timezone=True)`, `nullable=True`
  - `no_show_at`: `DateTime(timezone=True)`, `nullable=True`
- **`providers` table (`app/models/provider.py`)** (initial schema only in Phase 1):
  - `schedule_version`: `Integer`, `nullable=False`, `default=1`, `server_default=text("1")` (initial schema column added in Phase 1; bumping `schedule_version` on working-hour / `BlockedTime` mutations is deferred to the schedule-writer phase).

### `alembic/env.py` & PostgreSQL / SQLite Parity
- Update `app/models/booking.py` and `app/models/provider.py` **in lockstep** with the new Alembic revision (`down_revision = "r3b4c5d6e723"`).
- Because `alembic/env.py:67-85` bootstraps empty databases via `Base.metadata.create_all()` + 4 legacy revisions (`j1k2m3n4p5q6`, `i5f6a7b8c905`, `j6a7b8c9d006`, `k7b8c9d0e107`) + `stamp(head)`, keeping ORM models and migration columns identical guarantees parity between:
  - Fresh SQLite/PostgreSQL DBs (`create_all` bootstrap), and
  - Existing DBs upgrading incrementally (`alembic upgrade head` from `r3b4c5d6e723`).
- Use `op.add_column` with `server_default=sa.text("1")` for `version` and `schedule_version` so both SQLite `ALTER TABLE` and PostgreSQL `ALTER TABLE` succeed without table rewrites or `NOT NULL` backfill failures.

## 3. Canonical `BookingCommandService` (`app/services/booking/booking_command_service.py`)

> **Transaction Ownership (Flush-Only Contract)**: `BookingCommandService` is strictly **flush-only** (`db.flush()`). Callers (routers and composite services such as `checkout.py`, `conversational_booking_service.py`, and `appointment_workflow_service.py`) own `db.commit()`, rollback handling, and post-commit side effects (`arrival_event_broker` SSE, Google Calendar background sync, and post-commit notifications) so multi-entity transactions remain atomic.

### Command Surface
- `create_booking(db, *, tenant_id, actor, command: CreateBookingCommand, scoped_provider_id: Optional[int] = None) -> BookingMutationResult`
- `reschedule_booking(db, *, tenant_id, booking_id, actor, command: RescheduleBookingCommand, scoped_provider_id: Optional[int] = None) -> BookingMutationResult`
- `transition_status(db, *, tenant_id, booking_id, target_status, actor, expected_version=None, reason=None, scoped_provider_id: Optional[int] = None, ...) -> BookingMutationResult`
- `update_booking_details(db, *, tenant_id, booking_id, actor, command: UpdateBookingCommand, scoped_provider_id: Optional[int] = None) -> BookingMutationResult`

Optional `scoped_provider_id: Optional[int] = None` enforces `provider`-role isolation inside the service when a provider-scoped user mutates a booking.

### Deterministic Lock Ordering & Concurrency Rules
1. **Unlocked Read -> Lock Order (`Provider -> Resource(s) -> Booking`) -> Post-Lock Re-Verify**:
   - Perform an initial unlocked read of `Booking` (to discover `provider_id` and `service_id`), or read `SmsBookingProposal` first in the conversational SMS flow (yielding the lock DAG `SmsBookingProposal -> Provider -> Resource(s) -> Booking`).
   - Collect all affected `provider_id`s (e.g., old + new provider on reassignment), sort ascending, and lock `Provider` rows with `.with_for_update()`.
   - Resolve required `Resource` rows in a separate query `db.query(Resource).filter(...).order_by(Resource.id.asc()).with_for_update().all()` **before** calling `find_available_resources(...)` (avoiding PostgreSQL `FOR UPDATE` errors on `joinedload` outer joins; fixes `R-05` in `app/services/resource_service.py:108-158`).
   - Lock the target `Booking` row with `.with_for_update()`.
   - **Re-verify after lock**: After acquiring locks, re-verify `booking.provider_id`, `booking.version`, `booking.status`, and `scoped_provider_id` (if provided) so concurrent mutations between the unlocked read and lock acquisition fail closed with HTTP `409 Conflict` / `403 Forbidden`.
   - On SQLite (where `FOR UPDATE` is a no-op), maintain the exact same query order and rely on `uq_provider_slot_allocation` / `uq_active_bookings` + `IntegrityError` handling.
2. **Optimistic Concurrency (`version`)**:
   - When `expected_version is not None` and `booking.version != expected_version`, raise `BookingVersionConflictError` -> mapped to HTTP `409 Conflict` (`"Booking was modified concurrently; please refresh and retry."`).
   - Increment `booking.version += 1` on every flushed mutation.
3. **Unified State Machine & Reschedule Validation**:
   - Validate status transitions via `app/core/state_machine.py:is_valid_transition(booking.status, target_status)`.
   - For `reschedule_booking`, validate that `booking.status` is **non-terminal** (`booking.status not in {BookingStatus.CANCELLED, BookingStatus.COMPLETED, BookingStatus.NO_SHOW}`) rather than calling `is_valid_transition(PENDING, PENDING)` (since rescheduling a `PENDING` or `CONFIRMED` booking preserves its operational status while moving its window).
   - Populate lifecycle timestamps deterministically on transition:
     - `IN_PROGRESS` -> set `actual_start_time` if `None`.
     - `COMPLETED` -> set `completed_at` and `actual_end_time` if `None`.
     - `CANCELLED` -> set `cancelled_at` if `None`.
     - `NO_SHOW` -> set `no_show_at` if `None`.
4. **Atomic Side-Effect Reconciliation (Single Transaction, Pre-Commit)**:
   - `BookingSlotAllocation`: create on new booking; `reschedule_allocations_for_booking` on time/provider/mode change; `release_allocations_for_booking` on `CANCELLED` (and on `NO_SHOW` / `COMPLETED` subject to `PD-03` owner confirmation).
   - `BookingResourceAllocation`: release and re-allocate on reschedule/provider change; release on terminal statuses.
   - `AppointmentWorkflowCase`: resolve active cases on `CANCELLED`, `COMPLETED`, `NO_SHOW`; reset/update on reschedule.
   - `SmsArrivalSession`: close open arrival sessions (and revoke `ShortLink`s via `close_arrival_session`) on `CANCELLED`, `COMPLETED`, `NO_SHOW`; extend/reset timers on reschedule.
   - `BookingEvent` + `OutboxEvent` mapping:
     - `BookingEvent` (`app/models/outbox.py:124-150`) uses existing `BookingEventType` enum values (`CREATED`, `CANCELLED`, `COMPLETED`, `NOSHOW`, `RESOURCE_ALLOCATED`), mapping `confirmed`, `rescheduled`, and `in_progress` to `BookingEventType.STATUS_CHANGED` / `BookingEventType.UPDATED` with the specific action stored in `BookingEvent.data`.
     - `OutboxEvent.type` uses `"booking.created"`, `"booking.confirmed"`, `"booking.rescheduled"`, `"booking.cancelled"`, `"booking.completed"`, `"booking.no_show"`, `"booking.in_progress"`, `"booking.updated"`.
   - Itinerary recalculation: call `recalculate_provider_itinerary` for affected `(provider_id, date)` pairs before returning to caller for `commit()`.
   - Post-commit hooks (executed by caller after `db.commit()`): `arrival_event_broker.publish_tenant_event(..., "calendar_refresh", ...)` and Google Calendar background sync.

## 4. Incremental Migration Plan for All 9 Writers

| Step | Target File | Migration Scope |
| :--- | :--- | :--- |
| 1 | `app/services/sms/booking_facade.py` | Replace direct `Booking(...)` creation, raw string status writes (`"confirmed"`, `"cancelled"`), and un-locked `amend_booking` with thin delegation to `BookingCommandService` (deprecated wrapper, `R-08`). |
| 2 | `app/api/routers/bookings.py` | Migrate `create_booking`, `update_booking`, `update_booking_admin_status`, `confirm_booking`, `start_booking`, `cancel_booking`, `complete_booking`, `noshow_booking`, `reschedule_booking` to `BookingCommandService` (fixes `R-02`, `R-03`, `R-04`, `R-11`). |
| 3 | `app/api/routers/public_bookings.py` & `booking_forms.py` | Keep phone-verification/form-resolution guards in routers; delegate booking + slot + resource + outbox + itinerary creation to `BookingCommandService.create_booking`. |
| 4 | `app/api/routers/client_portal.py` | Delegate `client_reschedule_booking` and `client_cancel_booking` to `BookingCommandService` so `SmsArrivalSession` and `AppointmentWorkflowCase` reconcile atomically (`R-13`). |
| 5 | `app/api/routers/public_arrival.py` & `appointment_workflow_service.py` | Route `reschedule_booking_atomically`, `execute_user_case_action("cancel_booking")`, `resolve_workflow_case`, and `post_public_arrival_cancel` through `BookingCommandService`. |
| 6 | `app/services/booking/conversational_booking_service.py` | Keep `SmsBookingProposal` locking/validation in service; delegate booking creation to `BookingCommandService.create_booking` inside the same transaction. |
| 7 | `app/api/routers/checkout.py` | Keep Stripe session verification and `Invoice`/`InvoiceLine` creation; delegate `Booking` + `BookingSlotAllocation` + `Resource` lock + `OutboxEvent` creation in `checkout_commit` to `BookingCommandService` (`R-07`). |

## 5. Phase 1 File Allowlist & Pre-Coding Gate

> **Pre-Coding Policy Gate**: Owner confirmation of **`PD-01`** (admin status override rules) and **`PD-03`** (slot allocation release on `COMPLETED` / `NO_SHOW`) in `POLICY_DECISION_LOG.md` is required before Phase 1 coding begins.

- `alembic/versions/<rev>_add_booking_lifecycle_and_version_columns.py` (new migration off `r3b4c5d6e723`)
- `app/models/booking.py`
- `app/models/provider.py`
- `app/schemas/booking.py` (optional `version` / `expected_version` / lifecycle timestamp fields, backwards-compatible)
- `app/services/resource_service.py` (locked resource selection helper)
- `app/services/booking/slot_allocation_service.py` (included if `PD-03` approves slot release on `COMPLETED`/`NO_SHOW` or terminal-status audit parity)
- `app/services/booking/booking_command_service.py` (new canonical flush-only service)
- `app/services/booking/__init__.py`
- `app/services/booking/appointment_workflow_service.py`
- `app/services/booking/conversational_booking_service.py`
- `app/services/sms/booking_facade.py`
- `app/api/routers/bookings.py`
- `app/api/routers/public_bookings.py`
- `app/api/routers/booking_forms.py`
- `app/api/routers/client_portal.py`
- `app/api/routers/public_arrival.py`
- `app/api/routers/checkout.py`
- `app/services/booking/README.md`, `app/api/routers/README.md`, `docs/booking_upgrade/README.md` (Rule 10 living docs updates)
- `tests/test_booking_command_service.py`, `tests/test_checkout_commit_parity.py` + updates to `tests/test_bookings.py`, `tests/test_concurrency.py`, `tests/test_public_bookings_security.py`, `tests/test_booking_forms.py`, `tests/test_client_portal.py`, `tests/test_public_arrival_v2.py`, `tests/test_appointment_workflow.py`, `tests/test_conversational_booking.py`

## 6. Backwards-Compatible API Contract Notes

- All existing REST response envelopes (`{"ok": True, "data": ...}`) remain unchanged; `version` and nullable lifecycle timestamps are additive fields in `BookingResponse`.
- `expected_version` is optional on mutation requests during Phase 1 so existing frontend/widget clients continue working without breaking changes; when supplied and stale, endpoints return HTTP `409 Conflict`.
- `booking_facade.py` keeps its existing function signatures and return dict shapes while delegating internally to `BookingCommandService`.

## 7. Rollback & Forward-Fix Strategy

- **Schema Rollback**: Because the migration is strictly additive (`ADD COLUMN` with nullable timestamps and `server_default="1"` integer versions), `alembic downgrade r3b4c5d6e723` drops only the new columns cleanly without data loss on existing bookings.
- **Application Rollback**: If a regression is discovered in a migrated writer, revert that writer's call site or apply a targeted forward-fix in `BookingCommandService` while keeping the additive schema in place.

## 8. Verification & Testing Commands

```powershell
# 1. Verify Alembic migration up/down parity
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 1 unit, concurrency, and all 9-writer parity suites
.\.venv\Scripts\python.exe -m pytest `
  tests/test_booking_command_service.py `
  tests/test_checkout_commit_parity.py `
  tests/test_bookings.py `
  tests/test_concurrency.py `
  tests/test_public_bookings_security.py `
  tests/test_booking_forms.py `
  tests/test_client_portal.py `
  tests/test_public_arrival_v2.py `
  tests/test_appointment_workflow.py `
  tests/test_conversational_booking.py -v

# 3. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
```
