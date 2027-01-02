# Phase 7 Plan Audit: Two-Level Independent Review

**Plan Under Review:** `docs/booking_upgrade/PHASE7_IMPLEMENTATION_PLAN.md`  
**Baseline:** `main` @ `3e3f0ea4` | Alembic Head: `x9b0c1d2e329`  
**Overall Gate:** **APPROVED FOR IMPLEMENTATION (0 Blockers)**

---

## 1. Level 1 — Feasibility & Holistic Alternatives Audit

- **Verdict:** **`PASS`** (0 blockers)
- **Summary:**
  - Reuses existing backend services (`schedule_projection_service.project_provider_schedule`, `operations_policy_service.get_effective_policy`, `disruption_engine.preview_disruption_impact`, `scheduled_action_service.create_scheduled_action`, `lifecycle_correction_service.record_lifecycle_correction`), existing `/api/admin/booking-operations/*` REST endpoints, and existing admin SMS UI shells (`operational-settings-panel.tsx`, `appointment-workflows-tab.tsx`).
  - Correctly targets `app/services/business_assistant/tool_registry.py` (no separate `tool_executor.py` exists), preserves the 16-tool `VOICE_BUSINESS_ASSISTANT_TOOLS` schema untouched, and introduces zero new database migrations or parallel APIs.

---

## 2. Level 2 — Technical Plan Audit

- **Verdict:** **`PASS WITH FINDINGS`** (0 blockers, 4 non-blocking precision notes)
- **Required Precision Notes Incorporated for Implementation:**
  1. **ISO-8601 Datetime Parsing & Exception Rollback**:
     - Parse ISO-8601 string inputs (`due_at`, `expires_at`, `corrected_value`, `effective_at`) via `datetime.fromisoformat(...)` (and `date.fromisoformat(...)` for `target_local_date`) before calling `create_scheduled_action` or `record_lifecycle_correction`.
     - Wrap write tool execution in `try/except (DisruptionError, ValidationError, ValueError)` with explicit `db.rollback()` and fail-closed `{"status": "rejected", "reason": ...}` responses.
  2. **Boolean-Safe Integer Type Guards & Normalized `actor_role`**:
     - Guard all integer tool arguments with `isinstance(val, int) and not isinstance(val, bool)` (preventing Python `bool` subclassing `int` from bypassing type checks).
     - Pass `(user.role or "").lower()` as `actor_role` to `create_scheduled_action(...)`.
  3. **Strict `PUT /api/admin/booking-operations/policy` Payload Hygiene**:
     - In `frontend/src/pages/admin/sms/operational-settings-panel.tsx`, exclude `tenant_id`, `policy_version`, and `source` when constructing the `PUT /api/admin/booking-operations/policy` request body, because `OperationsPolicyUpdateRequest` enforces `ConfigDict(extra="forbid")` and would otherwise return HTTP `422`.
  4. **Zero-Console-Error Gate Runtime Preconditions**:
     - Ensure both the FastAPI backend (`localhost:7080`) and frontend dev server (`localhost:7070`) are running before executing `.\.venv\Scripts\python.exe scripts/verify_zero_console_errors.py`, and confirm `/api/admin/booking-operations/*` endpoints return `200 OK` under the `simplydemo` / `local-development-bypass` dev auth context.
