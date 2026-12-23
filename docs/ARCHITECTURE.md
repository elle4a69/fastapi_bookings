# FastAPI Bookings — Deep System Architecture

This document specifies the technical architecture, domain models, concurrency guarantees, integration boundaries, and security invariants governing **FastAPI Bookings**.

---

## 1. High-Level Architectural Topology

FastAPI Bookings is structured around an event-driven, multi-tenant backend built on FastAPI and SQLAlchemy, integrating transactional outbox workers, autonomous dialogue agents, and real-time frontend consumers. The backend Python dependency stack (`requirements.txt`) includes the official `openai` SDK (`openai>=1.50.0`) for LLM chat completions, tool calling, and vector embedding generation across the Native Business Assistant, SMS AI orchestrator, and knowledge curation services.

```mermaid
graph TB
    subgraph Edge["Edge / Traffic Ingress"]
        CORS["CORS & Host Validation"]
        RateLimit["SlowAPI Rate Limiter"]
        Correlation["Correlation Middleware (X-Request-ID, X-Trace-ID)"]
    end

    subgraph AuthLayer["Authentication & Multi-Tenant Resolution"]
        TenantResolver["Tenant Host / Header Resolver (app/api/deps.py)"]
        JWTValidator["JWT Token Decoder (app/core/security.py)"]
        RBAC["Role Gatekeeper (owner, admin, manager, provider, client)"]
    end

    subgraph CoreServices["Domain Services Layer"]
        SchedEngine["Scheduling & Slot Allocator (app/services/slot_allocation_service.py)"]
        SMSAutopilot["SMS Autonomous Dialogue Engine (app/services/sms)"]
        ChatwootSync["Chatwoot Omnichannel Bridge (app/services/sms/chatwoot_service.py)"]
        MemoryCurator["Semantic Memory Curator (app/services/curation)"]
        ResidentSentinel["Resident Agent & Health Sentinel (app/services/resident_agent)"]
    end

    subgraph Persistence["Storage & Concurrency Controls"]
        RelationalDB[(PostgreSQL Primary / SQLite Dev)]
        SlotAllocTable[("booking_slot_allocations (uq_provider_slot_allocation)")]
        OutboxQueue[("outbox_events & sms_outbound_jobs")]
        VectorStore[("curated_memories (pgvector embeddings)")]
    end

    subgraph ExternalEcosystem["External Services"]
        OpenAI["OpenAI API (GPT-4o)"]
        Chatwoot["Chatwoot Community / Cloud"]
        ClickSend["ClickSend / MobileMessage Gateway"]
        CalCom["Cal.com API v1"]
        SigNoz["SigNoz OTLP Collector"]
    end

    CORS --> RateLimit --> Correlation --> TenantResolver --> JWTValidator --> RBAC
    RBAC --> CoreServices

    SchedEngine --> RelationalDB
    SchedEngine --> SlotAllocTable
    SchedEngine -.-> CalCom

    SMSAutopilot --> RelationalDB
    SMSAutopilot --> OutboxQueue
    SMSAutopilot -.-> OpenAI
    SMSAutopilot <--> ChatwootSync
    ChatwootSync <--> Chatwoot

    OutboxQueue --> ClickSend

    MemoryCurator --> VectorStore
    ResidentSentinel --> RelationalDB
    ResidentSentinel -.-> SigNoz
```

---

## 2. Multi-Tenancy Architecture

