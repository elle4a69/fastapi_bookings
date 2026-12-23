# Core Configuration, Security, Redis & Telemetry

> **Google Calendar is outbound-only.** The application calendar, native working hours and manual blocks determine availability. Historical Google busy rows remain stored but are ignored; explicit user-initiated disconnect retains its existing cleanup behavior. New consent requests use the CalendarList read-only and events scopes; prior grants are not automatically revoked. Older inbound-import descriptions below are historical and do not describe current behavior.

## Purpose & Scope
The `app/core/` package encapsulates cross-cutting concerns for the application:
- Environment settings and secrets loading via Pydantic (`config.py`).
- Tenant/provider/service capability validation (`capability_validator.py`).
- Voice assistant operator controls, settings schemas, and session concurrency management (`operator_controls.py`).
- Shared query pagination utilities (`pagination.py`).
- Cryptographic password hashing, JWT access token generation, and role checks (`security.py`).
- Centralized, resilient Redis connection pooling, key namespacing, and health checks (`redis.py`).
- Finite state machines for appointment lifecycle transitions (`state_machine.py`).
- OpenTelemetry instrumentation, OTLP exporters, and PII redaction filters (`telemetry.py`).

---

## Architecture & Key Files

```
app/core/
├── capability_validator.py   # Tenant → Provider → Service hierarchy & booking service-mode validators
├── clock.py                  # Tenant-scoped virtual clock (`tenant_now`, `virtual_clock_context`, `bind_request_sandbox_clock`, `reset_request_sandbox_clock`) with zero DB overhead for non-sandbox tenants
├── config.py                 # Global Settings & fail-closed production secret validators (SECRET_KEY, FLEXPRICE_*, CODEX_CONTROL_CENTRE_TOKEN, SIMULATION_RUNNER_*, …)
├── operator_controls.py      # Voice assistant operator controls, settings schemas, and session concurrency limits
├── pagination.py             # Shared pagination helpers and response envelope utilities
├── rate_limiter.py           # Shared SlowAPI Limiter instance (default 10/minute; per-route overrides via @limiter.limit)
├── redis.py                  # Sync & Async Redis connection pools, 'fb:' key formatting, ping healthcheck & fallback
├── security.py               # Passlib/Bcrypt hashing and HS256 JWT encode/decode with expected_purpose isolation
├── state_machine.py          # BookingStatus state machine (pending → confirmed → completed / cancelled)
└── telemetry.py              # OpenTelemetry TracerProvider, MeterProvider, and privacy span processor
```

---

