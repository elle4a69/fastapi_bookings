# Phase 7 Implementation Plan: Native Operator Settings & Disruption UI + Business Assistant Operational Tools

## 1. Objective & Scope

Deliver Phase 7 of the FastAPI Bookings Upgrade (**Spec §§8.7, 12**) on top of Phases 1–6 (`main` @ `3e3f0ea4`, Alembic head `x9b0c1d2e329`), implementing:

1. **Business Assistant Operational Tools (`app/services/business_assistant/tool_registry.py`)**:
   - Add a modular `"booking_operations"` tool pack (`BOOKING_OPERATIONS_TOOLS`) to `ALL_TOOL_PACKS` and `ALL_BUSINESS_ASSISTANT_TOOLS` for text-chat Business Assistant sessions while keeping the 16-tool `VOICE_BUSINESS_ASSISTANT_TOOLS` (`_CANONICAL_VOICE_TOOL_NAMES`) set untouched.
   - Expose 5 scoped, allowlisted, tenant-isolated tools:
     - `get_today_operations_snapshot` (read-only)
     - `list_active_disruptions` (read-only)
     - `preview_disruption_impact` (read-only)
     - `schedule_operator_action` (RBAC-gated write)
     - `record_lifecycle_correction` (RBAC-gated write)
   - Zero unrestricted DB, shell, Git, or raw carrier access.
2. **Frontend Admin UI Extensions**:
   - **`frontend/src/pages/admin/sms/operational-settings-panel.tsx`**: Surface all **21 `BookingOperationsPolicy` settings** wired live to `GET /api/admin/booking-operations/policy` and `PUT /api/admin/booking-operations/policy` with live `policy_version` badge, validation bounds, and explicit save/error feedback.
   - **`frontend/src/pages/admin/sms/appointment-workflows-tab.tsx`**: Add a live **Disruptions & Scheduled Actions** panel wired to `/api/admin/booking-operations/disruptions*` and `/api/admin/booking-operations/scheduled-actions*` (active cases, participants, ranked plans, `approve`/`pause`/`resume`/`escalate`/`close` actions, and scheduled actions list + cancel).
3. **Living Documentation & Verification**:
   - Update `frontend/src/pages/admin/sms/README.md`, `app/services/business_assistant/README.md`, and `docs/booking_upgrade/README.md`.
   - Add `tests/test_phase7_operator_tools.py`, run `npm run build` in `frontend/`, and pass `scripts/verify_zero_console_errors.py` and `scripts/verify_living_docs.py`.

---

## 2. Business Assistant Operational Tools (`app/services/business_assistant/tool_registry.py`)

> **Codebase Note:** Tool schemas and execution dispatch both live in `app/services/business_assistant/tool_registry.py` (`BusinessAssistantToolRegistry.schemas` and `BusinessAssistantToolRegistry.execute`); there is no separate `tool_executor.py` module. `BusinessAssistantService` (`app/services/business_assistant/service.py`) instantiates `BusinessAssistantToolRegistry(..., packs=ALL_TOOL_PACKS)` for text-chat turns.

### 2.1 Pack Registration & Voice Schema Preservation

- Define `BOOKING_OPERATIONS_TOOLS: tuple[dict[str, Any], ...]` in `app/services/business_assistant/tool_registry.py`.
- Include `*BOOKING_OPERATIONS_TOOLS` in `ALL_BUSINESS_ASSISTANT_TOOLS`.
- Add `"booking_operations"` to `ALL_TOOL_PACKS` and handle `"booking_operations" in self._packs` inside `BusinessAssistantToolRegistry.schemas`.
- **Do NOT modify `_CANONICAL_VOICE_TOOL_NAMES` or `VOICE_BUSINESS_ASSISTANT_TOOLS`** (remains strictly 16 tools).

### 2.2 Tenant & RBAC Helper (`_resolve_authorized_operator`)

Before executing write tools (`schedule_operator_action`, `record_lifecycle_correction`), resolve the calling user from `self._adapters._db`, `self._adapters._tenant_id`, and `self._adapters._user_id`:
- Query `User` where `User.id == user_id` and `User.deleted_at.is_(None)` (if `deleted_at` exists) / `User.is_active.is_(True)`.
- Enforce tenant membership: `getattr(user, "is_platform_owner", False)` or `user.tenant_id == tenant_id`.
- Enforce RBAC matching `app/api/routers/booking_operations.py`: `(user.role or "").lower() in {"owner", "admin", "manager"}`.
- Fail closed with `{"status": "rejected", "reason": "..."}` if missing, inactive, cross-tenant, or unauthorized.

