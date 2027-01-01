# Phase 2 Implementation Plan: Central Communication Intent & Dispatch Gate (`R-01`, `R-08`, `R-11`, `R-12`, `R-18`)

## 1. Objective

Eliminate stale, out-of-order, and uncoordinated outbound SMS/notification dispatches, close the post-commit confirmation SMS gap, and bring `SmsOutboundJob` / `SmsAiJob` / `OutboxEvent` to schema and lease-execution parity by introducing:
1. An **additive Alembic migration** (`t5d6e7f8a925`) off `s4c5d6e7f824` adding `correlation_id`, `lease_owner`, `next_attempt_at`, `max_attempts`, and booking/intent expectation columns.
2. A **universal dispatch-time Communication Arbiter** (`app/services/sms/communication_arbiter.py`) evaluating booking state, version, start time, manual takeover, and newer staff replies under the fenced job lock immediately before carrier dispatch (`R-01`, `R-11`).
3. **Transactional confirmation SMS atomicity** (`R-08`) across `bookings.py`, `public_bookings.py`, and `conversational_booking_service.py` via `commit=False, raise_on_error=True` before `db.commit()`.
4. **Delivery-aware closure of `reschedule_confirmation_pending` alerts** (`R-12`) across `appointment_workflow_service.py`, `outbox_worker.py`, and `sms_webhooks.py`.
5. **SMS Outbox parity** (`R-18`) separating `next_attempt_at` from `lease_expires_at`, enforcing `max_attempts`, recording `lease_owner`, and using a consistent UTC `now` clock.

---

## 2. Additive Alembic Migration (Off `s4c5d6e7f824`)

**Revision file:** `alembic/versions/t5d6e7f8a925_add_sms_communication_intent_and_outbox_parity.py` (`down_revision = "s4c5d6e7f824"`).

### Schema Additions

- **`sms_outbound_jobs` (`app/models/sms_outbox.py`)**:
  - `correlation_id`: `String(64)`, `nullable=True`, `index=True`
  - `lease_owner`: `String(128)`, `nullable=True`
  - `next_attempt_at`: `DateTime(timezone=True)`, `nullable=True`, `index=True`
  - `max_attempts`: `Integer`, `nullable=False`, `default=5`, `server_default=text("5")`
  - `intent_type`: `String(64)`, `nullable=True`
  - `expected_booking_id`: `Integer`, `ForeignKey("bookings.id", ondelete="SET NULL")`, `nullable=True`, `index=True`
  - `expected_booking_version`: `Integer`, `nullable=True`
  - `expected_booking_status`: `String(32)`, `nullable=True`
  - `expected_booking_start_at`: `DateTime(timezone=True)`, `nullable=True`
  - `dispatch_disposition`: `String(32)`, `nullable=True` (`"approved"` | `"suppressed"` | `"deferred"`)
  - `suppression_reason`: `String(128)`, `nullable=True`
- **`sms_ai_jobs` (`app/models/sms_outbox.py`)**:
  - `correlation_id`: `String(64)`, `nullable=True`
  - `lease_owner`: `String(128)`, `nullable=True`
  - `lease_token`: `String(36)`, `nullable=True`
  - `retry_count`: `Integer`, `nullable=False`, `default=0`, `server_default=text("0")`
- **`outbox_events` (`app/models/outbox.py`)**:
  - `correlation_id`: `String(64)`, `nullable=True`

### `alembic/env.py` Bootstrap & PostgreSQL / SQLite Parity
- Update `app/models/sms_outbox.py` and `app/models/outbox.py` **in lockstep** with the migration so `alembic/env.py` empty-database bootstrap (`Base.metadata.create_all()` + 4 legacy revisions + `stamp(head)`) produces the exact same schema as incremental `alembic upgrade head` from `s4c5d6e7f824`.
- Use `op.add_column` with `server_default=sa.text("5")` (`max_attempts`) and `server_default=sa.text("0")` (`retry_count`) so both SQLite `ALTER TABLE` and PostgreSQL `ALTER TABLE` succeed without table rewrites or `NOT NULL` backfill errors.
- `downgrade()` cleanly drops all added indexes and columns in reverse order (`outbox_events.correlation_id`, `sms_ai_jobs.*`, `sms_outbound_jobs.*`).

---

## 3. Universal Dispatch-Time Communication Arbiter (`app/services/sms/communication_arbiter.py`)

### Decision Contract
Define `DispatchDecision`:
- `disposition`: `"approve" | "suppress" | "defer"`
- `reason`: `Optional[str] = None`
- `defer_until`: `Optional[datetime] = None`

