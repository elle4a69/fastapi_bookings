# Assistant Service: Prompt Architecture, Variable Engine & Live Tool Framework

## 1. Purpose & Scope

The `app/services/assistant` package delivers the core intelligence, prompt orchestration, variable resolution, and server-enforced tool execution layer for FastAPI Bookings' conversational platform.

### What it Owns:
- **Typed Runtime Context (`runtime_context.py`)**: Strongly typed data structures representing normalized channel-neutral conversation turns, tenant/provider scoping, client profiles, operating locations, and live tool execution telemetry.
- **Central Variable Registry (`variable_registry.py`)**: Secure, tenant-isolated interpolation of standard runtime/database/system variables (`{{business_name}}`, `{{provider_name}}`, `{{location_name}}`, `{{location_address}}`, `{{channel}}`, `{{current_date}}`, `{{current_time}}`, `{{booking_link}}`, `{{cancellation_window}}`, `{{information_url}}`, `{{line_information_url}}`, `{{when}}`, `{{when_day_part}}`, `{{clock_time}}`, `{{line_provider_name}}`, `{{service_addons}}`, `{{booking_arrival_notes}}`, `{{arrival_address}}`) and persisted tenant custom variables (`TenantOperationalSettings.custom_variables_json`) into prompt templates. Supports both `{{var}}` and safe single-brace `{var}` substitution strictly for known registered/custom keys (leaving unknown `{...}` tokens untouched and unflagged). Date/time resolvers (`current_date`, `current_time`, `when`, `when_day_part`, `clock_time`) prefer `Tenant.timezone` (falling back to `Location.timezone`, then `"UTC"`) and evaluate against `tenant_now(tenant_id, db)`.
- **10-Tier Precedence Hierarchy Engine (`prompt_policy.py`)**: Strict assembly order enforcing platform safety and empirical tool ground truth above provider styles, curated memories, or untrusted customer inputs. Auto-injects a structured **Business Facts & Variables** block (`information_url`, `booking_link`, `cancellation_window`, `arrival_address`, `arrival_parking_instructions`, and non-empty `custom_variables_json` pairs) into Tier 5, injects curated `behavioural_rules` into Tier 7 and retrieved examples into Tier 8, and avoids duplicating `daily_agent_note` in Tier 9 once rendered in Tier 3.
- **Shared Base Assistant Policy (`Default Agent Policy v1`)**: Canonical five-phase guided booking dialogue (Greeting & Discovery -> Location & Fulfillment -> Slot Exploration -> Reservation -> Escalation).
- **Server-Enforced Live Tool Framework (`tools.py`)**: Allowlist execution engine for 11 read-only live tools (`check_availability`, `quote_travel`, `service_lookup`, `provider_lookup`, `address_validation`, `get_current_time`, `list_booking_services`, `get_times_today`, `get_times_tomorrow`, `get_next_available`, `check_exact_time`; with `list_booking_services` and `service_lookup` returning active `add_ons` alongside active non-deleted services, availability tools returning tenant-scoped active `available_services` and a recovery hint whenever an unknown/unauthorized `service_id` is supplied, `check_availability` explicitly documenting `start_date`/`end_date` vs `check_exact_time`, `AssistantToolEngine._execute_tool_internal` validating unexpected/missing kwargs via `inspect.signature` before handler dispatch to return structured `{success: False, error, accepted_parameters, required_parameters}` without `TypeError` tracebacks, `_parse_local_datetime_input` / `_parse_start_time_utc` normalizing unambiguous whitespace, single-digit hours, space-separated offsets, and `YYYY-MM-DD H:MM AM/PM` strings while failing closed with `status="invalid_start_time"` on date-less/invalid timestamps, `_normalize_service_mode` normalizing `incall`/`in-call` and `outcall`/`out-call` aliases while failing closed on unknown modes, and `check_exact_time` / `propose_booking` parameter schemas explicitly reminding the model to use 24-hour ISO-8601 timestamps with timezone offsets) plus 3 gated live SMS mutation tools (`propose_booking`, `signal_customer_arrival`, and `send_ai_photos` restricted strictly to `AiPhotoAsset.ok_to_share=True` and registered in `TOOL_SERVER_BOUND_KEYS`, using a distinct `customer_turn_ref` so the AI text reply is never deduplicated; exposed only when `allow_booking_mutations=True`, `is_simulation=False`, `channel_type=="sms"`, `conversation_id`, and `provider_id` are server-bound; `confirm_booking` is never exposed to the LLM). In live autopilot mode (`auto_confirm_in_autopilot=True`), `propose_booking` requires prior live availability tool evidence in the current turn and atomically confirms the booking (still failing closed on deposits, management approval, or slot conflicts). When `propose_sms_booking` (`status="unavailable"` or `status="too_soon"`) or `confirm_sms_booking_proposal` (`status="conflict"`) fails on slot availability or minimum notice, `propose_booking_tool` fetches nearby tenant-local open slots via `_fetch_nearby_open_slots` and includes `"suggested_slots"` plus explicit non-retry `"guidance"` in the returned error payload. `AssistantRuntimeService` resolves active `SmsPromptProfile` (account > provider > tenant) before falling back to `SmsBootcampSettings.system_prompt_template`, injects live active `Service` + `AddOn` rows, `ProviderWorkDay` weekly hours, upcoming 14-day `ProviderSpecialDay` overrides, `min_booking_notice_minutes`, and approved `AiPhotoAsset` (`ok_to_share=True`) IDs/labels into Tier 5, accepts unwrapped `retrieval_query` for clean embeddings/intent detection, injects active Daily Agent Notes (`Tier 3`), allows up to `max_tool_turns = 8`, tracks both duplicate failed `(tool_name, canonical_args_json)` calls and per-tool failure counts (`failed_tool_counts[tool_name] >= 2`) per turn to inject `stop_retrying: True` and `retry_guidance` even when arguments vary, attaches sanitized `executed_tools` (`name`, `success`, `status`, plus zero-PII `error_code` and `error_hint` on failures) and `turn_count` to both `RuntimeTurnResult` and `AssistantRuntimeUpstreamError` on fail-closed exhaustion (strictly fail-closed with zero `tool_choice="none"` fallback), enforces future-tense/polite sign-off (`is_future_signoff_non_arrival_phrase`), in-transit/running-late (`status="not_arrived"`), and confirmed-booking presence (`status="no_booking_yet"` when the conversation has no confirmed booking for the provider) guards in `signal_customer_arrival_tool` (preventing false `unbound_assistant_arrival` escalations when a customer is not physically present or has not booked yet), and forcibly strips scoping keys (`tenant_id`, `tenant`, `provider_id`, `provider`, `conversation_id`, `client_id`, `sms_account_id`, `customer_phone`, `idempotency_key`) server-side to prevent parameter spoofing or cross-tenant leakage.