### 2.3 Tool Specifications & Contracts

1. **`get_today_operations_snapshot`** *(Strictly Read-Only)*
   - **Parameters**:
     - `provider_id`: `integer` (optional). If provided, verify `Provider.id == provider_id`, `Provider.tenant_id == tenant_id`, `Provider.deleted_at.is_(None)`. If omitted, query up to 20 active providers for `tenant_id`.
     - `target_local_date`: `string` (optional, `YYYY-MM-DD`). Defaults to today in the tenant's local timezone (`ZoneInfo(tenant.timezone)`).
   - **Execution**:
     - For each target provider, call `get_effective_policy(db, tenant_id=tenant_id, provider_id=provider.id)` and `project_provider_schedule(db, provider_id=provider.id, target_date=resolved_date)`.
     - Return `{"status": "ok", "target_local_date": ..., "providers": [...]}` containing policy summary (`autonomy_level`, `policy_version`, `delay_intervention_threshold_minutes`), working-day/shift bounds, `total_predicted_wait_minutes`, `forecast_overlaps`, and projected appointments (booking IDs, times, modes, predicted wait — zero customer PII).
   - **Error Handling**: Invalid date format or unknown/cross-tenant `provider_id` returns `{"status": "rejected", "reason": "..."}`.

2. **`list_active_disruptions`** *(Strictly Read-Only)*
   - **Parameters**:
     - `state`: `string` (optional filter, e.g., `"open"`, `"awaiting_consent"`, `"paused"`, `"escalated"`).
     - `provider_id`: `integer` (optional).
     - `target_local_date`: `string` (optional, `YYYY-MM-DD`).
     - `limit`: `integer` (`1..50`, default `20`).
   - **Execution**:
     - Query `DisruptionCase` filtered strictly by `DisruptionCase.tenant_id == tenant_id`.
     - If `state` is provided, filter `DisruptionCase.state == state`; otherwise exclude terminal states (`closed`, `resolved`) or return active cases ordered by `updated_at.desc(), id.desc()`.
     - Return `{"status": "ok", "disruptions": [...], "total": ...}` with case ID, `provider_id`, `target_local_date`, `state`, `trigger_source`, `policy_version`, `escalation_reason`, `paused_at`, `created_at`, `updated_at`.

3. **`preview_disruption_impact`** *(Strictly Read-Only)*
   - **Parameters**:
     - `provider_id`: `integer` (required).
     - `target_local_date`: `string` (required, `YYYY-MM-DD`).
     - `trigger_booking_id`: `integer` (optional).
     - `simulated_delay_minutes`: `integer` (optional, `0..240`).
   - **Execution**:
     - Call `disruption_engine.preview_disruption_impact(db, tenant_id=tenant_id, provider_id=provider_id, target_local_date=parsed_date, trigger_booking_id=trigger_booking_id, simulated_delay_minutes=simulated_delay_minutes)`.
     - Serialize `appointments` and `candidate_plans` (`plan_key`, `feasible`, `hard_constraint_violations`, `score_tuple`, `rationale`, `steps`) cleanly to JSON-compatible dicts.
     - Catch `DisruptionError` and return `{"status": "rejected", "reason": str(exc)}`.

4. **`schedule_operator_action`** *(RBAC-Gated Write)*
   - **Parameters**:
     - `action_type`: `string` enum `["send_eta_request", "send_booking_message", "reevaluate_disruption", "remind_operator", "cancel_booking", "reschedule_booking"]` (required).
     - `due_at`: `string` ISO-8601 datetime (required).
     - `idempotency_key`: `string` (`1..128` chars, required).
     - `provider_id`: `integer` (optional).
     - `booking_id`: `integer` (optional).
     - `disruption_case_id`: `integer` (optional).
     - `expires_at`: `string` ISO-8601 datetime (optional).
     - `preconditions`: `object` (optional, validated against `ScheduledActionPreconditions`).
     - `payload`: `object` (optional).
     - `expected_booking_version`: `integer` (optional).
   - **Execution**:
     - Enforce `_resolve_authorized_operator()` (`owner`/`admin`/`manager` in `tenant_id`).
     - Validate `preconditions` via `ScheduledActionPreconditions(**(preconditions or {})).model_dump()`.
     - Call `scheduled_action_service.create_scheduled_action(..., tenant_id=tenant_id, created_by_user_id=user.id, actor_role=user.role)`, `db.commit()`, `db.refresh(action)`.
     - On `DisruptionError` or validation error, `db.rollback()` and return `{"status": "rejected", "reason": str(exc)}`.

