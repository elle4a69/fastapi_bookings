# URL Shortener Service (`shortURLs/`)

FastAPI URL shortener backed by MongoDB. The service exposes bounded single and batch creation, redirect, deletion, health, and Prometheus metrics endpoints on port `8002`.

---

## 1. Purpose & Scope

The `shortURLs/` module is a standalone FastAPI microservice providing high-throughput, bounded URL shortening and redirection backed by MongoDB (PyMongo Async).

- **Core Ownership**:
  - Single and batch URL shortening (`POST /api/v1/shorten/`, `POST /api/v1/shorten/batch/`, `POST /api/v1/shorten/batch/concurrent/`).
  - Short-code redirection (`GET /api/v1/{short_code}`) and deletion (`DELETE /api/v1/urls/delete/{short_code}`).
  - Process-level capacity controls (`MAX_BATCH_SIZE`, `BATCH_MAX_CONCURRENCY`, `MAX_REQUEST_BODY_BYTES`).
  - Liveness (`/health/live`), readiness (`/health/ready`), structured logging (`structlog` with validated `X-Request-ID`), and Prometheus metrics (`/metrics/`).
  - Safe MongoDB deduplication and unique-index migration tooling (`app.utils.data_cleanup`).
- **Explicit Non-Goals**:
  - Does not access the primary FastAPI Bookings SQLite/PostgreSQL database.
  - Does not replace ingress-level rate limiting, TLS termination, or distributed OpenTelemetry tracing.

---

## 2. Architecture & Key Files

```
shortURLs/
├── docker-compose.yml                  # Local Docker Compose stack (web on 8002 -> 8000, mongo:7.0.16 on 27017)
├── start.bat                           # Windows local launch helper
├── README.md                           # Living documentation (Rule 10)
└── src/
    ├── app/
    │   ├── main.py                     # FastAPI app entrypoint, health checks, Prometheus /metrics/
    │   ├── api/
    │   │   ├── dependencies.py         # Request dependencies
    │   │   └── endpoints/
    │   │       ├── auth.py             # Auth endpoints
    │   │       └── url.py              # Single/batch shorten, redirect, and delete endpoints
    │   ├── core/                       # Settings and security helpers
    │   ├── db/
    │   │   ├── url_crud.py             # Async MongoDB CRUD and retry logic
    │   │   ├── url_mongodb.py          # PyMongo Async client lifecycle
    │   │   └── url_redis.py            # Optional Redis cache helper
    │   ├── middleware/
    │   │   ├── observability.py        # structlog X-Request-ID binding & Prometheus request metrics
    │   │   └── request_size.py         # MAX_REQUEST_BODY_BYTES enforcement middleware
    │   ├── models/domain.py            # Domain models
    │   ├── schemas/url.py              # Pydantic request/response schemas and batch envelopes
    │   ├── services/
    │   │   ├── auth_service.py         # Authentication service
    │   │   └── url_service.py          # Shortening, batch orchestration, and redirect logic
    │   └── utils/
    │       ├── data_cleanup.py         # Read-only audit & apply/rebuild-indexes MongoDB migration CLI
    │       ├── rate_limiter.py         # Rate limiting helper
    │       ├── snowflake_utils.py      # Snowflake ID generator for short codes
    │       └── url_utils.py            # URL normalization and validation utilities
    └── tests/
        ├── fakes.py                    # Isolated in-memory fake MongoDB for unit/API tests
        ├── test_data_cleanup.py        # Data cleanup and index rebuild tests
        ├── test_docs_urls.py           # Documentation URL tests
        ├── test_security.py            # Security and validation tests
        ├── test_url.py                 # API endpoint contract tests
        ├── test_url_crud_retry.py      # CRUD retry behavior tests
        └── test_url_service.py         # Service-layer unit tests
```

---

## 3. Setup, Configuration & Dependencies

### Run Locally

```sh
docker compose up -d --build
```