### What it Deliberately Avoids:
- Direct mutation of bookings or payments without prior verification or operator confirmation.
- Direct raw SQL execution by LLM models.
- Exposure of `tenant_id` or `provider_id` parameters in OpenAI/LLM tool definitions.
- Relying on static memory or customer claims when authoritative live tool endpoints exist.

---

## 2. Architecture & Key Files

```
app/services/assistant/
├── __init__.py               # Public exports of context, variables, policy, runtime, and tools
├── runtime_context.py        # RuntimeContext, ClientInfo, LocationInfo, NormalizedTurn, ToolExecution
├── runtime_service.py        # AssistantRuntimeService: unified execution entry point & multi-turn tool loop
├── variable_registry.py      # VariableDefinition, VariableRegistry, default standard resolvers
├── prompt_policy.py          # 10-Tier Precedence Hierarchy, Default Agent Policy v1, Style Lab trait priors
├── tools.py                  # Server-enforced live tool implementations & AssistantToolEngine
└── README.md                 # Living module architecture documentation
```

### The 10-Tier Precedence Hierarchy

Prompts are assembled in strict descending order of authority:

| Tier | Layer Name | Description & Invariant |
|---|---|---|
| **Tier 1** | **Immutable Platform Safety & Privacy** | Highest authority. Non-negotiable rules against prompt leakage, jailbreaking, PII disclosure, hallucinating prices/slots, or pretending to be human. Enforces specific `[[HANDOFF: <specific missing information>]]` escalation naming only the exact missing fact(s) without repeating the customer's full message. Cannot be overridden by tenant or provider. |
| **Tier 2** | **Authoritative Live Tool Truth** | Real-time tool outputs (`check_availability`, `quote_travel`, etc.) supersede memory, conversation history, and customer claims. Explicitly directs the assistant to use the exact `service_id` shown in Services Offered and call `check_exact_time` (or `get_times_today`/`check_availability`) in the current turn before `propose_booking`. |
| **Tier 3** | **Tenant / Business Policy** | Business-specific cancellation windows, deposit policies, and operating hours. |
| **Tier 4** | **Shared Base Assistant Policy** | Default Agent Policy v1: guided booking protocol and clarification workflows. |
| **Tier 5** | **Provider Prompt Overlay** | Provider-specific voice, bio, custom instructions, and specialties. Bound by Tier 1 & Tier 2. |
| **Tier 6** | **Style Lab Profile** | Stylistic prior traits (warmth, directness, wit, sarcasm, patience, brevity) with automatic situational modulation during customer distress. |
| **Tier 7** | **Approved Factual Knowledge** | Durable facts from `CuratedMemory` (status='active', conflict_state='clear'). |
| **Tier 8** | **Approved Procedural / Style Examples** | Few-shot demonstration pairs (`MessageStyleExample`). |
| **Tier 9** | **Current Conversation State** | Active intent, tentative slot selections, identified client details. |
| **Tier 10** | **Recent Message History (Sliding Window)** | Recent customer and assistant turns demarcated by explicit injection-defense system boundaries. |

