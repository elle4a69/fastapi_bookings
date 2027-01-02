# HTTP REST API Layer (`app/api/routers`)

> **Google Calendar is outbound-only.** The application calendar, native working hours and manual blocks determine availability. Historical Google busy rows remain stored but are ignored; explicit user-initiated disconnect retains its existing cleanup behavior. New consent requests use the CalendarList read-only and events scopes; prior grants are not automatically revoked. Older inbound-import descriptions below are historical and do not describe current behavior.

### Platform-only route dependency

Mounted Control Centre, resident-agent, and platform-support routes depend on
`app.api.deps.require_platform_owner`. It accepts only an active user whose
persisted `is_platform_owner` field is exactly true. Tenant roles, JWT role
claims, dynamic superuser attributes, and the local authentication token cannot
substitute for that database capability. No HTTP route grants or revokes it.

This module provides the HTTP REST API router registry, endpoint handlers, request/response serialization, rate-limiting, and error transformation for **FastAPI Bookings**.

---

## 1. Purpose & Scope

The API router module owns:
- HTTP ingress, routing, path parameter validation, and JSON serialization.
- Public intake endpoints for the frontend booking widget and client portal.
- Authenticated administration endpoints for owners, managers, and service providers.
- Webhook ingress handlers for SMS gateways and Stripe payment events.
- Centralized error formatting into standardized envelope responses (`ok: false`, `error: {...}`).

This module deliberately avoids direct SQL query generation where service facades exist, long-running blocking operations (which are delegated to outbox workers or background tasks), and business logic bypassing tenant scoping.

---

## 2. Architecture & Key Files

