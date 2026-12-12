# Web Push Notification Service (`app/services/push`)

## 1. Purpose & Scope
This module owns authenticated, tenant-scoped VAPID Web Push subscription management and structural push dispatch for **FastAPI Bookings** staff alerts (including Arrival v2 check-in and repeated chime alarms).

It deliberately avoids:
- Unauthenticated device-token registration (legacy `app/api/routers/devices.py` is never reused).
- Auto-generating ephemeral VAPID keys on disk or in memory.
- Including customer PII (names, phone numbers, emails, booking notes, or chat bodies) or bearer tokens in Web Push payloads.

## 2. Architecture & Key Files
- [`__init__.py`](file:///f:/Projects/fastapi_bookings/app/services/push/__init__.py): Public exports for push subscription lifecycle and delivery helpers.
- [`web_push_service.py`](file:///f:/Projects/fastapi_bookings/app/services/push/web_push_service.py):
  - `is_web_push_configured()` / `get_vapid_public_key()`: Fail-closed VAPID configuration guards raising `WebPushUnavailableError` when `VAPID_PUBLIC_KEY` or `VAPID_PRIVATE_KEY` is unset.
  - `upsert_subscription()` / `revoke_subscription()`: Tenant- and user-scoped persistence against `web_push_subscriptions` keyed by `(tenant_id, user_id, endpoint_hash)`.
  - `send_tenant_arrival_push()` / `send_user_test_push()`: Offloads `pywebpush.webpush(...)` via `asyncio.to_thread()`, automatically deactivates `404`/`410` expired endpoints, and increments `failed_count` on transient delivery failures.

## 3. Setup, Configuration & Dependencies
### Python Dependency
- `pywebpush>=2.0.0` (declared in `requirements.txt` and installed in `.venv`).

### Environment Variables (`app/core/config.py` & `.env.example`)
- `VAPID_PUBLIC_KEY`: Base64url-encoded VAPID public key.
- `VAPID_PRIVATE_KEY`: VAPID private key (PEM or raw base64url).
- `VAPID_SUBJECT`: Contact URI (e.g. `mailto:ops@example.com`).

### Database Table
- `web_push_subscriptions` (`app/models/web_push.py`, migration `a7c4e9d2f501_add_web_push_and_call_signals.py`).

## 4. Core Workflows & Contracts
1. **Browser Subscription**: Authenticated staff fetch `GET /api/admin/push/vapid-public-key`, subscribe via the PWA Service Worker (`frontend/public/push-sw.js` imported via `workbox.importScripts` in `frontend/vite.config.ts`), and persist the endpoint + keys via `POST /api/admin/push/subscribe`.
2. **Outbox Dispatch**: `app/services/outbox_worker.py` claims `OutboxEvent(type="arrival.alert")`, publishes a structural event to `arrival_event_broker`, and—when VAPID keys are configured—calls `send_tenant_arrival_push()` to wake backgrounded staff browsers.
3. **Self-Test & Revocation**: Staff can verify delivery with `POST /api/admin/push/test` (`404` if no active subscription, `503` if VAPID unset) and revoke their own endpoint via `DELETE /api/admin/push/subscribe`.

## 5. Data Safety & Isolation
- **Strict Tenant + User Scoping**: Every upsert, test push, and revocation filters by both `tenant_id` and `user_id` with a database unique constraint on `(tenant_id, user_id, endpoint_hash)`.
- **PII-Free Payloads**: Outgoing push payloads contain only structural identifiers (`arrival_session_id`, `booking_id`, `alert_sequence`, `tag`, `url`) and generic UI copy.
- **Fail-Closed Behaviour**: When `VAPID_PUBLIC_KEY` or `VAPID_PRIVATE_KEY` is missing, API endpoints return HTTP `503 Service Unavailable` instead of returning fake success or generating ephemeral keys.

## 6. Known Issues, Edge Cases & Outstanding Work
- Push delivery depends on browser push services (FCM, Mozilla AutoPush, Apple Web Push) over outbound HTTPS. Transient HTTP 5xx or network failures increment `failed_count` and are committed immediately; if all active tenant subscriptions fail transiently (`failed > 0` and `sent == 0`), the outbox worker raises `RuntimeError("WEB_PUSH_DELIVERY_FAILED")` so the `arrival.alert` event is retried via `_retry_claimed_event()` rather than marked `SUCCEEDED`.
- Automated pruning of long-inactive (`is_active=False`) subscription rows is deferred to future retention maintenance.

## 7. Verification & Testing Commands
```powershell
.\.venv\Scripts\python.exe -m alembic heads
.\.venv\Scripts\python.exe -m pytest tests/test_web_push_and_arrival_signaling.py -v
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/push/README.md
```