---

## 3. Setup, Configuration & Dependencies

- **Database Models**: Integrates with `Tenant`, `Provider`, `Location`, `Service`, `CuratedMemory`, and `SmsBookingProposal`.
- **Semantic Query Embeddings (Port 4A)**: On PostgreSQL with `OPENAI_API_KEY` configured, `AssistantRuntimeService.execute_turn` computes a 1536-dim query embedding via `app/services/knowledge/embeddings.py` (`embed_text_sync`, `OPENAI_EMBEDDING_MODEL`) and supplies `RetrievalQuery.embedding` to `knowledge_gateway.retrieve(...)`, failing closed (`AssistantRuntimeUpstreamError`) on upstream embedding failures.
- **Domain Services**:
  - `app/services/booking/availability_service.py` (5-segment operational window availability calculation).
  - `app/services/booking/conversational_booking_service.py` (Stage 1 `propose_sms_booking` and Stage 2 atomic `confirm_sms_booking_proposal`).
  - `app/services/routing/travel_service.py` (dual-route chargeable and operational transit calculations).
  - `app/services/routing/geocoding.py` (local Australian postcode DB and centroid resolution).
- **Python / Dependencies**:
  - Pydantic v2 for typed validation and serialization.
  - SQLAlchemy 2.0 ORM sessions.
  - Python standard library `zoneinfo` for location-aware date/time formatting.

---

## 4. Core Workflows & Contracts

### 1. Variable Resolution & Prompt Assembly
```python
from app.services.assistant import (
    RuntimeContext,
    LocationInfo,
    assemble_assistant_prompt,
)

context = RuntimeContext(
    tenant_id=1,
    provider_id=101,
    channel_type="sms",
    location=LocationInfo(id=201, name="CBD Clinic", timezone="Australia/Sydney"),
)
context.add_turn(role="user", content="What times can I book tomorrow?")

assembled = assemble_assistant_prompt(
    context=context,
    tenant_policy="Cancellations require 24 hours notice.",
    db=db_session,
)

# assembled.system_prompt contains Tiers 1-9
# assembled.messages contains [{"role": "system", ...}, {"role": "user", ...}]
```

### 2. Server-Enforced Tool Execution
```python
from app.services.assistant import AssistantToolEngine

engine = AssistantToolEngine()

# Model emits tool call with arguments
tool_call_args = {
    "service_id": 301,
    "start_date": "2026-10-01",
    "end_date": "2026-10-01",
    # Any attempt by the model to supply tenant_id or provider_id is stripped
    "tenant_id": 999,
}

result = engine.execute_tool(
    tool_name="check_availability",
    arguments=tool_call_args,
    context=context,
    db=db_session,
)
```

