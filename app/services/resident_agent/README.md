# Resident Autonomous Agent & Code Sentinel

## Purpose & Scope
The `app/services/resident_agent/` module provides persistent, autonomous codebase supervision, deep subsystem audits, telemetry health sentinels, and transaction integrity fuzzers for **FastAPI Bookings**.

Key responsibilities:
- Continuous scanning of repository integrity, route registrations, and schema boundaries.
- Platform-owner-authenticated Server-Sent Events (SSE) telemetry broadcast to the admin control panel.
- Bounded skill discovery and reads through the read-only Skills RAG service on `127.0.0.1:8008`.
- Transactional race-condition stress fuzzing to verify zero-double-booking locking under concurrent load.
- Remediation planning for human review; this module does not execute code changes.

---

## Architecture & Key Files

```text
app/services/resident_agent/
├── __init__.py             # Codex Resident Autonomous Agent package exports
├── alert_dispatcher.py     # Two-way alert channel and remote approval dispatcher (`AlertDispatcher`)
├── code_auditor.py         # Automated static and runtime code auditor across subsystems (`CodeAuditor`)
├── engine.py               # Central resident autonomous agent orchestrator (`ResidentAgentEngine`)
├── event_broker.py         # In-memory SSE event dispatch and replay (`ResidentAgentEventBroker`)
├── executor.py             # Unavailable remediation-execution boundary (`SafeFixExecutor`, fail-closed)
├── remediation_planner.py  # Automated remediation planner for human review (`RemediationPlanner`)
├── sentinel_scheduler.py   # Autonomous sentinel heartbeat and periodic sweep scheduler (`SentinelScheduler`)
├── skill_library.py        # Bounded port-8008 Skills RAG client (`SkillLibrary`); no host-file reads
├── stress_fuzzer.py        # Synthetic high-concurrency race-condition fuzzer (`ConcurrencyStressFuzzer`)
├── tech_radar.py           # Competitor and market technology radar (`MarketTechRadar`)
├── telemetry_sentinel.py   # Telemetry, outbox, and service health sentinel (`TelemetrySentinel`)
└── web_researcher.py       # Real-time internet research engine for the resident agent (`WebResearcher`)
```

---

## Setup, Configuration & Dependencies
- **Routes Exposed**: `/api/admin/resident-agent/status`, `/api/admin/resident-agent/events`, `/api/admin/resident-agent/audit`, `/api/admin/resident-agent/fuzz-concurrency`.
- **Database Tables**: Uses `bookings`, `booking_slot_allocations`, and `providers` for transactional lock fuzzing.
- **Dependencies**: Uses `asyncio`, `SQLAlchemy`, and standard FastAPI background tasks.
- **Authorization**: Every resident endpoint, including SSE, requires `require_platform_owner`. The SSE client authenticates with request headers; bearer values are never placed in query strings.
- **Skills RAG**: `SKILLS_RAG_URL` may override the loopback default. Explicit browser searches report HTTP 503 when the daemon is unavailable; advisory background enrichment degrades to no skill context. HTTP, socket, sandbox-denial, and malformed-response failures are all normalized to the same unavailable boundary.
- **Query Privacy**: Resident prompts, issue titles, customer text, tokens, and notes are never forwarded as Skills RAG URL parameters. The client derives at most twelve deduplicated terms from a fixed technical allowlist and uses a generic fallback when no term matches.

---

## Core Workflows & Contracts

### 1. Deep Subsystem Audit Flow
1. Admin triggers audit via UI or `POST /api/admin/resident-agent/audit`.
2. `code_auditor.py` (`CodeAuditor`) and `telemetry_sentinel.py` (`TelemetrySentinel`) execute verification passes across:
   - Route registration and precedence.
   - PII redaction compliance in telemetry.
   - Database foreign key cascades and multi-tenant isolation.
   - Outbox queue drain health.
3. Results are coordinated by `engine.py` (`ResidentAgentEngine`), stored in memory, and streamed via `event_broker.py` (SSE) to the admin frontend.

### 2. Concurrency & Race-Condition Fuzzing
1. Client requests fuzzer execution with `concurrency_level` (10x–30x).
2. `stress_fuzzer.py` (`ConcurrencyStressFuzzer`) generates concurrent coroutines targeting the exact same provider slot simultaneously.
3. Verifies that exactly one transaction succeeds while the rest are caught by atomic constraints (100% double-booking prevention).

### 3. Fail-Closed AI Advisory (`POST /api/admin/resident-agent/advisory`)
1. `ResidentAgentEngine.provide_advisory()` gathers optional web research and bounded local skill citations, then calls GPT-4o via `AsyncOpenAI`.
2. When `OPENAI_API_KEY` is unconfigured or the SDK is unavailable, it publishes an `error` event (`title="Advisory Failed"`) and raises `AdvisoryUnavailableError` (mapped to HTTP `503`).
3. When the upstream OpenAI call fails, it publishes an `error` event (`title="Advisory Failed"`) and raises `AdvisoryUpstreamError` (mapped to HTTP `502`). No static template prose or hardcoded fallback recommendations are returned.

---

## Data Safety, Multi-Tenancy & PII Isolation
- Fuzzing transactions run with isolated synthetic tenant labels (`fuzz_tenant_test`).
- All synthetic test bookings are rolled back or cleaned up immediately post-test.
- Zero customer PII or sensitive keys are logged in audit reports or emitted over SSE.
- Skill content is retrieved only by validated indexed identifier. Absolute paths, traversal strings, and direct filesystem reads are rejected.

---

## Known Issues, Edge Cases & Outstanding Work
- Fuzzer requires database row-level locking (`SELECT ... FOR UPDATE`) or discrete slot allocations; SQLite file locks behave differently from PostgreSQL row-level locks under extreme concurrency.
- The remediation executor is intentionally unavailable. It publishes an `UNAVAILABLE` status and rejects execution because no isolated coding worker, verification runner, or independent-review path is connected.
- Future work requires a separately approved worker with an isolated Git worktree, actual verification evidence, independent review, and deployment separation. Do not replace this boundary with simulated success.
- The event broker remains process-local and platform-owner scoped; durable run-scoped replay belongs to the separately approved supervisor persistence phase.

---

## Verification & Testing Commands
```bash
# Run resident agent unit and integration tests
.venv\Scripts\python.exe -m pytest tests/test_resident_agent.py -v

# Run race-condition baseline verification
.venv\Scripts\python.exe -m pytest tests/test_gate1_gate3_baseline.py -v
```
