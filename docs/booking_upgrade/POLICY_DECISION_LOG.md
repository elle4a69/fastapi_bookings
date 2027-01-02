# Owner Policy Decision Log (Spec Section 18.1)

> **Status Notice**: Policy decisions `PD-01`, `PD-03`, and `PD-04`–`PD-10` are **`APPROVED`** (owner approved conservative stack defaults across `PD-04`–`PD-10` and all operational policy knobs, with the explicit requirement that all options be persisted in `booking_operations_policies` and surfaced in settings via `GET/PUT /api/admin/booking-operations/policy` in Phase 4 and UI settings surfacing in Phase 7). `PD-02` remains **`OPEN — AWAITING OWNER CONFIRMATION`**.

| ID | Policy Area | Decision Question | Candidate Default (Non-Binding) | Status | Target Phase |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `PD-01` | **Admin Status Override (`bookings.py:634`)** | Should `PATCH /bookings/{id}/admin-status` enforce `is_valid_transition` strictly, or allow audited force-reopen from terminal states (`CANCELLED`, `NO_SHOW`, `COMPLETED`) when an explicit `override_reason` is supplied? | Enforce `is_valid_transition` by default; allow audited admin force-reopen from `CANCELLED`/`NO_SHOW` in `PATCH /bookings/{id}/admin-status` (`allow_admin_reopen=True`, re-allocating slots/resources under locks and recording the reopen in `BookingEvent.data`). | `APPROVED` | Phase 1 |
| `PD-02` | **Optimistic Concurrency Enforcement (`version`)** | Should `expected_version` be optional for backwards compatibility on existing REST clients (enforced whenever supplied) or mandatory on all `PATCH`/`POST` mutation endpoints? | Optional during Phase 1 rollout (return HTTP `409 Conflict` when provided and mismatched); mandatory in Phase 2+ after frontend adoption. | `OPEN — AWAITING OWNER CONFIRMATION` | Phase 1 |
| `PD-03` | **Slot Release on `COMPLETED` & `NO_SHOW`** | Should transitioning to `COMPLETED` or `NO_SHOW` release future unused `BookingSlotAllocation` slices immediately (freeing provider capacity for walk-ins/rebooking), or retain historical allocations for audit? | Release `BookingSlotAllocation` and `BookingResourceAllocation` on `CANCELLED` and `NO_SHOW`. Keep `BookingSlotAllocation` on `COMPLETED` (release only `BookingResourceAllocation`). Update `slot_allocation_service.py` (`audit_and_repair_slot_allocations`) to exclude `NO_SHOW` alongside `CANCELLED`. | `APPROVED` | Phase 1 |
| `PD-04` | **Confirmation SMS Atomicity (`bookings.py:613,797`)** | Should `enqueue_booking_confirmation_sms` execute inside the same DB transaction as booking confirmation, or asynchronously via the `generic` outbox worker? | Enqueue inside the same DB transaction (`commit=False`) when `SmsAccount` is enabled, or fail-closed if transactional enqueue is required. | `APPROVED` | Phase 3 |
| `PD-05` | **Checkout Slot Contention After Payment (`checkout.py:639`)** | When `checkout_commit` finds a slot taken *after* Stripe payment succeeded, should it automatically issue a Stripe refund, create a `ClientDispute` / credit, or return `409 Conflict` for staff resolution? | Return `409 Conflict` with an admin alert/review record; never issue automatic refunds without explicit owner policy approval. | `APPROVED` | Phase 5 |
| `PD-06` | **Client Portal Reschedule Limit** | Should `/api/portal/bookings/{id}/reschedule` (`client_portal.py:214`) share the 1-reschedule limit (`reschedule_count`) and `client_manage_cutoff_minutes` enforced by `public_arrival.py:528-537`? | Unify cutoff and `reschedule_count` enforcement across both self-service surfaces. | `APPROVED` | Phase 6 |
| `PD-07` | **Arrival Window & Auto-Check-In Policy** | When an inbound SMS arrival phrase matches within `arrival_window_before_minutes` / `arrival_window_after_minutes`, should it auto-promote deferred arrivals when an earlier in-room booking ends, or require staff confirmation? | Auto-mark arrived inside the configured window; defer if provider is in-room (`deferred=True`) and promote on `close_arrival_session`. | `APPROVED` | Phase 4 |
| `PD-08` | **Booking Facade Retirement (`booking_facade.py`)** | Should `app/services/sms/booking_facade.py` be retained as a thin backwards-compatible wrapper delegating to `BookingCommandService`, or removed once all callers are migrated? | Retain as a thin delegating wrapper in Phase 1, then remove after confirming zero external/legacy callers. | `APPROVED` | Phase 1 / 6 |
| `PD-09` | **Arrival Alert Loop Ownership (`app/main.py:229`)** | Should `start_arrival_alert_worker_loop` be moved out of `app/main.py` into a dedicated Compose worker process (`python -m app.worker arrival-alerts` or `sms-worker`), or gated by a Redis distributed lock? | Move into a single dedicated worker process (or `sms-worker` subtick) and remove from `app/main.py` web lifespan. | `APPROVED` | Phase 7 |
| `PD-10` | **Generic Outbox Worker Deployment (`docker-compose.prod.yml`)** | Should `python -m app.worker generic` run as its own dedicated container in `docker-compose.prod.yml` or be co-hosted with `arrival-stream-worker`? | Dedicated `generic-outbox-worker` container in `docker-compose.prod.yml` to preserve queue isolation and independent scaling. | `APPROVED` | Phase 2 |