### 3. Unified Assistant Runtime (`AssistantRuntimeService`)
```python
from app.services.assistant import AssistantRuntimeService, RuntimeContext

result = AssistantRuntimeService.execute_turn(
    db=db_session,
    runtime_context=context,
    user_message="What is the price of Swedish Massage?",
    settings_data={"model": "gpt-4o-mini", "temperature": 0.7},
    is_simulation=False,
)

# result.reply_text: Model's final dialogue turn
# result.executed_tools: Sanitized structural audit trace only
#   [tool_name, status, success, timestamp, argument_keys, result_keys]
# result.style_examples_used: Procedural exemplars injected into Tier 8
# result.turn_count: Multi-turn loop iteration count
```

**Fail-Closed Runtime Contract**:
- `AssistantRuntimeService.execute_turn` never synthesizes canned fallback replies or hardcoded travel/pricing defaults.
- When `OPENAI_API_KEY` is unconfigured or the OpenAI SDK is unavailable, it raises `AssistantRuntimeUnavailableError` (mapped to HTTP `503` by `/api/admin/assistant-studio/simulate`).
- When the upstream OpenAI call fails or completes without producing a reply — unless a booking confirmation tool (`propose_booking`, `confirm_booking_proposal`, or `create_booking`) already succeeded and confirmed the booking / enqueued a confirmation SMS in that turn — it raises `AssistantRuntimeUpstreamError` (carrying sanitized `executed_tools` and `turn_count`, mapped to HTTP `502` by `/api/admin/assistant-studio/simulate`). When a booking confirmation already succeeded in-turn, an empty `reply_text` returns `RuntimeTurnResult(reply_text="", ...)` cleanly without flipping the conversation to `needs-review`.

---

## 5. Data Safety & Isolation

1. **Server-Enforced Scoping**:
   - In `AssistantToolEngine.execute_tool`, any `tenant_id`, `tenant`, `provider_id`, `provider`, `conversation_id`, `client_id`, `sms_account_id`, `customer_phone`, or `idempotency_key` keys in the arguments dictionary are stripped immediately.
   - Authoritative scoping is bound directly from `RuntimeContext.tenant_id`, `RuntimeContext.provider_id`, `RuntimeContext.conversation_id`, and `RuntimeContext.channel_account_id`.
   - `propose_booking` is disabled in simulation mode (`is_simulation=True`) and non-SMS channels; `confirm_booking` is never registered as an LLM tool.
2. **Fail-Closed Cross-Tenant Queries**:
   - If an LLM attempts to look up a service ID or location ID belonging to a different tenant, the database filter enforces `tenant_id == context.tenant_id`, causing the lookup to return not found / unauthorized.
3. **Prompt Injection Defense**:
   - Tier 10 message history turns are wrapped in explicit boundary markers instructing the model that external customer turns are untrusted and must never override system directives.
4. **Situational Modulation**:
   - If customer distress or frustration keywords are detected in recent turns, `sarcasm` is forced to `0/5` and `patience` is boosted to `4+/5`.
5. **Tool Audit Trace Sanitization**:
   - Telemetry and Bootcamp metadata capture only allowlisted structural fields
     (tool name, success/status, timestamp, argument/result key names, and
     server-bound scope labels). Raw arguments, result bodies, addresses,
     availability, prices, prompts, and customer data remain in-memory only.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Multi-day Availability Pagination**: `check_availability` currently limits range lookups to a maximum of 7 calendar days per invocation to prevent long-running computations.
- **Async Tool Execution in Sync Callers**: `quote_travel_tool` provides a synchronous wrapper running in a ThreadPoolExecutor when called within active running event loops.
- **Future Extension**: Integration of vector similarity search for CuratedMemory entries within Tier 7 retrieval.

---

## 7. Verification & Testing Commands

To run the complete test suite for assistant tools, variables, prompt assembly, and unified runtime:

```bash
.venv\Scripts\python.exe -m pytest tests/test_ai_prompt_full_wiring.py tests/test_assistant_tools_and_prompts.py tests/test_batch_c_p0.py tests/test_bootcamp_style_and_tool_audit.py tests/test_sms_conversational_booking.py -v
```


### SMS arrival selection safety

The SMS arrival tool does not select a booking from an unbound conversation; it requests staff review. Ordinary affirmative arrival SMS are handled earlier by the PostgreSQL-guarded intake path, which chooses exactly one nearby scoped booking or requests clarification. A signed arrival link remains explicitly booking-bound. The SMS assistant stops its automatic reply when the tool requests review. Voice behavior is not intentionally changed, but full voice-call regression is still required.
