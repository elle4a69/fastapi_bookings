# Test Architecture & Verification Gates (`tests/`)

### Platform-owner authority coverage

`test_platform_owner_authority.py` covers persisted authorization,
transactional audit behavior, offline CLI safety, local-bypass containment,
idempotency, last-owner protection, and real file-backed SQLite concurrency.
An opt-in PostgreSQL gate, enabled only by the disposable-test harness through
`WP_SEC_01_TEST_POSTGRES_URL`, executes real advisory-lock-backed concurrent
grant and revoke transactions and verifies the persisted audit/cardinality
invariants against that isolated service.
`test_platform_owner_authority_migration.py` covers the parent-to-head upgrade,
false backfill/default/index, raw inserts, downgrade/re-upgrade, and single-head
linkage without using ORM `create_all()` as populated migration evidence.

Both test roots select process-unique temporary SQLite databases before app
imports. Session teardown disposes every loaded application database engine,
removes that process's temporary storage without suppressing failures, and
fails visibly if cleanup remains. Session-end sentinels fail if repository
runtime databases change. A child-process regression opens a real database
session and FastAPI `TestClient` lifespan, calls a mounted Control Centre
route, and then proves the focused run leaves neither application temp prefix
nor a changed default runtime database.

The `tests/` directory contains the automated test suites, fixtures, mock isolation wrappers, and release verification gates for **FastAPI Bookings**.

---

## 1. Purpose & Scope

The automated test framework owns:
- Verification of the core booking lifecycle, discrete 15-minute slot allocations, and double-booking collision prevention.
- Cal.com headless scheduling federation and event type synchronization.
- Website builder, draft saving, and live publishing regression tests.
- Autonomous SMS/MMS dialogue engine, debouncing, prompt hierarchy, and outbox delivery.
- Chatwoot webhook intake, contact mapping, and human takeover handshakes.
- Multi-tier role hierarchy (`owner`, `manager`, `provider`) and RBAC permissions.
- Client self-service portal, OTP authentication, and dispute lodging.
- Umbrella directory, geocoding fast-paths, and geo-radius Haversine calculation.
- OpenTelemetry telemetry pipelines, structural trace attributes, and PII redaction.
- Living documentation compliance verifiers and release gates (AGENTS.md Rule 10).

This module deliberately avoids making live external HTTP or SMS carrier calls during test execution, mutating live production databases, or persisting un-redacted customer PII in test fixtures.

---

## 2. Architecture & Key Files

```text
tests/                                   # 171 Python files total (168 test_*.py suites + conftest.py + fixtures/)
├── conftest.py                          # Pytest fixtures, isolated SQLite setup, socket blocking guards
├── fixtures/
│   ├── __init__.py                      # Shared fixture exports
│   └── channel_fixtures.py              # Omnichannel / Chatwoot / SMS shared synthetic fixtures
└── test_*.py                            # 168 automated test suites grouped by domain below
```

### Complete Test Suite Inventory by Domain (168 `test_*.py` Suites)

- **Business Assistant & Voice-First Onboarding (28 suites)**:
  - `test_business_assistant_adapters.py`, `test_business_assistant_api.py`, `test_business_assistant_coding_worker.py`, `test_business_assistant_customer_operations.py`, `test_business_assistant_diagnostic_mode.py`, `test_business_assistant_foundation.py`, `test_business_assistant_hardening_and_rollout.py`, `test_business_assistant_idempotency.py`, `test_business_assistant_knowledge_curation.py`, `test_business_assistant_migration_reconciliation.py`, `test_business_assistant_onboarding_api.py`, `test_business_assistant_realtime_api.py`, `test_business_assistant_realtime_voice.py`, `test_business_assistant_tickets_api.py`, `test_business_assistant_tickets_workflow.py`, `test_business_assistant_tool_execution.py`, `test_business_assistant_tool_registry.py`, `test_business_assistant_website_builder.py`
  - `test_onboarding_backend.py`, `test_onboarding_form_automation_qa.py`, `test_onboarding_interview_flow.py`, `test_onboarding_router.py`, `test_onboarding_schemas.py`, `test_onboarding_security_privacy_qa.py`, `test_onboarding_takeover_concurrency_qa.py`, `test_onboarding_text_and_intent_qa.py`, `test_onboarding_tools_and_gateway.py`, `test_text_chat_onboarding_automation.py`
- **GPT-Live, Realtime Voice, Operator Controls & UI Agent (5 suites)**:
  - `test_gpt_live.py`, `test_voice_transport_toggle.py`, `test_operator_controls.py`, `test_ui_agent.py`, `test_customer_ai_gateway.py`
- **Platform Ownership, Logto Identity & Flexprice Billing WP0–WP5 (10 suites)**:
  - `test_wp0_security_contract.py`, `test_wp1_logto_identity_contract.py`, `test_wp2_flexprice_billing_contract.py`, `test_wp3_entitlements_contract.py`, `test_wp4_ux_api_contract.py`, `test_wp5_operational_hardening.py`
  - `test_platform_owner_authority.py`, `test_platform_owner_authority_migration.py`, `test_tenant_modules.py`, `test_public_onboarding_and_invitation_contract.py`
