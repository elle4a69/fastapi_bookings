# AI Gateway & Policy Router (`app/services/gateway/`)

## 1. Purpose & Scope

The `app/services/gateway/` package centralizes outbound OpenAI Chat Completions requests, policy-based model routing, per-tenant sliding-window rate limiting, per-tenant budget tracking, and deterministic plain-language rule compilation.

It provides a shared governance layer for AI features (including Luna, Terra, website generation, and compiled messaging rules) so callers do not invoke raw OpenAI endpoints directly without passing through rate-limit and budget checks. Conversation storage, prompt construction, and channel delivery remain outside this package.

## 2. Architecture & Key Files

`app/services/gateway/` consists of 3 modules:

| File | Lines | Responsibility |
| :--- | :---: | :--- |
| `policy_router.py` | 147 | Maps policy names (`luna` -> `gpt-4o-mini`, `terra` -> `gpt-4o`, `website_generate` -> `gpt-4o`) via `MODELS` and `route_model()`. Enforces Redis Lua-scripted sliding-window rate limits (`check_rate_limit`, `SLIDING_WINDOW_LUA`) and budget counters (`enforce_tenant_budget`, `get_tenant_budget`, `ENFORCE_BUDGET_LUA`), plus `validate_request()` and `reset_limits()`. |
| `responses_client.py` | 64 | Exposes `async def generate_response(tenant_id, messages, policy_name="luna", response_format=None, api_key=None)` which validates rate/budget via `validate_request()`, posts to `https://api.openai.com/v1/chat/completions` with a 30-second `httpx.AsyncClient` timeout, and records usage via `enforce_tenant_budget()`. |
| `rule_compiler.py` | 76 | Exposes `async def compile_rule(tenant_id, plain_language_rule, api_key=None)` using OpenAI Structured Outputs (`type: "json_schema"`, `strict: True`, `policy_name="terra"`) and `evaluate_deterministic_rules(compiled_rules, message_body)` for priority-ordered keyword matching. |

## 3. Setup, Configuration & Dependencies

- **Python Packages**: `httpx`, `fastapi` (`HTTPException`), `redis` (via `app.core.redis.get_redis_client`).
- **Internal Dependencies**:
  - `app.core.redis.get_redis_client` for atomic Lua script execution.
  - `app.core.config.settings` for `OPENAI_API_KEY`.
- **Environment Variables**:
  - `OPENAI_API_KEY`: Required by `responses_client.py` unless an explicit `api_key` argument is passed by the caller. Missing keys raise `ValueError("OpenAI API Key is missing.")`.
  - Redis connection settings configured in `app/core/redis.py` for keys prefixed `fb:ratelimit:*` and `fb:budget:*`.

## 4. Core Workflows & Contracts

1. **Request Gate (`validate_request`)**:
   - Calls `check_rate_limit(tenant_id)` (default: 10 requests per 60-second window under key `fb:ratelimit:{tenant_id}:default`). Exceeding the limit raises `HTTPException(status_code=429, detail="Rate limit exceeded")`.
   - Calls `get_tenant_budget(tenant_id, provider_id, period)` (default `max_budget=10.0` under key `fb:budget:{tenant_id}:{provider_id}:{period}`). Reaching or exceeding the cap raises `HTTPException(status_code=402, detail="Tenant budget exceeded")`.
   - Returns the target OpenAI model string from `route_model(policy_name)` (defaulting unknown policies to `MODELS["luna"]`).
2. **LLM Execution (`generate_response`)**:
   - Invokes `validate_request(tenant_id, policy_name)`, resolves `api_key`, sends the JSON payload (including optional `response_format`) to `https://api.openai.com/v1/chat/completions`, calls `response.raise_for_status()`, charges `enforce_tenant_budget(tenant_id, cost)`, and returns the parsed JSON response dictionary.
3. **Rule Compilation & Evaluation (`rule_compiler.py`)**:
   - `compile_rule()` enforces a strict JSON schema with required keys `rule_type` (`selection`, `confirmation`, `cancellation`, `inquiry`, `fallback`), `trigger_keywords` (`string[]`), `action` (`string`), and `priority` (`integer`).
   - `evaluate_deterministic_rules()` sorts rules by `priority` descending and returns the first rule whose `trigger_keywords` appear in the lowercased message body, or `None`.

## 5. Data Safety & Isolation

- **Per-Tenant Key Namespacing**: Rate-limit keys (`fb:ratelimit:{tenant_id}:{endpoint_or_key}`) and budget keys (`fb:budget:{tenant_id}:{provider_id}:{period}`) isolate quota and spend accounting per tenant.
- **Credential Hygiene**: `OPENAI_API_KEY` is passed only in the outbound `Authorization: Bearer ...` header and is not returned in payloads; however, exception logging in `responses_client.py` (`logger.error(..., exc_info=True)`) must remain free of raw header dumps.
- **Strict Structured Outputs**: `compile_rule()` sets `"strict": True` and `"additionalProperties": False` so LLM-compiled rules cannot inject arbitrary executable fields into deterministic rule evaluation.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Hardcoded Mock Cost in `responses_client.py:58`**: `generate_response()` charges a static `cost = 0.01  # Mock cost` instead of calculating actual cost from the OpenAI response's `usage.prompt_tokens` and `usage.completion_tokens`, and ignores the boolean return value of `enforce_tenant_budget()` after the API call has already completed.
- **Silent In-Memory Fallbacks on Redis Failure (`policy_router.py:16-17`, `81-88`, `104-110`, `124-125`)**: If Redis is unreachable, `check_rate_limit()`, `enforce_tenant_budget()`, and `get_tenant_budget()` silently fall back to process-local `_LOCAL_RATE_LIMITS` and `_LOCAL_BUDGETS` dicts, which do not synchronize across workers and reset on restart.
- **Blocking `KEYS` Scan & Missing Budget TTL (`policy_router.py:59`, `47`)**: `reset_limits()` calls `r.keys("fb:ratelimit:*") + r.keys("fb:budget:*")`, which blocks single-threaded Redis in large keyspaces; `ENFORCE_BUDGET_LUA` increments `fb:budget:*` without setting an `EXPIRE` TTL.
- **Case-Sensitive Keyword Matching in `rule_compiler.py:73`**: `evaluate_deterministic_rules()` lowercases `message_body` into `clean_body` but checks `any(kw in clean_body for kw in keywords)` without lowercasing `kw`. Any compiled keyword containing uppercase characters will fail to match.

## 7. Verification & Testing Commands

Run the gateway and rule compiler pytest suites from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_rule_compiler.py tests/test_customer_ai_gateway.py tests/test_knowledge_phase1_gateway.py tests/test_onboarding_tools_and_gateway.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path app/services/gateway/README.md
```