## Setup, Configuration & Dependencies
Key environment variables in `.env`:
- `PUBLIC_BASE_URL`: Canonical public base URL for customer-facing booking and arrival links (optional; falls back to `FRONTEND_ORIGINS` or validated `Tenant.website`, failing closed to `""` when unset).
- `DATABASE_URL`: PostgreSQL connection string (cut over to dedicated instance on port 5433).
- `REDIS_URL`: Redis connection URL (default: `redis://127.0.0.1:6380/0`).
- `SECRET_KEY`: High-entropy key for JWT signature validation.
- `OPENAI_API_KEY`: API key for GPT-4o autonomous dialogue agent.
- `UI_AGENT_LIVE_MODEL`: Configured OpenAI Live voice model for GPT-Live WebRTC sessions (default: `gpt-live-1.1`).
- `CALCOM_API_KEY`: Optional Cal.com API key for headless scheduling federation.
- `LOCAL_AUTH_BYPASS`: Boolean flag strictly for local development on localhost/127.0.0.1 (forbidden in production).
- `OTEL_EXPORTER_OTLP_ENDPOINT`: SigNoz or OpenTelemetry collector endpoint (e.g. `http://localhost:4318`).
- `MAPBOX_ACCESS_TOKEN`: Mapbox geocoding token — used server-side ONLY, never exposed in API responses or frontend config.
- `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_SUBJECT`: VAPID credentials for authenticated Web Push arrival alerts (fail-closed HTTP `503` when unset).
- `ARRIVAL_WEBRTC_ICE_SERVERS_JSON`: Optional JSON array of `RTCIceServer` entries for anonymized Arrival v2 audio calls.
- `APPOINTMENT_WORKFLOW_WORKER_ENABLED`, `APPOINTMENT_WORKFLOW_INTERVAL_SECONDS`: Opt-in (`false` default) background worker toggle and polling interval (default `60.0`s) for autonomous appointment monitoring workflows.
- `ANDROID_APP_VERSION_CODE`, `ANDROID_APP_VERSION_NAME`, `ANDROID_APP_DOWNLOAD_URL`, `ANDROID_APP_RELEASE_NOTES`, `ANDROID_APP_SHA256`: Configurable Android companion APK OTA update metadata served by `GET /api/user/app-config` and `GET /api/mobile/app-config` (defaults: `1`, `"1.0.0"`, `""`, `""`, `""`).
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_CALENDAR_REDIRECT_URI`, `GOOGLE_CALENDAR_SYNC_WORKER_ENABLED`: Per-tenant Google Calendar OAuth 2.0 2-way sync credentials, optional explicit callback URI (connect/calendars/sync-now routes fail closed with HTTP `503` when client credentials are unset), and background 5-minute inbound sync worker loop toggle (`true` default in `app/main.py` lifespan).
- `SIMULATION_RUNNER_ENABLED`, `SIMULATION_RUNNER_POLL_SECONDS`, `SIMULATION_MAX_STEP_SIM_SECONDS`: Lifecycle Simulation Harness background runner toggle (default `true`, skipped under `PYTEST_CURRENT_TEST`), wall-clock poll cadence (default `2.0`s), and max simulated seconds per tick (default `300`s).

---

## Phase 5: Platform Routing, Observability & Governance Layer

### 5.1 RFC 6761 `*.localhost` Subdomain Gateway Routing

**Location:** [`app/api/deps.py`](file:///f:/Projects/fastapi_bookings/app/api/deps.py) — `_tenant_subdomain_from_host()` + `get_current_tenant()`

Subdomain resolution rules (in order of priority):

| Host Header | Extracted Subdomain |
|---|---|
| `simplydemo.localhost:7080` | `simplydemo` |
| `clinic.localhost:7070` | `clinic` |
| `clinic.localhost` | `clinic` |
| `simplydemo.bookopenapi.com` | `simplydemo` |
| `simplydemo.dev.localhost` | `simplydemo` |
| `localhost:7080` | *(none — falls back to X-Tenant)* |
| `www.example.com` | *(reserved — excluded)* |
| `myservice.run.app` | *(Cloud Run — excluded)* |

**RFC 6761 Compliance:** Port numbers are stripped before label parsing. Both `clinic.localhost` and `clinic.localhost:7080` are handled seamlessly without modifying `/etc/hosts`.

**Fallback chain:**
1. Host-header subdomain (from `Host` or `X-Forwarded-Host`).
2. `X-Tenant` request header (for API clients, curl, background workers, test fixtures).
3. `tenant` query parameter (legacy support).

**Error behaviour:**
- No tenant context → `HTTP 400 BAD_REQUEST`.
- Unknown subdomain → `HTTP 404 NOT_FOUND`.
- Host subdomain ≠ X-Tenant header → `HTTP 400 BAD_REQUEST` (prevents confusion).

---

### 5.3 SigNoz OpenTelemetry Observability Pipeline & Privacy Boundaries

**Location:** [`app/core/telemetry.py`](file:///f:/Projects/fastapi_bookings/app/core/telemetry.py)

FastAPI Bookings implements a centralized, privacy-safe OpenTelemetry pipeline delivering traces, metrics, and structured logs via OTLP HTTP to a SigNoz collector (configured via `OTEL_EXPORTER_OTLP_ENDPOINT`, default `http://localhost:4318` or `http://signoz-otel-collector:4318` in Docker).

