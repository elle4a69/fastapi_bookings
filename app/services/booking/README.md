# Booking Domain Service & Dynamic Itinerary Engine

## 1. Purpose & Scope

The `app.services.booking` module is the authoritative domain engine for:
- **5-Segment Operational Window Engine**: Calculating exact operational boundaries for in-call and out-call appointments:
  `[Inbound Operational Travel] -> [Pre-Buffer] -> [Client Service] -> [Post-Buffer] -> [Onward Operational Travel]`
- **Backward-Chaining Availability Search**: Evaluating candidate time slots by working backward from requested appointment starts to ensure physical feasibility and prevent transit collisions.
- **Atomic Operational Slot Allocation**: Locking discrete 15-minute slot slices across SQLite and PostgreSQL to guarantee first-submit-wins concurrency for the full operational window while maintaining client-visible appointment times.
- **Canonical Travel Ownership**: Enforcing that the destination appointment owns its inbound transit leg (`Booking B` owns `A -> B`), eliminating double-counting.
- **Phase 4 Dynamic Itinerary Recalculation & Conflict Sentinel**: Automatically recomputing provider operational windows and synchronizing slot allocations whenever bookings change (cancellations, reschedules, address changes, insertions), detecting infeasible itinerary collisions, and flagging them for administrative intervention while strictly maintaining the client Billing Snapshot Invariant.
- **Canonical Tenant-Timezone, Lead-Time & Buffer Resolution**: Unified availability, slot allocation, booking creation/update, and late-client alternative-slot search (`_find_alternative_slots`) onto `scheduling_service.compute_availability` with `resolve_tenant_timezone` (e.g. `Australia/Hobart`), `resolve_effective_buffers`, and tenant-configurable `min_booking_notice_minutes` (`enforce_min_notice=True` at public/AI availability boundaries and in `conversational_booking_service.py`) so zero-buffer services never trigger false 409 conflicts between read and write paths.
- **Native Late-Client Appointment Monitor & Atomic Operational Reschedule (`appointment_workflow_service.py`)**: Port 3 async 15s-throttled late-client monitor (Stage 1 `-15m` duplicate reminder removed) + **Phase B Multi-Client Overlap & Overrun Juggling Engine** (`_process_provider_overrun_juggling`, `_is_shift_conflict_free`, `_assert_discreet_overrun_copy`) reusing `AppointmentWorkflowCase` (`context_json["workflow_kind"] = "provider_overrun_delay"`, zero DB migrations) with per-tenant opt-in, 45s atomic SQL lease committed before OpenAI calls, pre-OpenAI `_resolve_sms_target` fail-closed gating, `user_assistant_ai_enabled` gating in `handle_user_enquiry_message` (returning `assistant_message=None, ai_enabled=False` when disabled without calling OpenAI), fail-closed first-person sole-operator SMS drafting (`overrun_delay_proposal`, `overrun_offer_alternatives` with strict discretion regex guard) & structured JSON reply classification (`accept_delay`, `decline_delay`, `running_late`, `accept_alternative`, `cancel`, `arrived`, `unclear`; `httpx.AsyncClient`, normalizing `BUSINESS_ASSISTANT_TEXT_MODEL` via `BusinessAssistantTextRuntime._resolve_chat_model`, using `max_completion_tokens` without `temperature` for `gpt-5`/`o1`/`o3`/`o4` models, and logging non-PII `model`/`status_code` on `HTTPStatusError`), autonomous reschedule with `in_call`-only buffer override and tenant-local-date itinerary recalculation, `_find_alternative_slots` conflict negotiation via `scheduling_service.compute_availability`, Arrival v2 dual check-in resolution (preserving active `provider_overrun_delay` cases until `room_details_sent_at is not None` and mirroring overrun SMS into `SmsArrivalMessage`), full `cancel_booking` parity, and persistent phone-redacted `AppointmentAssistantMessage` thread.

### What it Deliberately Avoids:
- Commercial travel pricing & fee calculation (owned by `app.services.routing.travel_service:calculate_chargeable_travel`).
- SMS messaging and AI conversations (owned by Assistant UI / `app.services.sms`).
- External payment gateway mutations (owned by `app.services.stripe_service`).

---

## 2. Architecture & Key Files