Define `evaluate_outbound_dispatch(db: Session, job: SmsOutboundJob, message: SmsMessage, conversation: SmsConversation, *, now: Optional[datetime] = None) -> DispatchDecision`:

1. **Booking Expectation & Lifecycle Checks** (when `job.expected_booking_id is not None`):
   - Query `Booking` scoped by `Booking.id == job.expected_booking_id` and `Booking.tenant_id == message.tenant_id`.
   - If `booking is None`: return `DispatchDecision("suppress", reason="expected_booking_missing")`.
   - Normalize `booking_status` (`getattr(booking.status, "value", booking.status)` uppercase string).
   - If `booking_status in {"CANCELLED", "NO_SHOW", "COMPLETED"}`: return `DispatchDecision("suppress", reason=f"booking_terminal:{booking_status.lower()}")`.
   - If `job.expected_booking_status` is set and `booking_status != job.expected_booking_status.upper()`: return `DispatchDecision("suppress", reason="booking_status_changed")`.
   - If `job.expected_booking_version is not None` and `booking.version != job.expected_booking_version`: return `DispatchDecision("suppress", reason="booking_version_changed")`.
   - If `job.expected_booking_start_at is not None` and `_as_utc(booking.start_time) != _as_utc(job.expected_booking_start_at)`: return `DispatchDecision("suppress", reason="booking_start_time_changed")`.

2. **Manual Takeover & Newer Staff Reply Checks (`T-21`)**:
   - Manual staff messages (`message.author_type == "staff"`) are **never** suppressed by takeover or newer-staff-reply rules.
   - For AI/automated intents (`message.author_type in {"ai", "fixed_autoresponder"}` or `job.intent_type in {"ai_reply", "first_contact_autoresponder", "workflow_nudge"}`):
     - If `(conversation.state or "").lower() in {"taken-over", "human_takeover", "needs-review"}` or `conversation.ai_enabled is False`: return `DispatchDecision("suppress", reason="conversation_manual_takeover")`.
   - For all automated/AI/reminder/confirmation intents (`message.author_type != "staff"` and not `allow_opted_out_confirmation` opt-out ack):
     - Note: `SmsMessage` tracks timestamps via `occurred_at` and `received_at` (no `created_at` column). Check for any `SmsMessage` in `conversation.id` with `tenant_id == message.tenant_id`, `direction == "outbound"`, `author_type == "staff"`, `status.notin_(("failed", "discarded", "cancelled", "suppressed"))`, and `occurred_at > _as_utc(message.occurred_at)`.
     - If found: return `DispatchDecision("suppress", reason="newer_staff_reply")`.

### Wiring into Enqueue & Dispatch
- **`app/services/sms/outbound_service.py` (`enqueue_outbound_message_transactional`)**:
  - Accept optional kwargs: `correlation_id`, `intent_type`, `expected_booking_id`, `expected_booking_version`, `expected_booking_status`, `expected_booking_start_at`, and persist them onto `SmsOutboundJob`.
- **`app/services/sms/booking_notification_service.py`**:
  - Pass `intent_type="booking_confirmation"` / `"booking_reminder"`, `expected_booking_id=booking.id`, `expected_booking_version=booking.version`, `expected_booking_status=_booking_status_value(booking).upper()`, and `expected_booking_start_at=booking.start_time` when calling `enqueue_outbound_message_transactional`.
- **`app/services/sms/outbox_worker.py` (`process_pending_sms_outbound_jobs`)**:
  - Under the fenced job lock (`locked_job = _owned_send_job(db, job_id, lease_token)`) immediately **before** setting `message.status = "sending"` and calling `await adapter.send(...)`:
  - Re-query `SmsConversation` with `.populate_existing()` (or `db.refresh(conversation)`) under `_owned_send_job` before calling `evaluate_outbound_dispatch` so concurrent manual takeovers are never missed due to SQLAlchemy identity map caching.
  - Call `decision = evaluate_outbound_dispatch(db, job, message, conversation, now=dispatch_now)`.
  - On `suppress`:
    - `job.status = "SUPPRESSED"`, `job.dispatch_disposition = "suppressed"`, `job.suppression_reason = decision.reason`, `job.lease_token = None`, `job.lease_owner = None`, `job.lease_expires_at = None`, `job.processed_at = dispatch_now`.
    - `message.status = "suppressed"`.
    - Update `NotificationLog` (when `message.client_request_id` matches `NotificationLog.dedupe_key` and `status == "queued"`) to `status = "suppressed"`.
    - Release the SMS quota reservation (`settle_sms_usage(db, message.tenant_id, usage_key, "rejected")`, which transitions `delivery_state` to `"released"` in `quota_reservations.py`; optionally expose a `settle_sms_usage_reservation(..., status="released")` wrapper for clarity).
    - Invoke `reconcile_workflow_confirmation_notice(db, message, status="suppressed", reason=decision.reason, now=dispatch_now)` so any linked `reschedule_confirmation_pending` alert updates its notice text and clears `requires_alert` when superseded/suppressed.
    - Record `SmsConversationEvent(type="outbound_suppressed", ...)` and `db.commit()`.
  - On `defer`:
    - Release lease (`job.status = "PENDING"`, `job.lease_token = None`, `job.lease_owner = None`, `job.lease_expires_at = None`, `job.next_attempt_at = decision.defer_until or (dispatch_now + timedelta(seconds=60))`, `job.dispatch_disposition = "deferred"`), `db.commit()`.
  - On `approve`:
    - Set `job.dispatch_disposition = "approved"` and proceed to `reserve_sms_usage(...)`, `message.status = "sending"`, `db.commit()`, and `await adapter.send(...)`.