FastAPI Bookings employs a shared-database, tenant-column partitioned architecture governed by [app/models/tenant.py](file:///F:/Projects/fastapi_bookings/app/models/tenant.py) and enforced in [app/api/deps.py](file:///F:/Projects/fastapi_bookings/app/api/deps.py).

### 2.1 Subdomain Resolution Strategy
Every inbound HTTP request undergoes tenant scoping before routing:
1. **Hostname Subdomain Inspection**:
   - For local development: `[subdomain].localhost` is extracted directly (e.g. `simplydemo.localhost:7080`).
   - For deployed environments: The first label of a qualified 3+ label hostname is extracted (e.g. `simplydemo.bookopenapi.com`). Platform domains (such as `.run.app` or bare `localhost`) are excluded.
2. **Proxy Fallback**:
   - For internal tests, API tests, and developer scripts where custom hostnames are impractical, the dependency inspects the `X-Tenant` header or the `tenant` query parameter.
3. **Collision Rejection**:
   - If both a host subdomain and an explicit `X-Tenant` header are provided, they must match exactly; otherwise, an `HTTP 400 Bad Request` is raised (`Tenant host and supplied tenant context do not match.`).
4. **Tenant Scoping on Queries**:
   - All domain entities (`User`, `Client`, `Provider`, `Service`, `Booking`, `SmsAccount`, `SmsConversation`) require a foreign key to `tenants.id`.
   - All router endpoints inject `tenant: Tenant = Depends(get_current_tenant)` and append `.filter(Model.tenant_id == tenant.id)` to every SQL query.

---

## 3. Database Layer & Concurrency Model

### 3.1 ORM, Migration Strategy & Dialect Handling
- **Engine**: SQLAlchemy 2.0 ORM with asynchronous capabilities (`async_database_url` via `asyncpg` / `aiosqlite`).
- **Migrations & Schema Evolution**: Alembic manages incremental migrations ([alembic/versions/](file:///f:/Projects/fastapi_bookings/alembic/versions/)). When bootstrapping an empty database, [alembic/env.py](file:///f:/Projects/fastapi_bookings/alembic/env.py) provisions tables via `target_metadata.create_all()` and stamps the database at current `head`. Note that legacy pre-Alembic tables (53 tables) and certain newer models (`curated_memories`, `tenant_websites`, `client_disputes`) lack discrete `create_table` revision files, relying on bootstrap stamping or runtime initialization helpers (`init_website_tables()`, `init_dispute_tables()`).
- **Dialect Handling**: Supports PostgreSQL 15+ for production environments (enforcing row-level pessimistic locking `FOR UPDATE SKIP LOCKED` and native pgvector types) and SQLite 3.38+ for developer testing (where `FOR UPDATE` is ignored and pgvector distance is simulated in Python). Production environments explicitly forbid SQLite (`ValueError` raised in [app/core/config.py](file:///f:/Projects/fastapi_bookings/app/core/config.py)).
- **Vector Storage & pgvector (Port 4A, Alembic head `d4a1e7b8f902`)**: The `curated_memories` table features a 1536-dimensional vector column (`embedding vector(1536)` via `pgvector.sqlalchemy.Vector`) indexed by the PostgreSQL HNSW cosine index `ix_curated_memories_embedding_hnsw`. Real embeddings are generated via `app/services/knowledge/embeddings.py` using `OPENAI_EMBEDDING_MODEL` (default `text-embedding-3-small`, configured in `.env.example` and passed to `web`, `sms-worker`, and `curator-worker` in `docker-compose.prod.yml`), failing closed on upstream/dimension errors (zero random Gaussian noise fallback). Migration `d4a1e7b8f902_port4_knowledge_files_and_audit_issues.py` adds `knowledge_files` and `knowledge_audit_issues` for the Knowledge Curator Power Tools. Both [app/engine/prompt_assembler.py](file:///f:/Projects/fastapi_bookings/app/engine/prompt_assembler.py) and the active runtime SMS/knowledge pipeline retrieve knowledge directly from PostgreSQL `pgvector` with Redis composite-epoch caching, falling back to token-based keyword ranking on SQLite test engines when query embeddings are absent.

### 3.2 Integer Bounds & Identifier Safety
To prevent integer overflow vulnerabilities across 32-bit and 64-bit boundaries, database IDs are constrained in [app/api/deps.py](file:///F:/Projects/fastapi_bookings/app/api/deps.py):
- `MAX_DATABASE_ID = 9_223_372_036_854_775_807` (signed 64-bit BIGINT max).
- Path parameters utilize the `DatabaseId` annotation:
  ```python
  DatabaseId = Annotated[int, Path(ge=1, le=MAX_DATABASE_ID, description="Unique positive database identifier")]
  ```
- Any identifier out of bounds immediately fails validation with HTTP 422.

### 3.3 First-Submit-Wins Concurrency & Slot Allocation
Double-booking prevention is enforced at the database level rather than using brittle in-memory locks:
1. **Discrete 15-Minute Slot Slices**:
   - Appointments are decomposed into 15-minute discrete time buckets spanning the service duration plus buffers (e.g., a 60-minute appointment generates four 15-minute slices: `09:00`, `09:15`, `09:30`, `09:45`).
2. **Atomic Unique Constraints**:
   - Model [BookingSlotAllocation](file:///F:/Projects/fastapi_bookings/app/models/booking_slot_allocation.py) enforces a composite unique constraint:
     ```sql
     CONSTRAINT uq_provider_slot_allocation UNIQUE (provider_id, slot_start)
     ```
3. **Collision Detection (`is_slot_allocation_conflict`)**:
   - When concurrent requests attempt to book overlapping intervals for the same provider, the second transaction violates `uq_provider_slot_allocation`.
   - [app/services/slot_allocation_service.py](file:///F:/Projects/fastapi_bookings/app/services/slot_allocation_service.py) intercepts the `IntegrityError` (matching PostgreSQL error code `23505` and SQLite failure messages) and cleanly translates it to an `HTTP 409 Conflict` (`The selected time slot was just booked by another client.`).

---

## 4. SMS Assistant & Autonomous Dialogue Engine

The SMS engine ([app/services/sms/](file:///F:/Projects/fastapi_bookings/app/services/sms/)) delivers a conversational booking assistant over SMS/MMS.

```mermaid
sequenceDiagram
    autonumber
    actor Customer as Customer (Phone)
    participant Gateway as ClickSend / Transport
    participant Inbound as inbound_service.py
    participant DB as Relational DB
    participant AI as ai_orchestrator.py
    participant Outbox as outbox_worker.py

    Customer->>Gateway: Sends SMS "Book 2pm tomorrow"
    Gateway->>Inbound: POST /api/sms/webhooks/{transport}/{public_id}
    Inbound->>Inbound: Verify Webhook Signature
    Inbound->>DB: Check SmsInboundReceipt (Idempotency)
    Inbound->>DB: Resolve / Create SmsConversation
    Inbound->>DB: Insert SmsMessage (direction=inbound, customer_turn_ref)
    Inbound->>DB: Enqueue SmsAiJob (run_at = now + 5s debounce)
    Note over Inbound,DB: Transaction Committed

    alt Debounce expires & no further messages
        AI->>DB: Fetch pending SmsAiJob
        AI->>AI: Consolidate customer burst turn
        AI->>OpenAI: GPT-4o Chat Completion + Booking Tools
        OpenAI-->>AI: Tool Call (find_live_availability / create_booking)
        AI->>DB: Execute booking facade action
        AI->>DB: Enqueue SmsOutboundJob (Transactional)
        Outbox->>DB: Poll leased outbound jobs
        Outbox->>Gateway: HTTP Dispatch to Mobile Carrier
        Gateway-->>Customer: Outbound Confirmation SMS
    end
```

### 4.1 Inbound Receipts & Burst Debouncing
- **Deduplication**: Inbound webhooks insert an `SmsInboundReceipt` keyed by `(sms_account_id, event_key)`. Duplicate vendor deliveries are acknowledged and dropped.
- **Turn Ref Debounce**: Inbound messages from the same customer within 10 seconds share the same `customer_turn_ref`.
- **Pending Job Cancellation**: Each new message in a burst cancels prior un-executed `SmsAiJob` rows and sets a 5-second debounce window (`run_at = now() + 5s`).

### 4.2 OpenAI Function Calling & Local Rule Engine Fallback
- When `OPENAI_API_KEY` is present, [app/services/sms/ai_orchestrator.py](file:///F:/Projects/fastapi_bookings/app/services/sms/ai_orchestrator.py) uses OpenAI Tool Calling with:
  - `list_provider_services`
  - `find_live_availability`
  - `create_booking`
  - `cancel_booking`
- If OpenAI is unavailable, timed out, or unconfigured, the system automatically falls back to `run_local_rules_engine()`, ensuring zero customer abandonment.

### 4.3 Human Takeover & State Machine
- Conversations feature an explicit state toggle: `auto-reply` vs `human-takeover`.
- When an operator replies in Chatwoot or the admin dashboard, the conversation switches to `human-takeover`, disabling autonomous AI responses until explicitly restored.

---

## 5. Chatwoot Omnichannel Synchronization & Messaging

FastAPI Bookings maintains a dual-webhook integration architecture with Chatwoot:

### 5.1 Canonical Mirror Webhook (`/api/sms/chatwoot/webhook`)
Handled by [app/services/sms/chatwoot_service.py](file:///F:/Projects/fastapi_bookings/app/services/sms/chatwoot_service.py):
- **SmsChatwootBinding**: Links an internal `SmsConversation` to a Chatwoot `conversation_id`, `contact_id`, and `inbox_id`. Supports 3-tier binding granularity (Tenant default, Provider-dedicated, Location-dedicated).
- **Inbound Mirroring**: When an SMS is received via ClickSend, `send_chatwoot_message` posts it to Chatwoot as an incoming message via Chatwoot's REST API.
- **Outbound Staff Takeover**: When a human agent types a reply in Chatwoot, Chatwoot posts an outgoing message event to `/api/sms/chatwoot/webhook`. The service inserts an outbound `SmsMessage(author_type="staff")`, flips `conversation.state = "taken-over"`, cancels pending `SmsAiJob`s, and logs an `SmsConversationEvent(type="takeover")`.
- **Self-Echo Deduplication**: AI replies dispatched from FastAPI carry a `client_request_id` (matched via Chatwoot `source_id`). When Chatwoot echoes the outgoing webhook, the system acknowledges it without false-positive takeover.

### 5.2 AgentBot Webhook & Human Handoff (`/api/v1/chatwoot/webhook`)
Handled by [app/api/routers/chatwoot_agentbot.py](file:///F:/Projects/fastapi_bookings/app/api/routers/chatwoot_agentbot.py) and [app/services/messaging/chatwoot_handoff.py](file:///F:/Projects/fastapi_bookings/app/services/messaging/chatwoot_handoff.py):
- **De-confliction**: Automatically ignores events belonging to inboxes managed by active `SmsChatwootBinding`s to prevent duplicate replies.
- **Human Handoff**: Regex triggers (`requires_human_handoff`) transfer conversations to human agents (`PATCH /api/v1/accounts/{id}/conversations/{id}` with `status="open"` and private note).
- **Automated Dialogue Engine**: Routes customer turns to LangGraph dialogue engine (`app/engine/dialogue_graph.py`).
- **Memory Curation Hook**: On `conversation_resolved`, enqueues background memory curation tasks (`curate_conversation_background`).

---

## 6. Cal.com Headless Integration Adapter

The system integrates with Cal.com via [app/services/scheduling/calcom_adapter.py](file:///F:/Projects/fastapi_bookings/app/services/scheduling/calcom_adapter.py):
- Acts as an asynchronous headless client using `httpx.AsyncClient`.
- Maps external Cal.com event types to internal provider services.
- Queries external availability via `/slots` with configurable network timeouts and error fallbacks.
- Provides fallback to the local scheduling engine when Cal.com is unreachable.

---

## 7. OpenTelemetry Pipeline & Privacy Controls

Telemetry architecture is defined in [app/core/telemetry.py](file:///F:/Projects/fastapi_bookings/app/core/telemetry.py):

```mermaid
flowchart LR
    SpanSource["FastAPI / Routers / Services"] --> SpanProcessor["BatchSpanProcessor"]
    SpanProcessor --> ExporterWrapper["Allowlist SpanExporter Wrapper"]
    
    subgraph PrivacyFilter["Privacy & Allowlist Enforcement"]
        AllowlistKeys["Allowlist Attribute Keys (SAFE_ATTRIBUTE_KEYS)"]
        BoundedEnums["Bounded Low-Cardinality Enums (HTTP, SMS, AI)"]
        RedactRegex["PrivacySafeLogFilter (Tokens, Passwords, Queries, Emails)"]
    end
    
    ExporterWrapper --> PrivacyFilter
    PrivacyFilter --> OTLPExporter["OTLP HTTP Exporter (/v1/traces, /v1/logs, /v1/metrics)"]
    OTLPExporter --> SigNozCollector["SigNoz Collector (:4318)"]
```

### 7.1 Strict Attribute Allowlisting
Raw spans are scrubbed by `_FilteringSpanExporter`:
- Only keys in `SAFE_ATTRIBUTE_KEYS` (e.g. `http.method`, `http.route`, `http.status_code`, `service.name`, `db.system`) are forwarded.
- Query parameters, phone numbers, customer names, SMS message text, and tokens are completely stripped.

### 7.2 Log Privacy Redaction (`PrivacySafeLogFilter`)
General operational logs exported to SigNoz pass through `PrivacySafeLogFilter`:
- Bearer tokens, JWTs, and authorization headers (`Bearer [REDACTED]`).
- Passwords, API keys, cookies, secrets, and webhook signatures (`key=[REDACTED]`).
- URL query strings in HTTP access lines (`GET /path?[REDACTED]`) and generic URLs.
- Email addresses (`[REDACTED_EMAIL]`) and customer PII.

### 7.3 Logger Topology & Handler Lifecycle
- Operational `LoggingHandler` attached to root logger and non-propagating framework loggers (`uvicorn`, `uvicorn.access`, `uvicorn.error`, `fastapi`).
- Dedicated structured telemetry handler attached to `fastapi_bookings.telemetry` (`propagate=False`).
- Idempotent lifecycle tracking via `_telemetry_owned_handlers` on startup and shutdown.

## 8. Role-Based Access Control (RBAC) & Security Boundaries

Authentication uses stateless JWT tokens passed via the `X-Token` header. Roles are enforced hierarchically in [app/api/deps.py](file:///F:/Projects/fastapi_bookings/app/api/deps.py):

| Role | Access Scope | Dep Check |
| :--- | :--- | :--- |
| **Owner** | Full administrative and tenant management access | `get_current_owner` |
| **Admin** | Equivalent to Owner for backwards compatibility | `get_current_admin` |
| **Manager** | Operational management, scheduling, reviews | `get_current_manager_or_owner` |
| **Provider** | Calendar, own bookings, own profile, client notes | `get_current_provider_user` |
| **Staff** | Any authenticated internal personnel (Owner, Manager, Provider) | `get_current_staff` |
| **Client** | Client portal, view/reschedule own appointments | `get_current_client` |
| **Public** | Booking widget, availability lookup, arrival chime | `get_public_tenant` |

---

## 9. Verification & Architecture Testing

Run the full architectural regression and boundary test suite:
```powershell
# 1. Multi-tenancy isolation tests
pytest tests/test_multi_tenancy.py -v

# 2. Concurrency and slot collision prevention tests
pytest tests/test_concurrency.py -v

# 3. Telemetry pipeline and redaction validation
pytest tests/test_telemetry_pipeline.py tests/test_telemetry_redaction.py -v

# 4. SMS Engine and OpenAI tool contracts
pytest tests/test_sms_openai.py tests/test_sms_foundation.py -v

# 5. Browser zero-console-error & network verification gate (Playwright headless)
python scripts/verify_zero_console_errors.py
```

---

## 10. Knowledge Architecture & Autonomous Learning (`pgvector`) (Specs 26, 27, 46, 54, 65, 83–87, 108, 109)

The **Knowledge Subsystem** provides a governed, multi-tenant epistemic architecture built directly on PostgreSQL `pgvector` HNSW authoritative storage and Redis composite-epoch retrieval caching.

```mermaid
flowchart TD
    ProviderAction["1. Provider Action<br/>(Info Request Answer / Bootcamp Teaching / Draft Edit)"]
    LearningEvent["2. LearningEvent Ingestion<br/>(Transactional Outbox, PII Scrubbed)"]
    UnifiedCurator["3. Unified Curator Pipeline<br/>(Scope, Dynamic Rejection, Safety Quarantining)"]
    PostgreSQL["4. PostgreSQL + pgvector HNSW<br/>(CuratedMemory active / superseded)"]
    RedisCache["5. Redis Retrieval Cache<br/>(Key: ...:knowledge:{epoch}:{query_hash})"]
    KnowledgeGateway["6. Knowledge Gateway<br/>(Bounded Multi-Channel: <=5 Facts, <=3 Rules, <=2 Examples)"]
    PromptBuilder["7. Unified Prompt Builder<br/>(Spec 54 Precedence: Live App Truth > Knowledge)"]
    ProviderAgent["8. Provider Agent Response<br/>(OpenAI GPT-4o / Local Rules Autopilot)"]

    ProviderAction --> LearningEvent
    LearningEvent --> UnifiedCurator
    UnifiedCurator --> PostgreSQL
    PostgreSQL -.-> RedisCache
    PostgreSQL --> KnowledgeGateway
    RedisCache --> KnowledgeGateway
    KnowledgeGateway --> PromptBuilder
    PromptBuilder --> ProviderAgent
```

### 10.1 Key End-to-End Architectural Guarantees (Spec 109)
1. **Explicit Teaching**: When a provider answers an info request or teaches an agent in Bootcamp, the knowledge is curated directly into `CuratedMemory` without requiring redundant manual review.
2. **PostgreSQL `pgvector` Primary Authority (Spec 83)**: PostgreSQL `CuratedMemory` with HNSW vector indexing (`ix_curated_memories_embedding_hnsw`) is the single authoritative store for both durable persistence and semantic retrieval.
3. **Partitioned Isolation**: Strict multi-tenant and provider boundary isolation enforced across all partitions (`tenant:{id}:provider:{id}` vs `tenant:{id}:shared`), Redis keys, and PostgreSQL queries.
4. **Dynamic Data Rejection (Spec 19)**: Ephemeral booking data, real-time availability slots, quotes, and payment links are rejected from long-term memory (`REJECT_DYNAMIC`).
5. **Operational Truth Wins (Spec 53, 54)**: UnifiedPromptBuilder places live application/tool state (services, business hours, calendar availability) ahead of long-term curated knowledge in instruction precedence.
6. **Bounded Scale (Spec 48)**: Multi-channel retrieval guarantees bounded prompt size regardless of catalog volume: $\le 5$ durable facts, $\le 3$ behavioural rules, $\le 2$ style examples.
7. **Loss Tolerance (Spec 51)**: Offline Redis outages degrade gracefully to direct PostgreSQL `pgvector` queries with zero customer disruption.

---

## 11. Phase 5: Platform Owner Governance, Telemetry & Subdomain Gateway

### 11.1 Chatwoot SuperAdmin Deep-Link Endpoint

**Route:** `GET /api/admin/governance/chatwoot-links` ([`app/api/routers/general_systems.py`](file:///F:/Projects/fastapi_bookings/app/api/routers/general_systems.py))

Platform owners navigate directly to the Chatwoot SuperAdmin console and the tenant's dedicated Chatwoot workspace from the admin panel. URLs are derived server-side from `CHATWOOT_BASE_URL` and `tenant.chatwoot_account_id`. No URL hardcoding in the frontend.

**Response contract:**
```json
{
  "ok": true,
  "super_admin_url": "{CHATWOOT_BASE_URL}/super_admin",
  "account_url": "{CHATWOOT_BASE_URL}/app/accounts/{chatwoot_account_id}",
  "chatwoot_account_id": 42,
  "base_url": "http://localhost:4000"
}
```
`account_url` is `null` when the tenant has no provisioned Chatwoot account.

**Frontend integration:** [`frontend/src/pages/admin/system.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/system.tsx) fetches the endpoint on mount and renders two real deep-link buttons.

---

### 11.2 RFC 6761 `*.localhost` Subdomain Gateway Routing

**Location:** [`app/api/deps.py`](file:///F:/Projects/fastapi_bookings/app/api/deps.py)

Developers use `tenant.localhost:7080` and `tenant.localhost:7070` without DNS or hosts-file changes. Port stripping ensures `clinic.localhost:7080` and `clinic.localhost` both resolve to `clinic`. Fallback to `X-Tenant` header supports API clients and test fixtures. Unknown subdomains → HTTP 404; mismatch between host and header → HTTP 400.

---

### 11.3 SigNoz Telemetry PII Isolation

**Location:** [`app/core/telemetry.py`](file:///F:/Projects/fastapi_bookings/app/core/telemetry.py)

`PrivacySafeSpanExporter` + `SanitizedSpanProxy` enforce `SAFE_ATTRIBUTE_KEYS` (frozenset). Any attribute not in the allowlist is silently dropped before SigNoz export. Value-level redaction catches email-like, phone-like, and bearer-token values even within allowed keys. `PrivacySafeLogFilter` covers all OTLP log pipelines.

---

### 11.4 Mapbox Token Server-Side Isolation & Geospatial Services

The server-side secret `MAPBOX_ACCESS_TOKEN` is used strictly within backend services:
- [`app/services/geocoding.py`](file:///F:/Projects/fastapi_bookings/app/services/geocoding.py): Background task geocoding tenant business addresses to `Tenant.latitude`/`Tenant.longitude`.
- [`app/services/routing/geocoding.py`](file:///F:/Projects/fastapi_bookings/app/services/routing/geocoding.py): Multi-tier forward geocoding and address search (`search_addresses_mapbox`) fallback when query cannot be resolved via the local Australian postcodes database (`au_postcodes.db`).

The server secret `MAPBOX_ACCESS_TOKEN` is never returned in API responses, never logged, and never exposed to the production frontend (`frontend/`). The separate prototype client (`mapbox/`) uses its own public Mapbox token (`pk.*`) for client-side raster/vector tile rendering on interactive maps.

---

### 11.5 Phase 5 Test Coverage

| Test File | Coverage |
|---|---|
| [`tests/test_tenant_resolution.py`](file:///F:/Projects/fastapi_bookings/tests/test_tenant_resolution.py) | RFC 6761 port stripping, reserved label exclusion, X-Tenant fallback, unknown → 404, missing → 400, mismatch → 400 |
| [`tests/test_telemetry_privacy.py`](file:///F:/Projects/fastapi_bookings/tests/test_telemetry_privacy.py) | SAFE_ATTRIBUTE_KEYS completeness, PII key exclusion, SanitizedSpanProxy filtering, value-level redaction, log filter |

---

## 12. Native Business Assistant & Realtime Voice Subsystem Architecture

### 12.1 Overview & Invariants
The Native Business Assistant delivers administrative conversational intelligence, in-app onboarding automation, and real-time voice interaction for platform tenants, governed by strict invariants:
- **100% Native Architecture**: Fully persisted and executed within FastAPI Bookings with zero runtime dependencies on legacy codebases.
- **Absolute Prohibition of Mocks (AGENTS.md Rule 3)**: All tools, voice relays, form adapters, and availability queries interact with real services and database transactions.
- **Visible Form Operation**: Agent writes stage values into UI form adapters (`stage_fields`) without premature database persistence (`staged_fields != saved`).
- **Cryptographic Gateways**: Consequential business mutations (identity updates, rule activations, website publications) require single-use HMAC-SHA256 confirmation nonces with 5-minute TTLs.
- **Staged Rollout Gating**: Controlled by `BUSINESS_ASSISTANT_ROLLOUT_STAGE` (`disabled`, `internal_synthetic`, `owner_staging`, `enabled`).

### 12.2 Canonical 16-Tool Voice Schema (`VOICE_BUSINESS_ASSISTANT_TOOLS`)
To prevent tool confusion, hallucinated navigations, and token bloat during real-time voice sessions, the voice engine is constrained to a canonical 16-tool schema:
1. **Navigation & UI (2)**: `navigate_route`, `highlight_field`
2. **Form & Onboarding Writes (6)**: `stage_fields`, `validate_form`, `request_save_authorization`, `commit_save`, `ask_clarification`, `pause_takeover`
3. **Essential Reads (6)**: `list_services`, `list_providers`, `check_slot_availability`, `get_onboarding_status`, `read_system_settings`, `diagnostic_report`
4. **Rule Writes (2)**: `draft_business_rule`, `activate_business_rule`

Duplicate aliases and non-voice tools (`save_form`, `prepare_fields`, `fill_form`, `navigate_show`, `read_status`, `read_context`, `read_onboarding_progress`) are strictly omitted from voice session schemas while remaining available in text chat.

### 12.3 Dual Realtime Voice Transports

```mermaid
graph LR
    subgraph Browser["Browser Client"]
        Microphone["Microphone (AudioContext 24kHz PCM)"]
        UIHook["useXAIGrokVoice / useLiveKitVoice"]
        RPCReceiver["RPC Receiver & Adapters"]
    end

    subgraph BackendGateway["FastAPI Backend"]
        VoiceRouter["Voice & Token Router (/realtime/xai-token)"]
        WSRelay["WebSocket Relay (/voice/realtime/xai-ws)"]
        ToolExecutor["Realtime Tool Policy Engine"]
    end

    subgraph UpstreamProviders["Voice Providers"]
        OpenAIRealtime["OpenAI Realtime (WebRTC)"]
        XAIGrok["xAI Grok Voice (grok-voice-think-fast-2.0)"]
    end

    Microphone --> UIHook
    UIHook <-->|WebRTC SDP| OpenAIRealtime
    UIHook <-->|WebSocket Audio| WSRelay
    WSRelay <-->|Upstream WS| XAIGrok
    UIHook -->|Execute Tool| ToolExecutor
    UIHook -->|Client RPC| RPCReceiver
```

1. **OpenAI Realtime / Direct WebRTC (`direct_gpt_live`)**:
   - Server-to-server SDP negotiation via `POST /api/admin/business-assistant/conversations/{id}/realtime`.
   - WebRTC audio stream with DataChannel transcript deltas and server-held API credentials.
2. **xAI Grok Voice Transport (`xai_grok_voice`) & WebSocket Relay**:
   - Powered by `grok-voice-think-fast-2.0` via client hook `useXAIGrokVoice`.
   - Streaming 16-bit PCM 24kHz audio bidirectional WebSocket pipeline.
   - Endpoint `GET /api/admin/business-assistant/realtime/xai-token` returns agent ID, authenticated endpoint, and local relay URL (`/api/admin/business-assistant/voice/realtime/xai-ws`).
   - Parsed tool calls invoke UI RPC actions via `executeRpcAction` and backend tools via `POST /conversations/{id}/realtime/tools`.

### 12.4 Single-Tab Active Executor Lease Token Forwarding
1. **Multi-Tab Isolation**: In multi-tab sessions, only one designated tab acquires the `active_executor_lease` (`executor-coordinator.ts`).
2. **Lease Token Forwarding for Voice**: When a voice session (`xai-grok-voice`, `direct-gpt-live`, `realtime-voice`) calls UI automation tools, LLMs do not supply a client lease token.
3. The RPC executor (`action-catalogue.ts`) detects trusted voice caller identities and forwards the active tab's lease token (`leaseMgr.getActiveLease().token`), preventing lease rejection while ensuring background tabs cannot execute rogue mutations.

### 12.5 Route Normalization & Security Allowlists
1. **Route Normalization (`normalizeRoute`)**:
   - Resolves aliases to canonical paths:
     - `services`, `catalog`, `/admin/services`, `/admin/catalog` → `/admin/catalog/services`
     - `website`, `website_editor` → `/admin/website`
     - `media` → `/admin/media`
     - `onboarding`, `settings`, `/admin/settings` → `/admin/settings/business`
     - `bookings` → `/admin/bookings`
   - Strips search parameters and hash anchors before comparison.
2. **Allowlist Validation (`isRouteAllowlisted`)**:
   - Strictly validates candidate routes against `ALLOWED_ROUTES`.
   - Rejects dangerous schemes (`javascript:`, `http:`, `https:`, `//`), directory traversal (`..`), and unauthorized administrative paths.

### 12.6 Live Diagnostic Mode & 8-Step System Runbook
- Configured via `GET/PATCH /api/admin/business-assistant/diagnostic-mode`.
- The `diagnostic_report` tool evaluates the live 8-step runbook (session configuration, attached tool inventory, recent tool logs, client state, route allowlist, onboarding plan, error logs, user permissions).
- Formats structured 5-part verdicts (Verdict, Working, Not working, Cannot do, Next step) persisted directly into `conversation_messages` with expandable `<details>`.

---

## 13. Production SMS Worker & Persistent MMS Media Storage (`docker-compose.prod.yml`)

- **`sms-worker` Container**: Runs `python -m app.worker sms` (`stop_grace_period: 30s`) on the private `fastapi_bookings_internal` network alongside `web`, `curator-worker`, `postgres`, and `redis`. Executes outbound SMS dispatch (`SmsOutboundJob`), debounced live SMS AI orchestration (`SmsAiJob` with `PROCESSING` claim + `use_tool_runtime=True`), repeating arrival chime alerts, and rate-limited bulk SMS campaigns on every tick.
- **Persistent MMS Media Volume**: Named volume `mms_media_data` (`fastapi_bookings_prod_mms_media_data`) is mounted at `/app/data/mms_media` (`MMS_MEDIA_DIR=/app/data/mms_media`, local default `data/mms_media` in `.env.example`) on both `web` and `sms-worker`. Validated JPEG/PNG/WebP images (<=5 MB) are stored under UUID filenames on disk and loaded at dispatch time so Postgres JSON never bloats with base64 blobs.


