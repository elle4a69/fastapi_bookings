# Requirements Traceability Matrix (RTM) & Remediation Register

## 1. Spec Sections 2–13 Traceability Matrix

| Spec Section | Capability / Requirement | Verified Current-State Anchors | Target Phase | Verification Method |
| :--- | :--- | :--- | :--- | :--- |
| Sec 2 | Canonical Booking Lifecycle & State Machine | `app/core/state_machine.py:13-40`, `app/models/booking.py:25-106`, 9 writers in `CURRENT_STATE_AND_CALL_GRAPH.md` | Phase 1 | Unit + concurrency tests (`test_bookings.py`, `test_concurrency.py`) + PostgreSQL `FOR UPDATE` test |
| Sec 3 | Deterministic Locking & Optimistic Concurrency | `bookings.py:519-520`, `resource_service.py:108-158` (missing lock), `booking.py` (no `version` column) | Phase 1 | Multi-thread/async contention test + HTTP `409` stale-version test |
| Sec 4 | Atomic Slot, Resource & Itinerary Reconciliation | `slot_allocation_service.py`, `resource_service.py`, `itinerary_service.py` | Phase 1 | Invariant suite asserting zero orphaned `BookingSlotAllocation` / `BookingResourceAllocation` |
| Sec 5 | Outbox Safety, Webhook Snapshot & Generic Worker | `outbox_service.py:13-54`, `outbox_worker.py:467-540`, `docker-compose.prod.yml` | Phase 2 | Outbox lease/retry/dead-letter tests + Compose worker parity check |
| Sec 6 | Unified SMS & Notification Dispatch | `booking_notification_service.py:448-784`, `outbound_service.py:340-420`, `sms/outbox_worker.py:193-647` | Phase 3 | Dedupe-key idempotency, quiet-hours, and opt-out tests |
| Sec 7 | Arrival Tunnel, Capability Tokens & Live Check-In | `arrival_service.py:639-730,2191-2280`, `arrival_decision.py:23-90`, `public_arrival.py:236-754` | Phase 4 | Token expiry, `NOWAIT` guard, deferred arrival promotion tests |
| Sec 8 | Late-Client Appointment Workflow & Case Resolution | `appointment_workflow_service.py:2671-3030,3527-3588` | Phase 4 | Workflow tick, case-lease, and 1-tap action parity tests |
| Sec 9 | Conversational SMS Booking & Proposals | `conversational_booking_service.py:373-1072` | Phase 5 | Proposal expiry, confirmation turn-ref, and slot-conflict tests |
| Sec 10 | Checkout, Invoicing & Deposit Commit Integrity | `checkout.py:540-704` | Phase 5 | Idempotent Stripe-paid commit + `BookingSlotAllocation` + `OutboxEvent` tests |
| Sec 11 | Client Portal & Widget Form Parity | `client_portal.py:214-413`, `booking_forms.py:511-613`, `public_bookings.py:38-290` | Phase 6 | Portal/widget reschedule, cancel, and phone-verification scope tests |
| Sec 12 | Worker Topology, Lifespan Deduplication & Observability | `app/main.py:229-240`, `app/worker.py:79-111`, `docker-compose.prod.yml` | Phase 7 | Single-leader/worker alert-loop test + readiness/telemetry checks |
| Sec 13 | PostgreSQL Parity & End-to-End Release Gates | `tests/conftest.py:21-24,128-137`, `alembic/env.py:65-85` | Phase 8 | PostgreSQL Alembic `upgrade head` + full Playwright zero-console-error gate |

## 2. Remediation Register (`R-01` – `R-18`)