---

## 4. Transactional Confirmation SMS Atomicity (`R-08`)

- **`app/services/sms/booking_notification_service.py` (`enqueue_booking_confirmation_sms`)**:
  - Add `raise_on_error: bool = False` alongside `commit: bool = True`.
  - Clean configuration/eligibility skips (`booking_not_confirmed`, `no_active_rule`, `already_sent`, `missing_client_phone`, `invalid_client_phone`, `no_enabled_sms_account`, `conversation_blocked`) continue returning `{"enqueued": False, "reason": ...}` without failing the booking mutation.
  - Scope `except IntegrityError:` strictly to the `with db.begin_nested():` `NotificationLog` insert (so `enqueue_outbound_message_transactional` errors propagate rather than being misclassified as `already_sent`).
  - When `commit=False` and `raise_on_error=True`, any unexpected DB/quota/enqueue exception re-raises so the caller's transaction rolls back atomically (fail-closed; no committed booking with a silently dropped confirmation SMS).
- **Caller Updates (move enqueue inside transaction before `db.commit()` with `commit=False, raise_on_error=True`)**:
  - `app/api/routers/bookings.py`:
    - `create_booking` (currently post-commit at lines 368–370)
    - `update_booking` (currently post-commit at lines 484–486; also add `except Exception: db.rollback(); raise` around the transaction block)
    - `confirm_booking` (currently post-commit at lines 588–589; also add `except Exception: db.rollback(); raise` around the transaction block)
  - `app/api/routers/public_bookings.py`:
    - `create_public_booking` (currently post-commit at lines 249–251)
  - `app/services/booking/conversational_booking_service.py`:
    - `confirm_sms_booking_proposal` (currently post-commit at lines 1015–1018)

---

## 5. Delivery-Aware Pending-Confirmation Alert Closure (`R-12`)

- **`app/services/booking/appointment_workflow_service.py` (line 3701)**:
  - Pass `case_id=case.id if case is not None else None` to `_post_assistant_message(...)` when creating the `reschedule_confirmation_pending` `AppointmentAssistantMessage`.
- **Shared Reconciliation Helper (`reconcile_workflow_confirmation_notice` in `app/services/booking/appointment_workflow_service.py` or `app/services/sms/outbox_worker.py`)**:
  - Inspects `(message.ai_metadata or {}).get("workflow_confirmation_notice_id")`.
  - Loads `AppointmentAssistantMessage` scoped by `id == notice_id` and `tenant_id == message.tenant_id`.
  - Note: `AppointmentAssistantMessage` uses `alert_acked_at` (not `acknowledged_at`).
  - **On confirmed delivery** (`delivered` via `sms_webhooks.py` or `reconcile_pending_android_gateway_messages`, OR terminal carrier acceptance `result.status == "success"` when `message.status in {"sent", "delivered"}` for transports that do not emit async delivery receipts):
    - Set `notice.requires_alert = False`, `notice.alert_acked_at = now_utc`, and update `notice.text` / `notice.metadata_json` to reflect confirmed delivery.
  - **On arbiter suppression** (`decision.disposition == "suppress"`):
    - Set `notice.requires_alert = False`, `notice.alert_acked_at = now_utc`, and update `notice.text` / `notice.metadata_json` to record that the confirmation SMS was superseded/suppressed (`decision.reason`).
  - **On permanent failure or stall** (all permanent failure paths: `_finish_unsent`, `missing_account`, `disabled_account`, `max_retries_exhausted`, `reconcile_pending_android_gateway_messages` `failed`/`stalled`, or `sms_webhooks.py` `delivery_receipt_webhook` with `update.status == "failed"`):
    - Keep/set `notice.requires_alert = True`, `notice.alert_acked_at = None`, and update `notice.text` with the failure/stall reason so operators are alerted immediately.