```
app/services/booking/
├── __init__.py                  # Unified package exports and backward-compatible shims
├── operational_window.py        # 5-segment operational window model & OperationalWindowCalculator
├── availability_service.py      # Backward-chaining availability search & out-call candidate evaluation
├── slot_allocation_service.py   # Discrete 15-minute slot generator, atomic DB locker, audit/repair
├── itinerary_service.py         # Dynamic itinerary recalculation engine & administrative conflict sentinel
├── schedule_projection_service.py # Strictly read-only minute-level forecast projection & impact solver (R-10)
├── appointment_workflow_service.py # Autonomous appointment monitoring, ETA parsing, fail-closed SMS escalation & atomic reschedule
├── booking_command_service.py   # Canonical flush-only booking command service (Phase 1A/1B/3)
├── operations_policy_service.py # Versioned tenant/provider booking operations policy service (Phase 4)
├── disruption_engine.py         # Multi-booking disruption engine & atomic swap-safe commit (Phase 4)
├── negotiation_service.py       # Autonomous/operator client negotiation & commitment ledger (Phase 5)
├── lifecycle_correction_service.py # Chronological lifecycle timestamp corrections & active timer sync (Phase 6)
├── scheduled_action_service.py  # Durable lease-claimed operator scheduled actions & precondition checks (Phase 6)
└── README.md                    # Living architectural documentation
```

