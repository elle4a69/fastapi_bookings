# Scheduling Engine & Cal.com Adapter (`app/services/scheduling`)

> **Google Calendar is outbound-only.** The application calendar, native working hours and manual blocks determine availability. Historical Google busy rows remain stored but are ignored; explicit user-initiated disconnect retains its existing cleanup behavior. New consent requests use the CalendarList read-only and events scopes; prior grants are not automatically revoked. Older inbound-import descriptions below are historical and do not describe current behavior.

This module defines the calendar calculation engine, provider availability matrix, discrete 15-minute slot allocation mechanism, double-booking collision prevention, and the headless Cal.com integration adapter for **FastAPI Bookings**.

---

## 1. Purpose & Scope

The Scheduling Engine owns:
- Computation of available appointment windows based on provider working hours, shift schedules, custom breaks, and blackout dates.
- Service buffer calculation (minimum buffer before and after appointments).
- Discrete 15-minute slot decomposition and database-level unique constraint collision enforcement (`uq_provider_slot_allocation`).
- Cal.com headless API federation via [calcom_adapter.py](file:///F:/Projects/fastapi_bookings/app/services/scheduling/calcom_adapter.py).
- Concurrency conflict resolution ensuring a deterministic "first-submit-wins" guarantee.

This module avoids holding long-lived in-memory locks or thread sleep pauses; all concurrency safety is anchored directly in database transaction isolation.

---

## 2. Architecture & Key Files

```mermaid
graph TD
    Client["Client / Widget / SMS"] --> SchedRouter["Availability / Booking Routers"]
    
    subgraph SchedCore["Scheduling Subsystem"]
        SchedSvc["app/services/scheduling_service.py"]
        SlotAllocSvc["app/services/slot_allocation_service.py"]
        CalCom["app/services/scheduling/calcom_adapter.py"]
    end

    subgraph DataModel["Persistence & Constraints"]
        WorkDays["ProviderWorkDay / ProviderSpecialDay"]
        Bookings["Booking (Status: PENDING, CONFIRMED)"]
        Allocations[("booking_slot_allocations (uq_provider_slot_allocation)")]
    end

    subgraph External["External Services"]
        CalComAPI["Cal.com API v1 (/slots, /bookings)"]
    end

    SchedRouter --> SchedSvc
    SchedSvc --> WorkDays
    SchedSvc --> Bookings
    SchedSvc -.-> CalCom
    CalCom <--> CalComAPI

    SchedRouter --> SlotAllocSvc
    SlotAllocSvc --> Allocations
```

### Key Files
- [calcom_adapter.py](file:///F:/Projects/fastapi_bookings/app/services/scheduling/calcom_adapter.py): Headless client connecting to Cal.com API with timeout management, slot retrieval, and booking hold fallbacks.
- [slot_allocation_service.py](file:///F:/Projects/fastapi_bookings/app/services/slot_allocation_service.py): Generator for 15-minute slot intervals, collision detection helper (`is_slot_allocation_conflict`), and audit/repair routines.
- [scheduling_service.py](file:///F:/Projects/fastapi_bookings/app/services/scheduling_service.py): Provider schedule calculator intersecting working days, blocked times, active bookings, and active tenant/provider `GoogleCalendarBusyBlock` intervals (when `GoogleCalendarConnection.sync_enabled=True`), with opt-in `enforce_min_notice: bool = False` (explicitly enabled at public/AI availability boundaries to enforce `TenantOperationalSettings.min_booking_notice_minutes`), `grid_anchor` 15-minute boundary snapping when `working_start` is clamped by `start_time` so offered slots remain stable across consecutive minutes, and `tenant_now(tenant_id, db)` virtual-clock support for sandbox tenants.
- [app/models/booking_slot_allocation.py](file:///F:/Projects/fastapi_bookings/app/models/booking_slot_allocation.py): SQLAlchemy model enforcing the unique constraint `(provider_id, slot_start)`.

---

## 3. Setup, Configuration & Dependencies

### Environment Variables
Configured in [app/core/config.py](file:///F:/Projects/fastapi_bookings/app/core/config.py):
```dotenv
CALCOM_API_KEY=cal_live_xxxxxxxx
CALCOM_BASE_URL=https://api.cal.com/v1
```

### Database Schema
- `provider_work_days`: Weekly operating hours (day of week 0-6, start/end times).
- `provider_special_days`: Date-specific overrides (holidays, special shifts).
- `blocked_times`: Manually blocked vacation or unavailability blocks.
- `booking_slot_allocations`: Durable 15-minute time slices. Unique index:
  ```sql
  CREATE UNIQUE INDEX uq_provider_slot_allocation ON booking_slot_allocations (provider_id, slot_start);
  ```

---

## 4. Core Workflows & Contracts

### 4.1 15-Minute Discrete Slot Allocation
Rather than storing appointments as floating start/end times that require expensive range overlap queries, appointments are sliced into 15-minute granules:
1. An appointment for Provider 1 from `10:00` to `11:00` (60 minutes) generates four discrete slots:
   - `10:00:00`
   - `10:15:00`
   - `10:30:00`
   - `10:45:00`
2. If buffers are configured (e.g., 15 minutes before or after), additional buffer slots are inserted.
3. Each slice is written to `booking_slot_allocations`.

```mermaid
sequenceDiagram
    autonumber
    participant ClientA as Client A (Req 1)
    participant ClientB as Client B (Req 2)
    participant Engine as Slot Allocation Service
    participant DB as Database (uq_provider_slot_allocation)

    par Concurrent Booking for 10:00 - 11:00
        ClientA->>Engine: Book Provider 1 (10:00 - 11:00)
        ClientB->>Engine: Book Provider 1 (10:00 - 11:00)
    end

    Engine->>DB: Begin TX A (Insert 10:00, 10:15, 10:30, 10:45)
    DB-->>Engine: TX A Committed Successfully

    Engine->>DB: Begin TX B (Insert 10:00, 10:15, 10:30, 10:45)
    DB-->>Engine: IntegrityError (uq_provider_slot_allocation violated!)
    Engine->>Engine: is_slot_allocation_conflict() -> True
    Engine-->>ClientB: HTTP 409 Conflict ("The selected time slot was just booked")
    Engine-->>ClientA: HTTP 200 OK (Booking Confirmed)
```

### 4.2 Cal.com Headless Integration Adapter
`CalComAdapter` exposes an asynchronous interface:
- `get_available_slots(event_type_id, start_time, end_time, time_zone)`: Retrieves available slots from Cal.com. If Cal.com times out or returns an error, the adapter logs the incident and returns an empty list gracefully.
- `create_booking(...)`: Posts confirmed bookings to the external Cal.com schedule.
- Supports external `httpx.AsyncClient` injection for connection reuse.

---

### 4.3 Multi-Location Topology & Availability Filtering (Phase 3)
When `location_id` is supplied to availability queries (`GET /availability` or `POST /availability`):
1. **Location Status & Isolation**: The target location must exist within the active `tenant_id` and have `active = True`. If inactive or not found, availability fails closed (returns an empty slot list).
2. **Provider Association Filtering**: Only practitioners associated with the specified location via the `location_providers` junction table are evaluated as candidate providers. Practitioners not linked to that location are excluded.
3. **Location-Scoped Operating Hours & Closures**:
   - `ProviderWorkDay`: Evaluates location-specific hours (`location_id == target_location_id`) before falling back to company-wide default operating hours (`location_id IS NULL`).
   - `ProviderSpecialDay`: Checks for location-specific closures/overrides (`location_id == target_location_id`) before company-wide overrides (`location_id IS NULL`).
4. **Location Blocked & Reserved Intervals**:
   - `BlockedTime` and `ReservedTime` checks clamp out unavailable slots if a block matches either:
     - Company-wide block (`provider_id IS NULL` and `location_id IS NULL`).
     - Location-wide block (`location_id == target_location_id`).
     - Provider-specific block matching the provider and either location-neutral or location-specific to `target_location_id`.
5. **TimeSlot Schema Output**: Every generated `TimeSlot` includes `location_id` reflecting the operating location.

---

## 5. Data Safety, Multi-Tenancy & PII Isolation

- **Tenant and Provider Scoping**: Work schedules and slot allocations are strictly scoped to the active `tenant_id` and `provider_id`. Slot conflicts cannot leak across providers or tenants.
- **Cross-Tenant Location & Provider Boundaries**: Providers cannot be associated with locations from other tenants (`LocationProvider` validation strictly enforces `provider.tenant_id == location.tenant_id`).
- **UTC Time Normalization & Tenant-Local Dates**: All timestamps are normalized to UTC via `normalize_to_utc()` before insertion into `booking_slot_allocations`, and `datetime` inputs to `get_available_slots` are converted to the tenant's local calendar date via `normalize_to_utc(date).astimezone(tenant_tz).date()` before building day boundaries.
- **Privacy in Concurrency Collisions**: When a conflict occurs, error details do not reveal the identity, phone number, or notes of the client who won the slot; only generic collision feedback is returned.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Historical Booking Migration**: Existing bookings created before discrete slot allocations must be backfilled using the slot audit/repair facility (`SlotAllocationAuditResult`). Follow-up: `audit_and_repair_slot_allocations` should also honor `Booking.ignore_buffers` on `in_call` bookings.
- **Distributed Clocks**: Cal.com integration depends on accurate clock synchronization (NTP) to ensure timezone conversions align with local clinic hours.

---

## 7. Verification & Testing Commands

Execute scheduling and concurrency test suites:
```powershell
# 1. Run First-Submit-Wins concurrency and race-condition tests
pytest tests/test_concurrency.py -v

# 2. Test scheduling intervals and service buffers
pytest tests/test_scheduling_intervals.py -v

# 3. Test multi-location availability filtering, operating hours & isolation
pytest tests/test_multi_location_availability.py -v

# 4. Test scheduling edge cases and boundary conditions
pytest tests/test_scheduling_edge_cases.py -v

# 5. Test Cal.com headless adapter and mock routes
pytest tests/test_calcom_adapter.py tests/test_calcom_router.py -v

# 6. Test slot allocation repair and backfill audit
pytest tests/test_slot_allocation_repair.py -v
```


## Google outbound-only behavior

The app never pulls Google events for availability. Google may mirror app booking create, update and cancellation when the staged outbound worker is enabled. The existing inbound worker flag is ignored. Legacy busy-block reads return an empty list; the former import action returns HTTP 410. No existing rows are deleted by this change.