```mermaid
flowchart TD
    subgraph Sources["Instrumentation Sources"]
        AppLogs["Application Code (Root Logger)"]
        ServerLogs["Server Loggers (uvicorn, fastapi)"]
        StructuredLogs["fastapi_bookings.telemetry"]
        Spans["FastAPI / SQLAlchemy / HTTPX Spans"]
        Metrics["Runtime / App Metrics"]
    end

    subgraph PrivacyFilters["Privacy & Lifecycle Gateways"]
        Redactor["PrivacySafeLogFilter (Bearer tokens, credentials, queries, PII)"]
        SpanAllowlist["SanitizedSpanProxy (SAFE_ATTRIBUTE_KEYS allowlist)"]
        LifecycleManager["_telemetry_owned_handlers Tracker"]
    end

    subgraph OTLPExporters["OTLP Exporters (Protobuf / HTTP)"]
        LogExp["OTLPLogExporter (/v1/logs)"]
        TraceExp["OTLPSpanExporter (/v1/traces)"]
        MetricExp["OTLPMetricExporter (/v1/metrics)"]
    end

    subgraph Collector["SigNoz Observability Engine"]
        SigNoz["SigNoz OTLP Collector (:4318)"]
    end

    AppLogs --> Redactor --> LogExp
    ServerLogs --> Redactor --> LogExp
    StructuredLogs --> LogExp
    Spans --> SpanAllowlist --> TraceExp
    Metrics --> MetricExp
    LogExp & TraceExp & MetricExp --> SigNoz
```

#### 1. Logger Topology & Zero-Duplication Guarantee
To eliminate duplicate log lines in SigNoz without losing framework output:
- **Root Logger (`logging.getLogger()`):** Receives application events via normal Python logging propagation. An operational `LoggingHandler` equipped with `PrivacySafeLogFilter` is attached here.
- **Non-Propagating Framework Loggers (`uvicorn`, `uvicorn.error`, `uvicorn.access`, `fastapi`):** Because `setup_logging()` sets `propagate = False` on these loggers, the operational OTLP handler is attached directly to each. Because propagation is disabled, events are processed once and never double-exported to root.
- **Dedicated Structured Telemetry Logger (`fastapi_bookings.telemetry`):** Has `propagate = False` and handles structured domain events (`record_webhook_event`, `record_sms_event`, `record_ai_event`, `record_arrival_event`, `record_telemetry_log`) with strict allowlisting.
- **Handler Lifecycle Management:** All attached handlers are tracked in `_telemetry_owned_handlers`. Repeated `init_telemetry()` and `shutdown_telemetry()` cycles safely flush, close, and detach handlers without leaking memory or leaving zombie handlers.

#### 2. Strict Span Attribute Allowlisting (`SAFE_ATTRIBUTE_KEYS`) & Tenant Attribution
Raw spans are scrubbed by `_FilteringSpanExporter` / `SanitizedSpanProxy`:
- **Allowlisted keys only:** `tenant_id`, `tenant_subdomain`, `route`, `http.method`, `http.route`, `http.status_code`, `http.scheme`, `http.target`, `db.system`, `db.operation`, `error.type`, `exception.type`, `service.name`, `service.namespace`, `deployment.environment`, `frontend.*` (structural only), `event_code`, `status`, `job_type`, `operation`, `reason`, `account_id`, `livekit.*`, `assistant.*`.
- **Tenant Attribution Span Injection:** 
  - `get_current_tenant` and `get_current_tenant_user` in `app/api/deps.py` automatically inject `tenant_id` and `tenant_subdomain` into the active OpenTelemetry span context when recording.
  - Correlation ID middleware in `app/main.py` records `tenant_subdomain` and `tenant_id` early from request headers or host resolution.
  - SigNoz Ingester (`pours/deployment/ingester/ingester.yaml`) configures `tenant_id` and `tenant_subdomain` as indexed metrics dimensions under `signozspanmetrics/delta` for multi-tenant latency and rate breakdowns.
- **All other attributes are dropped** to strictly enforce Rule 5 of `AGENTS.md`.

