# Services Module

## Purpose & Scope
This module contains the core business logic and external service integrations for the FastAPI Bookings engine. It serves as the middleware connecting our application's API endpoints to external SaaS providers, managing operations like tenant synchronization, webhook provisioning, and domain-specific processing.

## Architecture & Key Files

### Top-Level Service Modules (`app/services/` — 17 files)
- `availability_service.py`: Compatibility re-export for the availability calculation service in `app/services/scheduling/`.
- `booking_form_resolver.py`: Fixed-point booking-form constraint propagation (`BookingFormResolutionError`).
- `booking_relationship_resolver.py`: Central tenant-safe relationship compatibility queries (`RelationSpec`) across services, providers, locations, categories, add-ons, and products.
- `clicksend.py`: Legacy ClickSend SMS HTTP client (`ClickSendClient`).
- `embed_configuration.py`: Normalization and manifest generation for embedded booking widget surfaces.
- `fcm.py`: Firebase Cloud Messaging push notification client (`FCMClient`).
- `geocoding.py`: Server-side geocoding service using the Mapbox Geocoding API.
- `media_service.py`: Durable tenant-scoped media file persistence (`MediaService`), MIME validation, path traversal prevention, public website eligibility toggle, soft deletion with binary purging, and safe assistant media context projection.
- `outbox_service.py`: Generic transactional outbox event creation and queuing helpers.
- `outbox_worker.py`: Transactional outbox and webhook delivery worker (`OutboxClaim`, `WebhookDeliveryClaim`, `WebhookDeliveryError`, `WebhookRoundIncomplete`, `PermanentOutboxError`).
- `resource_service.py`: Physical resource allocation and requirement management service.
- `retention_service.py`: Scheduled data retention, archival, and cleanup service.
- `scheduling_service.py`: Core scheduling service engine for workdays, special days, and slot windows.
- `scheduling_utils.py`: Shared interval arithmetic and time-window utilities for the scheduling engine.
- `slot_allocation_service.py`: Compatibility re-export for discrete 15-minute slot allocation locking in `app/services/scheduling/`.
- `stripe_service.py`: Stripe payment intent and webhook verification service (`StripeService`).
- `website_initial_draft.py`: Deterministic initial public website starter draft assembler (`ensure_initial_website_draft`) built strictly from authoritative tenant records with zero hallucinated copy.

### Domain Subpackages (`app/services/*/`)
- `assistant/`, `auth/`, `booking/`, `business_assistant/`, `calendar/` (per-tenant Google Calendar OAuth 2-way sync), `channel/`, `curation/`, `gateway/`, `identity/`, `knowledge/`, `localization/`, `platform_billing/`, `resident_agent/`, `routing/`, `scheduling/`, `simulation/` (Lifecycle Simulation Harness: sandbox cloner, FK-safe reset, and continuous LLM lifecycle runner), `sms/`.
- Configuration for all services leverages `app/core/config.py` for API tokens, base URLs, and integration parameters.

## Core Workflows & Contracts

### Media Asset Lifecycle & Assistant Projection Flow
1. Media upload via `MediaService.save_upload`: enforces MIME type allowlist, checks forbidden script/executable extensions, streams chunks up to 25MB, writes into isolated `tenant_{tenant_id}/` storage, and creates DB record with `is_deleted=False`.
2. Public website eligibility toggle via `MediaService.update_eligibility`: sets `is_public_website_eligible` flag.
3. Assistant media context projection via `MediaService.get_assistant_media_context`: strictly filters for `is_public_website_eligible=True` and excludes internal/clinical notes to prevent private details from being exposed to assistant prompts or tools.
4. Soft deletion via `MediaService.delete_media`: flags `is_deleted=True` and removes the physical binary file from disk.

### Initial Website Draft Flow
1. Generates deterministic website draft from existing tenant data: active services, opening hours, provider details, and durable public-eligible Media records.
2. Idempotent draft creation (`ensure_initial_website_draft`) ensures private starter creation without overwriting existing live or customized websites.
3. Strict filtering prevents confidential clinical or internal operational notes from being included in public copy or gallery metadata.

## Setup, Configuration & Dependencies
Ensure the following configuration variables are set in your environment or `app/core/config.py`:
- `MEDIA_UPLOAD_DIR` (default: `uploads/media`)
- `MAPBOX_ACCESS_TOKEN` (server-side geocoding)
- `STRIPE_SECRET_KEY` / `STRIPE_WEBHOOK_SECRET` (payment verification)

External HTTP integrations use `httpx` for outbound API calls.

## Data Safety & Isolation
- All service queries strictly constrain lookups to the resolved `tenant_id` and `provider_id`.
- Access tokens are never logged or leaked. The services module respects strict data isolation principles and handles configuration secrets securely through `app/core/config.py`.
- In `media_service.py`, filesystem directories are partitioned by tenant (`uploads/media/tenant_{tenant_id}`) with path traversal prevention asserting that resolved destination paths remain within the upload root. Confidential clinical and booking notes are completely stripped from assistant context projections.

## Known Issues, Edge Cases & Outstanding Work
- `clicksend.py` remains as a legacy client module while active direct SMS transports are handled by `app/services/sms/transports/` (`mobilemessage`, `android_gateway`).
- Outbox webhook delivery retries rely on transactional claims in `outbox_worker.py` and require a running background worker loop in production deployments.

## Verification & Testing Commands
```bash
python -m pytest tests/test_media_backend.py -v
python -m pytest tests/test_website_initial_draft_service.py -v
python -m pytest tests/test_generic_outbox_safety.py -v
```

### Arrival stream worker isolation

`python -m app.worker arrival-stream` dispatches only durable arrival.stream events; `python -m app.worker generic` excludes that type and retains its existing outbox ownership. Existing lease, retry and dead-letter settings apply. See app/services/sms/README.md for the privacy, delivery and rollout contract. Verify worker configuration and health in the actual deployment.

Run python -m app.worker sms-usage for stale verification reservation recovery and conditional Flexprice submission. It runs independently of message delivery, with external submission paused by default. The platform billing README describes the claim, retry and reconciliation contract.