---

## 6. SMS Outbox Parity (`R-18`)

- **`app/services/sms/outbox_worker.py`**:
  - Separate `next_attempt_at` (scheduled retry/backoff/deferral time) from `lease_expires_at` (active worker lock expiration):
    - Eligible jobs (Step 1 query AND Step 2 atomic lease-claim `UPDATE` in lockstep):
      - `(SmsOutboundJob.status == "PENDING") & ((SmsOutboundJob.next_attempt_at.is_(None)) | (SmsOutboundJob.next_attempt_at <= now)) & ((SmsOutboundJob.lease_expires_at.is_(None)) | (SmsOutboundJob.lease_expires_at <= now))`
      - `OR ((SmsOutboundJob.status == "PROCESSING") & (SmsOutboundJob.lease_expires_at <= now))`
    - Enforce `SmsOutboundJob.retry_count < SmsOutboundJob.max_attempts` (replacing hardcoded `5`) in both Step 1 and Step 2.
  - On lease claim (Step 2 `UPDATE`): record `lease_owner` (process/worker identifier), `lease_token`, and `lease_expires_at = now + timedelta(minutes=2)`.
  - Replace all raw `datetime.now(timezone.utc)` calls in `outbox_worker.py` (lines `242, 349, 459, 540`) with the consistent `now` / `tenant_now` clock.
  - On rate-limit/quiet-hours deferral or retryable local-prep failure: clear `lease_token = None`, `lease_owner = None`, `lease_expires_at = None`, set `status = "PENDING"`, and set `next_attempt_at = now + timedelta(seconds=backoff_seconds)`.

---

## 7. Phase 2 File Allowlist

- `alembic/versions/t5d6e7f8a925_add_sms_communication_intent_and_outbox_parity.py` (new migration off `s4c5d6e7f824`)
- `app/models/sms_outbox.py`
- `app/models/outbox.py`
- `app/services/sms/communication_arbiter.py` (new)
- `app/services/sms/outbound_service.py`
- `app/services/sms/outbox_worker.py`
- `app/services/sms/booking_notification_service.py`
- `app/services/sms/quota_reservations.py` (optional `settle_sms_usage_reservation` wrapper if added)
- `app/api/routers/sms_webhooks.py`
- `app/api/routers/bookings.py`
- `app/api/routers/public_bookings.py`
- `app/services/booking/conversational_booking_service.py`
- `app/services/booking/appointment_workflow_service.py`
- `app/services/sms/README.md`, `app/services/booking/README.md`, `docs/booking_upgrade/README.md` (Rule 10 living docs updates)
- `tests/` (Phase 2 unit & integration tests: arbiter suppression/deferral/quota release, transactional confirmation rollback, delivery-aware alert closure, outbox `next_attempt_at` vs `lease_expires_at`)

---

## 8. Backwards Compatibility & Rollback Plan

- **Backwards Compatibility**:
  - All new kwargs on `enqueue_outbound_message_transactional` and `enqueue_booking_confirmation_sms` have safe defaults (`None`, `commit=True`, `raise_on_error=False`), preserving existing callers outside the updated booking paths.
  - Legacy `SmsOutboundJob` rows with `expected_booking_id=None`, `intent_type=None`, `next_attempt_at=None` are treated as eligible and approved by the arbiter unless conversation takeover/newer staff reply applies.
- **Rollback Plan**:
  - Schema: strictly additive `ADD COLUMN` migration; `alembic downgrade s4c5d6e7f824` drops only the new columns without data loss.
  - Application: revert `communication_arbiter.py` call in `outbox_worker.py` or `commit=False, raise_on_error=True` in the 5 confirmation call sites if an unexpected regression occurs.

---

## 9. Verification & Testing Commands

```powershell
# 1. Verify Alembic migration up/down parity
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 2 SMS, outbox, webhook, and workflow suites
.\.venv\Scripts\python.exe -m pytest `
  tests/test_port1b_booking_sms_reminders.py `
  tests/test_sms_webhooks.py `
  tests/test_appointment_workflow.py `
  tests/test_sms_conversational_booking.py `
  tests/test_generic_outbox_safety.py `
  tests/test_bookings.py `
  tests/test_public_bookings_security.py -v

# 3. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
```