#### 3. Value-Level Sanitization & Privacy Redaction (`PrivacySafeLogFilter`)
- **Bearer Tokens & Credentials:** `Bearer [REDACTED]`, `password=[REDACTED]`, `api_key=[REDACTED]`, `secret=[REDACTED]`, `cookie=[REDACTED]`, `token=[REDACTED]`.
- **HTTP Access Queries & Generic URLs:** Strips query parameters from access lines (`GET /path?query=val` → `GET /path?[REDACTED]`) and arbitrary URLs (`https://api.domain.com/v1?token=xyz` → `https://api.domain.com/v1?[REDACTED]`).
- **Emails & PII:** Redacts email addresses (`[REDACTED_EMAIL]`) and phone numbers (8–16 digits matching Australian or international formats).
- **Dynamic URL Paths:** URL path dynamic segments (numeric IDs, UUIDs, hex tokens, long slugs) are normalized to `/{id}`.

#### 4. Diagnostics & Sentinel Probes
- `GET /api/admin/system/diagnostics/telemetry/status` calls `get_telemetry_status_data()` to safely report pipeline health (`telemetry_enabled`, `trace_exporter_active`, `metric_exporter_active`, `log_exporter_active`, `last_export_status`, `last_export_timestamp`) without leaking internal endpoints or tokens.
- `TelemetrySentinel` (`app/services/resident_agent/telemetry_sentinel.py`) inspects pipeline health, SMS outbox queues, and retry backlogs to compute an overall health score.

---

### 5.4 Mapbox Token Server-Side Isolation

`MAPBOX_ACCESS_TOKEN` is:
- Stored exclusively in server-side environment (`.env` / Docker secrets).
- Used server-side in `app/services/geocoding.py` (background geocoding of tenant addresses) and `app/services/routing/geocoding.py` (forward geocoding and address search fallback).
- **Never serialized** into API response bodies, production frontend configs (`frontend/`), or public endpoints.
- The geocoding services construct the Mapbox URL server-side; coordinates are returned via `tenant.latitude`/`tenant.longitude` or `AddressAutocompleteItem` — not the raw secret token.
- (Note: The separate legacy prototype client in `mapbox/` uses its own public `pk.*` token strictly for browser-side tile rendering).

---

### 5.5 Admin System Health Endpoint

