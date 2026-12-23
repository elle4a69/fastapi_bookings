# Database Migrations Architecture & Ledger (`alembic/`)

### Platform-owner authority migration

Revision `d4b8f2a6c901` adds the non-null, permanently false-by-default
`users.is_platform_owner` column and the
`ix_users_platform_owner_active` composite index. It backfills every existing
row to false and never promotes an initial owner implicitly. Apply the migration
before offline provisioning; do not downgrade while new application code is
running because downgrade intentionally removes the capability state.

## 1. Purpose & Scope

The `alembic/` package manages relational schema migrations, version tracking, and schema evolution for **FastAPI Bookings**.

### What it owns:
- **Migration Execution Environment (`env.py`)**: Configures Alembic's online and offline migration contexts, dynamically binds to `settings.DATABASE_URL`, exposes `target_metadata = Base.metadata` for autogeneration, and handles bootstrap stamping for empty databases.
- **Migration Version History (`versions/`)**: Sequential revision scripts applying schema adjustments, column additions, foreign keys, and indexes.
- **Template Configuration (`script.py.mako`)**: Code generation template for new Alembic migration scripts.

### What it deliberately avoids:
- Does not define domain models (defined in `app/models/`).
- Does not manage runtime ORM sessions or connections (managed in `app/db/`).
- Does not execute non-relational graph or cache migrations (e.g. Neo4j Cypher schemas or Redis keyspaces).

---

## 2. Architecture & Key Files

```text
alembic/
├── env.py                # Alembic runtime environment, dynamic connection configuration, empty DB bootstrap
├── script.py.mako        # Migration template script
├── README.md             # This living architectural documentation
└── versions/             # 58 migration revisions ledger (grouped by domain/phase below)
```

### Complete Migration Inventory (`alembic/versions/` — 58 Revisions)

- **Core Schema, Tenancy, Soft-Delete & Catalog Assets (13 revisions)**:
  - `872af49ef6c4_initial_schema.py`
  - `b1c2d3e4f5a6_baseline_bridge.py`
  - `f3a4b5c6d7e8_reconcile_pre_upgrade_schema.py`
  - `m3n4p5q6r7s8_reconcile_missing_domain_tables.py`
  - `0ad8693fe61e_add_tenant_id_to_packages_and_plugins.py`
  - `480974c4f0a5_add_missing_tenant_ids_and_numeric_.py`
  - `3ffd6b0bbcaf_add_deleted_at_to_models.py`
  - `c37a157ed3b1_add_active_and_visibility_fields.py`
  - `989cd554d405_add_record_keeping_fields.py`
  - `ab69f4da7ff6_add_discovery_fields_to_tenant.py`
  - `2f379fcbe18c_add_image_to_service.py`
  - `5eb4cf78175f_add_image_to_location.py`
  - `ef32705b90fe_add_image_to_provider_category_addon_.py`
- **Scheduling, Slot Allocations, Booking Forms & Out-Call Travel (8 revisions)**:
  - `d9a1f4b2e8c1_add_booking_slot_allocations.py`
  - `e1b2c3d4e5f6_audit_and_repair_slot_allocations.py`
  - `d4f6h8j0l2n4_tenant_scoped_booking_idempotency.py`
  - `7a91f2c8d4e0_configurable_booking_forms.py`
  - `c5e6f7a8b9c0_add_incall_outcall_and_service_mode_schema.py`
  - `063f7f96be8d_add_flexible_travel_fee_models.py`
  - `f6a7b8c9d0e1_add_itinerary_conflict_fields.py`
  - `c4d31b16692d_add_remediation_fields.py`
- **Outbox, Webhooks, Modules & Translations (6 revisions)**:
  - `082c179fc570_extend_outbox_and_device_token.py`
  - `4c9f0a1b2d3e_normalize_outbox_tenant_id.py`
  - `d7e8f9a0b1c2_add_generic_outbox_leases.py`
  - `f2c0b8d9e7a1_add_webhook_delivery_safety.py`
  - `e8f9a0b1c2d3_add_tenant_modules_and_tier.py`
  - `e5g7i9k1m3o5_tenant_translations.py`
