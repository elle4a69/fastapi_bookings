# Phase 6 Independent Plan Audit & Deliverable Inspection

## 1. Initial Audit Verdicts

| Audit Gate | Initial Verdict | Scope |
| :--- | :--- | :--- |
| **Level 1 — Feasibility & Holistic Alternatives Audit** | `PASS WITH FINDINGS` | Assessed `booking_lifecycle_corrections` vs. mutating `bookings.actual_*` in place, `operator_scheduled_actions` durability vs. in-memory timers, `R-07` `_effective_room_end` precedence (`actual_end_time` -> `actual_start_time` -> legacy `room_details_sent_at`), `R-13`/`R-14` policy-window bounds and typed preconditions, and zero auto-reopen invariants (`T-15`, `T-16`). |
| **Level 2 — Technical Plan Audit** | `PASS WITH FINDINGS` (7 non-blocking refinements; resolved below) | Assessed service function signatures (`create_outbox_event`, `enqueue_outbound_message_transactional`), canonical lock ordering (`Provider -> Resource -> DisruptionCase -> Booking -> OperatorScheduledAction`), post-commit SSE broadcast ordering, savepoint `IntegrityError` handling for `idempotency_key` races, `arrival_service.py` alert suppression, and `cancel_booking` authority re-verification at execution time. |

---

## 2. Refinements Incorporated into `PHASE6_IMPLEMENTATION_PLAN.md`

All 7 findings from Level 1 and Level 2 have been incorporated into [PHASE6_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE6_IMPLEMENTATION_PLAN.md), leaving zero blockers for Phase 6 implementation:

1. **Signature Fix 1 (`create_outbox_event`)**:
   - In `lifecycle_correction_service.py`, `create_outbox_event(db, event_type="booking.lifecycle_corrected", payload={...}, tenant_id=tenant_id)` is called without `idempotency_key` (matching `app/services/outbox_service.py:13`).
2. **Signature Fix 2 (`enqueue_outbound_message_transactional`)**:
   - In `scheduled_action_service.py`, `enqueue_outbound_message_transactional(..., commit_metering=False)` is called without `commit` or `raise_on_error` (matching `app/services/sms/outbound_service.py:340`).
3. **Canonical Lock Order (`process_due_scheduled_actions`)**:
   - In Step 2, when `booking_id` is set, `resource_service.lock_resources_for_service(...)` is acquired *between* `Provider` and `Booking` (`Provider -> Resource -> DisruptionCase -> Booking -> OperatorScheduledAction`) so `BookingCommandService` never locks `Resource` after `Booking`.
4. **Post-Commit SSE Broadcast (`remind_operator`)**:
   - `arrival_event_broker.publish_tenant_event(...)` is deferred until **after** the stale-worker fence (`T-37`) and `db.commit()` succeed, preventing phantom SSE alerts on rolled-back or fenced executions.
5. **Savepoint `IntegrityError` Fallback**:
   - `idempotency_key` inserts in both `record_lifecycle_correction` and `create_scheduled_action` are wrapped in `with db.begin_nested():` + `except IntegrityError:` re-query so concurrent duplicate requests return idempotently (or `409` on payload mismatch).
6. **Arrival Service Hardening**:
   - `sess.deferred_ai_reply_due_at = None` is cleared alongside `deferred_wait_msg_due_at` when `field_name == "actual_start_time"`.
   - `process_repeated_arrival_alerts` is guarded with `booking.actual_start_time is None and booking.actual_end_time is None`.
7. **Authority Re-Check on `cancel_booking` Execution**:
   - `process_due_scheduled_actions` re-verifies `User.role` for `action.created_by_user_id` (alongside `policy.allow_no_show_auto_cancel`) at execution time and fails closed with `DisruptionAuthorityError` if the user is missing or their staff role was revoked.
