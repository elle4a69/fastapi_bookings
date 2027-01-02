# Pydantic API Schemas (`app/schemas/`)

## 1. Purpose & Scope

The `app/schemas/` package defines the Pydantic v2 request, response, and domain-contract data models for the FastAPI Bookings backend. Every HTTP boundary—admin management APIs, public booking and portal endpoints, Business Assistant workflows, SMS assistant pipelines, platform billing, and webhook registrations—serializes and validates payloads through the 52 schema modules in this directory.

This package is strictly responsible for structural validation, input sanitization, ORM-to-DTO projection (`ConfigDict(from_attributes=True)`), and response envelope consistency. It does not perform database I/O, authentication checks, or business-rule orchestration; those concerns live in `app/api/routers/`, `app/services/`, and `app/models/`.

## 2. Architecture & Key Files

`app/schemas/` is organized as a PEP 420 implicit namespace package (52 `.py` files, no `__init__.py`) grouped by domain surface:

| Domain Group | Key Files | Representative Schemas |
| :--- | :--- | :--- |
| **Core Booking & Scheduling** | `booking.py`, `booking_operations.py`, `appointment_workflow.py`, `booking_series.py`, `booking_form.py`, `availability.py`, `schedule.py`, `waitlist.py`, `itinerary.py`, `travel.py`, `calendar_note.py`, `google_calendar.py` | `Booking` (including `version`, lifecycle timestamps `actual_arrival_time`/`actual_start_time`/`actual_end_time`/`cancelled_at`/`completed_at`/`no_show_at`, and computed `arrived`, `arrived_at`, `admin_status`, `arrival_session_id`, `conversation_id`), `BookingCreate`, `BookingUpdate` (`expected_version`), `BookingStatusUpdate` (`expected_version`, `reason`), `BookingAdminStatusUpdate` (`expected_version`, `reason`), `BookingReschedule` (`expected_version`), `OperationsPolicyResponse`, `OperationsPolicyUpdateRequest`, `DisruptionCaseSummaryResponse`, `DisruptionCaseListResponse`, `DisruptionCaseDetailResponse`, `DisruptionParticipantResponse`, `DisruptionPlanResponse`, `DisruptionPreviewRequest`, `DisruptionPreviewResponse`, `DisruptionCaseActionRequest`, `ConsentUpdateItem`, `ClientCommitmentResponse`, `ClientCommitmentListResponse`, `DisruptionNegotiateRequest`, `CommitmentRespondRequest`, `LifecycleCorrectionCreateRequest`, `LifecycleCorrectionResponse`, `ScheduledActionPreconditions`, `ScheduledActionCreateRequest`, `ScheduledActionResponse`, `ScheduledActionListResponse`, `AppointmentWorkflowCaseListItem`, `AppointmentWorkflowCaseDetailResponse`, `AppointmentWorkflowRescheduleRequest`, `AppointmentAssistantMessageResponse`, `AppointmentAssistantThreadResponse`, `AppointmentAssistantMessageRequest`, `AppointmentAssistantMessageReplyResponse`, `AppointmentWorkflowAlertAckRequest`, `AppointmentWorkflowAlertAckResponse`, `AppointmentWorkflowCaseActionRequest`, `BookingSeriesCreate`, `AvailabilityQuery`, `AvailabilityResponse`, `ProviderWorkDayOut`, `ItineraryRecalculationResult`, `ChargeableTravelQuote`, `GoogleCalendarStatusResponse`, `GoogleCalendarConnectRequest`, `GoogleCalendarConnectResponse`, `GoogleCalendarListResponse`, `GoogleCalendarSettingsUpdate`, `GoogleCalendarSyncNowResponse`, `GoogleCalendarDisconnectResponse`, `GoogleCalendarBusyBlocksResponse` |
| **Catalog, Staff & Resources** | `service.py`, `provider.py`, `location.py`, `category.py`, `resource.py`, `addon.py`, `package.py`, `product.py`, `additional_field.py` | `ServiceCreate`, `ProviderListItem`, `LocationCreate`, `ResourceOut`, `AddOnOut`, `PackageOut`, `AdditionalFieldResponseCreate` |
| **Clients, Identity & Tenant Governance** | `tenant.py`, `user.py`, `client.py`, `client_portal.py`, `identity.py`, `invitation.py`, `tenant_modules.py`, `business_profile.py`, `translation.py`, `audit.py` | `TenantCreate`, `UserCreate`, `ClientCreate`, `ClientOtpVerifyRequest`, `IdentityMeResponse`, `TenantModulesResponse`, `PublicBusinessProfileOut`, `AuditLog` |
| **Website, Embeds & Public Discovery** | `website.py`, `embed_configuration.py`, `media.py`, `umbrella_directory.py`, `general_systems.py` | `WebsiteConfigSchema`, `WebsitePublishRequest`, `EmbedConfiguration`, `MediaItemResponse`, `DirectorySearchResponse`, `PluginStateOut` |
| **Business Assistant & Knowledge** | `business_assistant.py`, `curated_memory.py`, `learning_event.py`, `message_style_example.py`, `management_review_request.py`, `conversation.py` | `BusinessAssistantConversationCreate`, `BusinessAssistantTextTurnCreate`, `CuratedMemoryCreate`, `LearningEventRead`, `MessageStyleExampleRead` |
| **SMS Assistant & Channels** | `sms_account.py`, `sms_arrival.py`, `sms_bootcamp.py`, `sms_conversation.py`, `sms_message.py`, `sms_settings.py`, `bulk_sms.py`, `channel.py` | `SmsAccountCreate` / `SmsAccountUpdate` / `SmsAccountResponse` (including quiet hours `HH:MM`, throughput limit, catch-up cutoff, autoresponder cooldown/delay, AI debounce min/max & AU mobile restriction), `ArrivalCheckInRequest`, `ArrivalListItem` (`confirmed_arrived`), `ArrivalCloseResponse`, `ArrivalEndWarningAckResponse`, `ArrivalCallSessionResponse`, `ArrivalCallOfferRequest`, `ArrivalCallAnswerRequest`, `ArrivalCallCandidateRequest`, `PublicArrivalSessionResponse`, `PublicArrivalSlotsResponse`, `PublicArrivalRescheduleRequest`, `PublicArrivalRescheduleResponse`, `PublicArrivalCancelResponse`, `ArrivalMessageItem`, `AdminArrivalDetailResponse` (`confirmed_arrived`), `AdminArrivalReplyRequest`, `AdminArrivalReplyResponse`, `ArrivalCallSignalRequest`, `ArrivalCallSignalResponse`, `BootcampRunCreate`, `SmsConversationResponse` (`is_opted_out`, `client_name`, `last_message_preview`, `handoff_reason`), `SmsContactNameUpdate`, `SmsAnswerInfoRequest`, `SmsCatchUpRequest`, `SmsPromptProfileCreate`, `BulkSmsCampaignCreate`, `BulkSmsCampaignDetailResponse`, `BulkAudiencePreviewItem`, `SmsOptOutCreate`, `SmsOptOutResponse` |
| **Billing, Checkout, Notifications & Ops** | `checkout.py`, `payment.py`, `platform_billing.py`, `notification.py`, `web_push.py`, `webhook.py`, `platform_health.py`, `simulation.py` | `QuoteRequest`, `InvoiceLineOut`, `BillingAccountRead`, `TenantSubscriptionOverview`, `NotificationCreate`, `WebPushSubscribeRequest`, `VapidPublicKeyResponse`, `WebhookCreate`, `WebhookOut`, `PlatformReadinessResponse`, `SimulationStateResponse`, `SimulationSessionResponse`, `SimulationActorResponse`, `SimulationEventResponse`, `SimulationStartRequest`, `SimulationStepRequest`, `SimulationConfigPatchRequest`, `SimulationResetRequest`, `SimulationCheckpointResponse`, `SimulationCheckpointListResponse`, `SimulationCheckpointCreateRequest`, `SimulationRewindRequest` |

