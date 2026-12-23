# Data Models & Persistence Architecture (`app/models/`)

> **Google Calendar is outbound-only.** The application calendar, native working hours and manual blocks determine availability. Historical Google busy rows remain stored but are ignored; explicit user-initiated disconnect retains its existing cleanup behavior. New consent requests use the CalendarList read-only and events scopes; prior grants are not automatically revoked. Older inbound-import descriptions below are historical and do not describe current behavior.

### Platform authority boundary

`User.is_platform_owner` is a persisted, non-null, false-by-default capability
used only for cross-tenant platform operations. It is independent of tenant
`role` and is indexed with `is_active`. Public schemas and tokens do not expose
or mutate it; the offline authority service is its sole supported writer.

## 1. Purpose & Scope

The `app/models/` directory defines the complete SQLAlchemy 2.0 ORM domain schema for **FastAPI Bookings**.

### Primary Domain Entities:
- **Tenancy, Media & Core Identity**: `Tenant` (with `status`, `suspended_at`, `suspension_reason`), `TenantWebsite`, `Media` (tenant durable assets, public website eligibility, private clinical/booking notes), `User` (roles: `owner`, `manager`, `provider`, `platform_owner`; flags: `is_platform_owner`, `is_superuser`), `TenantInvitation` (single-use tokens, status lifecycle), `TenantTranslation`, `ExternalIdentityLink` (Logto sub to User mapping), `ExternalOrganizationLink` (Logto org_id to Tenant mapping), `IdentityOutboxEvent` (asynchronous tenant/org provisioning queue).
- **Platform Billing & Subscription Projections**: `BillingAccount` (tenant to Flexprice customer ID mapping, no payment credentials), `SubscriptionProjection` (out-of-order resilient projection of external subscription state), `EntitlementSnapshot` (active tenant feature limits and quotas), `ProviderEventInbox` (verified SHA-256 digested incoming provider events), `UsageEventOutbox` (idempotent metered consumption queue).
- **Catalog & Facilities**: `Service`, `Provider`, `Location`, `Category`, `AddOn`, `Product`, `Package`, `Resource`, `LocationProvider`, `LocationService`.

- **Operations & Scheduling**: `Booking`, `BookingSlotAllocation`, `AppointmentWorkflowCase`, `AppointmentWorkflowEvent`, `AppointmentAssistantMessage`, `CalendarNote`, `Client`, `ClientDispute`, `WaitlistEntry`, `BlockedTime`, `ReservedTime`, `GoogleCalendarConnection`, `GoogleCalendarEventLink`, `GoogleCalendarBusyBlock`.
- **Messaging & Omnichannel**: `Conversation`, `Message`, `ChannelAccount`, `MessageStyleExample`, `SmsAccount`, `SmsConversation`, `SmsMessage`, `SmsOutboundJob`, `SmsAiJob`, `SmsConversationEvent`, `SmsNote`, `SmsQuickTool`, `SmsOptOut`, `BulkSmsCampaign`, `BulkSmsRecipient`, `ShortLink`, `TenantOperationalSettings`, `AiPhotoAsset`.
- **Commercial & Financial**: `Invoice`, `InvoiceLine`, `Payment`, `PaymentProcessorConfig`, `TaxRate`, `PromotionCode`, `Tip`.
- **Intelligence, Bootcamp & Epistemic Memory**: `CuratedMemory` (with pgvector embedding), `KnowledgeProposal`, `KnowledgeFile` (tenant/provider UTF-8 text assets, max 2 MiB), `KnowledgeAuditIssue` (11-check integrity audit findings with optimistic `record_revisions_json`), `LearningEvent`, `SmsBootcampSettings`, `SmsBootcampRun`, `SmsBootcampConversation`, `SmsBootcampMessage`, `AuditLog`.
- **Business Assistant**: `BusinessAssistantConversation`, `BusinessAssistantMessage`, `BusinessAssistantToolRun`, `BusinessAssistantMemory`, `BusinessAssistantOnboardingProgress`, `SupportTicketDeduplicationClaim`, `SupportTicketEvent`, `AssistantErrorLog`.
- **Support Tickets**: `SupportTicket`, `SupportTicketMessage`, `SupportTicketAuditEvent` (tenant-scoped support tickets with threaded messages, append-only audit events, triage priority, idempotency, error context, and external codex thread coordination).

---

## 2. Architecture & Key Files