- **SMS, Chatwoot, Omnichannel & Bootcamp (9 revisions)**:
  - `62202d3e7aa6_add_sms_module.py`
  - `73647371c9bc_add_sms_rate_limit_fields.py`
  - `73a63e930e5b_add_chatwoot_integration.py`
  - `5f8f9989df0c_add_webhook_secret_to_chatwoot_bindings.py`
  - `c3e5g7i9k1m2_add_chatwoot_account_id_to_tenants.py`
  - `f6h8j0l2n4p6_multi_location_and_chatwoot_bindings.py`
  - `s4t5u6v7w8x9_add_chatwoot_fields_and_provider_knowledge.py`
  - `e4f5a6b7c8d9_add_bootcamp_settings_fields.py`
  - `k2m3n4p5q6r7_add_sms_bootcamp_message_status.py`
- **Epistemic Knowledge, Curation & pgvector (5 revisions)**:
  - `a1b2c3d4e5f6_add_knowledge_graph_projections.py`
  - `b2c3d4e5f6a7_add_learning_event_worker_leasing.py`
  - `a1c2e3g4i5k6_add_channel_neutral_and_style_example_tables.py`
  - `b2d3f4h5j6l7_add_tenant_assistant_policy.py`
  - `j1k2m3n4p5q6_add_pgvector_extension_and_hnsw_index.py`
- **Business Assistant, Media, Onboarding & Support Tickets (11 revisions)**:
  - `g7h9j1k3m5n7_add_business_assistant_foundation.py`
  - `h8j0k2m4n6p8_reconcile_business_assistant_schema.py`
  - `p1q2r3s4t5u6_add_business_assistant_knowledge_fields.py`
  - `u5v6w7x8y9z0_add_business_assistant_customer_operations.py`
  - `v7w8x9y0z1a2_expand_support_ticket_contract.py`
  - `w8x9y0z1a2b3_add_business_assistant_website_builder.py`
  - `x9y0z1a2b3c4_add_sso_and_profile_fields_to_users.py`
  - `y0z1a2b3c4d5_add_media_items_table.py`
  - `z1a2b3c4d5e6_add_onboarding_workflow_tables.py`
  - `a1b2c3d4e5f7_add_business_assistant_diagnostics.py`
  - `10251fbf7103_create_support_ticket_tables.py` *(branch ancestor reconciled by merge revision `14ce58b60482`)*
- **Platform Governance, Logto Identity, Flexprice Billing & Google Calendar Sync (WP0–WP3, Batch D3)**:
  - `d4b8f2a6c901_add_platform_owner_authority.py` *(parent: `10251fbf7103`; idempotent `users.is_platform_owner` + `ix_users_platform_owner_active`)*
  - `a2b3c4d5e6f8_wp0_platform_ownership_and_tenant_lifecycle.py` *(parent: `10251fbf7103`)*
  - `b3c4d5e6f7a9_wp1_logto_identity_foundation.py`
  - `c4d5e6f7a8b9_wp2_flexprice_billing_and_projections.py`
  - `d5e6f7a8b9c0_wp3_entitlement_grants_and_metering.py` *(parent: `c4d5e6f7a8b9`)*
  - `14ce58b60482_merge_platform_owner_and_wp3_heads.py` *(Merges `d4b8f2a6c901` and `d5e6f7a8b9c0`)*
  - `g3d4e5f6a703_add_google_calendar_sync_tables.py` *(Current single `head`, chained off `f2c3d4e5a602`; creates `google_calendar_connections`, `google_calendar_event_links`, and `google_calendar_busy_blocks` with multi-tenant indexes, unique constraints, and `sync_locked_until` lease column)*

### Empty Database Bootstrap Pattern (`alembic/env.py:59-72`):
Because the repository adopted Alembic after initial core domain tables were already created in legacy FastBook, the oldest revision (`872af49ef6c4`) is an incremental delta rather than a zero-baseline script. To allow clean local and CI environments to bootstrap reliably:
1. `env.py` inspects the target database connection.
2. If `destination == "head"` and no user tables exist (empty database), it executes `target_metadata.create_all(bind=connection)`.
3. It immediately stamps the revision history at the current `head` (`context.get_context().stamp(script, script.get_current_head())`).
4. Pre-existing databases proceed through standard incremental revision chains.

