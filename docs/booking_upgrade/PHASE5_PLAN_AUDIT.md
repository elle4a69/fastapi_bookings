# Phase 5 Independent Plan Audit & Deliverable Inspection

## 1. Initial Audit Verdicts

| Audit Gate | Initial Verdict | Scope |
| :--- | :--- | :--- |
| **Level 1 — Feasibility & Holistic Alternatives Audit** | `PASS WITH FINDINGS` | Assessed `client_commitments` ledger necessity vs. `DisruptionParticipant` columns alone, `eta_cooldown_minutes` (`T-04`), zero cross-client disclosure, `R-15` conservative no-show staff escalation (`allow_no_show_auto_cancel=False`, `T-25`), and `R-17` row-lock parity on `public_mark_arrived`. |
| **Level 2 — Technical Plan Audit** | `FAIL` (2 blocking lock-ordering inversions; resolved below) | Assessed canonical lock ordering across `Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant`, `T-28` stale-offer supersession persistence across router transaction boundaries, `T-06` commitment-type/outcome validation, `eta_cooldown_minutes` query semantics, `SmsAccount`/`SmsConversation` resolution, `AI_AUTOMATED_INTENTS` parity, tenant checks, and `downgrade()` index cleanup. |

---

## 2. Blocking & Material Findings Resolved in `PHASE5_IMPLEMENTATION_PLAN.md`

All findings from Level 1 and Level 2 have been incorporated into [PHASE5_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE5_IMPLEMENTATION_PLAN.md), making the plan ready for Level 2 re-verification:

1. **Blocking Fix 1 — Canonical Lock Order (`Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant`)**:
   - `request_downstream_eta_or_pushback`: performs an unlocked read of `DisruptionCase.provider_id` first, then locks **`Provider` -> `DisruptionCase` -> `Booking`** (eliminating the `DisruptionCase -> Provider` inversion).
   - `record_client_negotiation_response`: performs an unlocked read of `DisruptionCase.provider_id` and `ClientCommitment.booking_id`, pre-locks `Resource(s)` via `_lock_resources_for_bookings` when `outcome == "accept"` may invoke `commit_disruption_plan`, and acquires locks strictly in **`Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant`** order (eliminating any `Resource` lock after `Booking`).
2. **Material Fix 2 — `T-28` Stale-Offer Supersession Persistence**:
   - When `booking.version != commitment.booking_version` or `plan.plan_version != commitment.plan_version`, `record_client_negotiation_response` marks `commitment.status = "superseded"`, runs `detect_or_update_disruption(...)`, and returns `NegotiationResponseResult(commitment=commitment, outcome="stale_superseded", ...)` without raising an exception.
   - `POST .../commitments/{commitment_id}/respond` commits (`db.commit()`) before returning HTTP `409 Conflict` (`JSONResponse`) so the `"superseded"` commitment row and re-evaluated plan are durably persisted.
3. **Material Fix 3 — `T-06` `commitment_type` vs. `outcome` Validation**:
   - Rejects `outcome in {"accept", "decline"}` on `commitment_type == "eta_request"` with `422 DisruptionValidationError`.
4. **Material Fix 4 — `eta_cooldown_minutes` (`T-04`)**:
   - Cooldown query checks `ClientCommitment.commitment_type.in_(["eta_request", "eta_reported"])` with `ClientCommitment.status.in_(["pending", "accepted"])` and `ClientCommitment.recorded_at >= cooldown_cutoff`, and `eta_report` always records an `"eta_reported"` ledger entry.
5. **Minor & Parity Fixes**:
   - `SmsAccount` resolution prefers `provider_id == case.provider_id` and falls back to `provider_id.is_(None)`.
   - `SmsConversation` resolution filters `deleted_at.is_(None)` and enforces `not is_blocked` / opt-out checks.
   - Added `"disruption_eta_request"` and `"disruption_pushback_offer"` to `AI_AUTOMATED_INTENTS` in `app/services/sms/communication_arbiter.py` (added to Phase 5 file allowlist).
   - Added `case.state in {"paused", "resolved", "closed"}` guard (`409`) to `record_client_negotiation_response`.
   - Added `_assert_user_tenant(current_user, tenant)` at entry of all 3 new endpoints in `app/api/routers/booking_operations.py`.
   - Updated `w8a9b0c1d228` `downgrade()` to explicitly drop all single-column `op.f("ix_client_commitments_*")` and composite indexes before `op.drop_table("client_commitments")`.
