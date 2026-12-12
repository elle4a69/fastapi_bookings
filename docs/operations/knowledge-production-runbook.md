# FastAPI Bookings — Knowledge Subsystem Production Operations Runbook

**Document Revision:** 2.0.0  
**Target Architecture:** FastAPI Bookings Production Topology (PostgreSQL 16 + pgvector, Redis 7, FastAPI, Autonomous Daemons)  
**Specification References:** Sections 10–15, 24–28, 30–37, 39–42  
**Security Classification:** Highly Confidential — Zero credentials, secrets, or PII logged or exposed.

---

## 1. System Architecture & Topology

The FastAPI Bookings production system deploys a decoupled, fault-tolerant topology designed for strict multi-tenant isolation, data integrity, and operational resilience.

### Service Topology (`docker-compose.prod.yml`)
- **`web`**: Multi-worker ASGI application server (`uvicorn app.main:app --workers 4`), hosting REST APIs, public booking widgets, and diagnostics.
- **`curator-worker`**: Autonomous background worker (`python -m app.services.knowledge.curator_worker`) leasing and converting pending `LearningEvents` into approved curated memories.
- **`postgres`**: Authoritative relational and `pgvector` HNSW vector store (`pgvector/pgvector:pg16`). All tenants, providers, bookings, learning events, curated memories, and audit logs originate here.
- **`redis`**: Ephemeral caching and distributed rate limiting (`redis:7-alpine`). Disposable without permanent data loss.

### Network Isolation (Section 26)
- All database and cache containers (`postgres`, `redis`) reside exclusively on the private internal Docker bridge network: `fastapi_bookings_internal`.
- **Zero public host port bindings**: Ports 5432 and 6379 are never exposed to the public internet or external host interfaces.
- The `web` service binds to `127.0.0.1:7080` to receive requests strictly through the reverse proxy / TLS termination layer.

---

## 2. Service Management & Worker Operations

### Starting Services
```bash
# Start all production services in detached mode
docker compose -f docker-compose.prod.yml up -d

# Verify all containers are healthy
docker compose -f docker-compose.prod.yml ps
```

### Stopping Services & Graceful Shutdown
All daemons implement signal traps (`SIGTERM`, `SIGINT`) allowing in-flight batches to complete before process exit.
```bash
# Graceful stop with 30s timeout for worker shutdown
docker compose -f docker-compose.prod.yml stop -t 30

# Terminate containers
docker compose -f docker-compose.prod.yml down
```

### Restarting Workers Independently
```bash
# Restart Curator worker
docker compose -f docker-compose.prod.yml restart curator-worker
```

### Manual Worker Execution (Diagnostics / Recovery)
Workers can be run manually in one-shot or continuous foreground mode:
```bash
# Foreground execution of curator worker
python -m app.services.knowledge.curator_worker
```

---

## 3. Health Checks & Diagnostics Endpoints (Section 24)

### Granular Readiness Probe: `/api/v1/diagnostics/readiness`
The platform exposes a consolidated, granular health check verifying every backing dependency:
```bash
curl -s http://127.0.0.1:7080/api/v1/diagnostics/readiness
```

**Response Format:**
```json
{
  "status": "healthy",
  "fastapi": "healthy",
  "postgresql": "healthy",
  "redis": "healthy",
  "curator_worker": "healthy"
}
```

- **HTTP 200**: All core systems operational (`status: "healthy"`).
- **HTTP 503**: Primary database unreachable or degraded (`status: "degraded"`).

### Additional Probes
- `/ready`: Lightweight Kubernetes/Docker database connectivity check (`SELECT 1`).
- `/health`: Fast liveness check for reverse proxy health monitoring.
- `/api/admin/diagnostics/telemetry/status`: Observability exporter status check.

---

## 4. PostgreSQL Backup & Restoration Procedures (Sections 11, 12)

PostgreSQL is the single source of truth. Backups must be performed regularly and validated periodically via restore drills.

### Logical Backup Procedure (Section 11)
Execute a consistent logical database backup using `pg_dump`. Credentials are drawn from environment configuration and never passed on command-line arguments.