```text
app/models/                   # 56 domain model modules + __init__.py (57 files total)
├── __init__.py               # Re-exports all models and populates Base.metadata
├── additional_field.py       # AdditionalField, AdditionalFieldResponse (intake custom fields)
├── addon.py                  # AddOn, ServiceAddOn (service add-ons and mappings)
├── appointment_workflow.py   # AppointmentWorkflowCase, AppointmentWorkflowEvent, AppointmentAssistantMessage (Port 3 Late-Client Monitor, 45s lease, proposed/offered slots, operator chat & alerts)
├── audit.py                  # AuditLog (immutable tenant/platform audit trail)
├── booking.py                # Booking, ServiceMode (appointment lifecycle, in-call/out-call, idempotency, reschedule_count)
├── booking_form.py           # BookingForm (persisted tenant-scoped configurable booking forms)
├── booking_series.py         # BookingSeries (recurring appointment series)
├── booking_slot_allocation.py# BookingSlotAllocation (discrete 15-minute slot allocation locking table)
├── bulk_sms.py               # SmsOptOut (per-account opt-out), BulkSmsCampaign, BulkSmsRecipient (rate-limited time-windowed bulk SMS)
├── business_assistant.py     # BusinessAssistantConversation, BusinessAssistantMessage, BusinessAssistantToolRun, BusinessAssistantMemory, BusinessAssistantOnboardingProgress, SupportTicket
├── calendar_note.py          # CalendarNote (calendar annotations partitioned by tenant_id and provider_id)
├── category.py               # Category, ServiceCategory (service taxonomy)
├── checkout.py               # Invoice, InvoiceLine, PromotionCode, TaxRate, Tip, PaymentProcessorConfig
├── client.py                 # Client (customer directory, contact details, geo/address)
├── client_dispute.py         # ClientDispute (self-service client disputes and resolutions)
├── conversation.py           # ChannelType, MessageDirection, MessageSource, DeliveryStatus, ChannelAccount, Conversation
├── curated_memory.py         # CuratedMemory (active durable facts with pgvector) and KnowledgeProposal queue
├── knowledge_curator_assets.py # KnowledgeFile (UTF-8 scoped files, 2 MiB cap) & KnowledgeAuditIssue (11-check audit + 409 revision guard)
├── external_identity.py      # ExternalIdentityLink, ExternalOrganizationLink, IdentityOutboxEvent (WP1 Logto)
├── gdpr_consent.py           # GdprConsent compatibility export module
├── general_systems.py        # PluginState, GdprConsent (plugin toggles and GDPR consent logs)
├── google_calendar.py        # GoogleCalendarConnection (domain-separated Fernet tokens, sync_token, sync_locked_until), GoogleCalendarEventLink, GoogleCalendarBusyBlock (UTC, zero PII)
├── invitation.py             # TenantInvitation (single-use cryptographic tokens, roles, status lifecycle)
├── learning_event.py         # LearningEvent (human-in-the-loop learning signals & worker leasing)
├── location.py               # Location, LocationProvider, LocationService, LocationCategory, LocationProduct
├── management_review_request.py # ManagementReviewRequest (staff/owner escalation review queue)
├── media.py                  # Media (durable tenant assets, public website eligibility, private notes)
├── message_style_example.py  # MessageStyleExample (approved few-shot dialogue exemplars)
├── notification.py           # Notification, NotificationTemplate, ReminderRule, NotificationLog (with unique tenant-prefixed dedupe_key), DeviceToken, NotificationPreference
├── onboarding.py             # OnboardingPlan, OnboardingStep, OnboardingAuditLog (voice-first onboarding)
├── operational_settings.py   # TenantOperationalSettings (Arrivals v2, 6 quick replies, WebRTC, voice trigger, browser alarm, 8 Late-Client Appointment Monitor settings, global_ai_enabled, training_mode_enabled, Batch D1 user_assistant_ai_enabled, audio quiet rules, min_booking_notice_minutes, show_message_avatars, daily_agent_note + expiry, custom_variables_json, custom_qa_rules_json, config_version) & AiPhotoAsset (tenant-scoped AI Photo Gallery)
├── outbox.py                 # OutboxEvent, BookingEventType, BookingEvent (generic transactional outbox)
├── package.py                # ServicePackage, PackageStep (multi-step service bundles)
├── payment.py                # Payment (recorded payment transactions)
├── platform_billing.py       # BillingAccount, SubscriptionProjection, EntitlementSnapshot, ProviderEventInbox, UsageEventOutbox, PlatformEntitlementGrant (WP2/WP3)
├── product.py                # Product, ServiceProduct (retail and booking-attached products)
├── provider.py               # Provider (practitioners, bios, in-call/out-call travel config)
├── provider_category.py      # ProviderCategory (tenant-scoped provider/category restrictions)
├── provider_knowledge.py     # ProviderKnowledge (active provider facts with supersession index)
├── resource.py               # Resource, ServiceResourceRequirement, BookingResourceAllocation
├── schedule.py               # ProviderWorkDay, ProviderSpecialDay, BlockedTime, ReservedTime
├── service.py                # Service (treatments, durations, pricing, buffers, in-call/out-call flags)
├── service_provider.py       # ServiceProvider (service-to-provider assignments)
├── short_link.py             # ShortLink (native Postgres general & Fernet-encrypted arrival short URLs)
├── simulation.py             # SimulationSession (virtual clock, atomic tick lease, run_epoch/seed_value, replay_recorded_turns, replay_script_json, auto_checkpoint_interval_sim_minutes, max_checkpoints, last_checkpoint_virtual_at), SimulationActor, SimulationEvent, SimulationCheckpoint (Lifecycle Simulation Harness, migrations `o0e1f2a3b420` & `p1f2a3b4c521`)
├── sms_account.py            # SmsAccount (tenant SMS line credentials, prompt profile, AI mode, debounce/cooldown/AU mobile controls)
├── sms_arrival.py            # SmsArrivalSession, SmsArrivalMessage, SmsArrivalCallSignal, SmsArrivalCallSession (Arrivals v2 lifecycle, timers, voice guard, live chat with media_rel_path, and stateful WebRTC calls)
├── sms_bootcamp.py           # SmsBootcampRun, SmsBootcampConversation, SmsBootcampMessage, SmsBootcampSettings
├── sms_conversation.py       # SmsConversation (SMS thread state, takeover, controls, deleted_at soft-delete)
├── sms_knowledge.py          # SmsKnowledgeEntry, SmsPromptProfile (SMS knowledge base and prompt profiles)
├── sms_message.py            # SmsMessage (individual inbound/outbound/draft SMS records)
├── sms_outbox.py             # SmsOutboundJob, SmsAiJob (job_type, source_message_id, lease_expires_at), SmsConversationEvent, SmsNote
├── sms_quick_tool.py         # SmsQuickTool (5-slot tenant/user quick-response macro configurations)
├── sms_receipt.py            # SmsInboundReceipt, SmsDeliveryReceipt (idempotent carrier/webhook receipts)
├── support_ticket.py         # SupportTicket, SupportTicketMessage, SupportTicketAuditEvent (UUID PKs)
├── tenant.py                 # Tenant, TravelChargeOrigin (multi-tenant account, tiers, suspension status, `is_sandbox` flag)
├── tenant_translation.py     # TenantTranslation (per-tenant dynamic wording and industry preset overrides)
├── tenant_website.py         # TenantWebsite (single-page website builder config and template versions)
├── user.py                   # User (auth, hashed passwords, roles, is_platform_owner, is_superuser)
├── waitlist.py               # WaitlistStatus, WaitlistEntry (appointment waitlist queue)
├── web_push.py               # WebPushSubscription (authenticated tenant/user-scoped VAPID Web Push endpoints)
└── webhook.py                # WebhookRegistration, WebhookDelivery (tenant outbound webhook subscriptions)
```