- **Support Tickets, Resident Agent & Codex Supervisor / CCC Bridge (7 suites)**:
  - `test_support_ticket_models.py`, `test_support_ticket_workflow.py`, `test_admin_support_tickets.py`, `test_ccc_bridge.py`, `test_codex_backend_mount.py`, `test_codex_end_to_end_integration.py`, `test_resident_agent.py`
- **SMS Assistant, Bootcamp, Chatwoot & Omnichannel Messaging (29 suites)**:
  - `test_sms_arrivals.py`, `test_sms_assistant_ui_controls.py`, `test_sms_bootcamp.py`, `test_sms_chatwoot.py`, `test_sms_curator_service.py`, `test_sms_foundation.py`, `test_sms_import_assistant_ui.py`, `test_sms_integration.py`, `test_sms_learning_events.py`, `test_sms_openai.py`, `test_sms_prompt_builder.py`, `test_sms_prompt_hierarchy.py`, `test_sms_rate_limiting.py`, `test_sms_webhooks.py`
  - `test_bootcamp_style_and_tool_audit.py`, `test_bootcamp_tool_integration.py`, `test_agent_runner.py`, `test_channel_neutral.py`, `test_channel_neutral_auditor_edge_cases.py`, `test_channel_neutral_foundation.py`, `test_chatwoot_agentbot.py`, `test_chatwoot_docker_e2e.py`, `test_chatwoot_industry_service.py`, `test_chatwoot_provisioner.py`, `test_chatwoot_provisioning.py`, `test_contact_sync.py`, `test_sso_chatwoot.py`, `test_sync_mock_to_chatwoot.py`, `test_assistant_tools_and_prompts.py`
- **Epistemic Knowledge Graph, Assistant Studio & Curation (24 suites)**:
  - `test_assistant_studio_api.py`, `test_assistant_studio_policy_and_scoping.py`, `test_curator_import_safety.py`, `test_curator_unified_learning.py`, `test_knowledge_classifier_typed_variables.py`, `test_knowledge_curator_api.py`, `test_knowledge_curator_safety.py`, `test_knowledge_phase1_gateway.py`, `test_knowledge_phase2_curator.py`, `test_knowledge_phase3_worker.py`, `test_knowledge_phase4_projection_worker.py`, `test_knowledge_phase5_phase6_backfill.py`, `test_knowledge_phase7_phase8_retrieval.py`, `test_knowledge_phase9_phase10_shadow_canary.py`, `test_knowledge_phase11_phase14_cutover.py`, `test_rule_compiler.py`
  - `test_track1_foundation.py`, `test_track1_vector_audit.py`, `test_track3_dialogue_audit.py`, `test_track3_dialogue_engine.py`, `test_track4_adversarial_audit.py`, `test_track4_curator_background.py`, `test_track4_memory_curator.py`, `test_track4_pii_scrubber.py`
- **Core Booking, Scheduling, Travel, Forms & Cal.com (24 suites)**:
  - `test_booking_form_contracts.py`, `test_booking_policies_remediation.py`, `test_bookings_performance.py`, `test_calcom_adapter.py`, `test_calcom_router.py`, `test_calendar_notes.py`, `test_concurrency.py`, `test_configurable_booking_forms.py`, `test_distance_calculator.py`, `test_domain_contracts_phase1.py`, `test_dynamic_itinerary_phase4.py`, `test_geocoding_cache.py`, `test_location_persistence.py`, `test_multi_location_availability.py`, `test_operational_window_phase3.py`, `test_provider_list_schema.py`, `test_public_entities_remediation.py`, `test_relationships_remediation.py`, `test_scheduling_constraints.py`, `test_scheduling_edge_cases.py`, `test_scheduling_intervals.py`, `test_slot_allocation_repair.py`, `test_travel_service_phase2.py`, `test_umbrella_directory.py`
- **Website Builder, Media, Client Portal, Localization & Commercial (11 suites)**:
  - `test_client_portal.py`, `test_embed_configuration.py`, `test_media_backend.py`, `test_notification_configs.py`, `test_payment_processor_configs.py`, `test_payment_routes_disabled.py`, `test_seed_demo_structured_catalog.py`, `test_tenant_translations.py`, `test_website_initial_draft_service.py`, `test_website_module.py`, `test_clean_numbered_data_and_scenarios.py`
