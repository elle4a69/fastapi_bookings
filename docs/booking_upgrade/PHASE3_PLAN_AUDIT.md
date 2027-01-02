# Phase 3 Independent Plan Audit & Deliverable Inspection

## 1. Audit Verdicts

| Audit Gate | Verdict | Scope |
| :--- | :--- | :--- |
| **Level 1 — Feasibility & Holistic Alternatives Audit** | `PASS WITH FINDINGS` | Challenged problem scope, persisted `ignore_buffers` vs. ad-hoc bypasses, unified `BookingCommandService` routing in `reschedule_booking_atomically`, read-only minute-level projection vs. 15-minute `BookingSlotAllocation` buckets, and worker topology deduplication. |
| **Level 2 — Technical Plan Audit** | `PASS WITH FINDINGS` | Assessed Alembic `t5d6e7f8a925 -> u6e7f8a9b026` parity, `ignore_buffers` gating/reset across `create_booking` / `reschedule_booking` / `update_booking_details`, `get_provider_itinerary_conflicts` timezone fallback, shared base-location helper reuse, and `docker-compose.prod.yml` service parity. |

## 2. Audit Findings & Phase 3 Plan Incorporations

All findings from Level 1 and Level 2 have been incorporated into [PHASE3_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE3_IMPLEMENTATION_PLAN.md):

1. **`ignore_buffers` Gating, Reset & Duplicate Recalculation Removal (`booking_command_service.py` & `appointment_workflow_service.py`)**:
   - In `booking_command_service.py:801-817` (`reschedule_booking`), both `buf_before, buf_after = 0, 0` and `operational_window_start`/`operational_window_end` overrides are gated on `booking.ignore_buffers` (`bool(ignore_buffers) and not is_outcall`), and `booking.ignore_buffers` is reset to `False` when later rescheduled without `ignore_buffers=True`. The same `not is_outcall` guard is applied in `create_booking` (`line 473`) and `update_booking_details` (forcing `ignore_buffers=False` if `service_mode` transitions to `out_call`).
   - In `appointment_workflow_service.py:4041-4104`, both the duplicated `else:` branch and the redundant `recalculate_provider_itinerary` calls after `BookingCommandService.reschedule_booking` are removed since `BookingCommandService` already invokes `_recalculate_affected_itineraries`.
   - `slot_allocation_service.py:344-381` (`audit_and_repair_slot_allocations`) is recorded as a known follow-up to select `b.ignore_buffers` in repair sweeps.
2. **`get_provider_itinerary_conflicts` Timezone Fallback (`itinerary_service.py:595-620`)**: Resolves `tenant_tz` via `_resolve_provider_timezone` when `tenant_id is None and provider_id is not None`.
3. **Shared Base-Location Helper (`R-10`)**: Extracts `resolve_provider_base_location(provider)` in `itinerary_service.py` and reuses it in `schedule_projection_service.py` instead of duplicating origin resolution.
4. **`docker-compose.prod.yml` Parity (`R-14`)**: Configures `generic-outbox-worker` with full parity with `sms-worker` (`build: {context: ., dockerfile: Dockerfile}`, `env_file: [{path: .env, required: false}]`, `PYTHONUNBUFFERED=1`, `APP_ENV=production`).
