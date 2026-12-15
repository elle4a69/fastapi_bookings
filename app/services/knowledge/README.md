# Knowledge Architecture & pgvector Subsystem (`app/services/knowledge/`)

## 1. Purpose & Scope

The **Knowledge Subsystem** provides a multi-tenant, provider-isolated semantic memory and cache layer built directly on PostgreSQL `pgvector` (HNSW cosine index) and Redis. It serves as the long-term epistemic memory for business rules, durable facts, style guidance, and provider preferences.

### What it owns:
- **Curator Background Worker (`curator_worker.py`)**: Autonomous polling worker with database leasing (`lease_owner`, `lease_expires_at`), exponential retry backoff, max retry exhaustion, and strict multi-tenant isolation.
- **Unified Curator Pipeline (`curator.py`)**: Mandatory 9-step ingestion and continuous curation pipeline enforcing scope boundaries, PII scrubbing, dynamic data rejection, safety quarantining, supersession tracking, and atomic PostgreSQL `CuratedMemory` persistence with Redis epoch invalidation.
- **Multi-tenant and provider-partitioned knowledge retrieval** via scoped partition keys (`tenant:{tenant_id}:shared` vs `tenant:{tenant_id}:provider:{provider_id}`).
- **Epistemic authority classification (`Authority`)** and knowledge categorization (`KnowledgeKind`).
- **Dynamic operational data rejection policies (Spec 19)**: Blocking live booking times, quotes, payment links, customer data, and redacted customer markers from polluting long-term memory (`REJECT_DYNAMIC`).
- **Typed procedural-variable boundary (`classifier.py`)**: New learning content may reference only `{business_name}`, `{provider_name}`, `{location_name}`, `{location_address}`, `{service_name}`, `{service_area}`, and `{booking_link}`. Dates, times, availability, prices, booking IDs, and customer/contact/address values are never normalised into memory; they must come from a tenant/provider-scoped live tool at response time. Style retrieval derives a conservative intent and applies provider -> tenant -> platform precedence; it does not inject unrelated recent examples.
- **Security and prompt-injection guardrails (`is_system_safety_violation`)**: Quarantining safety breaches into review queues (`QUARANTINE`).
- **Bounded Multi-Channel Retrieval (`retrieval.py`)**: 3 bounded retrieval channels separating factual knowledge (`retrieve_facts`), behavioural rules (`retrieve_behaviour`), and style examples (`retrieve_examples`) with strictly bounded context windows (Specs 47, 48, 96).
- **PostgreSQL `pgvector` Primary Retrieval (Spec 66)**: Queries active `CuratedMemory`, approved `SmsKnowledgeEntry`, and tenant/provider-scoped `KnowledgeFile` documents (bounded 800-char chunks, max 200 scanned chunks per file, max 2 matched chunks per file, dynamic-data and safety-violation filtered) directly in PostgreSQL using native `pgvector` cosine distance (`CuratedMemory.embedding.cosine_distance(query_vector)`) accelerated by the HNSW index `ix_curated_memories_embedding_hnsw`, with keyword token matching on SQLite test engines or when query embeddings are absent.
- **Master Spec 54 Prompt Precedence Convergence**: Exact 10-layer hierarchical instruction precedence ensuring live operational truth wins (Spec 53), safety rules are immutable, and knowledge context is cleanly segmented.
- **Redis Retrieval Caching & Epoch Invalidation (`cache.py`)**: Cache keys `fb:tenant:{tenant_id}:provider:{provider_id}:knowledge:{epoch}:{query_hash}` using composite epochs `f"{tenant_epoch}:{provider_epoch}"` for instant O(1) cache busting upon curation (Specs 49, 50, 97).
- **Configuration Caching (Spec 52)**: Epoch-invalidated caching for provider profile configurations (`fb:tenant:{tenant_id}:provider:{provider_id}:profile:{epoch}`).
- **Resilient Redis Loss Tolerance (Specs 51, 98)**: Seamless fallback to direct PostgreSQL `pgvector` queries when Redis encounters connection failures or crashes.

### What it deliberately avoids:
- **No external graph database dependency**: Neo4j / Graphiti has been retired in favor of native PostgreSQL `pgvector` HNSW indexing.
- **No live booking creation or modification**: Does not manipulate calendar holds or bookings directly.
- **No Chatwoot dependency**: Chatwoot is decoupled and excluded from curated knowledge storage.
- **No live external calls during tests**: Operates deterministically without live OpenAI or external network requirements.

