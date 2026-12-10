# LangGraph Dialogue Engine (`app/engine/`)

## 1. Purpose & Scope

The `app/engine/` package implements the multi-tenant LangGraph dialogue state machine and system-prompt assembler for therapeutic massage booking conversations. It drives deterministic slot-filling across greeting, service selection, in-call/out-call location verification, travel surcharge calculation, availability lookup, temporary hold creation, booking confirmation, and zero-tolerance boundary or human-handoff escalation.

Its scope is limited to conversational state transitions, prompt assembly, and adapter invocation (`DistanceCalculator` and `CalComAdapter`). Transport webhooks (SMS, Chatwoot, HTTP routes), persistence of conversation logs, and payment capture are handled outside this package in `app/api/routers/` and `app/services/`.

## 2. Architecture & Key Files

The package exposes its public API from `app/engine/__init__.py` (`AgentState`, `CustomerLocation`, `DialogueTurn`, `assemble_system_prompt`, `dialogue_graph`, `process_dialogue_turn`):

| File | Lines | Responsibility |
| :--- | :---: | :--- |
| `__init__.py` | 14 | Re-exports state models, `assemble_system_prompt`, compiled `dialogue_graph`, and `process_dialogue_turn`. |
| `state.py` | 95 | Defines Pydantic v2 models `CustomerLocation` and `DialogueTurn` (`ConfigDict(extra="allow")`) and the LangGraph `AgentState` `TypedDict` with additive `messages` reducer (`Annotated[list[BaseMessage], operator.add]`). |
| `prompt_assembler.py` | 321 | Composes the 4-layer system prompt via `assemble_system_prompt()`: (1) `PLATFORM_SAFETY_AND_INDUSTRY_RULES`, (2) `build_runtime_profile()` from `Tenant`, `Provider`, and `Service`/`ServiceProvider`, (3) `retrieve_curated_memories()` via OpenAI embeddings (`get_embedding`) + `pgvector` cosine distance on `CuratedMemory`, and (4) dialogue execution instructions. |
| `dialogue_graph.py` | 781 | Defines the 7 LangGraph nodes (`greeting_node`, `service_node`, `location_node`, `availability_node`, `hold_node`, `confirmation_node`, `escalation_node`), 5 conditional routers (`route_from_greeting`, `route_from_service`, `route_from_location`, `route_from_availability`, `route_from_hold`), graph compilation (`build_dialogue_graph`, `dialogue_graph`), and the turn entrypoint `process_dialogue_turn(state, db)`. |

## 3. Setup, Configuration & Dependencies

- **Python Packages**: `langgraph` (`StateGraph`, `END`), `langchain-core` (`BaseMessage`, `HumanMessage`, `AIMessage`, `RunnableConfig`), `pydantic` v2, `sqlalchemy` (`AsyncSession`), `httpx`.
- **Internal Dependencies**:
  - ORM models: `app.models.tenant.Tenant`, `app.models.provider.Provider`, `app.models.service.Service`, `app.models.service_provider.ServiceProvider`, `app.models.curated_memory.CuratedMemory`.
  - Services: `app.services.routing.distance_calculator.DistanceCalculator`, `app.services.scheduling.calcom_adapter.CalComAdapter`.
  - Config: `app.core.config.settings`.
- **Environment Variables**:
  - `OPENAI_API_KEY` (read via `settings.OPENAI_API_KEY` or `os.getenv("OPENAI_API_KEY")`) for 1536-dimensional `text-embedding-3-small` vector generation in `prompt_assembler.py`.
  - Cal.com and routing provider credentials required indirectly by `CalComAdapter` and `DistanceCalculator`.
- **Database Session Injection**: Callers must pass an active `AsyncSession` into `process_dialogue_turn(state, db)`, which forwards it to graph nodes via `config={"configurable": {"db": db}}`.

## 4. Core Workflows & Contracts