---

## 3. Setup, Configuration & Dependencies

### Configuration Binding
- Connection URL is loaded dynamically from `app.core.config.settings.DATABASE_URL` inside [`alembic/env.py`](file:///f:/Projects/fastapi_bookings/alembic/env.py#L21):
  ```python
  config.set_main_option("sqlalchemy.url", settings.DATABASE_URL)
  ```
- Target metadata is imported from [`app.db.database.Base`](file:///f:/Projects/fastapi_bookings/app/db/database.py#L45) with full model registration via `import app.models`.

---

## 4. Core Workflows & Contracts

### 4.1 Applying Migrations
```powershell
# Upgrade to current head
.\.venv\Scripts\alembic.exe upgrade head

# Inspect current revision status
.\.venv\Scripts\alembic.exe current

# View heads in revision tree
.\.venv\Scripts\alembic.exe heads
```

### 4.2 Creating New Migrations
```powershell
# Autogenerate migration candidate from models diff
.\.venv\Scripts\alembic.exe revision --autogenerate -m "describe_schema_change"
```

### 4.3 Safe Reversible DDL Contract
All migrations must implement both `upgrade()` and `downgrade()` functions. When modifying column nullability or introducing foreign keys, backfills must be executed inside the transaction before tightening nullability constraints (see pattern in [`f3a4b5c6d7e8_reconcile_pre_upgrade_schema.py`](file:///f:/Projects/fastapi_bookings/alembic/versions/f3a4b5c6d7e8_reconcile_pre_upgrade_schema.py)).

---

## 5. Data Safety & Isolation

- **Transactional Migrations**: Migrations run inside explicit transactions (`with context.begin_transaction():`), ensuring automatic rollback upon syntax or constraint errors.
- **Tenant ID Integrity**: Reconciliations systematically backfill and enforce `tenant_id` foreign keys with `ondelete="CASCADE"`.
- **Dialect Parity Handling**: Where SQLite and PostgreSQL syntax diverge (such as partial index constraints), revisions use dialect checks (`if bind.dialect.name == "sqlite":` or `sqlite_where` / `postgresql_where`).

---

## 6. Known Issues, Edge Cases & Outstanding Work

1. **Unified Migration Head (Reconciled in `14ce58b60482`)**:
   - The previously diverging branches from `10251fbf7103` (`d4b8f2a6c901_add_platform_owner_authority.py` and `d5e6f7a8b9c0_wp3_entitlement_grants_and_metering.py`) are reconciled into a single unified head: `14ce58b60482` (`14ce58b60482_merge_platform_owner_and_wp3_heads.py`).
   - `d4b8f2a6c901` uses `sa.inspect(op.get_bind())` guards for `users.is_platform_owner` and `ix_users_platform_owner_active` (and preserves `is_platform_owner` during downgrade when `is_superuser` from `a2b3c4d5e6f8` is present), so standard `alembic upgrade head` executes cleanly on both fresh and pre-existing databases.
2. **Reconciled Domain Models (Completed in `m3n4p5q6r7s8`)**:
   - Domain tables `tenant_websites` ([app/models/tenant_website.py](file:///f:/Projects/fastapi_bookings/app/models/tenant_website.py#L96)), `client_disputes` ([app/models/client_dispute.py](file:///f:/Projects/fastapi_bookings/app/models/client_dispute.py#L30)), `sms_quick_tools` ([app/models/sms_quick_tool.py](file:///f:/Projects/fastapi_bookings/app/models/sms_quick_tool.py#L13)), and `gdpr_consents` ([app/models/general_systems.py](file:///f:/Projects/fastapi_bookings/app/models/general_systems.py#L35)) were reconciled into the migration ledger via revision `m3n4p5q6r7s8_reconcile_missing_domain_tables.py` using idempotent `inspect(op.get_bind()).get_table_names()` guards.
3. **pgvector Extension & HNSW Indexing (Reconciled)**:
   - Migration `j1k2m3n4p5q6` (`j1k2m3n4p5q6_add_pgvector_extension_and_hnsw_index.py`) adds `CREATE EXTENSION IF NOT EXISTS vector;` and establishes HNSW cosine index `ix_curated_memories_embedding_hnsw` on `curated_memories.embedding`.
4. **Partial Index DDL Divergence**:
   - In revision `3ffd6b0bbcaf`, PostgreSQL partial indexes require explicit cast syntax (`postgresql_where=sa.text("status != 'CANCELLED'::bookingstatus")`), while SQLite requires untyped string comparisons (`sqlite_where=sa.text("status != 'cancelled'")`).

---

## 7. Verification & Testing Commands

```powershell
# Check current revision against head
.\.venv\Scripts\alembic.exe heads
.\.venv\Scripts\alembic.exe current

# Verify schema history integrity
.\.venv\Scripts\alembic.exe check

# Verify parity between PostgreSQL ports
.\.venv\Scripts\python.exe scripts/verify_db_parity.py
```

Revision `i5f6a7b8c905` adds a PostgreSQL tenant-scoped partial unique index on normalized active Australian mobile numbers. It deliberately fails when legacy duplicates exist; staff must review conflicts before retrying. It leaves existing records and non-Australian numbers unchanged. SQLite migrations skip the index and verified phone onboarding remains unavailable there.


Fresh database bootstrap: `alembic upgrade head` builds ORM tables and also runs the
`i5f6a7b8c905` SQL-only phone-identity migration before stamping head. This creates
the PostgreSQL normalization function and uniqueness index; SQLite intentionally
does not enable verified onboarding. Future migration-only database objects need
a corresponding bootstrap step or a metadata declaration. Existing databases
continue through the normal migration chain.

Fresh PostgreSQL bootstrap installs the `vector` extension before ORM tables are
created, then runs revision `j1k2m3n4p5q6` to create the HNSW index. The database
role must have permission to install the extension; a failure rolls back bootstrap.


## Google outbound staged delivery

Google outbound capture revision j6a7b8c9d006 installs PostgreSQL-only triggers and recovery state; fresh bootstrap invokes it explicitly. Conflicting legacy links stop migration rather than being merged.

Fresh PostgreSQL bootstrap also runs `k7b8c9d0e107` after the calendar
capture migration so its SMS arrival association guard functions and triggers
are installed before the database is stamped at head.

Revision `m8c9d0e1f208` adds trusted SMS usage provenance and fenced billing claim columns/index. Fresh bootstrap obtains these from the ORM metadata. Existing usage rows remain unlabelled for operator reconciliation. Downgrade refuses to discard the provenance once new SMS usage exists.


Revision `n9d0e1f2a319` repairs the curated-memory HNSW index on older
metadata-bootstrapped PostgreSQL databases. It preserves an existing valid
equivalent index, refuses an invalid/conflicting same-name object, and does not
drop indexes on downgrade. The transactional index build uses a five-second
lock-acquisition timeout but may block writes while building; assess table size,
permissions and a suitable maintenance window before rollout. SQLite skips it.

## Lifecycle Simulation Harness (`o0e1f2a3b420`, `p1f2a3b4c521`)

- Revision `o0e1f2a3b420` (`o0e1f2a3b420_add_simulation_harness_tables.py`, chained off `n9d0e1f2a319`) adds `tenants.is_sandbox` (`ix_tenants_is_sandbox`) and creates `simulation_sessions` (including `tick_locked_until`, `tick_lease_token`, `run_epoch`, and `seed_value`), `simulation_actors`, and `simulation_events` with SQLite + PostgreSQL compatibility.
- Revision `p1f2a3b4c521` (`p1f2a3b4c521_add_simulation_checkpoints.py`, current single `head`, chained off `o0e1f2a3b420`) creates `simulation_checkpoints` (with `tenant_id`, `session_id`, `kind`, and `virtual_now` indexes) and adds Phase 2 replay/checkpoint columns (`replay_recorded_turns`, `replay_script_json`, `auto_checkpoint_interval_sim_minutes`, `max_checkpoints`, `last_checkpoint_virtual_at`) to `simulation_sessions`, with `batch_alter_table` downgrade parity for SQLite and PostgreSQL.