```bash
# Set timestamp variable
TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
BACKUP_FILE="backups/fastapi_bookings_backup_${TIMESTAMP}.sql"

# Execute pg_dump from within the isolated database container
docker exec fastapi_bookings_postgres_prod pg_dump -U postgres --clean --if-exists -f /tmp/backup.sql fastapi_bookings

# Copy backup to host repository
docker cp fastapi_bookings_postgres_prod:/tmp/backup.sql "${BACKUP_FILE}"
docker exec fastapi_bookings_postgres_prod rm /tmp/backup.sql

# Log backup metadata (Timestamp, Database, Size, Version)
echo "Backup saved to: ${BACKUP_FILE}"
ls -lh "${BACKUP_FILE}"
```

### Restoration Verification Drill (Section 12)
Restore drills must verify schema alignment and exact row counts without modifying or disturbing the production database:

1. **Create Disposable Verification Database**:
   ```bash
   docker exec fastapi_bookings_postgres_prod psql -U postgres -c "CREATE DATABASE fastapi_bookings_restore_verify;"
   ```

2. **Restore Logical Dump**:
   ```bash
   docker cp "${BACKUP_FILE}" fastapi_bookings_postgres_prod:/tmp/restore.sql
   docker exec fastapi_bookings_postgres_prod psql -U postgres -d fastapi_bookings_restore_verify -f /tmp/restore.sql -q
   docker exec fastapi_bookings_postgres_prod rm /tmp/restore.sql
   ```

3. **Verify Alembic Migration State**:
   ```bash
   docker exec fastapi_bookings_postgres_prod psql -U postgres -d fastapi_bookings_restore_verify -c "SELECT version_num FROM alembic_version;"
   ```
   *Expected Head:* Must match current production revision head (e.g. `b2c3d4e5f6a7`).

4. **Verify Representative Model Row Parity**:
   ```sql
   SELECT 'tenants' AS model, COUNT(*) FROM tenants
   UNION ALL SELECT 'providers', COUNT(*) FROM providers
   UNION ALL SELECT 'clients', COUNT(*) FROM clients
   UNION ALL SELECT 'bookings', COUNT(*) FROM bookings
   UNION ALL SELECT 'conversations', COUNT(*) FROM sms_conversations
   UNION ALL SELECT 'messages', COUNT(*) FROM sms_messages
   UNION ALL SELECT 'learning_events', COUNT(*) FROM learning_events
   UNION ALL SELECT 'curated_memories', COUNT(*) FROM curated_memories
   UNION ALL SELECT 'sms_bootcamp_settings', COUNT(*) FROM sms_bootcamp_settings;
   ```
   *Verification:* Ensure row counts match pre-backup source counts 1:1.

5. **Clean Up Verification Database**:
   ```bash
   docker exec fastapi_bookings_postgres_prod psql -U postgres -c "DROP DATABASE fastapi_bookings_restore_verify;"
   ```

---

## 5. Disposable Infrastructure Recovery

### Redis Cache Recovery (Section 14)
Redis is strictly an ephemeral acceleration and distributed synchronization layer:
- **Stored Data**: Retrieval cache keys (`fb:knowledge:retrieval:*`), temporary session locks, rate limit counters.
- **Recovery Strategy**:
  1. Restart or wipe Redis instance at will (`docker compose -f docker-compose.prod.yml restart redis`).
  2. Cache misses automatically trigger authoritative read-through to PostgreSQL `pgvector`.
  3. No operational data loss occurs on complete Redis failure or cache flushing (`redis-cli flushall`).

---

## 6. Worker Crash Recovery & Stale Lease Reclamation (Section 15)

The autonomous worker (`curator-worker`) uses lease-based concurrency locks to guarantee exactly-once execution across horizontal worker instances.

### How Worker Leasing Works
1. When a worker claims an item (`LearningEvent`), it atomically assigns:
   - `lease_owner = <worker_uuid>`
   - `lease_expires_at = now() + interval (2 minutes)`
   - `status = "processing"`
2. If the worker process crashes, is killed, or suffers an OOM event mid-batch:
   - The lease naturally expires after 120 seconds.
   - On the next poll cycle, any active worker queries `WHERE status = 'processing' AND lease_expires_at < now()`.
   - The stale item is claimed by a healthy worker, increments `attempt_count`, and continues processing.
3. **No manual intervention is required** for transient crashes.

---