The router registry is mounted in [app/main.py](file:///F:/Projects/fastapi_bookings/app/main.py) and authenticated via [app/api/deps.py](file:///F:/Projects/fastapi_bookings/app/api/deps.py).

```mermaid
graph TD
    ClientReq["Inbound HTTP Request"] --> MainApp["app/main.py (FastAPI App)"]
    MainApp --> RateLimit["SlowAPI Rate Limiter"]
    MainApp --> CorrID["X-Request-ID Header Middleware"]
    CorrID --> RouterGroup{"Route Path Matching"}

    RouterGroup -->|"/api/auth/*"| AuthRouter["auth.py"]
    RouterGroup -->|"/api/public/*"| PublicRouters["availability.py, public_bookings.py, public_clients.py"]
    RouterGroup -->|"/api/admin/*"| AdminRouters["bookings.py, providers.py, services.py, clients.py, admin_schedule.py"]
    RouterGroup -->|"/api/client-portal/*"| PortalRouter["client_portal.py"]
    RouterGroup -->|"/api/sms/*"| SMSRouters["sms_accounts.py, sms_conversations.py, sms_webhooks.py"]
    RouterGroup -->|"/api/resident-agent/*"| AgentRouter["resident_agent.py"]
    RouterGroup -->|"/api/webhooks/*"| WebhookRouters["stripe_webhooks.py"]

    AuthRouter & PublicRouters & AdminRouters & PortalRouter & SMSRouters & AgentRouter --> Deps["app/api/deps.py (Auth, Tenant, RBAC, DB)"]
    Deps --> DB[(Database Session)]
```

### Complete Router Registry (`app/api/routers/` — 75 Routers + `__init__.py`)

#### Authentication, Identity, Platform Billing & Governance
- [__init__.py](file:///F:/Projects/fastapi_bookings/app/api/routers/__init__.py): Aggregate router exports and registration helper.
- [auth.py](file:///F:/Projects/fastapi_bookings/app/api/routers/auth.py): User login (`POST /api/admin/auth` rejects deactivated accounts with `403 Forbidden`), public auth config (`GET /api/public/auth/config` returning Google SSO settings plus the server-resolved `tenant_subdomain` for host-aliased deployments), non-401 session probe (`GET /api/admin/auth/session` returning HTTP `200` with `authenticated: true/false` from header or `assistant_ui_admin_session` HttpOnly cookie), authenticated profile (`GET /api/admin/auth/me`), credential verification, JWT token issuance, and invitation acceptance.
- [identity.py](file:///F:/Projects/fastapi_bookings/app/api/routers/identity.py): Logto identity exchange (`POST /api/identity/exchange`), Logto link alias (`POST /api/identity/logto/link`), caller identity mapping (`GET /api/identity/me`), organization directory (`GET /api/identity/organizations`), and webhook intake (`POST /api/identity/webhook`).
- [tenants.py](file:///F:/Projects/fastapi_bookings/app/api/routers/tenants.py): Multi-tenant lifecycle and control-plane router gated by `require_platform_owner` (`POST /api/tenants`, suspend/reactivate, owner invitations, and IDOR-safe inspection).
- [tenant_modules.py](file:///F:/Projects/fastapi_bookings/app/api/routers/tenant_modules.py): Tenant modules and authoritative entitlements router (`GET /api/admin/tenant/modules`, module toggling, platform-owner tier updates).
- [platform_billing.py](file:///F:/Projects/fastapi_bookings/app/api/routers/platform_billing.py): Tenant subscription overview, hosted billing portal sessions (fail-closed `502` on Stripe failure with no silent fallback; `FLEXPRICE_SANDBOX_PORTAL_URL` gated strictly to non-production when Stripe is unset), metered usage reporting, and platform operator billing console (overview, diagnostics, inbox/retry, grants, reconciliation).
- [flexprice_webhooks.py](file:///F:/Projects/fastapi_bookings/app/api/routers/flexprice_webhooks.py): Flexprice billing webhook receiver (`POST /api/webhooks/flexprice`) with HMAC-SHA256 verification, SHA-256 payload digest audit trail, and idempotent deduplication.
- [platform_health.py](file:///F:/Projects/fastapi_bookings/app/api/routers/platform_health.py): Platform deep readiness probe (`GET /api/platform/health/readiness` and `/health/ready`) with PostgreSQL, Redis, Logto, and Flexprice checks and fail-closed HTTP 503 semantics.
- [audit.py](file:///F:/Projects/fastapi_bookings/app/api/routers/audit.py): Tenant-scoped administrative audit log inspection routes.
- [general_systems.py](file:///F:/Projects/fastapi_bookings/app/api/routers/general_systems.py): Tenant-scoped plugin state toggles (`GET/POST/PUT /api/admin/plugin-states` resolved via `get_current_tenant` for platform-owner safety) and GDPR consent routes.
- [system.py](file:///F:/Projects/fastapi_bookings/app/api/routers/system.py): System administration, live dependency latency health endpoint (`GET /api/admin/system/health`), and cleanup routes.
- [diagnostics.py](file:///F:/Projects/fastapi_bookings/app/api/routers/diagnostics.py): System diagnostics, granular readiness, telemetry status, and projection metrics routes (`GET /*/metrics` fails closed with HTTP `503` and `metrics: null` on DB query errors).
- [operator_controls.py](file:///F:/Projects/fastapi_bookings/app/api/routers/operator_controls.py): Admin and operator controls for voice assistant settings, model/voice allowlists, concurrency caps, and health checks.
- [resident_agent.py](file:///F:/Projects/fastapi_bookings/app/api/routers/resident_agent.py): Platform-owner-only operational health checks, deep audit/fuzzer controls, header-authenticated SSE, and fail-closed bounded port-8008 Skills RAG access.
- [admin_support_tickets.py](file:///F:/Projects/fastapi_bookings/app/api/routers/admin_support_tickets.py): Platform Owner Support Ticket Review Queue and Codex Launch Bridge (`/api/admin/support-tickets`) with fail-closed `turn/start` acknowledgement semantics.
- [support_tickets.py](file:///F:/Projects/fastapi_bookings/app/api/routers/support_tickets.py): Tenant Support Ticket Intake API (`/api/support/tickets`) with idempotency deduplication, tenant replies, internal note protection, and PII scrubbing.

#### Core Booking, Scheduling, Availability & Calendar Operations
- [assistant_studio.py](file:///F:/Projects/fastapi_bookings/app/api/routers/assistant_studio.py): Authenticated Assistant Studio administrative router (`/api/admin/assistant-studio/*`) including inline-editable proposal curation (`edited_user_query`/`edited_response`), real OpenAI embedding persistence, collision-safe status transitions, and editable business variables (`GET/PUT /variables` persisting `TenantOperationalSettings.custom_variables_json` and `Tenant.website`).
- [assistant_studio_curator.py](file:///F:/Projects/fastapi_bookings/app/api/routers/assistant_studio_curator.py): Mounted under `/api/admin/assistant-studio/curator/*`; owns pipeline telemetry, `CuratedMemory` CRUD with real embeddings, epistemic graph, `GET /embeddings/status` + fail-closed `POST /embeddings/backfill`, `POST /learnings/sms-pair-preview` + `/sms-pair-import`, 11-check `POST /integrity/run` + `GET /integrity/issues` + 409-guarded `POST /integrity/issues/{id}/resolve`, proposal power tools (`PATCH /proposals/{id}`, `POST /proposals/{id}/redraft`, `/redraft-pending`, `/approve-pending`, `/approve-selected`), and tenant-scoped `KnowledgeFile` CRUD/search/purge (strict filename regex + 2 MiB cap, invalidating Redis retrieval cache via `knowledge_gateway.invalidate(tenant.id, provider_id)` on create/update/delete/purge).
- [bookings.py](file:///F:/Projects/fastapi_bookings/app/api/routers/bookings.py): Primary admin booking management, scheduling, and status transitions (`create_booking`, `update_booking`, `update_booking_admin_status` with `allow_admin_reopen=True`, `confirm_booking`, `start_booking`, `cancel_booking`, `complete_booking`, `noshow_booking`, `reschedule_booking`), delegating all core booking mutations to `BookingCommandService` (atomic `Provider -> Resource -> Booking` locking, `expected_version` optimistic concurrency, `PD-01` admin reopen, `PD-03` slot/resource release including `NO_SHOW` slot release and `AppointmentWorkflowCase`/`SmsArrivalSession` reconciliation) while preserving RBAC, `provider` role scoping, caller-owned `db.commit()`, `enqueue_booking_confirmation_sms`, `arrival_event_broker` SSE broadcasts, and `BackgroundTasks` outbound Google Calendar sync.
- [booking_operations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/booking_operations.py): Admin REST API (`/api/admin/booking-operations/*`, `require_role(["owner", "admin", "manager"])`) for versioned booking operations policy (`GET/PUT /policy`), tenant-scoped disruption case inspection (`GET /disruptions`, `GET /disruptions/{case_id}`), strictly read-only simulation (`POST /disruptions/preview`), operator case actions (`POST /disruptions/{case_id}/actions`: `approve`, `reject`, `replan`, `pause`, `resume`, `escalate`, `close`), Phase 5 client negotiation & commitment ledger routes (`GET /disruptions/{case_id}/commitments`, `POST /disruptions/{case_id}/negotiate`, `POST /disruptions/{case_id}/commitments/{commitment_id}/respond` returning `409 Conflict` with persisted supersession on stale offers), and Phase 6 lifecycle corrections & durable scheduled actions (`POST /bookings/{booking_id}/lifecycle-corrections`, `GET /scheduled-actions`, `POST /scheduled-actions`, `DELETE /scheduled-actions/{action_id}`).
- [google_calendar.py](file:///F:/Projects/fastapi_bookings/app/api/routers/google_calendar.py): Per-tenant Google Calendar OAuth 2-way sync endpoints (`/api/admin/integrations/google-calendar/{status,connect,calendars,settings,sync-now,disconnect,busy-blocks}` and signed-state OAuth callback `/api/integrations/google-calendar/callback`) with HTTP `503` fail-closed guards when OAuth credentials are unset, allowlisted `return_origin` open-redirect rejection, and tenant-scoped zero-PII busy-block retrieval.
- [appointment_workflows.py](file:///F:/Projects/fastapi_bookings/app/api/routers/appointment_workflows.py): Tenant- and provider-scoped Late-Client Appointment Monitor routes (`/api/admin/appointment-workflows/*`: list, static routes `GET /assistant/thread`, `POST /assistant/message` respecting `user_assistant_ai_enabled` with `assistant_message=None, ai_enabled=False` when disabled and fail-closed 503 on AI error, `POST /alerts/ack`, async `POST /run-check`, detail `/{case_id}`, 1-tap `POST /{case_id}/actions/{action}`, `eta`, `nudge`, atomic `reschedule` preserving `CONFIRMED`, `resolve`, `pause`).
- [availability.py](file:///F:/Projects/fastapi_bookings/app/api/routers/availability.py): Real-time availability calculation accepting `date` as `YYYY-MM-DD` or ISO datetime in `Tenant.timezone`, supporting in-call and out-call 5-segment operational windows with `resolve_effective_buffers` parity.
- [admin_schedule.py](file:///F:/Projects/fastapi_bookings/app/api/routers/admin_schedule.py): Admin provider workdays, special days, blocked times, and schedule management routes.
- [admin_dashboard.py](file:///F:/Projects/fastapi_bookings/app/api/routers/admin_dashboard.py): Admin dashboard aggregate bootstrap endpoint.
- [calendar_notes.py](file:///F:/Projects/fastapi_bookings/app/api/routers/calendar_notes.py): Tenant- and provider-scoped admin calendar annotation routes.
- [series.py](file:///F:/Projects/fastapi_bookings/app/api/routers/series.py): Recurring booking series creation, inspection, and management routes.
- [waitlist.py](file:///F:/Projects/fastapi_bookings/app/api/routers/waitlist.py): Appointment waitlist registration and promotion routes.
- [itinerary.py](file:///F:/Projects/fastapi_bookings/app/api/routers/itinerary.py): Admin and operational routes for provider itinerary recalculation and conflict sentinel checks.
- [travel.py](file:///F:/Projects/fastapi_bookings/app/api/routers/travel.py): Public and out-call travel calculations (address standardization, suburb typeahead, centroid fee estimates, exact address quotes, operational transit segments).
- [calcom.py](file:///F:/Projects/fastapi_bookings/app/api/routers/calcom.py): Cal.com headless scheduling federation and synchronization routes.
- [search.py](file:///F:/Projects/fastapi_bookings/app/api/routers/search.py): Multi-criteria availability and catalog search routes.

#### Catalog, Entities, Relationships, Media & Commercial Checkout
- [services.py](file:///F:/Projects/fastapi_bookings/app/api/routers/services.py): Service catalog CRUD routes.
- [service_relations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/service_relations.py): Service-to-provider, category, add-on, and product relationship management routes.
- [providers.py](file:///F:/Projects/fastapi_bookings/app/api/routers/providers.py): Provider/staff CRUD, bios, service-mode configuration, and `sync_workdays_from_schedule` persisting edited `start_time`/`end_time` bounds from `active_slots` or explicit working hours into `ProviderWorkDay`.
- [locations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/locations.py): Physical business location CRUD routes (`/locations`, `/locations/{id}`).
- [location_relations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/location_relations.py): Location-to-provider, service, category, and product relationship sync routes.
- [categories.py](file:///F:/Projects/fastapi_bookings/app/api/routers/categories.py): Service category CRUD routes.
- [addons.py](file:///F:/Projects/fastapi_bookings/app/api/routers/addons.py): Service add-on CRUD routes.
- [products.py](file:///F:/Projects/fastapi_bookings/app/api/routers/products.py): Retail and booking-attached product CRUD routes.
- [packages.py](file:///F:/Projects/fastapi_bookings/app/api/routers/packages.py): Multi-step service package and package step CRUD routes.
- [resources.py](file:///F:/Projects/fastapi_bookings/app/api/routers/resources.py): Physical resource and service resource requirement CRUD routes.
- [relationship_management.py](file:///F:/Projects/fastapi_bookings/app/api/routers/relationship_management.py): Tenant-safe generic relationship, inline-create, and aggregate editor APIs.
- [clients.py](file:///F:/Projects/fastapi_bookings/app/api/routers/clients.py): Admin client directory CRUD routes.
- [additional_fields.py](file:///F:/Projects/fastapi_bookings/app/api/routers/additional_fields.py): Intake additional field definitions and response routes.
- [booking_forms.py](file:///F:/Projects/fastapi_bookings/app/api/routers/booking_forms.py): Admin and narrow public-widget APIs for configurable booking forms, including `editorial_steps` layout and `crimson_noir` theme support in `/api/admin/booking-forms/configuration-catalogue` and `runtime_manifest()`.
- [forms.py](file:///F:/Projects/fastapi_bookings/app/api/routers/forms.py): Legacy intake form schema and submission routes.
- [business_profile.py](file:///F:/Projects/fastapi_bookings/app/api/routers/business_profile.py): Tenant business profile configuration and geocoding routes.
- [media.py](file:///F:/Projects/fastapi_bookings/app/api/routers/media.py): Durable tenant media upload, eligibility toggling, soft deletion, admin streaming, and public website-eligible delivery.
- [website.py](file:///F:/Projects/fastapi_bookings/app/api/routers/website.py): Single-page website builder configuration, draft preview, publication, and fail-closed public website chat routes with inlined `_resolve_public_website_static_faq` (propagating retrieval/DB errors directly to HTTP `503` + `needs-review` without silent fallback).
- [translations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/translations.py): Dynamic wording and localization router (`GET /api/public/translations`, `GET/PUT /api/admin/translations`).
- [ui_config.py](file:///F:/Projects/fastapi_bookings/app/api/routers/ui_config.py): Tenant UI configuration and embed customization endpoints.
- [checkout.py](file:///F:/Projects/fastapi_bookings/app/api/routers/checkout.py): Commercial checkout totals, invoicing, tax rates, promo codes, tips, processor config routes, and `checkout_commit` (validating Stripe session outside DB locks and delegating atomic `Booking` + `BookingSlotAllocation` + `Resource` + `OutboxEvent` creation to `BookingCommandService.create_booking` in the same transaction as `Invoice` and `InvoiceLine`).
- [payments.py](file:///F:/Projects/fastapi_bookings/app/api/routers/payments.py): Payment route boundary (disabled/gated in non-Stripe configurations).
- [stripe_webhooks.py](file:///F:/Projects/fastapi_bookings/app/api/routers/stripe_webhooks.py): Inbound Stripe payment webhook handler with signature verification.
- [webhooks.py](file:///F:/Projects/fastapi_bookings/app/api/routers/webhooks.py): Tenant outbound webhook registration and delivery CRUD routes.
- [notifications.py](file:///F:/Projects/fastapi_bookings/app/api/routers/notifications.py): Notification templates, reminder rules (including idempotent `POST /api/admin/reminder-rules/seed-defaults` populating default booking confirmation and 1-hour reminder rules with `min_lead_time_minutes`), preferences, and logs routes.
- [devices.py](file:///F:/Projects/fastapi_bookings/app/api/routers/devices.py): Tenant-scoped push notification device token registration routes.
- [management_reviews.py](file:///F:/Projects/fastapi_bookings/app/api/routers/management_reviews.py): Management review request creation and resolution routes.

#### Public Booking Widget, Discovery & Client Portal
- [public_bootstrap.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_bootstrap.py): Public tenant bootstrap endpoint (`GET /api/public/bootstrap`) returning tenant metadata (including `logo_url`, `timezone`, and `enabled_modules`), active services, providers, locations, and tenant-scoped active visible `addons` with linked `service_ids` and `extra_duration_minutes`.
- [public_arrival.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_arrival.py): Public Arrival v2 capability-authenticated router (`/api/public/arrival/*`, `X-Arrival-Token` header or `SecretStr` body only, explicit per-route `60/minute` and `120/minute` SlowAPI limits) with row-locked (`lock_for_update=True`) check-in (`POST /arrive` invalidating pending `ClientCommitment` pushback offers on arrival), window & chat/call gating, 30–45s debounced Waiting Concierge, header-auth SSE (`/events`), DB-allowlisted arrival media (`/media/{filename}` with `Cache-Control: no-store` & `X-Content-Type-Options: nosniff`), zero-login `/slots` (`exclude_booking_id` + tenant-timezone date), `/reschedule` (1-reschedule limit, `actor_user_id=None`, tenant-timezone formatted confirmation SMS via `build_booking_time_tokens`), `/cancel` (provider lock, allocation/resource release, itinerary recalc, outbox), and stateful WebRTC `/call/*` + `/call/signal` endpoints.
- [short_links.py](file:///F:/Projects/fastapi_bookings/app/api/routers/short_links.py): Native Postgres short links (`POST /api/admin/short-links`, `DELETE /api/admin/short-links/{id}`, public `GET /s/{code}`, Fernet-encrypted arrival `GET /a/{code}` -> `/arrive#<token>`, and call wake-up `GET /c/{code}` -> `/call#<token>` returning `302 Found` with anti-open-redirect/anti-SSRF validation and `Cache-Control: no-store` / `Referrer-Policy: no-referrer`), delegating arrival link creation to `app/services/sms/short_link_service.py`.
- [mobile_app.py](file:///F:/Projects/fastapi_bookings/app/api/routers/mobile_app.py): Zero-APK-rebuild Android user app endpoints (`/api/mobile/*` and thin aliases `/api/auth/login`, `/api/auth/logout`, `/api/user/app-config` with configurable Android OTA metadata from `ANDROID_APP_*` env vars, live `voiceGuardActive`/`voiceGuardUntil`, and Batch D1 quiet-rule/avatar/user-AI fields, `/api/user/events` with Redis-backed monotonic integer SSE `id:`, live presence registration/unregistration, short-lived per-alert DB session evaluation of `evaluate_audio_quiet_rules` with `booking_end_warning`/`manual_user_alarm` hard bypass, initial `snapshot`, and immediate individual replay of active unacked arrivals/end-warnings/calls, `/api/user/voice-trigger-settings`, `/api/mobile/arrivals/{id}/acknowledge`, `/api/mobile/arrivals/{id}/ack-end-warning`) with HttpOnly `assistant_ui_admin_session` cookie + Bearer auth, strict tenant isolation, and phone-redacted `DeclarativeAlertEnvelope.kt` wire format (including `sms_delivery_failed`/`sms_delivery_stalled`, `manual_user_alarm`/`manual_user_alarm_silenced`, and `config_updated` Batch D1 pass-through).
- [operational_settings.py](file:///F:/Projects/fastapi_bookings/app/api/routers/operational_settings.py): Authenticated, tenant-scoped admin endpoints (`/api/admin/operational-settings/*`) for Arrivals v2 settings, `global_ai_enabled` & `training_mode_enabled` toggles (`PUT ""` and `PATCH /ai-toggles`), 6 quick-reply slots with validated image upload/delete, parking image upload/delete, write-only TURN credential handling (`has_webrtc_turn_password`), voice-trigger & browser alarm defaults, and centralized blocked-contacts listing & audit-preserving unblock.
- [simulation.py](file:///F:/Projects/fastapi_bookings/app/api/routers/simulation.py): Lifecycle Simulation Harness admin router (`/api/admin/simulation/{state,start,pause,stop,step,config,reset,checkpoints,checkpoints/{id}/rewind}`). Returns `200 {is_sandbox: false, session: null, actors: [], events: []}` on live tenants for `GET /state` and `200 {checkpoints: []}` for `GET /checkpoints` (never exposing `snapshot_json`), enforces `403 Forbidden` on non-sandbox mutations, returns `413` when a checkpoint exceeds the 16 MiB compressed size cap, and returns `409 Conflict` when an atomic tick lease is active.
- [public_bookings.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_bookings.py): Public appointment intake endpoints consumed by the booking widget, keeping phone-verification/policy guards in the router and delegating booking + slot + resource + outbox + itinerary creation to `BookingCommandService.create_booking`, triggering opt-in confirmation SMS when created in `CONFIRMED` status and broadcasting post-commit PII-free `new_booking` + `calendar_refresh` SSE events via `arrival_event_broker`.
- [public_clients.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_clients.py): Public client lookup, registration, and portal auth endpoints (`POST /password-reset/request` and `GET /terms` fail closed with HTTP `501 Not Implemented` until backed by real delivery/storage).
- [public_entities.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_entities.py): Public read-only listing routes for services, providers, locations, categories, add-ons, and packages.
- [public_timeline.py](file:///F:/Projects/fastapi_bookings/app/api/routers/public_timeline.py): Public provider schedule, workday, slot generation, and first-available-day endpoints.
- [client_portal.py](file:///F:/Projects/fastapi_bookings/app/api/routers/client_portal.py): Self-service client appointment views, reschedules, cancellations (delegating `client_reschedule_booking` and `client_cancel_booking` to `BookingCommandService` so `SmsArrivalSession` and `AppointmentWorkflowCase` reconcile atomically), and dispute center routes.
- [discovery.py](file:///F:/Projects/fastapi_bookings/app/api/routers/discovery.py): Multi-tenant Discovery Map API (`/api/discovery/map`, `/api/discovery/services`, admin geocode trigger).
- [umbrella_directory.py](file:///F:/Projects/fastapi_bookings/app/api/routers/umbrella_directory.py): Umbrella Directory and geo-radius map marketplace API router.

#### SMS, Omnichannel Messaging & AI Assistants
- [conversations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/conversations.py): Channel-neutral omnichannel conversations API router.
- [sms_accounts.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_accounts.py): Tenant SMS account/line CRUD, transport validation (`simulator`, `mobilemessage`, `android_gateway`), Fernet-encrypted credential persistence, `webhook_secret` redaction, and partial-update secret preservation.
- [bulk_sms.py](file:///F:/Projects/fastapi_bookings/app/api/routers/bulk_sms.py): Tenant-scoped admin Bulk SMS Campaigns & Per-Account Opt-Outs router mounted at `/api/admin/bulk-sms` (`GET/POST /campaigns`, `GET /campaigns/{id}`, `POST /campaigns/{id}/{start,pause,cancel,retry-failed}`, `GET /audience-preview`, `GET /messages/export.csv` with CSV formula-injection neutralization, `GET/POST /opt-outs`, `DELETE /opt-outs/{id}`).
- [sms_arrivals.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_arrivals.py): Public body-token arrival capability check-in and tenant-scoped staff arrival operations (structural list & detail with `confirmed_arrived`, live chat + ad-hoc MMS photo upload `POST /{arrival_id}/messages/mms`, header-authenticated SSE `/events`, and anonymized WebRTC signaling `/{arrival_id}/call/signal`).
- [web_push.py](file:///F:/Projects/fastapi_bookings/app/api/routers/web_push.py): Authenticated, tenant- and user-scoped VAPID Web Push subscription router mounted at `/api/admin/push` (`GET /vapid-public-key`, `POST /subscribe`, `DELETE /subscribe`, `POST /test`), failing closed with HTTP `503` when VAPID keys are unset.
- [sms_bootcamp.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_bootcamp.py): SMS Assistant UI Bootcamp simulation runs, tenant-scoped manual composer (`POST /conversations/{conversation_id}/messages` clearing handoff state and resuming only halted runs), and isolated settings router.
- [sms_conversations.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_conversations.py): SMS conversation threads (`GET /api/admin/sms/conversations` and `GET /api/admin/sms/conversations/{id}` plus lifecycle/control endpoints batch-populate `last_message_preview` from the latest non-draft, non-discarded `SmsMessage` via a portable SQLAlchemy window query with whitespace collapse and 140-char truncation, tenant-scoped `client_name` from `Client.name`, and `handoff_reason` via `_load_conversation_handoff_reasons` strictly for `state == "needs-review"` conversations from the latest qualifying `SmsConversationEvent` with a non-empty `meta["reason"]`, including held-draft `ai_reply_generated` events, historical message-body search, `is_opted_out` flag, inline contact rename `PATCH /{id}/contact`, single-message delete `DELETE /{id}/messages/{message_id}`), draft moderation queue (draft approval populates `SmsOutboundJob.tenant_id`, transitions `needs-review` -> `active` when no other pending drafts remain, and stamps `tenant_id` on all `SmsConversationEvent` audit rows), lifecycle controls, explicit takeover/release toggles (manual staff reply preserves `ai_enabled` without forced auto-takeover), `POST /catch-up` (fail-closed `409` if Global AI is off, Training Mode is on, or autopilot AI is inactive), `POST /conversations/{id}/messages/{message_id}/retry` & `POST /jobs/{job_id}/retry` (supports retrying `failed` or `stalled` outbound messages even when the prior outbox job succeeded, bumping `retry_generation`), `DELETE /{id}` soft-delete, `POST /{id}/messages/mms` (<=5MB, JPEG/PNG/WebP magic-byte validation, disk-backed UUID storage), `GET /{id}/messages/{message_id}/media` (`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`), `POST /{id}/answer-info-request` (enqueues real outbound reply alongside curator proposal), and quick tools management (fail-closed on AI/provider errors; no synthetic replies).
- [sms_curator.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_curator.py): Autonomous Knowledge Curator operations, proposal review, and memory management router.
- [sms_settings.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_settings.py): SMS assistant settings, prompt profiles, and knowledge proposal resolution routes.
- [sms_webhooks.py](file:///F:/Projects/fastapi_bookings/app/api/routers/sms_webhooks.py): Inbound & delivery-receipt webhook receiver for tenant-scoped `mobilemessage`, `android_gateway`, and `simulator` accounts (restricts omitted `account_public_id` on `/incoming` to `simulator` only; returns `HTTP 410 GONE` for decommissioned legacy carriers `telstra`, `twilio`, `sinch`, `direct`, `carrier`, `clicksend`, `click_send`).
- [assistant_studio.py](file:///F:/Projects/fastapi_bookings/app/api/routers/assistant_studio.py): Assistant Studio 10-tier policy management, style examples, simulation sandbox, dataset importer, and evaluation suite (fail-closed on LLM/provider failures).
- [assistant_studio_curator.py](file:///F:/Projects/fastapi_bookings/app/api/routers/assistant_studio_curator.py): Assistant Studio curator proposal review and knowledge governance routes.
- [business_assistant.py](file:///F:/Projects/fastapi_bookings/app/api/routers/business_assistant.py): Authenticated internal Business Assistant text chat, realtime voice SDP/xAI discovery (`GET /realtime/xai-token` never returns raw `XAI_API_KEY`), knowledge rules, website proposals, diagnostics, and fail-closed CCC ticket bridge (maps `CCCBridgeError` to HTTP `502 Bad Gateway` without mutating ticket status on upstream failure).
- [voice.py](file:///F:/Projects/fastapi_bookings/app/api/routers/voice.py): Authenticated, tenant-scoped HTTP and WebSocket boundary for direct realtime voice engines (`GET /transport` and `GET /realtime/xai-token` require `get_current_tenant` + `get_current_staff` and never expose `XAI_API_KEY`; `POST /conversations/{id}/session` mints 2-minute HS256 `purpose="xai_ws_relay"` JWTs; `WS /realtime/xai-ws` verifies the relay JWT, active tenant, and active user before dialing xAI, closing with `1008` on failure).
- [ui_agent.py](file:///F:/Projects/fastapi_bookings/app/api/routers/ui_agent.py): UI Agent DOM automation and stream planning router (fail-closed on LLM/planner errors; no deterministic template fallbacks).
- [deps.py](file:///F:/Projects/fastapi_bookings/app/api/deps.py): Shared FastAPI dependency injection module (`get_current_tenant`, `get_current_user` supporting `Authorization`, `X-Token`, and `assistant_ui_admin_session` HttpOnly cookie fallback with identical JWT/tenant/active-user validation, `require_role`, `require_platform_owner`, `get_current_tenant_user`, `get_current_client`).

---

## 3. Setup, Configuration & Dependencies

### Dependencies
- **FastAPI** & **Starlette**: HTTP routing, request parsing, and exception handling.
- **SlowAPI**: Rate limiting middleware for public routes (`default_limits=["10/minute"]`).
- **SQLAlchemy Session**: Injected into every route handler via `Depends(get_db)`.
- **Pydantic Schemas**: Request validation and response serialization models ([app/schemas/](file:///F:/Projects/fastapi_bookings/app/schemas/)).

### Environment Variables
Configured in [app/core/config.py](file:///F:/Projects/fastapi_bookings/app/core/config.py):
- `FRONTEND_ORIGINS`: Allowed CORS origins for widget and admin dashboards.
- `SECRET_KEY`: Used to sign and verify HMAC-SHA256 JWT tokens.
- `PUBLIC_API_KEY`: API key for public booking widget authentication.

---

## 4. Core Workflows & Contracts

### 4.1 Standardized Error Schema
All uncaught exceptions, Starlette HTTP exceptions, and validation errors are intercepted by global handlers in [app/main.py](file:///F:/Projects/fastapi_bookings/app/main.py) to guarantee a consistent JSON response:

```json
{
  "ok": false,
  "error": {
    "code": "NOT_FOUND",
    "message": "Booking not found",
    "details": {},
    "request_id": "9b1deb4d3b7d4bad9bdd2b0d7b3dcb6d"
  }
}
```

Standard error codes:
- `400`: `BAD_REQUEST`
- `401`: `UNAUTHORIZED`
- `403`: `FORBIDDEN`
- `404`: `NOT_FOUND`
- `409`: `CONFLICT` (e.g. double booking collision)
- `422`: `VALIDATION_ERROR` (Pydantic schema validation failure)
- `429`: `TOO_MANY_REQUESTS` (SlowAPI rate limit hit)
- `500`: `INTERNAL_SERVER_ERROR`

### 4.2 Authentication & Role Contracts
Clients pass their JWT access token via the `Authorization: Bearer` header, `X-Token` header, or the `HttpOnly; SameSite=Lax; Secure` `assistant_ui_admin_session` cookie (issued by `POST /api/auth/login` and `POST /api/mobile/auth/login` for the Android WebView session bridge):
- **Public Widget**: Calls `/api/public/bootstrap` using `PUBLIC_API_KEY` to obtain a public tenant-scoped token.
- **Client Portal**: Clients log in via phone/email OTP and receive a client token containing `tenant_id` and client `sub`.
- **Staff / Admin**: Staff log in at `/api/admin/auth` or `/api/auth/login` with username/password, receiving a tenant-scoped JWT (`sub`, `role`, `provider_id`, `tenant_id`). Frontend hydration probes `GET /api/admin/auth/session` (always HTTP `200`, returning `authenticated: false, data: null` when unauthenticated or cross-tenant) to support both `localStorage` tokens and `HttpOnly` cookie sessions without triggering 401 console errors on public routes.

---

## 5. Data Safety, Multi-Tenancy & PII Isolation

1. **Strict Tenant Partitioning**:
   - `get_current_tenant` guarantees that every request is bound to a single verified `Tenant`.
   - Routes filter every read and write with `tenant_id == tenant.id`.
2. **Numeric ID Bounds Checking**:
   - Every integer path parameter is annotated with `DatabaseId` (`ge=1, le=9_223_372_036_854_775_807`), preventing integer truncation and SQL injection bugs.
3. **Correlation Tracking Without PII**:
   - `add_correlation_id_header` injects `X-Request-ID` and `X-Trace-ID` matching the active OpenTelemetry span context.
   - PII (passwords, payment details, phone numbers) is never echoed in correlation headers or error responses.
4. **Website Chat Transcript HMAC Token Protection**:
   - Web chat history endpoints (`GET /api/public/website/chat/{conversation_id}`) enforce tenant-scoped HMAC-SHA256 session token verification (`X-Chat-Session-Token` or `token`) or authorized tenant staff authentication (`X-Token`).
   - Prevents unauthenticated conversation ID enumeration and transcript data leakage.
6. **Public Timeline Workday Scoping**:
   - Provider timeline endpoints (`GET /api/public/timeline/schedule/{provider_id}`) strictly bind company-wide workdays (`provider_id IS NULL`) and special-day overrides to `current_tenant.id`.
7. **Admin GDPR Consent Isolation**:
   - GDPR consent queries (`GET /api/admin/gdpr-consents` and `GET /api/admin/gdpr-consents/{client_id}`) strictly enforce `GdprConsent.tenant_id == current_tenant.id`.
8. **Public Timeline Service and Provider Scoping (IDOR-01)**:
   - Public slot generation (`GET /api/public/timeline/slots` and `/first-available-day`) injects `get_public_tenant` and validates `ServiceModel.tenant_id == current_tenant.id` and `ProviderModel.tenant_id == current_tenant.id`.
9. **Device Push Token Registration Isolation (IDOR-02)**:
   - Device registration (`POST /api/v1/devices/register`) resolves tenant context, populates `tenant_id`, and verifies `user_id`/`client_id` ownership within that tenant.
10. **Notification Template Code Tenant Scoping (IDOR-03)**:
    - Template creation (`POST /api/admin/notification-templates`) scopes code uniqueness queries to `tenant.id`.
11. **Package Step Ownership & Service Scoping (IDOR-04)**:
    - Step mutations (`PUT/DELETE /api/admin/packages/steps/{step_id}`) join `ServicePackage` to verify `tenant_id`, and step creation validates that the attached `service_id` belongs to the tenant.
12. **Service Resource Requirement Isolation (IDOR-05)**:
    - Requirement creation and deletion (`/api/admin/resources/requirements`) joins `Service` to enforce `Service.tenant_id == tenant.id`.
13. **Checkout Package Scoping & Diagnostics Scoping (IDOR-06, IDOR-07)**:
    - Total calculations (`POST /api/public/checkout/total`) verify `ServicePackage.tenant_id == tenant_id`, and admin diagnostics (`GET /api/admin/system/diagnostics`) scopes entity counts to `current_admin.tenant_id`.
14. **Voice Relay Token Isolation, Account Deactivation & Plugin State Scoping**:
    - `voice.py` requires `get_current_tenant` and `get_current_staff` on `GET /transport` and `GET /realtime/xai-token`, omits `XAI_API_KEY` from all HTTP responses (matching `business_assistant.py`'s `GET /realtime/xai-token`), mints short-lived (2-minute) HS256 JWTs scoped with `purpose="xai_ws_relay"`, and verifies the relay JWT, active tenant, and active user on `WS /realtime/xai-ws` (closing with `WS_1008_POLICY_VIOLATION` on any failure).
    - `auth.py` (`POST /api/admin/auth`) rejects deactivated users (`is_active=False`) with `403 Forbidden`, and `deps.py` rejects deactivated users with `401 Unauthorized` across HS256, Logto, and platform-owner paths (excluding inactive platform owners from `LOCAL_AUTH_BYPASS`).
    - `general_systems.py` scopes `GET/POST/PUT /api/admin/plugin-states` by resolved `tenant.id` from `get_current_tenant` rather than `current_user.tenant_id`, ensuring cross-tenant platform owners (`tenant_id=None`) operate safely within the resolved tenant boundary.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Purged Dead Scenario Seeding Route (Work Package 5 Completed)**:
  - The legacy unreachable scenario seeding route (`POST /seed-scenarios`), which was permanently disabled behind an unconditional 409 Conflict exception followed by ~400 lines of dead code, has been completely purged from production `sms_conversations.py`. Production API traffic remains strictly real, tenant-isolated, and free of mock seeding routes.
- **Rate Limiting on Reverse Proxies**: SlowAPI uses `get_remote_address`, which resolves proxy IPs if `Forwarded` / `X-Forwarded-For` is not configured in upstream load balancers.
- **Public Bootstrap Deprecation**: Legacy endpoints allowing token-less public queries are being migrated to strictly enforce tenant subdomains.

---

## 7. Verification & Testing Commands

Execute targeted router tests:
```powershell
# 0. Test Phase 1 security hardening & tenant isolation remediations
pytest tests/test_security_isolation_remediation.py -v

# 1. Test authentication contracts and token verification
pytest tests/test_auth_contract.py -v

# 2. Test public intake and booking form contracts
pytest tests/test_booking_form_contracts.py tests/test_configurable_booking_forms.py -v

# 3. Test client portal routes
pytest tests/test_client_portal.py -v

# 4. Test role hierarchy enforcement
pytest tests/test_role_hierarchy.py -v

# 5. Test numeric bounds on path parameters
pytest tests/test_numeric_id_bounds.py -v

# 6. Test system health & diagnostics
pytest tests/test_system_health.py tests/test_wp5_fail_closed.py -v

# 7. Test Assistant Studio policy persistence, scoping lockdown & importer dry-run safety
pytest tests/test_assistant_studio_policy_and_scoping.py tests/test_assistant_studio_api.py tests/test_curator_import_safety.py -v

# 8. Test SaaS Control Plane & Operational Hardening (WP0-WP5)
pytest tests/test_wp0_security_contract.py tests/test_wp1_logto_identity_contract.py tests/test_wp2_flexprice_billing_contract.py tests/test_wp3_entitlements_contract.py tests/test_wp4_ux_api_contract.py tests/test_wp5_operational_hardening.py -v

# 10. Test Voice Relay Auth, Deactivated Account Gates & Production Secret Guards
pytest tests/test_voice_transport_toggle.py tests/test_auth_deactivated_and_config.py -v

# 11. Test Fail-Closed Diagnostics, Public Clients, CCC Bridge & Billing Portal Contracts (WP5-B)
pytest tests/test_wp5_fail_closed.py tests/test_ccc_bridge.py tests/test_audit_fixes.py tests/test_wp4_ux_api_contract.py -v

# 12. Test Tenant-Scoped Direct SMS/MMS Transports & Webhook Hardening
pytest tests/test_sms_direct_transports.py tests/test_sms_webhooks.py -v

# 13. Test Phase 3D Bulk SMS Campaigns & Per-Account STOP Opt-Out
pytest tests/test_bulk_sms_campaigns.py -v

# 14. Test Port 2A Operational Settings & Android DeclarativeAlertEnvelope Wire Contract
pytest tests/test_mobile_app.py tests/test_operational_settings.py -v

# 15. Test Batch B1 Availability, Calendar, PUT Reallocation & Public Reschedule Contracts
pytest tests/test_batch_b1_availability_calendar_p0.py tests/test_audit_fixes.py tests/test_public_arrival_v2.py -v

# 16. Test Batch B2 Android Monotonic Redis SSE IDs, Active Replay & Booking SSE Broadcasts
pytest tests/test_batch_b2_android_sse_p0.py tests/test_mobile_app.py -v

# 17. Test Batch C Backend P0s (BootCamp composer, variable registry, KnowledgeFile retrieval, website FAQ)
pytest tests/test_batch_c_p0.py tests/test_assistant_tools_and_prompts.py tests/test_website_module.py -v

# 18. Test SMS Conversation Preview & Client Name Batch Serialization
pytest tests/test_sms_conversation_preview.py -v
```

---

## 8. System Health & Readiness

### 8.1 Admin System Health Endpoint (`GET /api/admin/system/health`)

**Route:** `GET /api/admin/system/health`  
**Auth:** Requires authenticated admin (`get_current_admin` + `get_current_tenant`)  
**Location:** [`app/api/routers/system.py`](file:///F:/Projects/fastapi_bookings/app/api/routers/system.py)  
**Schema:** `SystemHealthResponse` in [`app/schemas/general_systems.py`](file:///F:/Projects/fastapi_bookings/app/schemas/general_systems.py)

Performs **live connectivity probes** against every service dependency and returns measured round-trip latency. Always returns **HTTP 200** — callers must inspect `api_status` and per-service `status` fields.

| Service | Probe | Latency |
|---|---|---|
| **PostgreSQL / SQLite** | `SELECT 1` via injected DB session | Yes |
| **Redis** | `PING` via `get_redis_client()` sync pool | Yes |
| **Background Workers** | `null` / `source=none` — no Celery/ARQ configured | None |

If any probe fails: service is marked `"down"`, `api_status` becomes `"degraded"`. Each check is individually `try/except`-wrapped — the endpoint never crashes.

**Frontend:** [`frontend/src/pages/admin/system.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/system.tsx) renders per-service latency badges. On fetch error an alert banner is shown — no fake fallback data (Rule 3 compliant).

**Test coverage:** [`tests/test_system_health.py`](file:///F:/Projects/fastapi_bookings/tests/test_system_health.py)

### 8.2 Granular System Health & Readiness Verification (Section 24)

The router layer provides unauthenticated public readiness checks (`/health/granular`, `/readiness`) and admin-scoped diagnostics (`/diagnostics/readiness`, `/api/admin/diagnostics/readiness`):
- **PostgreSQL Database Connectivity**: Verified via lightweight `SELECT 1` ping.
- **Redis Cache Subsystem**: Checked via real sync ping against connection pool.
- **Background Queue Lag**: Quantifies pending `learning_events` awaiting curation.
- **Telemetry & Worker Status**: Evaluates tracing initialization and curator worker responsiveness.
- **Response Format**: Status 200 with `status: "ready"` if all critical subsystems are online; Status 503 with degraded component details if any core dependency fails.

### 8.3 Platform SaaS Deep Readiness Probe (WP5: `GET /api/platform/health/readiness` & `/health/ready`)

**Routes:** `GET /api/platform/health/readiness` and `GET /health/ready`  
**Location:** [`app/api/routers/platform_health.py`](file:///F:/Projects/fastapi_bookings/app/api/routers/platform_health.py)  
**Schema:** `PlatformReadinessResponse` in [`app/schemas/platform_health.py`](file:///F:/Projects/fastapi_bookings/app/schemas/platform_health.py)

Designed specifically for Kubernetes pod readiness probes and AWS/GCP Application Load Balancer health checks:
- **Comprehensive Dependency Checks**: Assesses PostgreSQL (`SELECT 1`), Redis (`PING`), Logto Identity (`/.well-known/openid-configuration`), and Flexprice Billing (`/health`).
- **Fail-Closed Semantics**: If database connectivity fails, immediately returns **HTTP 503 Service Unavailable** with `"status": "down"`, pulling the instance out of traffic rotation.
- **Zero-Credential Guarantee**: Never leaks connection strings, passwords, auth headers, API keys, or tenant PII in response payloads.
- **Test coverage:** [`tests/test_wp5_operational_hardening.py`](file:///F:/Projects/fastapi_bookings/tests/test_wp5_operational_hardening.py)

---

## 9. Platform Ownership, Tenant Lifecycle & Control-Plane Security Boundary (WP0)

### 10.1 Control-Plane vs Data-Plane Architecture
- **Control-Plane Endpoints**:
  - Gated by `require_platform_owner` (backed by `get_current_platform_owner`).
  - Strict enforcement: caller must have `is_platform_owner=True`, `is_superuser=True`, or `role='platform_owner'`. Tenant-level owners (`role='owner'`) receive `403 Forbidden`.
  - Do not require an `X-Tenant` header or resolved tenant subdomain.
  - Endpoints:
    - `POST /api/tenants`: Create tenant, auto-generate single-use cryptographic invitation for initial owner, log audit event.
    - `POST /api/tenants/{tenant_id}/suspend`: Suspend tenant with mandatory `reason`.
    - `POST /api/tenants/{tenant_id}/reactivate`: Reactivate suspended tenant.
    - `PUT /api/tenants/{tenant_id}/tier`: Mutate subscription tier (`starter`, `growth`, `unlimited`).
    - `GET /api/admin/support-tickets/*`: Review cross-tenant support tickets and launch Codex threads.
- **Data-Plane Isolation & Suspension Containment**:
  - All data-plane endpoints rely on `get_current_tenant`.
  - When `tenant.status == 'suspended'`, `get_current_tenant` immediately aborts with `HTTP 403 Forbidden` (`{"detail": "Tenant is suspended: <reason>"}`).
  - Normal tenant users cannot authenticate or execute any requests against a suspended tenant.
- **Invitation-Based Onboarding**:
  - Auto-provisioning via Google OAuth is eliminated. Uninvited Google OAuth logins receive `403 Forbidden`.
  - Invitations are issued via `POST /api/tenants/{tenant_id}/invitations` or auto-issued during `POST /api/tenants`.
  - Accepted via `POST /api/auth/invitations/accept` with `{"token": "...", "login": "...", "password": "..."}`, creating the user, marking invitation `accepted`, and issuing authentication tokens.
- **Cross-Tenant IDOR Guard**:
  - `GET /api/tenants/{tenant_id}` verifies that `current_user` is either a verified platform owner or a user belonging to `tenant_id`. Unrelated tenant users receive `403 Forbidden`.





## Client identity and booking safety (remediation)

Public widget and full-page booking submissions bind the booking to the tenant-scoped authenticated client; an arbitrary client ID or supplied phone number is not proof of ownership. Portal client tokens and scoped public client tokens are accepted by `get_verified_client`; conflicting credentials are rejected. Existing public registration does not prove phone ownership, so verified onboarding and end-to-end frontend integration remain release blockers. Guest booking without a client token is not supported by these routes. Public client identification requires same-tenant staff authentication, accepts phone/email in the request body, returns only the ID and creation flag, and rejects multiple exact matches. Device registration requires an authenticated same-tenant owner and prevents token reassignment.

Portal rescheduling checks availability and updates slot/resource allocations and booking events in one transaction. Cancellation releases allocations and emits the cancellation event. Both publish a calendar refresh and schedule optional Google synchronization; this background synchronization is not a durable delivery guarantee.

Bulk SMS audience previews and message exports do not expose legacy shared client names; only booking records carry appointment names.

Unlinked client disputes display the client ID rather than the historical shared client name; disputes tied to a booking use that booking’s recorded name.


Website chat starts a fresh anonymous conversation without linking unverified contact details to a client. Continuations and history require the tenant/conversation-bound X-Chat-Session-Token header. Previous website chat tokens are invalidated; existing client records are not modified.

The staff-only website-contact endpoint is tenant scoped and returns visitor-supplied contact as unverified metadata, never as client identity.

### Verified mobile booking and portal sign-in

Public bookings now require `X-Booking-Verification`, obtained from `/api/public/phone-verification/challenge` and `/verify` after selecting a service and provider. The credential is scoped to the tenant, client, provider, service and current normalized phone; ordinary client tokens are not phone ownership evidence. The widget booking endpoint accepts the same credential and rejects provider or service changes. The challenge is one-use and its code is not returned in the response.

Portal sign-in uses `/api/portal/auth/providers`, `/send-otp` and `/verify-otp`; callers must submit the selected provider and challenge ID. Legacy portal credentials and the previous fixed/demo OTPs are invalid. Portal access tokens are tied to the current phone and cease working if it changes. A provider with no unique active supported SMS account cannot send a code. Email-only portal sign-in is not available. The recipient sees their own profile, while historic client names are not presented as booking names.

The former password-only public-client registration and login return 410 because they could preclaim a phone without proof. Existing credentials and records are retained; clients use mobile portal sign-in. Anonymous public contact creation is disabled. The public self-profile accepts only a phone-verified portal token, excludes staff-only fields and does not allow phone edits until a separate verified-change workflow exists. External clients relying on the retired contracts require migration.

Phone verification fails closed if Redis or the PostgreSQL identity constraint is unavailable. The mobile uniqueness migration rejects active equivalent Australian numbers within a tenant; existing duplicates stop the migration for staff review and are never merged. Non-Australian numbers are unaffected by the index but cannot use this SMS verification flow. Full production migration-chain validation and real provider delivery remain required.


## Google outbound staged delivery

Google Calendar status includes outbound paused/enabled/unavailable state and tenant-scoped pending/error counts. Booking delivery stays paused by default.

SMS draft approvals and manual retries reserve quota before queueing. A message with an unconfirmed carrier outcome cannot be explicitly retried through the ordinary retry routes. The generic usage intake does not accept SMS meters or reserved SMS event identifiers. Platform-owner billing diagnostics expose tenant-scoped counts for reservation, carrier review, billing receipt and legacy reconciliation.

Public-arrival reschedule queues its SMS confirmation within the reschedule transaction; the route owns the final commit or rollback.

Mobile Message account credentials may include `mobilemessage_signing_secret`; account responses expose only a credential-present boolean and never the signing value. A blank update preserves the existing secret.


## Google outbound-only behavior

The app never pulls Google events for availability. Google may mirror app booking create, update and cancellation when the staged outbound worker is enabled. The existing inbound worker flag is ignored. Legacy busy-block reads return an empty list; the former import action returns HTTP 410. No existing rows are deleted by this change.