### Key Models & Vector Attributes:
- [`CuratedMemory`](file:///f:/Projects/fastapi_bookings/app/models/curated_memory.py#L36):
  * `embedding = Column(Vector(1536), nullable=True)`: 1536-dimensional embedding using `pgvector.sqlalchemy.Vector`.
  * Status constraint: `ck_curated_memories_status` (`active`, `quarantined`, `superseded`).
  * Kind constraint: `ck_curated_memories_kind` (`durable_fact`, `response_guidance`, `style_example`).
  * Index: `ix_curated_memory_retrieval_scope` on `(tenant_id, provider_id, status, effective_from, effective_until)`.
  * HNSW Cosine Index: `ix_curated_memories_embedding_hnsw` on `embedding` using `hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)` (migration `j1k2m3n4p5q6`).
- [`BookingSlotAllocation`](file:///f:/Projects/fastapi_bookings/app/models/booking_slot_allocation.py#L17):
  * `UniqueConstraint("provider_id", "slot_time", name="uq_provider_slot_allocation")`: Discrete 15-minute slot allocation locking table.
- [`SmsBootcampMessage`](file:///f:/Projects/fastapi_bookings/app/models/sms_bootcamp.py#L77):
  * `status = Column(String(32), nullable=False, default="pending", server_default="pending")`: Real database column backed by linear migration `k2m3n4p5q6r7`, superseding previous property hack.
- [`SupportTicket`](file:///f:/Projects/fastapi_bookings/app/models/support_ticket.py#L32):
  * Primary keys: 36-character standard UUID (`id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))`).
  * Tenancy & Creator Scoping: Partitioned by `tenant_id` (`ForeignKey('tenants.id', ondelete='CASCADE')`) and `created_by_user_id` (`ForeignKey('users.id', ondelete='CASCADE')`).
  * Idempotency & Triage: Unique constraint on `('tenant_id', 'idempotency_key')`, triage priority (`normal`, `high`, `urgent`), and compound index on `('tenant_id', 'status')`.
  * External CCC Thread Reference: `codex_thread_id` (String(64)) reference to external Codex thread without hard cross-database foreign key.
  * Child Tables: `support_ticket_messages` (with sender type and tenant/internal visibility) and `support_ticket_audit_events` (immutable lifecycle audit logging), both featuring cascading deletion from `support_tickets`.

---

## 3. Setup, Configuration & Dependencies

- **SQLAlchemy 2.0**: Declarative ORM base defined in [`app/db/database.py`](file:///f:/Projects/fastapi_bookings/app/db/database.py#L45).
- **pgvector**: `from pgvector.sqlalchemy import Vector` provides vector column type binding for PostgreSQL.
- **Alembic Migrations**: Linear migration chain in `alembic/versions/` terminating at single head `g3d4e5f6a703` (`g3d4e5f6a703_add_google_calendar_sync_tables.py`, chained off `f2c3d4e5a602`).
- **Metadata Discovery**: Importing `app.models` in [`app/models/__init__.py`](file:///f:/Projects/fastapi_bookings/app/models/__init__.py#L1) guarantees that all models register onto `Base.metadata`.

---

## 4. Core Workflows & Contracts

### 4.1 Tenancy & Relationship Topology
- Every model referencing a tenant has an explicit `tenant_id` foreign key:
  ```python
  tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
  ```
- Cross-tenant relationships between locations, providers, and services are rejected by application-level validation and composite constraints.

### 4.2 In-Call / Out-Call Domain Schema
- **Tenant**: `allow_in_call` (bool), `allow_out_call` (bool), `travel_charge_origin` (`ALWAYS_FROM_BASE` | `ACTUAL_ORIGIN`).
- **Provider**: `allow_in_call`, `allow_out_call`, `in_call_address`, `out_call_radius_km`, `base_outcall_surcharge`, `per_km_fee`, `travel_fee_mode`, `fixed_travel_fee`, `travel_distance_tiers`, `turnaround_buffer_mins`.
- **Service**: `allow_in_call`, `allow_out_call`, `outcall_price`, `outcall_buffer_before`, `outcall_buffer_after`.
- **Booking**: `service_mode` (`in_call` | `out_call`), travel snapshot fields (`client_suburb`, `client_postcode`, `service_address`, `chargeable_travel_distance_km`, `chargeable_travel_fee`).

---

## 5. Data Safety & Isolation

1. **Mandatory Multi-Tenant Partitioning**: All queries, mutations, jobs, proposals, and events must explicitly filter on `tenant_id`.
2. **Pessimistic & Atomic Double-Booking Prevention**: Discrete 15-minute slot allocations (`booking_slot_allocations`) enforce atomic unique constraints per provider and timestamp.
3. **Tenant-Scoped Booking Idempotency**: `bookings` enforces `UniqueConstraint('tenant_id', 'idempotency_key', name='uq_tenant_booking_idempotency')`.
4. **GDPR Consent Partitioning**: `gdpr_consents` is explicitly partitioned by `tenant_id` (`ForeignKey('tenants.id', ondelete='CASCADE')`).
5. **Bootcamp Settings Scoping**: `sms_bootcamp_settings` enforces `UniqueConstraint('tenant_id', 'provider_id', name='uq_sms_bootcamp_settings_tenant_provider')`.
6. **Bootcamp Message Status Invariant**: `sms_bootcamp_messages.status` enforces `nullable=False`, `default="pending"`, and `server_default="pending"`, ensuring structural integrity across simulations and migrations.
7. **Cryptographic Token Cipher Isolation (IDOR-08)**: `SmsAccount` derives Fernet cryptographic ciphers strictly from `settings.SECRET_KEY` (never from `PUBLIC_API_KEY`), ensuring sensitive carrier credentials cannot be decrypted using public widget credentials.
8. **Support Ticket Idempotency & Creator Scoping**: `support_tickets` enforces `UniqueConstraint('tenant_id', 'idempotency_key', name='uq_support_tickets_tenant_idempotency')` and indexes `('tenant_id', 'status')`. All ticket audit records and messages are cascade-deleted when the parent ticket is purged.
9. **Media Asset Partitioning & Context Isolation**: `media_items` strictly partitions by `tenant_id` (`ForeignKey('tenants.id', ondelete='CASCADE')`). Physical storage paths are scoped to `tenant_{tenant_id}`. Ingestion into Business Assistant context (`MediaService.get_assistant_media_context`) strictly filters on `is_public_website_eligible=True` and completely strips the confidential `notes` field to prevent sensitive clinical or staff notes from leaking into AI or public surfaces.
10. **Platform Ownership, Tenant Suspension & Cryptographic Invitations (WP0)**: `users.is_platform_owner` and `users.is_superuser` decouple global control-plane rights from tenant `role='owner'`. `users.tenant_id` is nullable for cross-tenant operators. `tenants.status` (`active` | `suspended`), `tenants.suspended_at`, and `tenants.suspension_reason` enforce absolute data-plane suspension containment. Single-use `tenant_invitations` enforce token uniqueness, expiration (7-day lifecycle), and explicit email-matching onboarding.

---

## 6. Known Issues, Edge Cases & Outstanding Work

1. **Domain Model Schema Reconciliation (Work Package 5 Completed)**:
   - Previously unmigrated models (`TenantWebsite` in `tenant_websites`, `ClientDispute` in `client_disputes`, `SmsQuickTool` in `sms_quick_tools`, and `GdprConsent` in `gdpr_consents`) are now fully reconciled into the linear Alembic ledger via migration `m3n4p5q6r7s8_reconcile_missing_domain_tables.py`.
   - The migration uses idempotent `inspect(op.get_bind()).get_table_names()` guards ensuring clean execution on fresh databases as well as databases bootstrapped with `create_all()`.
   - `SmsBootcampMessage.status` is migrated via linear Alembic migration `k2m3n4p5q6r7`.
2. **Support Ticket Persistence Infrastructure**:
   - Migration `10251fbf7103_create_support_ticket_tables.py` establishes real database tables for `support_tickets`, `support_ticket_messages`, and `support_ticket_audit_events`.
   - 36-char UUID primary keys are generated client-side by default with PostgreSQL string persistence.
3. **pgvector HNSW Vector Indexing**:
   - `CuratedMemory.embedding` is defined as `Column(Vector(1536), nullable=True)`.
   - Migration `j1k2m3n4p5q6` adds the PostgreSQL HNSW index `ix_curated_memories_embedding_hnsw` on `curated_memories USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)`. Full sequential scans are eliminated for vector similarity queries on PostgreSQL.
4. **SQLite Dialect Incompatibilities**:
   - SQLite does not support `Vector(1536)` vector arithmetic or distance operators (`<=>`, `<->`). When running under SQLite (unit testing), cosine distance is simulated in Python.
   - Partial index definitions diverge between dialects (`sqlite_where` vs `postgresql_where`) in [`app/models/booking.py`](file:///f:/Projects/fastapi_bookings/app/models/booking.py#L34).

---

## 7. Verification & Testing Commands

```powershell
# Verify Python syntax and compilation of all model files
.\.venv\Scripts\python.exe -m py_compile app/models/*.py

# Verify single linear Alembic head
python -m alembic heads

# Verify schema and row parity between primary and test databases
.\.venv\Scripts\python.exe scripts/verify_db_parity.py

# Run media backend tests
.\.venv\Scripts\python.exe -m pytest tests/test_media_backend.py -v

# Run support ticket models verification suite
.\.venv\Scripts\python.exe -m pytest tests/test_support_ticket_models.py -v

# Run model constraint and vector audit test suite
.\.venv\Scripts\python.exe -m pytest tests/test_track1_vector_audit.py tests/test_concurrency.py -v

# Run SMS bootcamp tests
python -m pytest tests/test_sms_bootcamp.py -v
```

## 8. Provider Knowledge & Geo-Address Schema
- **Client**: Includes explicitly named geo/address fields: `street_address`, `suburb`, `latitude`, `longitude`.
- **Provider**: Includes `system_persona` and `max_char_limit` to support direct ingress routing and agent profiling.
- **ProviderKnowledge**: Represents facts about a provider (identified via `tenant_id` and `fact_key`). Includes `idx_active_knowledge` to allow fast filtering of active facts (`superseded_at IS NULL`).


The platform billing UsageEventOutbox records SMS provenance, reservation and settlement state, and the billing worker claim and retry times. Revision m8c9d0e1f208 adds these fields without relabeling historical rows.


## Google outbound-only behavior

The app never pulls Google events for availability. Google may mirror app booking create, update and cancellation when the staged outbound worker is enabled. The existing inbound worker flag is ignored. Legacy busy-block reads return an empty list; the former import action returns HTTP 410. No existing rows are deleted by this change.