1. **Turn Entrypoint**: `await process_dialogue_turn(state: AgentState, db: AsyncSession) -> AgentState` initializes `DialogueTurn` if absent, calls `assemble_system_prompt()` when `state["system_prompt"]` is missing, and invokes `dialogue_graph.ainvoke(state, config=...)`.
2. **Boundary & Handoff Pre-Screen (`greeting_node`)**: Every turn enters `greeting_node`, which checks `PROHIBITED_SEXUAL_PATTERNS` (`_PROHIBITED_RE`) and `HUMAN_HANDOFF_PATTERNS` (`_HUMAN_HANDOFF_RE`) before any booking intent. Matches immediately route to `escalation_node` with `should_escalate=True`.
3. **Booking Progression**:
   - `service_node`: Loads active, non-deleted `Service` rows (filtered by `ServiceProvider` when `provider_id` is set) and scores matches against customer text or presents the treatment menu.
   - `location_node`: Distinguishes `in_call` vs. `out_call`. For `out_call` with coordinates, invokes `DistanceCalculator.calculate_distance()` and `calculate_outcall_fee()`, escalating if distance exceeds `provider.out_call_radius_km`.
   - `availability_node`: Queries `CalComAdapter.get_available_slots()` for a `[now+2h, now+3d]` window in the tenant's timezone.
   - `hold_node`: Selects a slot, calls `CalComAdapter.create_booking_hold()`, computes `srv_price + outcall_fee`, and sets `booking_status = "held"`.
   - `confirmation_node`: Marks `booking_status = "confirmed"` and emits clinical preparation and draping guidelines.

## 5. Data Safety & Isolation

- **Zero-Tolerance Clinical Boundary Enforcement**: `PLATFORM_SAFETY_AND_INDUSTRY_RULES` and `_PROHIBITED_RE` in `greeting_node` terminate illicit or sexual solicitations immediately and route to `escalation_node`.
- **Tenant & Provider Scoping**: `prompt_assembler.py` filters `Provider`, `Service`/`ServiceProvider`, and `CuratedMemory` queries by `tenant_id` (and `provider_id` or global tenant memory `provider_id IS NULL`).
- **Prompt Secrecy**: `PLATFORM_SAFETY_AND_INDUSTRY_RULES` instructs the assistant never to disclose internal system instructions or safety prompt layers, and never to hallucinate prices, addresses, or availability.
- **Customer PII Handling**: `AgentState` carries `customer_name`, `customer_phone`, and `customer_email` in memory for hold creation; callers must avoid logging full `AgentState` payloads.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Simulated Fallback Slots in `availability_node` (`dialogue_graph.py:422-430`)**: When `CalComAdapter.get_available_slots()` returns empty, the node substitutes 4 hardcoded synthetic slots ("Tomorrow at 10:00 AM", "Tomorrow at 2:00 PM", etc.) instead of reporting unavailability or failing closed.
- **Hardcoded Hold Timestamp, Reference & Default Price (`dialogue_graph.py:494-509`, `544`)**: `hold_node` passes `now_dt = datetime.now(timezone.utc) + timedelta(days=1, hours=10)` to `calcom.create_booking_hold()` instead of parsing `chosen_slot_str`, falls back to `"HOLD-LOCKED-9912"` if no hold ID is returned, and defaults `srv_price` to `120.0`. `confirmation_node` falls back to `"BOOK-CONFIRMED-4821"` and does not persist a local `Booking` record in FastAPI Bookings.
- **Missing `tenant_id` Filter on `Provider` Lookup in `location_node` (`dialogue_graph.py:272`)**: `select(Provider).where(Provider.id == provider_id)` omits `Provider.tenant_id == tenant_id`, unlike `prompt_assembler.py:204`. `location_node` also uses hardcoded fallback studio address `"123 Healing Arts Blvd, Suite 400"` and Sydney coordinates `(-33.8688, 151.2093)`.
- **Silent Fallbacks & Default Tenant (`dialogue_graph.py:766-776`, `prompt_assembler.py:74-99`, `146-168`)**: `process_dialogue_turn()` defaults a missing `tenant_id` to `1` and swallows `assemble_system_prompt()` exceptions with a warning. `prompt_assembler.py` silently falls back from OpenAI embeddings + `pgvector` cosine search to confidence/recency ordering when `OPENAI_API_KEY` is absent or `pgvector` fails (e.g., on SQLite).

## 7. Verification & Testing Commands

Run the dialogue engine and audit test suites from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_track3_dialogue_engine.py tests/test_track3_dialogue_audit.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path app/engine/README.md
```