- **Security, Multi-Tenancy, Outbox, Telemetry, Rollout & Governance (30 suites)**:
  - `test_audit_fixes.py`, `test_audit_hooks.py`, `test_audit_resolution.py`, `test_auth_contract.py`, `test_fuzzer.py`, `test_fuzzer_remediation.py`, `test_gate1_gate3_baseline.py`, `test_generic_outbox_safety.py`, `test_living_documentation.py`, `test_multi_tenancy.py`, `test_numeric_id_bounds.py`, `test_outbox_tenant_migration.py`, `test_phase_5_6_7.py`, `test_predecessor_record_keeping.py`, `test_privacy_scrubbing.py`, `test_production_readiness_drills.py`, `test_production_rollout_stages.py`, `test_retention_remediation.py`, `test_role_hierarchy.py`, `test_security_fuzzing.py`, `test_security_isolation_remediation.py`, `test_system_health.py`, `test_telemetry_pipeline.py`, `test_telemetry_privacy.py`, `test_telemetry_redaction.py`, `test_tenant_resolution.py`, `test_test_safety.py`, `test_three_tenant_isolation.py`, `test_verify_production_secrets.py`, `test_webhook_safety.py`

### Key Test Entrypoints:
- [conftest.py](file:///f:/Projects/fastapi_bookings/tests/conftest.py): Global test configuration providing rollback database sessions, client fixtures (`TestClient`, `AsyncClient`), and socket-level network blocks.
- [test_concurrency.py](file:///f:/Projects/fastapi_bookings/tests/test_concurrency.py): Multi-threaded race condition tests verifying discrete slot reservation atomicity.
- [test_sms_foundation.py](file:///f:/Projects/fastapi_bookings/tests/test_sms_foundation.py): Comprehensive unit and integration tests for SMS dialogue debouncing, state machines, and account isolation.
- [test_living_documentation.py](file:///f:/Projects/fastapi_bookings/tests/test_living_documentation.py): Validates documentation parser, stub detector, manifest generator, and SQLite FTS5 search index.
- [test_telemetry_redaction.py](file:///f:/Projects/fastapi_bookings/tests/test_telemetry_redaction.py): Regression suite ensuring 100% PII redaction across telemetry spans and metrics.

---

## 3. Setup, Configuration & Dependencies

### Prerequisites & Test Runner
- **Test Framework**: `pytest` (v8.3+) with plugins `pytest-asyncio`, `pytest-cov`, `pytest-subtests`.
- **Database Backend**: Isolated in-memory SQLite databases (`sqlite:///:memory:`) configured with transactional rollback after each test case.
- **Environment Flags**:
  - `OTEL_SDK_DISABLED=true`: Prevents unwanted background telemetry export during local test runs.
  - `APP_ENV=test`: Sets testing security profiles and predictable seed constants.

---

## 4. Core Workflows & Contracts

### 4.1 Pytest Fixture Lifecycle & Session Isolation
1. **Engine Setup**: `conftest.py` initializes an in-memory SQLite schema using SQLAlchemy `Base.metadata.create_all()`.
2. **Session Fixture**: Yields a scoped database session. After test completion, the session is cleanly closed and rolled back.
3. **HTTP Client Fixture**: Provides FastAPI `TestClient` pre-configured with default tenant headers (`X-Tenant: simplydemo`).

### 4.2 Network Isolation Guard (Socket Blocker)
- During test execution, standard socket connections to external hosts (OpenAI, ClickSend, Chatwoot, Cal.com) are intercepted and blocked by `conftest.py`.
- Any unexpected live network call immediately triggers a test failure, guaranteeing 100% offline determinism and eliminating flaky test runs.

---

## 5. Data Safety & Isolation

- **Synthetic Phone & Email Constants**: All test cases use reserved synthetic numbers (`0411000001`–`0411000005`) and test email domains (`@example.com`).
- **In-Memory Volatility**: Tests never persist data to disk or write to production database files (`fastapi_bookings.db`).
- **PII Scrubbing Audits**: Telemetry and curator tests explicitly assert that credit card patterns, phone numbers, and street addresses are replaced with `<REDACTED_*>` tokens before assertions complete.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Async Fixture Event Loop Deprecation**: Future versions of `pytest-asyncio` default loop scope to function scope; explicit `asyncio_default_fixture_loop_scope = "function"` is recommended in `pytest.ini`.
- **Schemathesis Fuzzer Execution Time**: `test_fuzzer.py` generates hundreds of randomized API permutations and is excluded from fast gate checks via `--ignore=tests/test_fuzzer.py`.
- **SQLite Concurrency Simulation**: In-memory SQLite uses database-level locks rather than row-level locking; concurrency tests simulate multi-worker behavior using transactional rollback checks.

---

## 7. Verification & Testing Commands

To run the automated test suites:

```powershell
# 1. Run all unit and integration tests (excluding heavy fuzzer)
python -m pytest tests/ --ignore=tests/test_fuzzer.py -v

# 2. Run concurrency slot allocation tests
python -m pytest tests/test_concurrency.py -v

# 3. Run living documentation compliance test suite
python -m pytest tests/test_living_documentation.py -v

# 4. Run test suite with code coverage analysis
python -m pytest --cov=app tests/
```