### Key Modules & Symbols:
- [`recalculate_provider_itinerary`](file:///f:/Projects/fastapi_bookings/app/services/booking/itinerary_service.py): Core entry point for daily provider itinerary recomputation. Resolves the tenant's IANA timezone (`resolve_tenant_timezone`, `resolve_tenant_local_date`), parses provider shift hours and day query windows in tenant-local time (converted to UTC), resolves in-call/out-call buffers via `resolve_effective_buffers` (preserving `(0, 0)` buffers when `booking.ignore_buffers` is `True` on `in_call` bookings), excludes `CANCELLED` and `NO_SHOW` bookings, wraps slot-allocation synchronization inside `db.begin_nested()` savepoints (never calling `db.rollback()`), and flags conflicts.
- [`project_provider_schedule`](file:///f:/Projects/fastapi_bookings/app/services/booking/schedule_projection_service.py) & [`simulate_booking_impact`](file:///f:/Projects/fastapi_bookings/app/services/booking/schedule_projection_service.py): Strictly read-only minute-level forecast projection and in-memory impact solver (zero DB writes, zero SMS/outbox side effects).
- [`get_provider_itinerary_conflicts`](file:///f:/Projects/fastapi_bookings/app/services/booking/itinerary_service.py): Retrieves active flagged itinerary conflicts across provider schedules.
- [`OperationalWindow`](file:///f:/Projects/fastapi_bookings/app/services/booking/operational_window.py): Dataclass encapsulating the 5 chronological segments, operational boundaries, and JSON serialization.
- [`OperationalWindowCalculator`](file:///f:/Projects/fastapi_bookings/app/services/booking/operational_window.py): Domain service calculating transit durations, buffer intervals, and canonical ownership.
- [`get_available_slots`](file:///f:/Projects/fastapi_bookings/app/services/booking/availability_service.py): Primary availability entrypoint accepting `service_mode`, `client_suburb`, and `service_address`.
- [`evaluate_outcall_day_slots`](file:///f:/Projects/fastapi_bookings/app/services/booking/availability_service.py): High-performance slot evaluation engine with backward chaining and forward candidate shifting.
- [`create_allocations_for_booking`](file:///f:/Projects/fastapi_bookings/app/services/booking/slot_allocation_service.py): Atomically commits `BookingSlotAllocation` rows spanning the operational window.
- [`is_slot_allocation_conflict`](file:///f:/Projects/fastapi_bookings/app/services/booking/slot_allocation_service.py): Identifies PostgreSQL (`23505`) and SQLite unique constraint violations on `uq_provider_slot_allocation`.
- [`BookingCommandService`](file:///f:/Projects/fastapi_bookings/app/services/booking/booking_command_service.py): Canonical flush-only command service (`create_booking`, `transition_status`, `reschedule_booking`, `update_booking_details`) enforcing deterministic `Provider -> Resource -> Booking` lock ordering, `Booking.version` optimistic concurrency (`BookingVersionConflictError` / HTTP 409), `PD-01` audited admin reopen, `PD-03` slot/resource release (`CANCELLED`/`NO_SHOW` release both; `COMPLETED` retains slots and releases resources), and atomic reconciliation of `AppointmentWorkflowCase`, `SmsArrivalSession` (+ `ShortLink` revocation), `BookingEvent`, `OutboxEvent`, and `recalculate_provider_itinerary`. All 9 booking writers (`bookings.py`, `public_bookings.py`, `booking_forms.py`, `client_portal.py`, `public_arrival.py`, `checkout.py`, `booking_facade.py`, `appointment_workflow_service.py`, `conversational_booking_service.py`) now delegate core booking mutations here.
- [`reschedule_booking_atomically`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Delegates booking reschedule, slot/resource reallocation, itinerary recalculation, and arrival timer reset to `BookingCommandService.reschedule_booking` inside `db.begin_nested()`, preserving `in_call`-only `ignore_buffers` override, `BookingStatus.CONFIRMED`, workflow case `keep_monitoring` / `resolved` state updates, and `calendar_refresh` SSE.
- [`process_appointment_workflow_tick`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Async 15s-throttled monitoring tick running Phase B `_process_provider_overrun_juggling` (detecting active in-room `_effective_room_end + buffer_after` collisions against upcoming/waiting Client B within 30m, validating downstream Client C / `BlockedTime` / tenant-timezone working hours via `_is_shift_conflict_free`, drafting discreet personal-reason delay proposals or alternative slots, mirroring into `SmsArrivalMessage`, and enforcing triple-layer idempotency) before the Step 2 late-client scan (which skips active `provider_overrun_delay` cases) over confirmed bookings in `[grace_minutes, no_show_threshold + 5]` past start time with per-tenant opt-in, 45s atomic SQL lease, pre-outreach ETA scan, Arrival v2 cross-suppression, no-show escalation (`resolved_no_show`, never auto-cancels), and fail-closed OpenAI SMS drafting.
- [`handle_client_workflow_reply`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Async fail-closed OpenAI structured JSON reply classifier (`running_late | accept_alternative | accept_delay | decline_delay | cancel | arrived | unclear`), allowing proposed/offered slot clock times in `_mentions_other_appointment`, autonomous reschedule with `/a/{code}` confirmation SMS and arrival-chat mirroring, `_find_alternative_slots` conflict negotiation, and 1-tap operator escalations.
- [`has_active_appointment_workflow_case`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Hard-stop guard queried by SMS inbound and AI orchestration pipelines to suppress autonomous AI replies while an active appointment workflow case is open.
- [`confirm_sms_booking_proposal`](file:///f:/Projects/fastapi_bookings/app/services/booking/conversational_booking_service.py): Atomically confirms an `SmsBookingProposal` into a `Booking` + `OutboxEvent("booking.created")` (supports `require_cross_turn=False` for single-step live autopilot booking after live availability tool verification), enforces tenant-configured `min_booking_notice_minutes` via `get_min_booking_notice_minutes` (matching `propose_sms_booking`), widens `_check_slot_conflicts` SQL pre-filtering by ±120 minutes and checks symmetric padded buffer overlap (`b_blocked_start < padded_end and b_blocked_end > padded_start`), converts `booking.start_time` to the tenant-local calendar date when calling `recalculate_provider_itinerary`, invokes `enqueue_booking_confirmation_sms(db, booking)`, triggers non-blocking outbound Google Calendar sync (`safe_sync_booking_to_google_calendar`), and returns `confirmation_sms_enqueued` so `ai_orchestrator.py` short-circuits duplicate LLM replies only when a confirmation SMS was actually enqueued.
- [`get_effective_policy`](file:///f:/Projects/fastapi_bookings/app/services/booking/operations_policy_service.py) & [`upsert_policy`](file:///f:/Projects/fastapi_bookings/app/services/booking/operations_policy_service.py): Versioned operations policy resolution (`provider_override` -> `tenant_default` -> `stack_default` with 21 conservative defaults) and strict validated upsert with monotonic `policy_version` and `OutboxEvent`.
- [`detect_or_update_disruption`](file:///f:/Projects/fastapi_bookings/app/services/booking/disruption_engine.py), [`evaluate_and_rank_candidate_plans`](file:///f:/Projects/fastapi_bookings/app/services/booking/disruption_engine.py), [`preview_disruption_impact`](file:///f:/Projects/fastapi_bookings/app/services/booking/disruption_engine.py), & [`commit_disruption_plan`](file:///f:/Projects/fastapi_bookings/app/services/booking/disruption_engine.py): Multi-booking disruption engine (Alembic `v7f8a9b0c127`) enforcing a single active `DisruptionCase` per `(tenant_id, provider_id, target_local_date)`, deterministic lexicographic plan scoring, strictly read-only simulation on detached copies, and swap-safe Release-All -> Reallocate-All atomic commits under sorted `Provider -> Resource -> Case/Bookings` locks.
- [`request_downstream_eta_or_pushback`](file:///f:/Projects/fastapi_bookings/app/services/booking/negotiation_service.py), [`record_client_negotiation_response`](file:///f:/Projects/fastapi_bookings/app/services/booking/negotiation_service.py), [`invalidate_pending_commitments_for_booking`](file:///f:/Projects/fastapi_bookings/app/services/booking/negotiation_service.py), & [`handle_no_show_threshold_breach`](file:///f:/Projects/fastapi_bookings/app/services/booking/negotiation_service.py): Phase 5 autonomous & operator-triggered client negotiation service and `ClientCommitment` ledger (Alembic `w8a9b0c1d228`), enforcing canonical `Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant` lock ordering, `eta_cooldown_minutes`, zero cross-client disclosure, `communication_arbiter` intent/booking fencing, `T-28` stale-offer supersession persistence, `T-26` post-cancellation escalation, and `R-15` conservative no-show staff escalation.
- [`record_lifecycle_correction`](file:///f:/Projects/fastapi_bookings/app/services/booking/lifecycle_correction_service.py): Phase 6 chronological lifecycle timestamp correction service (`actual_arrival_time <= actual_start_time <= actual_end_time`, `422` on conflict) with `(tenant_id, idempotency_key)` savepoint deduplication, `Provider -> Booking` lock ordering, `booking.version` increment, active-only `SmsArrivalSession` timer reconciliation (never replaying historical alerts or auto-reopening `COMPLETED`/`CANCELLED`/`NO_SHOW` bookings), and atomic `BookingEvent` + `OutboxEvent` (`booking.lifecycle_corrected`) emission (Alembic `x9b0c1d2e329`).
- [`create_scheduled_action`](file:///f:/Projects/fastapi_bookings/app/services/booking/scheduled_action_service.py), [`list_scheduled_actions`](file:///f:/Projects/fastapi_bookings/app/services/booking/scheduled_action_service.py), [`cancel_scheduled_action`](file:///f:/Projects/fastapi_bookings/app/services/booking/scheduled_action_service.py), & [`process_due_scheduled_actions`](file:///f:/Projects/fastapi_bookings/app/services/booking/scheduled_action_service.py): Phase 6 durable scheduled action engine (`OperatorScheduledAction`, Alembic `x9b0c1d2e329`) enforcing `scheduled_action_min_seconds`..`scheduled_action_max_days` policy bounds, restricted `ScheduledActionPreconditions` (`extra="forbid"`), `cancel_booking` authority gating (`allow_no_show_auto_cancel` or `owner`/`admin`/`manager` role re-verified at execution), atomic conditional `UPDATE` lease claim, canonical `Provider -> Resource -> DisruptionCase -> Booking -> OperatorScheduledAction` lock order, live precondition re-evaluation (`skipped` when invalidated), stale-worker `lease_token` fencing, and post-commit SSE broadcast for `remind_operator`.

---

## 3. Setup, Configuration & Dependencies

### Database Tables:
- `booking_slot_allocations`: Enforces `UniqueConstraint("provider_id", "slot_start", name="uq_provider_slot_allocation")`.
- `bookings`: Stores appointment record with visible `start_time`, `end_time`, `service_mode`, `client_suburb`, `service_address`, `has_itinerary_conflict`, `itinerary_conflict`, `ignore_buffers`, `forecast_arrival_time`, `forecast_start_time`, and `forecast_end_time` (Alembic `u6e7f8a9b026`).
- `services`: Holds `duration`, `buffer_before`, `buffer_after`, `outcall_buffer_before`, `outcall_buffer_after`.
- `providers`: Holds `in_call_address`, `out_call_radius_km`, `allow_in_call`, `allow_out_call`.
- `provider_work_days` & `provider_special_days`: Provider working hours and override dates governing daily shift feasibility.

### Dependencies:
- Local Australian postcodes database (`app/services/routing/data/au_postcodes.db`): Sub-millisecond offline coordinate resolution.
- `TravelCalculationService` (`app/services/routing/travel_service.py`): Operational transit distance and duration calculation.

---

## 4. Core Workflows & Contracts

### 4.1 5-Segment Operational Window Breakdown
```mermaid
flowchart LR
    A["Inbound Transit<br/>(Origin -> Client)"] --> B["Pre-Buffer<br/>(outcall_buffer_before)"]
    B --> C["Client Service<br/>(service.duration)"]
    C --> D["Post-Buffer<br/>(outcall_buffer_after)"]
    D --> E["Onward Transit<br/>(Client -> Next/Base)"]
```

#### Formulas:
- **In-Call**:
  - `operational_window_start = client_start - buffer_before`
  - `operational_window_end = client_end + buffer_after`
- **Out-Call**:
  - `operational_window_start = client_start - outcall_buffer_before - inbound_travel_minutes`
  - `operational_window_end = client_end + outcall_buffer_after + outbound_travel_minutes`

### 4.2 Dynamic Itinerary Recalculation Flow (Phase 4)
```mermaid
sequenceDiagram
    participant Event as Mutation Event (Cancel/Reschedule/Create)
    participant Engine as Itinerary Recalculation Engine
    participant Travel as TravelCalculationService
    participant Alloc as Slot Allocation Sync
    participant Sentinel as Conflict Sentinel

    Event->>Engine: recalculate_provider_itinerary(provider_id, target_date)
    Engine->>Engine: Query active non-cancelled bookings (chronological)
    Engine->>Travel: Calculate transit from actual preceding waypoint
    Engine->>Engine: Evaluate feasibility (shift hours & preceding buffer)
    alt Feasible
        Engine->>Alloc: Atomically synchronize 15-minute slot slices (backward expansion)
        Engine->>Engine: Clear booking conflict flag
    else Infeasible
        Engine->>Sentinel: Flag booking with conflict reason
        Engine->>Sentinel: Return ItineraryConflict for staff audit
    end
    Engine->>Engine: Assert Billing Snapshot Invariant (fee unchanged)
```

### 4.3 Billing Snapshot Invariant
Under all circumstances during itinerary recalculation:
- `booking.chargeable_travel_fee` is strictly immutable.
- Operational leg modifications (such as backward expansion from 1 hour to 2 hours of transit due to cancellation of an intermediate booking) only adjust calendar blocking and operational allocations; client billing snapshots remain unchanged.

### 4.4 Backward-Chaining Slot Evaluation
To evaluate candidate start $T_{start}$:
1. Identify provider's latest preceding booking $B_{prev}$ on that date.
2. Calculate provider earliest free time: $T_{free} = B_{prev}.end + B_{prev}.post\_buffer$.
3. Compute required operational start: $T_{op\_start} = T_{start} - outcall\_buffer\_before - transit(Origin \rightarrow Client)$.
4. If $T_{op\_start} < T_{free}$:
   - Collision detected.
   - Forward shift candidate slot: $T_{next} = T_{free} + transit(Origin \rightarrow Client) + outcall\_buffer\_before$.
   - Align up to the next 15-minute boundary and continue scan.

---

## 5. Data Safety & Isolation

- **Multi-Tenant Isolation**: Every query filters by `tenant_id`. Slot allocations enforce `tenant_id` alignment.
- **Atomic Concurrency**: Concurrency conflicts raise `IntegrityError` on `uq_provider_slot_allocation`, mapped to HTTP 409 Conflict.
- **PII Protection**: Telemetry and audit logs record only aggregate operational metrics (zero client addresses, names, or phone numbers in logs).
- **Billing Snapshot Invariant**: The commercial fee agreed at checkout is strictly isolated from internal operational routing adjustments.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Reschedule Slot Allocation Synchronization (Resolved - DEF-01)**: Previously, staging new slot allocations under `autoflush=False` in `reschedule_allocations_for_booking` masked them from `recalculate_provider_itinerary`, causing duplicate allocation creation and 409 conflict crashes. Explicit `db.flush()` was added after `create_allocations_for_booking` to ensure immediate queryability before subsequent recalculations.
- **Multi-day transit spans**: Out-call appointments are currently constrained to a single calendar working day.
- **Real-Time Traffic Updates**: Transit calculations currently use deterministic road graph metrics; live traffic streaming hooks will feed into the operational window calculator in future iterations.

---

## 7. Verification & Testing Commands

Run Phase 3 & Phase 4 schedule, itinerary, projection, disruption engine, and conflict sentinel test suites:
```bash
.\.venv\Scripts\python.exe -m pytest tests/test_phase4_disruption_engine.py tests/test_phase3_schedule_itinerary.py tests/test_phase0_baseline_reproductions.py tests/test_dynamic_itinerary_phase4.py tests/test_itinerary_incall_conflicts.py -v
```

Run full operational window, Batch B1 availability/calendar, Phase B overlap juggling, and routing regression suite:
```bash
.\.venv\Scripts\python.exe -m pytest tests/test_phase_b_overlap_juggling.py tests/test_batch_b1_availability_calendar_p0.py tests/test_scheduling_constraints.py tests/test_scheduling_edge_cases.py tests/test_scheduling_intervals.py tests/test_multi_location_availability.py tests/test_booking_policies_remediation.py tests/test_slot_allocation_repair.py tests/test_appointment_workflow.py tests/test_dynamic_itinerary_phase4.py tests/test_operational_window_phase3.py tests/test_travel_service_phase2.py -v
```


## Booking and reply safety (remediation)

Widget creation serializes the selected provider, rechecks availability, and records slot/resource allocations and a booking event transactionally. Portal rescheduling and cancellation synchronize allocations and events with the application calendar; optional Google synchronization runs in the background. Other booking paths and shared-resource concurrency require independent verification.

When a client reply matches multiple active appointment cases, automatic action pauses and each case is escalated to staff review. Candidate cases are rechecked after asynchronous classification before automation acts.

SMS conversational booking matches tenant client identities using normalized sender phone numbers. Equivalent formats reuse the same client. Duplicate, inactive, missing-phone or mismatched conversation/proposal links require staff review; no shared client name is created. Booking names remain on each booking. The tenant-wide phone scan needs performance testing on large datasets.

### SMS reply post-model state checks

Late and reschedule SMS replies use the per-client PostgreSQL transaction guard for short decision phases. Model calls occur outside the guard; after each call the workflow reacquires it and reloads the conversation, case, booking, options and takeover state. A reply naming another appointment or person, multiple plausible bookings or an unclear choice among several offered times is routed for staff review. For this free-text workflow, another active booking for the same client and provider on either relevant local calendar day is considered potentially ambiguous, even when hours apart; cancelled bookings, other providers and distant dates do not create that ambiguity. The inbound message remains recorded.

A successful move and a staff-visible pending-confirmation notice commit together before confirmation drafting. Queueing the confirmation and its SMS quota reservation updates the notice to say the message is queued. Staff must check and dismiss that notice after every queued reschedule, including successful sends; this conservative manual step remains until delivery-aware automatic closure is implemented and verified. A failed or interrupted follow-up leaves staff a durable notice. Staff takeover or changed options suppress a stale draft. The event worker is required for notification delivery; these guarantees do not imply provider delivery or replay to disconnected staff.


### Guarded SMS arrival decisions

Affirmative SMS arrival phrases are evaluated in a short PostgreSQL transaction against confirmed bookings in the existing configured arrival window, scoped to the sender's client, tenant and provider. Per-client transaction guards and eligibility-write triggers serialize the arrival decision against booking, session, workflow, conversation and identity changes. The inbound message is committed first. A single match uses the canonical arrival transition; no match or multiple matches queues a neutral clarification and staff alert without choosing a booking. An unlinked sender is asked for the appointment time without creating or linking a client. Signed arrival links remain booking-bound. Guard failure or unsupported database routes the retained message for staff review; it does not establish availability of automatic check-in on SQLite.

The guard also protects the bounded late/reschedule reply phases described above. PostgreSQL statement, lock and idle transaction timeouts reduce some stalls but do not establish a total transaction deadline. Event delivery requires the dedicated stream worker. See `tests/test_sms_arrival_policy.py` and the isolated PostgreSQL webhook/concurrency probe for coverage; a representative production migration, voice call and workload checks remain outstanding.