---

## Owner-Approved Operational Policy Knobs (Phase 4 Persistence & Phase 7 UI Surfacing)

The owner has approved **conservative stack defaults** for all operational policy knobs, subject to the explicit requirement that **every option be persisted in `booking_operations_policies`** (tenant default with optional provider-level override), exposed via **`GET/PUT /api/admin/booking-operations/policy` in Phase 4**, and surfaced in the **Admin Settings UI in Phase 7**:

| Policy Knob | Conservative Stack Default | Bounded Range / Allowed Values | Purpose |
| :--- | :--- | :--- | :--- |
| `autonomy_level` | `"observe"` | `"observe"`, `"propose"`, `"auto_notify"`, `"auto_reschedule_with_consent"` | Controls whether disruptions only observe, propose plans, notify, or auto-reschedule with consent. |
| `delay_intervention_threshold_minutes` | `15` | `1..180` | Minimum predicted delay/wait before triggering disruption intervention. |
| `delay_threshold_strict_gt` | `true` | `boolean` | When `true`, triggers on `delay > threshold`; when `false`, triggers on `delay >= threshold`. |
| `max_auto_pushback_minutes` | `30` | `0..240` | Maximum pushback allowed for candidate reschedule steps. |
| `max_affected_bookings` | `3` | `1..20` | Maximum downstream bookings in a single disruption plan before escalating. |
| `planning_horizon_scope` | `"local_day"` | `"local_day"` | Horizon for disruption projection and candidate evaluation. |
| `require_explicit_client_consent` | `true` | `boolean` | Requires `consent_status == "granted"` before committing a reschedule plan. |
| `allow_no_show_auto_cancel` | `false` | `boolean` | Prohibits automatic cancellation of no-shows without operator approval. |
| `allow_shortened_service` | `false` | `boolean` | Prohibits shortening booked service duration to absorb delays. |
| `allow_provider_reassignment` | `false` | `boolean` | Prohibits moving a booking to a different provider during disruption recovery. |
| `eta_cooldown_minutes` | `30` | `1..240` | Cooldown between repeated ETA/delay outreach prompts. |
| `checkin_window_before_minutes` | `30` | `0..240` | Minutes before `start_time` that client check-in is accepted. |
| `checkin_window_after_minutes` | `30` | `0..240` | Minutes after `start_time` that client check-in is accepted. |
| `no_show_threshold_minutes` | `25` | `5..240` | Minutes past `start_time` before no-show escalation triggers. |
| `wait_initial_debounce_seconds` | `60` | `0..600` | Initial debounce before acting on newly detected wait/overrun. |
| `wait_followup_debounce_seconds` | `30` | `0..600` | Debounce for follow-up evaluation ticks. |
| `arrival_followup_minutes` | `2` | `0..60` | Minutes after arrival event for follow-up check. |
| `service_end_warning_minutes` | `5` | `0..60` | Minutes before scheduled end to warn on potential overrun. |
| `manual_takeover_minutes` | `30` | `1..480` | Duration of manual operator takeover/pause window. |
| `scheduled_action_min_seconds` | `30` | `5..3600` | Minimum lead time for scheduled workflow/disruption actions. |
| `scheduled_action_max_days` | `7` | `1..30` | Maximum horizon in days for scheduled workflow/disruption actions. |