The `GET /api/admin/system/health` endpoint (implemented in [`app/api/routers/system.py`](file:///f:/Projects/fastapi_bookings/app/api/routers/system.py)) uses `app/core/redis.py` and the injected SQLAlchemy session to measure live service latency:

| Core Function | Used By | Purpose |
|---|---|---|
| `get_redis_client()` in `redis.py` | `_check_redis()` | Issue a real `PING` and measure round-trip ms |

The health endpoint never crashes — each probe is wrapped in `try/except`. If Redis or PostgreSQL is unavailable the service is reported as `"down"` and `api_status` is set to `"degraded"`.

**Background workers:** No Celery/ARQ queue system is configured. The endpoint reports `background_workers` as `{ status: "ok", latency_ms: null, detail: "source=none; no distributed task queue is configured" }` rather than inventing a fake count.

---

## Redis Integration & Key Namespacing

- **Key Prefixing**: All Redis keys are strictly formatted via `format_key()` with the prefix `fb:` or `fb:{tenant_id}:...` ensuring strict multi-tenant isolation.
- **Connection Pools**: Thread-safe sync (`get_redis_client()`) and async (`get_async_redis_client()`) connection pools lazily initialized with reconnect handling and bounded connection counts.
- **Health Checks**: Synchronous `ping()` and asynchronous `async_ping()` methods for liveness/readiness probes.
- **Resilient Fallback**: Graceful local in-memory fallback mechanisms protect callers during transient Redis unavailability.

---

## Data Safety & Privacy
- **Redaction by Design**: `telemetry.py` strips all customer identities, phone numbers, emails, addresses, and query-string tokens from traces and logs before exporting.
- **Low-Cardinality Attributes Only**: Spans record structural data like HTTP method, route template, status code, and tenant hash.
- **Hashed Identifiers in Caches**: OTP cache keys hash phone numbers (`fb:otp:{tenant_id}:{sha256(phone)}`) so cleartext customer numbers are never stored in cache keys.
- **Mapbox Token Isolation**: The geocoding API token is server-side only; coordinates are what the API returns, not the token.
- **JWT Purpose Isolation (`security.py`)**: `decode_access_token(token, expected_purpose=None)` fails closed (`None`) whenever `payload.get("purpose") != expected_purpose`, preventing single-purpose tokens (such as 2-minute `purpose="xai_ws_relay"` WebSocket relay JWTs) from being replayed on standard REST authentication endpoints.
- **Production Default-Secret Fail-Closed Guards (`config.py`)**: In `APP_ENV in ("production", "prod")`, `Settings.validate_production_security` raises `ValueError` at startup if `FLEXPRICE_WEBHOOK_SECRET` (`""` / `"test-flexprice-webhook-secret"`), `FLEXPRICE_API_KEY` (`""` / `"test-flexprice-api-key"`), or `CODEX_CONTROL_CENTRE_TOKEN` (`""` / `"local_secret"`) retain empty or development default values, or if `FLEXPRICE_SANDBOX_PORTAL_URL` is non-empty (in addition to `LOCAL_AUTH_BYPASS`, `SECRET_KEY`, `PUBLIC_API_KEY`, and SQLite).

---

## Known Issues, Edge Cases & Outstanding Work

1. **External SigNoz Collector Prerequisite**: `docker-compose.prod.yml` and `docker-compose.yml` do NOT spin up a SigNoz collector container. The collector must be running independently on port 4318 or `OTEL_SDK_DISABLED=true` must be set to avoid connection warning logs.
2. **Vendored `signoz/` Source Tree Removed**: The vendored `signoz/` source tree has been removed from the repository; SigNoz runs externally via official Docker images over OTLP (`OTEL_EXPORTER_OTLP_ENDPOINT`).
3. **`OTEL_SDK_DISABLED=true` in Pytest**: Enforced globally in `tests/conftest.py` to guarantee zero outbound network traffic during test execution.
4. **Third-Party Loggers**: Any newly introduced logger that sets `propagate = False` must be registered in `init_telemetry()` or its output will not reach OTLP log export.

---

## Verification & Testing Commands

Execute verified test commands against telemetry, security, and governance modules:
```powershell
# 1. Run telemetry pipeline and lifecycle tests
python -m pytest tests/test_telemetry_pipeline.py -v

# 2. Run telemetry privacy and attribute allowlist tests
python -m pytest tests/test_telemetry_privacy.py -v

# 3. Run telemetry redaction and PII filter tests
python -m pytest tests/test_telemetry_redaction.py -v

# 4. Run Phase 5 governance, tenant resolution, and security isolation suite
python -m pytest tests/test_tenant_resolution.py tests/test_security_isolation_remediation.py tests/test_auth_deactivated_and_config.py tests/test_wp5_fail_closed.py -v
```

`PHONE_VERIFICATION_TRUSTED_PROXIES` is a comma-separated CIDR allowlist for reverse proxies whose forwarded client addresses may be trusted. Untrusted peers cannot choose their source address using forwarded headers. `PHONE_VERIFICATION_SOURCE_LIMIT` defaults to 100 requests per ten minutes per tenant/source. With no trusted-proxy configuration, all customers behind a shared proxy may share one limit; configure and test it against the actual deployment topology.


## Google outbound staged delivery

`GOOGLE_CALENDAR_OUTBOUND_DURABLE_ENABLED` defaults to false; enabling it starts the staged PostgreSQL-only booking-update worker. Leave it off until the migration, single-writer cutover and release checks are complete.

SMS_USAGE_DISPATCH_ENABLED defaults to false. The dedicated sms-usage worker can reconcile stale local holds with dispatch off. Enable network submission only after verifying the target Flexprice environment, v1 ingest contract, deduplication and operator reconciliation.


## Google outbound-only behavior

The app never pulls Google events for availability. Google may mirror app booking create, update and cancellation when the staged outbound worker is enabled. The existing inbound worker flag is ignored. Legacy busy-block reads return an empty list; the former import action returns HTTP 410. No existing rows are deleted by this change.
