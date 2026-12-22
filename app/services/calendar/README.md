# Google Calendar OAuth 2-Way Sync Service (`app/services/calendar/`)

> **Google Calendar is outbound-only.** The application calendar, native working hours and manual blocks determine availability. Historical Google busy rows remain stored but are ignored; explicit user-initiated disconnect retains its existing cleanup behavior. New consent requests use the CalendarList read-only and events scopes; prior grants are not automatically revoked. Older inbound-import descriptions below are historical and do not describe current behavior.

> Staged booking-update delivery is paused by default. This notice and the staged-delivery section supersede older direct-push descriptions below.

## 1. Purpose & Scope

The `app/services/calendar/` package owns per-tenant Google Calendar OAuth 2.0 2-way synchronization for **FastAPI Bookings**:
- **OAuth 2.0 Authorization & State Protection**: Builds Google OAuth consent URLs with HMAC-SHA256 signed `state` tokens binding `tenant_id`, `user_id`, optional `provider_id`, allowlisted `return_origin`, expiry, and cryptographic nonce; exchanges authorization codes; and rotates refresh tokens automatically.
- **Outbound Booking Push**: Pushes booking creates, updates, reschedules, cancellations, and no-shows to connected Google Calendars via FastAPI `BackgroundTasks` (`run_booking_google_calendar_sync_in_background`) with `extendedProperties.private.fb_booking_id` / `fb_tenant_id` echo-loop markers and booking-commit isolation.
- **Inbound Busy-Block Pull**: Performs incremental `syncToken` pulls (with `410 Gone` full-resync recovery), suppresses FastAPI Bookings echo loops, filters cancelled and `transparent` events, parses all-day dates in `Tenant.timezone` to UTC, stores fixed zero-PII summaries (`"Google Calendar Busy"`), and serializes multi-worker pulls with an atomic 120-second `sync_locked_until` lease.
- **Periodic Background Sync & Disconnect**: Runs a 5-minute periodic pull loop (`start_google_calendar_sync_worker_loop`) and best-effort token revocation with cascading cleanup (`disconnect_google_calendar_connection`).

### What it Deliberately Avoids
- Does not treat Google Calendar as the booking source of truth (FastAPI Bookings remains authoritative).
- Does not import or persist raw Google event titles, descriptions, or attendee lists (prevents third-party PII ingestion).
- Does not fall back to unconfigured or mock credentials; fails closed with `GoogleCalendarConfigError` (HTTP `503`) or `GoogleCalendarSyncError` (HTTP `502`).

---

## 2. Architecture & Key Files

```text
app/services/calendar/
├── __init__.py                  # Package initializer
├── google_calendar_service.py   # OAuth state, token refresh/rotation, outbound push, inbound pull, lease & worker loop
└── README.md                    # This living architectural documentation
```

### Related Integration Touchpoints
- **Models**: `app/models/google_calendar.py` (`GoogleCalendarConnection`, `GoogleCalendarEventLink`, `GoogleCalendarBusyBlock`, Fernet helpers `encrypt_gcal_token` / `decrypt_gcal_token`).
- **Schemas**: `app/schemas/google_calendar.py` (request/response DTOs for status, connect, calendars, settings, sync-now, disconnect, busy-blocks).
- **Router**: `app/api/routers/google_calendar.py` (`/api/admin/integrations/google-calendar/*` and `/api/integrations/google-calendar/callback`).
- **Availability Engine**: `app/services/scheduling_service.py` intersects `GoogleCalendarBusyBlock` rows for active (`sync_enabled=True`) connections during `compute_availability`.
- **Booking Mutation Hooks**: `app/api/routers/bookings.py`, `app/api/routers/public_bookings.py`, `app/api/routers/public_arrival.py`, and `app/services/booking/conversational_booking_service.py` schedule outbound push tasks after DB commit.

---

## 3. Setup, Configuration & Dependencies

### Environment Variables (`app/core/config.py` / `.env.example`)
- `GOOGLE_CLIENT_ID`: Google Cloud OAuth 2.0 Web Client ID (required for connect/calendars/sync-now; fails closed with HTTP `503` when blank).
- `GOOGLE_CLIENT_SECRET`: Google Cloud OAuth 2.0 Web Client Secret (required; fails closed with HTTP `503` when blank).
- `GOOGLE_CALENDAR_REDIRECT_URI`: Optional explicit OAuth callback URI; falls back to `{PUBLIC_BASE_URL}/api/integrations/google-calendar/callback` or request base URL.
- `GOOGLE_CALENDAR_SYNC_WORKER_ENABLED`: Boolean toggle (default `true`) controlling whether the periodic 5-minute inbound Google Calendar busy-block sync worker loop starts in `app/main.py` lifespan.
- `SECRET_KEY`: Required for HMAC-SHA256 OAuth state signing (`gcal-oauth-state-v1:{SECRET_KEY}`) and domain-separated Fernet token encryption (`google-calendar-oauth-v1:{SECRET_KEY}`).
- `FRONTEND_ORIGINS` / `PUBLIC_BASE_URL`: Used by `validate_return_origin` to allowlist post-OAuth redirect origins alongside `localhost` and `{tenant.subdomain}.*`.

### Database Tables (`alembic/versions/g3d4e5f6a703_add_google_calendar_sync_tables.py`)
- `google_calendar_connections`: Per-tenant/provider encrypted tokens, `calendar_id`, `sync_token`, `sync_enabled`, `sync_locked_until`, `last_synced_at`, `last_sync_error`.
- `google_calendar_event_links`: Outbound `booking_id <-> google_event_id` mapping with `etag` and `last_pushed_at`.
- `google_calendar_busy_blocks`: Inbound UTC busy windows with fixed `"Google Calendar Busy"` summary and `is_all_day` flag.