5. **`record_lifecycle_correction`** *(RBAC-Gated Write)*
   - **Parameters**:
     - `booking_id`: `integer` (required).
     - `field_name`: `string` enum `["actual_arrival_time", "actual_start_time", "actual_end_time"]` (required).
     - `corrected_value`: `string` ISO-8601 datetime (required).
     - `reason`: `string` (`1..1000` chars, required).
     - `idempotency_key`: `string` (`1..128` chars, required).
     - `effective_at`: `string` ISO-8601 datetime (optional).
     - `expected_version`: `integer` (optional).
   - **Execution**:
     - Enforce `_resolve_authorized_operator()` (`owner`/`admin`/`manager` in `tenant_id`).
     - Call `lifecycle_correction_service.record_lifecycle_correction(..., tenant_id=tenant_id, actor_user_id=user.id)`, `db.commit()`, `db.refresh(correction)`.
     - On `DisruptionError` or validation error, `db.rollback()` and return `{"status": "rejected", "reason": str(exc)}`.

---

## 3. Frontend Admin UI Extensions

### 3.1 `frontend/src/pages/admin/sms/operational-settings-panel.tsx`

Add a **Booking Operations Policy** card wired live to `GET /api/admin/booking-operations/policy` and `PUT /api/admin/booking-operations/policy` using `apiClient` / `authenticatedAdminFetch` (matching the existing panel's auth pattern).

- **Header & Status**:
  - Live `policy_version` badge (`v{policy_version} · {source}` where `source` is `tenant_default` / `provider_override` / `stack_default`).
  - Dedicated `Save Policy` button with loading/saving spinner and fail-closed `toast.success` / `toast.error` feedback (zero silent fallbacks or mock defaults).
- **All 21 `BookingOperationsPolicy` Fields** (matching `OperationsPolicyResponse` & `OperationsPolicyUpdateRequest` in `app/schemas/booking_operations.py`):
  1. `autonomy_level` (`select`: `observe`, `propose`, `auto_notify`, `auto_reschedule_with_consent`)
  2. `delay_intervention_threshold_minutes` (`number`, `1..180`)
  3. `delay_threshold_strict_gt` (`Switch`)
  4. `max_auto_pushback_minutes` (`number`, `0..240`)
  5. `max_affected_bookings` (`number`, `1..20`)
  6. `planning_horizon_scope` (`select`: `local_day`)
  7. `require_explicit_client_consent` (`Switch`)
  8. `allow_no_show_auto_cancel` (`Switch`)
  9. `allow_shortened_service` (`Switch`)
  10. `allow_provider_reassignment` (`Switch`)
  11. `eta_cooldown_minutes` (`number`, `1..240`)
  12. `checkin_window_before_minutes` (`number`, `0..240`)
  13. `checkin_window_after_minutes` (`number`, `0..240`)
  14. `no_show_threshold_minutes` (`number`, `5..240`)
  15. `wait_initial_debounce_seconds` (`number`, `0..600`)
  16. `wait_followup_debounce_seconds` (`number`, `0..600`)
  17. `arrival_followup_minutes` (`number`, `0..60`)
  18. `service_end_warning_minutes` (`number`, `0..60`)
  19. `manual_takeover_minutes` (`number`, `1..480`)
  20. `scheduled_action_min_seconds` (`number`, `5..3600`)
  21. `scheduled_action_max_days` (`number`, `1..30`)

### 3.2 `frontend/src/pages/admin/sms/appointment-workflows-tab.tsx`

Add a live **Disruptions & Scheduled Actions** panel wired via `apiClient` to `/api/admin/booking-operations/*`:

- **Disruption Cases Section**:
  - Load `GET /api/admin/booking-operations/disruptions` alongside `loadWorkspace`.
  - Display active/recent disruption cases (`id`, `provider_id`, `target_local_date`, `state` badge, `trigger_source`, `policy_version`, `escalation_reason`).
  - Clicking/expanding a case loads `GET /api/admin/booking-operations/disruptions/{case_id}` to display:
    - **Participants**: `booking_id`, `role`, `original_start_time` -> `projected_start_time` / `proposed_start_time`, `predicted_wait_minutes`, `consent_status`.
    - **Ranked Candidate Plans**: `plan_version`, `feasible` badge, `hard_constraint_violations_json`, `score_tuple_json`, `rationale`, `steps_json`, `status`.
  - **Operator Action Controls** (`POST /api/admin/booking-operations/disruptions/{case_id}/actions`):
    - `Approve Plan` (`action: "approve"`, `expected_plan_version`, `plan_id`) on feasible candidate/selected plans
    - `Pause` (`action: "pause"`) / `Resume` (`action: "resume"`)
    - `Escalate` (`action: "escalate"`)
    - `Close` (`action: "close"`)
    - `Replan` (`action: "replan"`)
    - Explicit loading state and `toast.error` on 4xx/5xx.
- **Durable Scheduled Actions Section**:
  - Load `GET /api/admin/booking-operations/scheduled-actions?limit=50`.
  - Display each action (`id`, `action_type`, `status` badge, `due_at`, `booking_id`, `disruption_case_id`, `skip_or_error_reason`).
  - `Cancel` button on `pending` actions calling `DELETE /api/admin/booking-operations/scheduled-actions/{action_id}` with refresh and toast feedback.

---

## 4. Living Documentation Updates

Update the following Rule 10 living documents in the same turn as implementation:
- `app/services/business_assistant/README.md`: Document the `"booking_operations"` pack and 5 operational tools while noting `VOICE_BUSINESS_ASSISTANT_TOOLS` remains at 16 tools.
- `frontend/src/pages/admin/sms/README.md`: Document the 21-field `BookingOperationsPolicy` panel in `operational-settings-panel.tsx` and the Disruptions & Scheduled Actions panel in `appointment-workflows-tab.tsx`.
- `docs/booking_upgrade/README.md`: Add Phase 7 plan/audit links and verification command.

---

## 5. Verification Plan

1. **Backend Unit & Integration Tests (`tests/test_phase7_operator_tools.py`)**:
   - Verify `ALL_BUSINESS_ASSISTANT_TOOLS` includes all 5 new tools while `len(VOICE_BUSINESS_ASSISTANT_TOOLS) == 16` remains unchanged.
   - Verify `get_today_operations_snapshot`, `list_active_disruptions`, and `preview_disruption_impact` are strictly read-only, tenant-isolated (cross-tenant `provider_id` / cases rejected or invisible), and match `project_provider_schedule` / `preview_disruption_impact` outputs.
   - Verify `schedule_operator_action` and `record_lifecycle_correction` enforce `owner`/`admin`/`manager` RBAC + tenant isolation, persist real `OperatorScheduledAction` / `BookingLifecycleCorrection` rows, and fail closed on invalid inputs/versions.
   - Run: `.\.venv\Scripts\python.exe -m pytest tests/test_phase7_operator_tools.py -v`
2. **Frontend Build**:
   - Run `npm run build` in `frontend/` (TypeScript + Vite production bundle).
3. **Universal Frontend Zero-Console-Error Gate**:
   - Ensure backend and frontend dev servers are running on their expected ports (`localhost:7070` / `localhost:7080`), then run:
   - `.\.venv\Scripts\python.exe scripts/verify_zero_console_errors.py`
   - Assert exit code `0`, zero `console.error`, zero `pageerror`, and zero 4xx/5xx network failures across all routes including `/admin/sms-assistant`.
4. **Living Documentation Gate**:
   - Run: `.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/business_assistant/README.md --path frontend/src/pages/admin/sms/README.md --path docs/booking_upgrade/README.md`

---

## 6. Phase 7 File Allowlist & Rollback Notes

### 6.1 Changed-File Allowlist
- `app/services/business_assistant/tool_registry.py`
- `frontend/src/pages/admin/sms/operational-settings-panel.tsx`
- `frontend/src/pages/admin/sms/appointment-workflows-tab.tsx`
- `tests/test_phase7_operator_tools.py`
- `app/services/business_assistant/README.md`
- `frontend/src/pages/admin/sms/README.md`
- `docs/booking_upgrade/README.md`
- `docs/booking_upgrade/PHASE7_IMPLEMENTATION_PLAN.md`
- `docs/booking_upgrade/PHASE7_PLAN_AUDIT.md`

### 6.2 Rollback Notes
- Phase 7 introduces **zero database migrations** and **zero changes to `VOICE_BUSINESS_ASSISTANT_TOOLS`** or existing booking-operations REST endpoints.
- Rolling back Phase 7 is a clean `git revert` of the Phase 7 commit(s), restoring `tool_registry.py`, the two frontend SMS admin components, tests, and docs with zero schema downgrade required.
