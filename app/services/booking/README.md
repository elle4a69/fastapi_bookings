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
- **Native Late-Client Appointment Monitor & Atomic Operational Reschedule (`appointment_workflow_service.py`)**: Port 3 async 15s-throttled late-client monitor (Stage 1 `-15m` duplicate reminder removed) with per-tenant opt-in, 45s atomic SQL lease committed before OpenAI calls, `user_assistant_ai_enabled` gating in `handle_user_enquiry_message` (returning `assistant_message=None, ai_enabled=False` when disabled without calling OpenAI), fail-closed first-person sole-operator SMS drafting & structured JSON reply classification (`httpx.AsyncClient`), autonomous reschedule with `in_call`-only buffer override, `_find_alternative_slots` conflict negotiation via `scheduling_service.compute_availability`, Arrival v2 dual check-in resolution, full `cancel_booking` parity, and persistent phone-redacted `AppointmentAssistantMessage` thread.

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
├── appointment_workflow_service.py # Autonomous appointment monitoring, ETA parsing, fail-closed SMS escalation & atomic reschedule
└── README.md                    # Living architectural documentation
```

### Key Modules & Symbols:
- [`recalculate_provider_itinerary`](file:///f:/Projects/fastapi_bookings/app/services/booking/itinerary_service.py): Core entry point for daily provider itinerary recomputation. Rebuilds chronological legs, evaluates feasibility against provider shift hours and turnaround buffers, atomically expands/synchronizes slot slices, and flags conflicts.
- [`get_provider_itinerary_conflicts`](file:///f:/Projects/fastapi_bookings/app/services/booking/itinerary_service.py): Retrieves active flagged itinerary conflicts across provider schedules.
- [`OperationalWindow`](file:///f:/Projects/fastapi_bookings/app/services/booking/operational_window.py): Dataclass encapsulating the 5 chronological segments, operational boundaries, and JSON serialization.
- [`OperationalWindowCalculator`](file:///f:/Projects/fastapi_bookings/app/services/booking/operational_window.py): Domain service calculating transit durations, buffer intervals, and canonical ownership.
- [`get_available_slots`](file:///f:/Projects/fastapi_bookings/app/services/booking/availability_service.py): Primary availability entrypoint accepting `service_mode`, `client_suburb`, and `service_address`.
- [`evaluate_outcall_day_slots`](file:///f:/Projects/fastapi_bookings/app/services/booking/availability_service.py): High-performance slot evaluation engine with backward chaining and forward candidate shifting.
- [`create_allocations_for_booking`](file:///f:/Projects/fastapi_bookings/app/services/booking/slot_allocation_service.py): Atomically commits `BookingSlotAllocation` rows spanning the operational window.
- [`is_slot_allocation_conflict`](file:///f:/Projects/fastapi_bookings/app/services/booking/slot_allocation_service.py): Identifies PostgreSQL (`23505`) and SQLite unique constraint violations on `uq_provider_slot_allocation`.
- [`reschedule_booking_atomically`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Locks `Provider` (`with_for_update()`), validates `BlockedTime`, supports `in_call`-only `ignore_buffers` override, resets active `SmsArrivalSession` timers, executes slot/resource/itinerary updates inside `db.begin_nested()` savepoint, preserves `BookingStatus.CONFIRMED`, and emits `OutboxEvent("booking.rescheduled")` + `calendar_refresh` SSE.
- [`process_appointment_workflow_tick`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Async 15s-throttled monitoring tick over confirmed bookings in `[grace_minutes, no_show_threshold + 5]` past start time with per-tenant opt-in, 45s atomic SQL lease, pre-outreach ETA scan, Arrival v2 cross-suppression, no-show escalation (`resolved_no_show`, never auto-cancels), and fail-closed OpenAI SMS drafting.
- [`handle_client_workflow_reply`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Async fail-closed OpenAI structured JSON reply classifier (`running_late | accept_alternative | cancel | arrived | unclear`), autonomous reschedule with `/a/{code}` confirmation SMS, `_find_alternative_slots` conflict negotiation, and 1-tap operator escalations.
- [`has_active_appointment_workflow_case`](file:///f:/Projects/fastapi_bookings/app/services/booking/appointment_workflow_service.py): Hard-stop guard queried by SMS inbound and AI orchestration pipelines to suppress autonomous AI replies while an active appointment workflow case is open.
- [`confirm_sms_booking_proposal`](file:///f:/Projects/fastapi_bookings/app/services/booking/conversational_booking_service.py): Atomically confirms an `SmsBookingProposal` into a `Booking` + `OutboxEvent("booking.created")` (supports `require_cross_turn=False` for single-step live autopilot booking after live availability tool verification), invokes `enqueue_booking_confirmation_sms(db, booking)`, triggers non-blocking outbound Google Calendar sync (`safe_sync_booking_to_google_calendar`), and returns `confirmation_sms_enqueued` so `ai_orchestrator.py` short-circuits duplicate LLM replies only when a confirmation SMS was actually enqueued.

---

## 3. Setup, Configuration & Dependencies

### Database Tables:
- `booking_slot_allocations`: Enforces `UniqueConstraint("provider_id", "slot_start", name="uq_provider_slot_allocation")`.
- `bookings`: Stores appointment record with visible `start_time`, `end_time`, `service_mode`, `client_suburb`, `service_address`, `has_itinerary_conflict`, and `itinerary_conflict`.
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

Run Phase 4 dynamic itinerary and conflict sentinel test suite:
```bash
py -3.11 -m pytest tests/test_dynamic_itinerary_phase4.py -v
```

Run full operational window, Batch B1 availability/calendar, and routing regression suite:
```bash
.\.venv\Scripts\python.exe -m pytest tests/test_batch_b1_availability_calendar_p0.py tests/test_scheduling_constraints.py tests/test_scheduling_edge_cases.py tests/test_scheduling_intervals.py tests/test_multi_location_availability.py tests/test_booking_policies_remediation.py tests/test_slot_allocation_repair.py tests/test_appointment_workflow.py tests/test_dynamic_itinerary_phase4.py tests/test_operational_window_phase3.py tests/test_travel_service_phase2.py -v
```