---

## 2. Architecture & Key Files

```text
app/services/knowledge/
├── __init__.py               # Package exports for gateway, curator, workers, models, and policies
├── types.py                  # Enums (KnowledgeKind, Authority, CuratorAction) & Pydantic models (KnowledgeScope, etc.)
├── policy.py                 # Scope validation, dynamic operational data filters, safety violation detection
├── classifier.py             # Fail-closed factual/procedural classifier and typed-variable registry
├── asset_importer.py         # Checksum-verified packaged intent example importer
├── example_service.py        # Bounded procedural style example retrieval
├── cache.py                  # Redis composite epoch management, key hashing, and query result caching
├── embeddings.py             # Real OpenAI 1536-dim semantic embeddings (sync/async, fail-closed, zero Gaussian fallback)
├── sms_pair_miner.py         # Historical SMS Q&A pair miner (PII/dynamic-filtered preview & deduped proposal import)
├── integrity_audit.py        # 11-check Knowledge Integrity Audit + optimistic 409 stale-revision guard
├── retrieval.py              # Bounded multi-channel pgvector retrieval (Facts, Behaviour, Examples, embedding_used metadata)
├── gateway.py                # KnowledgeGateway: retrieve, publish, and invalidate orchestrations
├── curator.py                # UnifiedCurator: autonomous 9-step continuous knowledge curation pipeline (content-fingerprinted style edits + real embeddings)
├── curator_worker.py         # CuratorWorker: autonomous leasing worker & async background polling loop
└── README.md                 # This living architectural documentation
```