## 3. Setup, Configuration & Dependencies

- **Runtime Dependencies**: Pydantic v2 (`BaseModel`, `ConfigDict`, `Field`, `SecretStr`, `field_validator`, `model_validator`), Python standard library (`datetime`, `ipaddress`, `socket`, `typing`, `urllib.parse`, `enum`).
- **ORM Integration**: 47 of the 53 schema files configure `model_config = ConfigDict(from_attributes=True)` to project SQLAlchemy ORM instances directly into response models without legacy Pydantic v1 `class Config` or `orm_mode`.
- **Network Dependency in Validation**: `webhook.py` performs synchronous DNS resolution (`socket.getaddrinfo`) inside `validate_webhook_target_url()` to block SSRF against non-public IP addresses during schema validation.
- **No Environment Variables**: Schema modules do not read `.env` files directly; runtime configuration is injected at the router or service layer.

## 4. Core Workflows & Contracts

1. **Create / Update / Out Triad**: Most domain modules expose `*Base`, `*Create`, `*Update` (optional partial-update fields), and `*Out` (or `*Read`) models, paired with standard `{ "ok": bool, "data": ... }` response envelopes (`*Response`, `*ListResponse`).
2. **Webhook SSRF & Secret Contract (`webhook.py`)**:
   - `WebhookCreate`, `WebhookUpdate`, and `WebhookSecretRotate` enforce direct `https://` URLs with no embedded credentials, query strings, fragments, `localhost`, or private/non-global IP resolutions.
   - Signing secrets must contain at least 32 non-whitespace characters.
   - `WebhookOut` deliberately omits `secret` and exposes only `has_secret: bool`.