The API is available at `http://localhost:8002` (container port `8000`, MongoDB `mongo:7.0.16-jammy` on `27017`):
- API docs: `/docs`
- Liveness: `/health/live`
- Readiness: `/health/ready`
- Metrics: `/metrics/`

### Capacity Controls & Environment Variables

The following environment variables provide bounded, configurable behavior:
- `MAX_BATCH_SIZE`: Maximum items per batch request (defaults to `100`).
- `BATCH_MAX_CONCURRENCY`: Maximum concurrent tasks in `/batch/concurrent/` (defaults to `10`).
- `MAX_REQUEST_BODY_BYTES`: Maximum HTTP request body size in bytes (defaults to `524288`).
- `LOG_JSON`: Set `LOG_JSON=true` in production for structured JSON logs.
- `LOG_LEVEL`: Controls `structlog` verbosity.

The application limits protect each process. A production ingress should still enforce its own request-body, connection, and tenant-rate limits.

---

## 4. Core Workflows & Contracts

### 4.1 HTTP API Endpoints
- `POST /api/v1/shorten/`
- `POST /api/v1/shorten/batch/`
- `POST /api/v1/shorten/batch/concurrent/`
- `GET /api/v1/{short_code}`
- `DELETE /api/v1/urls/delete/{short_code}`

Both batch endpoints return the same ordered response envelope:

```json
{
  "results": [
    {
      "index": 0,
      "long_url": "https://example.com/",
      "status": "success",
      "short_url": "http://short.url/abc",
      "created_at": 123,
      "error_code": null,
      "retryable": false
    }
  ],
  "success_count": 1,
  "failure_count": 0
}
```

All-success batches return HTTP `200`. Partial failures return HTTP `207` with safe per-item error codes; database exception text is never returned to clients.

### 4.2 Logging and Observability
`structlog` produces structured logs and binds a validated `X-Request-ID` to each request. Set `LOG_JSON=true` in production and use `LOG_LEVEL` to control verbosity. Prometheus request and batch-item metrics are exposed at `/metrics/`.

### 4.3 MongoDB Migration
The service uses PyMongo Async. Before deploying the unique `short_code` index to an existing database:

```sh
python -m app.utils.data_cleanup --export dup_report.json
python -m app.utils.data_cleanup --apply --rebuild-indexes --export dup_report.json
```

The first command is read-only. The second command:
1. merges duplicate `long_url` records;
2. synchronizes `short_code` from `short_url`;
3. reassigns duplicate codes while updating both fields together;
4. validates all invariants;
5. replaces a legacy non-unique `short_code` index only after validation passes.

Back up the database before applying the migration.

---

## 5. Data Safety & Isolation

- **Safe Error Envelopes**: Partial batch failures return HTTP `207` with sanitized per-item `error_code` values; raw database exception text is never exposed to clients.
- **Bounded Resource Consumption**: `MAX_REQUEST_BODY_BYTES`, `MAX_BATCH_SIZE`, and `BATCH_MAX_CONCURRENCY` bound memory and database load per request.
- **Test Isolation**: API tests use HTTPX `ASGITransport` and an isolated in-memory fake database (`src/tests/fakes.py`). They do not require a live HTTP server and cannot write into the configured MongoDB instance.
- **Database Isolation**: Runs against its own dedicated MongoDB volume (`mongo_data`), completely isolated from the main FastAPI Bookings relational database.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **No Distributed Tracing**: Distributed tracing is intentionally not included yet. Request IDs (`X-Request-ID`) provide correlation without adding an OpenTelemetry collector to this single service.
- **Ingress-Level Limits Required**: Process-level capacity controls do not replace edge/ingress rate limiting, connection caps, or multi-tenant quota enforcement in production deployments.

---

## 7. Verification & Testing Commands

```sh
# Run the test suite inside the Docker web container
docker compose exec web pytest -q

# Verify living documentation compliance from repository root
python scripts/verify_living_docs.py --path shortURLs/README.md
```