### Key Models & Classes:
- [`BoundedKnowledgeRetriever`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/retrieval.py): Implements bounded 3-channel retrieval (Facts, Behaviour, Examples) with PostgreSQL `pgvector` HNSW cosine similarity, keyword relevance ranking, and provider prioritization (Specs 47, 48, 66, 96).
- [`LearningEvent`](file:///f:/Projects/fastapi_bookings/app/models/learning_event.py): Ingestion event model augmented with leasing (`lease_owner`, `lease_expires_at`), retries (`attempt_count`, `next_attempt_at`, `last_error`), and claim index (`ix_learning_events_claim`).
- [`CuratorWorker`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/curator_worker.py): Autonomous background worker that claims, leases, and executes pending learning events with exponential backoff and multi-tenant isolation.
- [`UnifiedCurator`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/curator.py): Unified autonomous curation engine consolidating factual curation, behavioral guidance, draft edit evaluation, safety quarantines, and a final classifier gate before `CuratedMemory` persistence.
- [`CuratorDecision`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/curator.py): Structured, privacy-safe decision payload returned by the curation pipeline.
- [`KnowledgeScope`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/types.py): Strict tenant and provider scope defining partition boundaries (`gt=0` enforced).
- [`KnowledgeGateway`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/gateway.py): Primary programmatic interface for knowledge retrieval, caching, and invalidation.
- [`KnowledgeItem`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/types.py): Discrete unit of curated knowledge with authority tracking.
- [`RetrievalQuery`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/types.py): Encapsulates query utterance, target scopes, and filtering criteria.
- [`RetrievalResult`](file:///f:/Projects/fastapi_bookings/app/services/knowledge/types.py): Aggregated facts, behavioral rules, examples, and audit metadata.

---

## 3. Setup, Configuration & Dependencies

### Dependencies
- `pgvector>=0.3.0`: PostgreSQL vector extension and SQLAlchemy column bindings (`Vector(1536)` + HNSW index).
- `redis>=5.0.0`: Redis client for epoch management and query caching.

### Configuration (`app/core/config.py`)
| Variable | Default Value | Description |
| :--- | :--- | :--- |
| `KNOWLEDGE_FACTS_LIMIT` | `5` | Maximum factual knowledge items in bounded context (Spec 48) |
| `KNOWLEDGE_BEHAVIOUR_LIMIT` | `3` | Maximum behavioural guidance items in bounded context (Spec 48) |
| `KNOWLEDGE_EXAMPLES_LIMIT` | `2` | Maximum style examples in bounded context (Spec 48) |
| `KNOWLEDGE_CACHE_TTL_SECONDS` | `300` | Redis knowledge retrieval cache TTL in seconds (Spec 49) |
| `OPENAI_EMBEDDING_MODEL` | `text-embedding-3-small` | OpenAI model for 1536-dimensional `pgvector` semantic embeddings (fail-closed on upstream/dimension errors) |
| `CURATOR_WORKER_ENABLED` | `True` | Master switch for background Curator worker execution |
| `CURATOR_WORKER_INTERVAL_SECONDS` | `5.0` | Curator worker polling interval in seconds |

---

## 4. Core Workflows & Contracts

### Curator Background Worker Workflow (Specs 30, 31, 70, 71, 72, 73)
```mermaid
flowchart TD
    A["CuratorWorker Poll"] --> B{"Step 1: Claim Eligible Events"}
    B -->|Filter: pending / retry OR stale processing expired| C["Step 2: Atomic Lease Acquisition"]
    C -->|status=processing, lease_owner=UUID, lease_expires_at=+2m| D["Commit Lease Immediately"]
    D --> E["Step 3: Process Claimed Event"]
    E --> F{"UnifiedCurator Execution"}
    F -->|Success| G["status=processed, processed_at=now, clear lease, commit"]
    F -->|Exception / Failure| H["Rollback Transaction"]
    H --> I["Increment attempt_count, record last_error"]
    I --> J{"attempt_count >= max_retries?"}
    J -->|Yes| K["status=failed, clear next_attempt_at, clear lease, commit"]
    J -->|No| L["status=retry, next_attempt_at=now + 10*(2^attempt), clear lease, commit"]
```

### Curation Pipeline Workflow (Specs 11–24, 74, 75)
```mermaid
flowchart TD
    A["LearningEvent (customer_message, human_content, etc.)"] --> B{"1. Scope Validation"}
    B -->|Invalid| C["Reject: REJECT_SCOPE"]
    B -->|Valid| D["2. PII Scrubbing (scrub_pii)"]
    D --> E{"3 & 4. Safety Guard & Dynamic Check"}
    E -->|Safety Violation / Flagged Dynamic| F["Quarantine Proposal (QUARANTINE)"]
    E -->|Dynamic Operational Fact| G["Reject: REJECT_DYNAMIC"]
    E -->|Durable Knowledge| H{"5. Evidence / Event Type"}
    H -->|draft_edit: Minor| I["NOOP / Ignored"]
    H -->|draft_edit: Material| J["Propose Style Evidence (EVIDENCE)"]
    H -->|approved_draft| K["Weak Reinforcement Telemetry"]
    H -->|knowledge_answer / correction| L{"6. Conflict & Supersession Check"}
    L -->|Conflict with Active Fact| M["Mark Old Fact as 'superseded'"]
    L -->|New Fact| N["7. Insert CuratedMemory ('active', pgvector indexed)"]
    M --> N
    N --> P["8. Invalidate Cache Epoch (gateway.invalidate)"]
    P --> Q["Return CuratorDecision"]
```

### Retrieval & Invalidation Workflow
1. **Retrieval**: Checks Redis cache using composite epoch `f"{tenant_epoch}:{provider_epoch}"` and query hash; on miss, executes bounded PostgreSQL `pgvector` HNSW similarity retrieval.
2. **Invalidation**: `gateway.invalidate(tenant_id, provider_id)` increments the Redis epoch counter. Tenant invalidations immediately bump the composite epoch, instantly invalidating all cached provider entries for that tenant.

---

## 5. Data Safety & Isolation

The Knowledge Subsystem operates under stringent isolation, privacy, and safety boundaries to ensure zero cross-tenant leakage, zero operational hallucination, and full compliance with **AGENTS.md**:

### 5.1 Multi-Tenant & Provider Partitioning
- **Strict Partitioning (Spec 34)**:
  - Provider-private knowledge is partitioned under `tenant:{tenant_id}:provider:{provider_id}`.
  - Organization-wide knowledge is partitioned under `tenant:{tenant_id}:shared`.
  - Providers within the same tenant query their private partition and the tenant-shared partition, but are mathematically barred from accessing sibling provider partitions.
  - Queries across distinct tenants (`tenant_id_A` vs `tenant_id_B`) are strictly partitioned at the relational database level (`WHERE CuratedMemory.tenant_id == query.tenant_id`).
- **Scope Validation (`validate_scope`)**: Every ingestion event, curation proposal, and retrieval query asserts `tenant_id > 0`. Provider queries assert provider ownership under the active tenant.

### 5.2 Dynamic Operational Fact Rejection (Spec 19)
- Real-time availability, clock times, calendar slots, appointment durations, dynamic pricing quotes, and ephemeral payment links are strictly rejected (`REJECT_DYNAMIC`).
- Dynamic operational data is transient truth owned by the live scheduling engine and tools (Layer 2). Allowing it to persist in long-term curated memory (Layer 6) causes stale scheduling hallucination.
- Both `is_dynamic_operational_data()` and the fail-closed pre-promotion classifier (`classify_curated_memory_candidate`) reject operational patterns before persistence in `CuratedMemory`.

### 5.3 PII Scrubbing Across All Storage Layers (Specs 20, 33, 35)
- All human text inputs, feedback wording, and dialogue turns pass through `scrub_pii()` before entering `CuratedMemory`.
- Australian mobile numbers (`04xx`), landlines, international numbers, email addresses, credit cards, full customer names, and street addresses are replaced with typed redaction tokens.
- Raw customer identifiers or conversation transcripts are never persisted into curated memories.

### 5.4 System Safety & Prompt Injection Guardrails
- Input queries and candidate facts are evaluated via `is_system_safety_violation()`.
- System override markers (`[SYSTEM]`, `<|im_start|>`), role spoofing, and jailbreak attempts are immediately blocked.
- Violating learning events are quarantined (`status="quarantined"`, `resolution_code="quarantined_safety_violation"`) for administrative review and never enter active knowledge retrieval.

### 5.5 Concurrency Safety & Lease-Based Worker Isolation
- The background worker (`curator_worker`) claims records using PostgreSQL `FOR UPDATE SKIP LOCKED`.
- Each claim atomically writes `status="processing"`, `lease_owner=<worker_uuid>`, and `lease_expires_at=now() + 2 minutes`.
- Multiple concurrent worker instances process disjoint batches without lock contention or duplicate execution.
- If a worker crashes or encounters an OOM event mid-batch, stale leases naturally expire after 120 seconds and are reclaimed by healthy workers on the subsequent polling cycle.

---

## 6. Known Issues, Edge Cases & Outstanding Work

1. **Neo4j / Graphiti Retirement Completed (Phase 1A)**:
   - All Neo4j driver, Graphiti episode projection, and projection outbox worker components have been retired in favor of PostgreSQL `pgvector` HNSW indexing (`ix_curated_memories_embedding_hnsw`) as the single authoritative store and retrieval engine.
2. **SQLite Test Dialect Cosine Simulation**:
   - SQLite test databases do not support native `pgvector` distance operators (`<=>`); `retrieval.py` falls back to deterministic token-based keyword matching when running on SQLite or when query embeddings are absent.
3. **Redis Cache Hit Ratio Telemetry (`assistant_studio_curator.py`)**:
   - When Redis is unavailable, `pipeline-status` reports `0.0` cache hit ratio rather than failing the diagnostics page.

---

## 7. Verification & Testing Commands

### 7.1 Focused Subsystem Tests
```powershell
# Phase 1: Knowledge Gateway & Cache Invalidation
python -m pytest tests/test_knowledge_phase1_gateway.py -v

# Phase 2: Curator Ingestion & Persistence
python -m pytest tests/test_knowledge_phase2_curator.py -v

# Phase 3: Curator Background Worker & Leasing
python -m pytest tests/test_knowledge_phase3_worker.py -v

# Phase 7 & 8: Bounded Retrieval, KnowledgeFile Ingestion & Redis Dual-Epoch Cache
python -m pytest tests/test_knowledge_phase7_phase8_retrieval.py tests/test_batch_c_p0.py -v

# Phase 11-14: Live Retrieval Cutover
python -m pytest tests/test_knowledge_phase11_phase14_cutover.py -v
```

### 7.2 Assistant Studio Curator API Verification
```powershell
python -m pytest tests/test_knowledge_curator_api.py -v
```

### 7.3 Upstream SMS & Prompt Precedence Regression Tests
```powershell
python -m pytest tests/test_sms_prompt_builder.py tests/test_sms_learning_events.py tests/test_sms_curator_service.py -v
```

---

## 8. Complete End-to-End Architecture Flow (Spec 109)

The diagram below documents the unified epistemic lifecycle connecting provider actions to runtime agent retrieval:

```mermaid
flowchart TD
    A["1. Provider Action<br/>(Info Request Answer / Bootcamp / Draft Edit)"] --> B["2. LearningEvent Ingestion<br/>(Scrubbed PII, Scoped Tenant & Provider)"]
    B --> C["3. Unified Curator Pipeline<br/>(Policy Guards, Dynamic Data Rejection, Safety Quarantines)"]
    C --> D["4. CuratedMemory Persistence<br/>(PostgreSQL + pgvector HNSW Authoritative Store)"]
    D --> H["5. Redis Retrieval Cache<br/>(Dual Epoch Invalidation: tenant_epoch:provider_epoch)"]
    H --> I["6. Knowledge Gateway<br/>(Bounded Multi-Channel Retrieval: <=5 Facts, <=3 Rules, <=2 Examples)"]
    I --> J["7. Unified Prompt Builder<br/>(Master Spec 54 Precedence: Live App Truth > Curated Knowledge)"]
    J --> K["8. Provider Agent Execution<br/>(OpenAI GPT-4o / Fail-Closed Orchestrator)"]
```

---

## 9. Phase 11–14 Cutover & Legacy Retirement Summary (Specs 26, 27, 46, 54, 65, 83–87, 108)

- **Phase 11 (Live Retrieval Cutover)**: All SMS and Bootcamp reply generation routes live queries through `knowledge_gateway.retrieve(...)`.
- **Phase 12 (Stop Duplicate Legacy Writes)**: Duplicate inserts into `SmsKnowledgeEntry` on info request answers and bootcamp responses are ceased. `LearningEvent` and `CuratedMemory` serve as the primary write path. Historical `SmsKnowledgeEntry` rows are kept intact for audit compliance.
- **Phase 13 (Stop Legacy Reads)**: Legacy table queries (`shared_knowledge`, `provider_knowledge`, unbounded `curated_memories` scans) are eliminated from prompt construction.
- **Phase 14 (Consolidation & Catalogues)**: Deprecated legacy endpoints and curator services cleanly delegate to `UnifiedCurator`. Neo4j/Graphiti has been retired in favor of PostgreSQL `pgvector` HNSW primary retrieval.

---

## 10. Continuous Curation Governance & Provider Isolation Rules

### 12.1 Strict Provider Proposal Scoping & Isolation
`UnifiedCurator` enforces strict provider and tenant boundary isolation across proposal matching, resolution, and quarantine:
- **Explicit Scoping (`proposal_matches_scope`)**: When an event has a specific `provider_id`, only proposals with `KnowledgeProposal.provider_id == event.provider_id` are eligible for matching, resolution, or safety quarantine. If `event.provider_id is None`, only tenant-shared proposals (`KnowledgeProposal.provider_id.is_(None)`) match.
- **Cross-Provider Protection**: Provider A's events never resolve, supersede, quarantine, or reject Provider B's proposals.
- **Target Memory Linking**: Resolved proposals point to `CuratedMemory.id` via `target_memory_id` strictly within the matching provider/tenant scope.

### 12.2 Flag-Only Corrections (Telemetry & Evidence Only)
- **Zero Factual Invention**: When an operator flags an assistant response with a critique or correction reason but does not provide explicit replacement wording (`human_content=None`), the curator treats the signal as feedback/telemetry evidence only.
- **Evidence-Only Decision**: Returns `CuratorActionValue("EVIDENCE", ...)` with `status="processed"`, `retained_as_evidence=True`, and `memory_id=None`. No factual `CuratedMemory` or canonical knowledge proposal is created from operator criticism alone.
- **Behavioral Distinctions**: Only explicit, clean human replacement text (`clean_human`) or genuine behavioral instructions create new knowledge entries.

### 12.3 Dynamic Operational Fact Rejection
- Dynamic operational data (live calendar times, availability slots, real-time rates, one-off payment links) detected via `is_dynamic_operational_data` are immediately rejected (`REJECT_DYNAMIC`).
- Pending proposals associated with dynamic facts are rejected with `reason_code="dynamic_operational_data"` strictly within the event's scoped provider partition.

---

## 13. Curator Safety, Example Store & Approved Dataset Importer (Workstream 3)

### 13.1 Architectural Separation: Factual vs Procedural Knowledge
To prevent graph pollution and instruction cross-talk, FastAPI Bookings strictly enforces an architectural partition between business facts and conversational style:
- **`CuratedMemory` (`curated_memories` table)**: Authoritative, reviewed static business knowledge (e.g., parking facilities, clinic access, cancellation policies, amenities). Dynamic pricing, real-time availability, and conversational dialog flows are strictly prohibited.
- **`MessageStyleExample` (`message_style_examples` table)**: Dedicated procedural store for approved conversational turns and tone exemplars. Stores sanitized customer/assistant dialog pairs to condition LLM phrasing and tone without polluting factual epistemic graphs.
- **Epistemic Invariant Guarantee**: Factual knowledge MUST NEVER be written to `MessageStyleExample`, and style examples MUST NEVER be written to `CuratedMemory`. Tested and verified across all curation and import paths.

### 13.2 Fail-Closed Safety Classifier (`classifier.py`)
Any candidate content proposed for durable storage is evaluated against deterministic safety classifiers:
| Category | Evaluated Criteria | Safety Action | Store Target |
| :--- | :--- | :--- | :--- |
| `DYNAMIC_OPERATIONAL` | Mentions of specific dates, times, days, prices, slots, appointment lengths, or live schedule details | `REJECT` / `QUARANTINE` | Blocked from all durable stores |
| `PII` | Unscrubbed mobile numbers (`04xx`), landlines, emails, street addresses, credit cards, full customer names | `REJECT` / `QUARANTINE` | Blocked from all durable stores |
| `PROMPT_INJECTION` | System override instructions, jailbreak attempts, role manipulation, delimiter escapes (`[SYSTEM]`, `<\|im_start\|>`) | `REJECT` | Immediate rejection |
| `FACTUAL_PROPOSAL` | Declarative, non-conversational static business truths | `ACCEPT` | `CuratedMemory` ONLY |
| `PROCEDURAL_EXAMPLE` | Conversational dialogue turns, sanitized tone exemplars | `ACCEPT` | `MessageStyleExample` ONLY |

**Fail-Closed Policy**: If input text is empty, whitespace-only, corrupted, or exhibits ambiguous classifications, the classifier defaults strictly to `SafetyDecision.REJECT`.

### 13.3 Typed Variables & Placeholder Allowlist Validation
To prevent prompt injection, server-side template injection (SSTI), or variable hallucination, all procedural style examples must conform to a strict placeholder allowlist:
- **Approved Standard Placeholders**:
  - `{business_name}`: Resolved business or clinic name.
  - `{provider_name}`: Active provider's display name.
  - `{location_name}`: Location / clinic branch title.
  - `{location_address}`: Physical location address.
  - `{booking_link}`: Canonical tenant booking widget URL.
  - `{service_name}`: Requested or confirmed service title.
- **Legacy Seed Placeholders**: Permitted exclusively when `is_approved_source=True` for the cryptographically verified seed dataset (`{address}`, `{building_number}`, `{date}`, `{hotel_name}`, `{level_number}`, `{name}`, `{phone}`, `{provider_name}`, `{room_number}`, `{suburb}`, `{time}`, `{website}`).
- **Strict Prohibition of Raw Execution Syntax**: Any Jinja tags (`{{...}}`, `{%...%}`), shell variables (`${...}`), server tags (`<%...%>`), evaluation expressions (`{eval(...)}`), or unapproved custom variables are rejected immediately with `SafetyDecision.REJECT` and blocked by Pydantic schema validation.

### 13.4 ORM & Schema Field Alignment with Prompt Policy
- **Primary Schema / Column Contract**: `client_message` and `assistant_reply`.
- **Prompt Policy Assembly Compatibility**: `MessageStyleExample` ORM and Pydantic schemas expose bidirectional `@property` aliases for `user_query` (maps to `client_message`) and `ideal_response` (maps to `assistant_reply`).
- **Prompt Policy Assembly**: In `PromptPolicyAssembler` (Tier 8), style examples seamlessly project into few-shot guidance prompts regardless of attribute naming.

### 13.5 Packaged Safe Asset Importer (`asset_importer.py`)
The asset importer provides deterministic, verified batch ingestion of approved intent examples packaged directly within the platform:
- **Packaged Internal Asset**: `app/services/knowledge/data/approved_intent_examples.jsonl` (resolved dynamically via `Path(__file__).parent / "data" / "approved_intent_examples.jsonl"`, removing any external system dependencies).
- **Line Count**: Exactly 180 checksum-pinned source records. Each record is
  independently classified; records containing dynamic operational content,
  PII, or unsafe placeholders are rejected rather than trusted merely because
  they are present in the packaged asset.
- **Cryptographic Fingerprint**: SHA-256 digest `F0C80D93EAB23D7772B7454C81F38027D23D1C6D6E88D4F1EF1314E5B54303A6`.
- **Pre-Ingestion Verification**: Before parsing any records, the importer computes the full-file SHA-256 digest. If the hash does not match `EXPECTED_SHA256`, the importer halts immediately with a `ValueError`.
- **Stream Ingestion & Safety Screening**: Reads lines sequentially, parsing JSON payloads and passing each `(client_message, assistant_reply)` pair through `classify_style_example`.
- **Deterministic Idempotency**: Matches existing records via `compute_style_example_hash(intent, client_message)` (`SHA-256(intent::client_message)`). Re-running the importer incurs 0 duplicate insertions.
- **Scope Customization**: Supports importing records as global platform defaults (`tenant_id=None, provider_id=None`) or targeted to specific tenants and providers.
- **Dry-Run Safety Guarantee**: When invoked with `dry_run=True`, the importer
  performs complete cryptographic verification, JSON parsing, safety
  classification, and duplicate detection without adding, flushing,
  committing, or rolling back caller-owned database state.
- **Invariant Guarantee**: Formally asserts that `CuratedMemory` row counts remain strictly unchanged before and after import.

### 13.6 Bounded Procedural Example Retrieval (`example_service.py`)
Procedural style examples are retrieved on-demand for system/few-shot prompt conditioning via `retrieve_style_examples`:
- **Bounded Footprint**: Defaults to `limit=3` and enforces a maximum character budget (`max_char_budget=2400`, ~600 tokens) to prevent prompt bloat.
- **Hierarchical Priority Scoping**:
  1. **Provider-Specific Overrides**: Records matching both `tenant_id` and `provider_id`.
  2. **Tenant Defaults**: Records matching `tenant_id` with `provider_id IS NULL`.
  3. **Platform Seeds**: Platform-wide fallback records where `tenant_id IS NULL` and `provider_id IS NULL`.
- **Prompt Formatter**: `format_style_examples_for_prompt` renders retrieved exemplars into structured Markdown blocks ready for LLM context injection.

---

## 14. Unified Curator, Variable Normalization & Harmonized Bootcamp Learning (Stream C)

### 14.1 Classifier Screening at Write & Approval Gates
To prevent unreviewed or unsafe content from bypassing classification:
- **Assistant Studio Example Gates (`POST /examples`, `PUT /examples/{id}`)**: Both `client_message` and `assistant_reply` are screened through `classify_text` and `normalize_template_variables`. Any input containing `DYNAMIC_OPERATIONAL` facts (dates, clock times, live quotes), `PII`, or `PROMPT_INJECTION` is rejected immediately with HTTP 422.
- **Curator Proposal Approval Gate (`POST /curator/proposals/{id}/curate`)**: Screened at the moment of approval (`proposal.proposed_fact`). Forbids acceptance if it contains dynamic operational data or PII, transitioning the proposal to `rejected` (or `quarantine`) with `resolution_code="rejected_by_curator_classifier"`. Only proposals classified as static `FACTUAL_PROPOSAL` are promoted into `CuratedMemory`. Style guidance proposals promote strictly into `MessageStyleExample` and never touch `CuratedMemory`.

### 14.2 Variable Normalization & Central Registry
- **Canonical Placeholders**: Standard templates support `{business_name}`, `{provider_name}`, `{location_name}`, `{location_address}`, `{service_name}`, `{service_area}`, `{booking_link}`, and `{cancellation_window}`.
- **Syntax Normalization (`normalize_template_variables`)**: Normalizes double braces (`{{var}}` -> `{var}`) and interior whitespace (`{ var }` -> `{var}`).
- **Forbidden Operational Placeholders**: Dynamic operational variables (`{date}`, `{time}`, `{slot}`, `{price}`, `{deposit}`, `{customer_name}`, etc.) are rejected with `ValueError` to guarantee live tool routing at runtime.
- **Variable Registry Extensions**: `VariableRegistry` registers `service_area` and `cancellation_window` resolvers.

### 14.3 Harmonized Bootcamp Learning Flows
1. **Information Requests**: Lessons submitted via `/conversations/{id}/information-request/respond` are stored as pending `KnowledgeProposal` (`proposal_type="gap"`) and processed through `UnifiedCurator` / worker. They are NEVER written directly into prompt-bearing `SmsBootcampSettings.custom_training_notes`.
2. **Corrections**: Flag-only corrections (reason without replacement text) are recorded strictly as `evidence_only` feedback telemetry (`decision_code="evidence_only"`). They NEVER create durable facts in `CuratedMemory`. Only corrections with non-empty `corrected_wording` passing the classifier propose factual knowledge.
3. **Draft Approvals / Edits**: When an operator edits a draft, it is retained as evidence. Minor incidental edits (`ratio > 0.85` and `delta < 5`) produce `decision_code="evidence_only"` and are classified as `incidental` before material safety evaluation, ensuring incidental punctuation/formatting edits are not rejected as unsafe drafts. Material edits propose procedural style guidance (`knowledge_kind="style_example"`, `category="style"`) which upon approval creates `MessageStyleExample` and NEVER pollutes `CuratedMemory`.

### 14.4 Standardized Auditable Decision Codes
Every curator decision emits one of the 6 standardized auditable codes:
- `accepted`: Factual candidate approved into `CuratedMemory`.
- `evidence_only`: Incidental edits, approved drafts, and flag-only critique retained for telemetry.
- `pending_review`: Material draft edits and gap suggestions awaiting operator review.
- `quarantined`: Safety violations or dynamic facts quarantined for safety inspection.
- `rejected`: Policy failures, scope mismatches, and classifier rejections.
- `superseded`: Prior durable knowledge replaced by newer approved truth.

### 14.5 Verification Commands
```bash
.venv\Scripts\python.exe -m pytest -q tests/test_curator_unified_learning.py tests/test_curator_import_safety.py tests/test_assistant_studio_api.py tests/test_sms_bootcamp.py
```

---

## 13. Assistant Studio Knowledge Curator API (`assistant_studio_curator.py`)

The **Knowledge Curator API** powers the Assistant Studio Curator visual interfaces (Screens A, B, C, D) with real-time, zero-mock PostgreSQL `pgvector` management endpoints mounted under `/api/admin/assistant-studio/curator`:

### 13.1 Endpoints & Responsibilities
- `GET /pipeline-status`: Returns 6 evolutionary pipeline stages with real-time queue counters (`pending_curation`, `active_memories`, `pending_projections`, `vector_indexed_count`, `redis_cache_hit_ratio`, `dead_letters`) and `vector_store_online`.
- `GET /memories`: Scoped list of `CuratedMemory` records with query search, category/kind filtering, provider vs. tenant-shared partitioning, and `graph_projection_status: "postgres_primary"`.
- `POST /memories`: Authoring endpoint for new durable facts with dynamic leak detection (`classify_text`), PII scrubbing, content hashing, PostgreSQL `pgvector` persistence, and dual-epoch Redis cache invalidation.
- `PUT /memories/{id}`: Immutable supersession edit and status transitions:
  - When content or category is edited: atomically sets prior record to `status="superseded"` and inserts a new `CuratedMemory` with `supersedes_id` pointing to the previous record.
  - When toggling quarantine: updates `status="quarantined"` or `status="active"`.
- `DELETE /memories/{id}`: Retraction/archival with Redis cache epoch invalidation.
- `GET /graph-nodes`: Generates epistemic relation nodes and directed ontological edges (`PREFERS`, `AVOIDS`, `SUPERSEDES`, `APPLIES_WHEN`, `HAS_BOUNDARY`, `SUPPORTED_BY`) from PostgreSQL `CuratedMemory` with `vector_store_online` status.

### 13.2 Partition Isolation & Zero-Mock Guarantee
- Every query enforces `tenant_id` isolation from the authenticated JWT session.
- Dual-partition scoping separates `tenant:{id}:shared` and `tenant:{id}:provider:{id}` knowledge.
- In accordance with **AGENTS.md Rule 3**, no mock data or synthetic timeouts are used; every action writes to PostgreSQL and signals Redis cache invalidation via `gateway.invalidate(tenant_id, provider_id)`.

### 13.3 Verification Commands
```bash
.venv\Scripts\python.exe -m pytest -v tests/test_knowledge_curator_api.py
```