3. **Business Assistant Contract (`business_assistant.py`)**: At 670 lines and 60 schema classes, this module defines the typed contracts for conversations, turns, proposals, approvals, studio voice/text sessions, and website builder draft operations.
4. **Checkout & Billing (`checkout.py`, `platform_billing.py`)**: Defines line-item quotes, invoices, subscription projections, and entitlement snapshots consumed by admin billing views and `TenantModulesResponse`.

## 5. Data Safety & Isolation

- **Write-Only Secrets**: `webhook.py` never serializes signing secrets in output schemas (`WebhookOut` exposes `has_secret: bool`). `sms_arrival.py` uses `SecretStr` for sensitive check-in tokens.
- **Public vs. Admin Projection Separation**: Modules such as `business_profile.py` (`PublicBusinessProfileOut` vs. `BusinessProfileOut`), `translation.py` (`PublicTranslationsResponse` vs. `AdminTranslationsResponse`), and `client.py` (`PublicClientProfileUpdate` vs. `ClientUpdate`) explicitly restrict fields exposed to unauthenticated or client-portal callers.
- **Tenant Scoping Boundary**: Request schemas intentionally omit `tenant_id` on tenant-scoped admin mutations so routers derive `tenant_id` exclusively from authenticated session context rather than untrusted request bodies.
- **SSRF Prevention**: `validate_webhook_target_url()` in `webhook.py` rejects private, loopback, link-local, and unresolvable hosts at schema validation time.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Duplicate `ServiceMode` Enum**: `ServiceMode` is independently defined in both `app/schemas/availability.py` and `app/schemas/booking.py`. Any future modality addition must stay synchronized across both files until consolidated into a shared module.
- **Blocking DNS Resolution in `webhook.py`**: `validate_webhook_target_url()` calls synchronous `socket.getaddrinfo()` inside a Pydantic `@field_validator`, which can block the FastAPI async event loop briefly on slow DNS lookups and can fail in offline unit tests unless mocked or given public-resolving test fixtures.
- **Limited `SecretStr` Adoption**: Only `sms_arrival.py` uses `SecretStr`; other credential-bearing create/update schemas (such as `webhook.py` and `sms_account.py`) accept plain `str` inputs and rely on callers not to log raw request models.
- **Implicit Namespace Package**: `app/schemas/` has no `__init__.py`; imports must reference concrete submodules (e.g., `from app.schemas.booking import BookingCreate`) rather than wildcard package imports.

## 7. Verification & Testing Commands

Run targeted schema contract and validation tests from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_onboarding_schemas.py tests/test_provider_list_schema.py tests/test_webhook_safety.py tests/test_tenant_modules.py tests/test_tenant_translations.py tests/test_sms_conversation_preview.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path app/schemas/README.md
```

Portal OTP requests require an Australian mobile and provider ID. Verification additionally requires the returned challenge ID and six-digit code. Fixed demo codes and email-only sign-in are not accepted. Client names belong to individual bookings, not the shared profile.


## Google outbound staged delivery

Google Calendar status exposes outbound state and tenant-scoped pending/error counts without revealing credentials or booking details.

PlatformTenantDiagnostics includes sms_usage_delivery counts by state and the sms_usage_dispatch_enabled configuration flag. Billing ingest receipt does not establish invoice processing or worker uptime.