### Runtime Dependencies
- `httpx` (bounded timeouts: connect 3s, read 5s, write 5s, pool 3s), `cryptography.fernet.Fernet`, SQLAlchemy 2.0, Python `zoneinfo.ZoneInfo`.

---

## 4. Core Workflows & Contracts

### 4.1 OAuth Connect & Callback
1. `POST /api/admin/integrations/google-calendar/connect` validates `is_google_calendar_configured()` (else HTTP `503`), validates the caller `Origin` via `validate_return_origin` (else HTTP `400`), and returns a signed `auth_url`.
2. `GET /api/integrations/google-calendar/callback` verifies HMAC signature and expiry via `verify_oauth_state`, re-validates `return_origin` against the tenant's subdomain/allowlist (stripping untrusted origins to a relative path), exchanges the code for tokens, stores Fernet-encrypted credentials, runs an initial busy-block pull, and redirects `302` to `/admin/settings/business?gcal=connected` (or `?gcal=error&reason=...`).

### 4.2 Outbound Booking Push
- After booking DB commits (admin create/update/admin-status/confirm/reschedule/cancel/noshow, public create, public arrival cancel/reschedule, conversational booking confirm), `run_booking_google_calendar_sync_in_background(booking.id, booking.tenant_id, action)` opens an isolated `SessionLocal()`, refreshes expired tokens if needed, and executes `POST` (create), `PATCH` (update/reschedule), or `DELETE` (cancel/no-show) against Google Calendar API v3 with `extendedProperties.private.fb_booking_id`.
- Sync errors are logged and persisted in `connection.last_sync_error` without rolling back committed bookings.

### 4.3 Inbound Busy-Block Pull & Availability Integration
- `pull_google_calendar_busy_blocks` acquires an atomic SQL conditional lease (`sync_locked_until = now + 120s`), skips if already locked (`skipped_locked=True`), and always clears `sync_locked_until = None` in `finally:`.
- Uses `syncToken` when available; on HTTP `410 Gone`, clears stale busy blocks for that connection and performs a fresh `[-7d, +90d]` full resync.
- Skips events carrying `extendedProperties.private.fb_booking_id`, `status == "cancelled"`, or `transparency == "transparent"`.
- `scheduling_service.compute_availability` blocks candidate slots overlapping active `GoogleCalendarBusyBlock` rows for the tenant/provider when `sync_enabled=True`.

---

## 5. Data Safety & Isolation

- **Encryption at Rest**: Access and refresh tokens are encrypted with domain-separated Fernet derived from `SECRET_KEY` (`google-calendar-oauth-v1:{SECRET_KEY}`), isolated from SMS credential encryption. Blank `SECRET_KEY` fails closed with `ValueError`.
- **Zero-PII Inbound Storage**: External Google Calendar event titles and attendees are discarded; only UTC time bounds, `google_event_id`, `is_all_day`, and the fixed literal `"Google Calendar Busy"` are stored.
- **Open-Redirect & CSRF Prevention**: Signed HMAC-SHA256 state tokens expire in 10 minutes; `return_origin` is validated both at `/connect` and again on `/callback`.
- **Strict Multi-Tenant Isolation**: Every connection, event link, busy block, and availability query filters strictly by `tenant_id` (and `provider_id` when provider-scoped).
- **Fail-Closed Token Revocation**: On `invalid_grant` / HTTP `400`/`401` during refresh, `ensure_valid_access_token` persists a sanitized `"reconnect required"` error in `last_sync_error` and raises `GoogleCalendarSyncError`.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Polling Cadence**: Inbound busy blocks refresh every 5 minutes via `start_google_calendar_sync_worker_loop` and on-demand via `POST /api/admin/integrations/google-calendar/sync-now`. Google Calendar push webhooks (`watch` channels) are not yet implemented.
- **Per-Provider UI Selector**: The backend schema and service support optional `provider_id` scoping on connections, while the initial settings UI operates on the default tenant-wide connection (`provider_id=None`).

---

## 7. Verification & Testing Commands

```powershell
# Run the full Batch D3 Google Calendar OAuth 2-way sync test suite
.\.venv\Scripts\python.exe -m pytest tests/test_google_calendar_sync.py -v

# Verify scheduling integration & zero regressions
.\.venv\Scripts\python.exe -m pytest tests/test_google_calendar_sync.py tests/test_scheduling_edge_cases.py tests/test_scheduling_intervals.py tests/test_batch_b1_availability_calendar_p0.py -q

# Verify Living Documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/calendar/README.md
```


## Google outbound staged delivery

Booking updates are captured transactionally on PostgreSQL and remain queued while outbound delivery is paused (the default). The staged worker is the only outbound writer; recovery is eventual, requires a running worker, and has not been verified with a live provider. SQLite outbound is unavailable. Missing, disabled or failing old connections retain cleanup records and leave a visible pending delivery error while other eligible calendars can still be updated; cleanup retries when the old connection becomes available. Failures updating an eligible connection likewise leave the booking pending for retry without blocking other eligible connections.


## Google outbound-only behavior

The app never pulls Google events for availability. Google may mirror app booking create, update and cancellation when the staged outbound worker is enabled. The existing inbound worker flag is ignored. Legacy busy-block reads return an empty list; the former import action returns HTTP 410. No existing rows are deleted by this change.