## 7. Failed Learning Event Inspection & Replay Procedure (Section 39)

When a `LearningEvent` fails processing across 5 consecutive attempts (`attempt_count >= max_retries`), it transitions to `failed`.

### Inspecting Failed Events
Inspect failed learning events directly in PostgreSQL without exposing PII:
```sql
SELECT id, tenant_id, event_type, attempt_count, last_error, updated_at
FROM learning_events
WHERE status = 'failed'
ORDER BY updated_at DESC
LIMIT 50;
```

### Replay Procedure
Once the root cause is resolved, reset failed items to `pending`:
```sql
UPDATE learning_events
SET status = 'pending',
    attempt_count = 0,
    last_error = NULL,
    lease_owner = NULL,
    lease_expires_at = NULL,
    next_attempt_at = NOW()
WHERE status = 'failed' AND tenant_id = 1;
```
The `curator-worker` will immediately claim and re-process the batch.

---

## 8. Rollback Safety (Sections 32, 33)

**NEVER run destructive database rollbacks** (`alembic downgrade`) in production. Schema additions are strictly backward-compatible. All knowledge persistence and retrieval operates directly against PostgreSQL `pgvector` with Redis epoch caching.

---

## 9. Observability, Monitoring & Alerts (Sections 34, 35)

### OpenTelemetry / SigNoz Metrics & Traces
The application instruments all critical paths with structured telemetry:
- `knowledge.curator.process_batch`: Number of events processed, duration, error counts.
- `knowledge.retrieval`: Total retrieval duration, cache hit ratio, PostgreSQL `pgvector` latency.

### Recommended Alert Conditions
| Alert Name | Condition | Severity | Notification Channel | Remediation |
|------------|-----------|----------|----------------------|-------------|
| **PostgreSQL Unreachable** | `readiness.postgresql == unhealthy` | P1 - CRITICAL | PagerDuty / Ops Call | Check container health, disk space, and connection pool |
| **Worker Crash Loop** | Worker restarts > 3 in 10 mins | P1 - CRITICAL | Slack / Ops On-Call | Inspect worker container logs for unhandled exceptions |
| **Failed Curation Spurt** | > 10 failed learning events / hour | P2 - HIGH | Slack #alerts | Run failed event inspection query, inspect `last_error` |
| **Cache Miss Anomaly** | Cache hit ratio < 20% over 1 hour | P3 - MEDIUM | Slack #ops | Check Redis connectivity and key TTL configurations |

---

## 10. Common Failure Symptoms & Remediation Guide

### 1. Connection Pool Exhaustion (`QueuePool limit of size 10 overflow 20 reached`)
- **Symptom**: HTTP 500s or hanging API requests.
- **Cause**: Slow unindexed queries or worker sessions not closing properly.
- **Action**: Verify `DB_POOL_SIZE` and `DB_MAX_OVERFLOW` settings. Ensure all workers use context managers (`with SessionLocal() as db:`).

### 2. Worker Starvation / Processing Stalled
- **Symptom**: `LearningEvent` queue growing, status remains `pending`.
- **Cause**: Worker daemon died without restarting, or all workers holding expired leases.
- **Action**: Check `docker compose -f docker-compose.prod.yml ps`. Restart `curator-worker` if down.

---

## 11. Pre-Deployment Checklist (Section 42)

Before any release or cutover to production, the Release Engineer must sign off on the following:

- [ ] **1. Secrets Validation**:
  ```bash
  python scripts/verify_production_secrets.py --env production
  ```
  *Requirement:* Exit code 0, all secrets marked `SECURE`, zero `MISSING` or `INSECURE`.
- [ ] **2. Test Suite & Release Gates**:
  ```bash
  python scripts/verify_all_release_gates.py
  ```
  *Requirement:* All verification gates passing.
- [ ] **3. Fresh Database Backup**:
  Logical backup taken and verified per Section 4 above.
- [ ] **4. Alembic Migration Alignment**:
  ```bash
  python -m alembic current
  ```
  *Requirement:* Current revision matches migration head.
- [ ] **5. Readiness Endpoint Verified**:
  ```bash
  curl -s http://127.0.0.1:7080/api/v1/diagnostics/readiness
  ```
  *Requirement:* Returns `200 OK` with `"status": "healthy"`.