| ID | Issue Summary | Verified Status | Evidence / Anchor | Target Phase | Verification Method |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `R-01` | 9 fragmented booking writers bypass shared invariants | **CONFIRMED** | `CURRENT_STATE_AND_CALL_GRAPH.md` §3 (`bookings.py`, `checkout.py`, `booking_facade.py`, etc.) | Phase 1 | Route all writers through `BookingCommandService` |
| `R-02` | `bookings.py` status endpoints (`confirm`, `start`, `cancel`, `complete`, `noshow`, `reschedule`) lack `Provider` `FOR UPDATE` lock | **CONFIRMED** | `app/api/routers/bookings.py:764-1015` | Phase 1 | `BookingCommandService` enforces `Provider -> Resource -> Booking` lock |
| `R-03` | `update_booking_admin_status` bypasses `is_valid_transition` | **CONFIRMED** | `app/api/routers/bookings.py:665-666` | Phase 1 | State-machine validation (or explicit audited override policy) |
| `R-04` | `complete_booking` and `noshow_booking` do not release `BookingSlotAllocation` | **CONFIRMED** | `app/api/routers/bookings.py:896-963` | Phase 1 | Slot-allocation release assertion on terminal transitions |
| `R-05` | `Resource` rows are not locked (`FOR UPDATE`) during `allocate_resources`, risking cross-provider double-allocation | **CONFIRMED** | `app/services/resource_service.py:108-158` | Phase 1 | Lock `Resource` rows ascending by `id` in `BookingCommandService` |
| `R-06` | `bookings` table lacks optimistic concurrency `version` and lifecycle timestamps | **CONFIRMED** | `app/models/booking.py:25-80` | Phase 1 | Additive Alembic migration + HTTP `409` stale-version test |
| `R-07` | `checkout_commit` omits `Provider` lock, `BookingSlotAllocation`, `OutboxEvent`, and itinerary recalc | **CONFIRMED** | `app/api/routers/checkout.py:540-704` | Phase 1 / 5 | Migrate `checkout_commit` to `BookingCommandService` |
| `R-08` | `booking_facade.py` bypasses locks, state machine (`"confirmed"`/`"cancelled"` strings), and slot allocations | **CONFIRMED** | `app/services/sms/booking_facade.py:266-445` | Phase 1 | Delegate `booking_facade.py` to `BookingCommandService` |
| `R-09` | `docker-compose.prod.yml` missing `generic` outbox worker container (`python -m app.worker generic`) | **CONFIRMED** | `docker-compose.prod.yml`, `app/worker.py:80,101` | Phase 2 | Add `generic-outbox-worker` service + health/dispatch test |
| `R-10` | `app/main.py` starts `start_arrival_alert_worker_loop` inside every Uvicorn worker (`--workers 4`) | **CONFIRMED** | `app/main.py:229-240`, `docker-compose.prod.yml:31` | Phase 7 | Move to dedicated worker or Redis leader-lease |
| `R-11` | `update_booking` and `update_booking_admin_status` omit `OutboxEvent` emission | **CONFIRMED** | `app/api/routers/bookings.py:460-760` | Phase 1 | Emit canonical `BookingEvent` + `OutboxEvent` in `BookingCommandService` |
| `R-12` | `enqueue_booking_confirmation_sms` runs post-commit in `bookings.py:613,797`, risking lost SMS on crash | **CONFIRMED** | `app/api/routers/bookings.py:611-613,795-797` | Phase 3 | Enqueue inside transaction or via `OutboxEvent` consumer |
| `R-13` | `client_portal.py` cancel/reschedule do not close/reset `SmsArrivalSession` or `AppointmentWorkflowCase` | **CONFIRMED** | `app/api/routers/client_portal.py:214-413` | Phase 1 / 4 | Handled atomically by `BookingCommandService` |
| `R-14` | `OutboxEvent` lease/state/terminal check constraints & `SKIP LOCKED` claims | **VERIFIED SAFE** | `app/models/outbox.py:42-85`, `app/services/outbox_worker.py:176-290` | Phase 2 | Existing outbox safety tests remain green |
| `R-15` | `enqueue_outbound_message_transactional` conversation `key_share` + quota lock + idempotency | **VERIFIED SAFE** | `app/services/sms/outbound_service.py:372-412` | Phase 3 | Existing outbound SMS safety tests remain green |
| `R-16` | `arrival_decision.py` `NOWAIT` lock discipline & `try_arrival_decision_guard` | **PARTIAL** | `app/services/sms/arrival_decision.py:41-90` (file docstring notes experimental status, though wired at `arrival_service.py:2200`) | Phase 4 | Formalize contract & add lock-contention regression tests |
| `R-17` | `tests/conftest.py` tests SQLite only, masking PG `FOR UPDATE`, `NOWAIT`, and partial indexes | **CONFIRMED** | `tests/conftest.py:21-24,128-137`, `app/models/booking.py:35` | Phase 8 | Add PostgreSQL test profile / CI job running Alembic + contention suite |
| `R-18` | `alembic/env.py` empty-DB bootstrap mixes `create_all()` with 4 legacy revisions | **PARTIAL** | `alembic/env.py:65-85` | Phase 1 / 8 | Test both empty-DB `create_all` bootstrap and incremental `r3b4c5d6e723 -> head` |

## 3. Acceptance Test Matrix (`T-01` – `T-60`)

| Range | Domain / Requirement Coverage | Target Phase | Verification Method |
| :--- | :--- | :--- | :--- |
| `T-01` – `T-08` | Canonical booking creation, idempotency keys, buffer calculation, `BookingSlotAllocation` uniqueness, `Resource` row locking | Phase 1 | Pytest (`test_booking_command_service.py`, `test_concurrency.py`) |
| `T-09` – `T-16` | Optimistic concurrency (`version` mismatch -> HTTP `409`), state-machine transition matrix, lifecycle timestamps (`cancelled_at`, `completed_at`, `no_show_at`, `actual_*`) | Phase 1 | Pytest unit + API integration suite |
| `T-17` – `T-24` | All 9 writer parity tests (`bookings`, `public_bookings`, `booking_forms`, `client_portal`, `public_arrival`, `checkout`, `conversational_booking`, `appointment_workflow`, `booking_facade`) | Phase 1–6 | Pytest router & service integration tests |
| `T-25` – `T-32` | `OutboxEvent` & `WebhookDelivery` transactional enqueue, `generic` worker lease/retry/dead-letter, `arrival.stream` isolation | Phase 2 | Pytest outbox worker suite + Compose smoke test |
| `T-33` – `T-40` | Confirmation SMS enqueue atomicity, reminder rules, quiet hours, opt-out enforcement, `SmsOutboundJob` lease recovery | Phase 3 | Pytest (`test_sms_booking_notifications.py`, `test_sms_outbox.py`) |
| `T-41` – `T-48` | Arrival capability token resolution, `NOWAIT` SMS arrival tunnel, deferred in-room promotion, workflow case auto-resolution on arrival/cancel/reschedule | Phase 4 | Pytest (`test_public_arrival.py`, `test_appointment_workflow.py`) |
| `T-49` – `T-54` | Conversational SMS proposal confirm/reject, `checkout_commit` Stripe-paid idempotency + slot allocation + invoice atomicity | Phase 5–6 | Pytest (`test_conversational_booking.py`, `test_checkout.py`) |
| `T-55` – `T-60` | Single arrival-alert loop across multi-worker web, PostgreSQL `alembic upgrade head` parity, PG `FOR UPDATE` contention, and `verify_zero_console_errors.py` | Phase 7–8 | PostgreSQL integration run + Playwright headless gate |
