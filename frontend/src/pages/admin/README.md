# Admin Management Portal & App Store

## Purpose & Scope
The `frontend/src/pages/admin/` directory implements the staff and administrative console for **FastAPI Bookings**. It serves business owners, operators, dispatchers, and practitioners. Key responsibilities include:

- The `/admin/business-assistant` workspace is the single global Business Assistant surface (legacy `/admin/gpt-live` redirects to `/admin/business-assistant`, and duplicate `ui-agent` `AgentSidebar`/`GhostCursor` overlays are unmounted from `AdminLayout`).
- Operational scheduling, calendar visualizer, and booking lifecycle control.
- Tenant configuration, modular app store, and tier entitlements.
- AI orchestration via the SMS Assistant and Resident Agent.
- Customer relationship management, client histories, and reviews.
- Enterprise compliance (GDPR, audit logging, system metrics, and telemetry).

The admin module deliberately leaves public-facing bookings and client self-service interactions to `/book`, `/site`, and `/portal`.

---

## Architecture & Key Files

### Directory Layout
```
frontend/src/pages/admin/
├── catalog/                     # Service catalog, providers, locations & bundles
│   ├── add-ons.tsx              # Add-on upsells
│   ├── categories.tsx           # Service categorization hierarchy
│   ├── locations.tsx            # Physical facilities & timezones
│   ├── packages.tsx             # Bundled multi-session packages
│   ├── products.tsx             # Inventory & retail items
│   ├── providers.tsx            # Staff & practitioner profiles
│   ├── scheduling.tsx           # Multi-provider scheduling rules
│   └── services.tsx             # Services definition & booking durations
├── compliance/
│   └── gdpr.tsx                 # Data subject export & erasure tools
├── configuration/
│   └── additional-fields.tsx    # Custom metadata fields configuration
├── finance/                     # Invoices, payments, taxes & processors
│   ├── invoices.tsx             # Invoicing management with PDF/email triggers
│   ├── payments.tsx             # Transactions history & refund tracking
│   ├── processors.tsx           # Stripe, Square, PayPal gateway settings
│   ├── promotions.tsx           # Coupon codes & promotional discounts
│   └── tax-rates.tsx            # Tax calculation rules & rates
├── notifications/
│   ├── messages.tsx             # Outbound communication history
│   ├── reminders.tsx            # Automated SMS/Email appointment triggers with one-time default seeding (POST /api/admin/reminder-rules/seed-defaults) & min_lead_time_minutes editor
│   └── templates.tsx            # Message content templates
├── provider/                    # Practitioner portal views
│   ├── my-jobs.tsx              # Assigned bookings and status controls
│   ├── my-profile.tsx           # Personal provider profile & bio
│   └── my-schedule.tsx          # Personal working hours & exceptions
├── schedule/
│   ├── exceptions.tsx           # Blocked dates & holiday overrides
│   └── workdays.tsx             # Weekly operating schedules
├── settings/
│   ├── business.tsx             # Tenant profile, logo, timezone, currency & Google Calendar 2-Way Sync card
│   ├── google-calendar-sync-card.tsx # Google Calendar OAuth 2-Way Sync Add-On card mounted in Business Settings
│   ├── modules.tsx              # Modular App Store & tier quota management
│   ├── plugins.tsx              # Third-party extensions
│   └── webhooks.tsx             # Outbound webhook registrations
├── sms/                         # SMS Assistant suite (consolidated messages with context & notes, arrivals, triage, bootcamp, settings)
├── audit.tsx                    # System audit trail viewer
├── booking-form-editor.tsx      # Split-canvas studio with live device viewport preview, layout mode switch & strict tenant module suppression
├── booking-forms.tsx            # Modern card/table booking forms manager with search/filter, templates, direct links & embed generator
├── bookings.tsx                 # Bookings tabular list with inline admin status selector (PATCH /api/bookings/{id}/admin-status) & Arrived/Completed Total, Net & 40% Net summary bar
├── dashboard.tsx                # Configurable operational dashboard with customizable cards and deep module linking
├── daily-tally.tsx              # Daily Tally view (/admin/daily-tally) showing arrived bookings with Arrived time, Net, Extras, Gross, 40% Net & fixed bottom totals footer
├── calendar.tsx                 # Full interactive agenda & timeline calendar with admin status selector (unwrapping BookingResponse envelope), external read-only "Google Calendar Busy" overlay, 1-tap SMS/Arrival shortcuts & inline Extras amount editor
├── clients.tsx                  # Client CRM, contact details & appointment notes
├── media.tsx                    # Media asset gallery & file uploader
├── plan-billing.tsx             # Tenant subscription plan, quota usage & billing portal page
├── platform-billing-console.tsx # Platform-owner SaaS billing, entitlements & tenant grant console
├── relationships.tsx            # Graph overview of service-provider-location bindings
├── relationships-matrix.tsx     # Matrix editor for service/provider assignments
├── relationships-tree.tsx       # Hierarchical tree representation of relationships
├── resident-agent.tsx           # AI resident engineer & conversational coding studio
├── resources.tsx                # Facility rooms, chairs & equipment booking
├── reviews.tsx                  # Client testimonials, ratings & dispute approvals
├── sms-assistant.tsx            # Unified SMS command center shell
├── system.tsx                   # Health status, cache inspection & DB metrics
├── telemetry.tsx                # Real-time OpenTelemetry trace & span inspector
├── tenants.tsx                  # Super Admin Control Plane: Tenant directory, provision modal, invitation URL copy & lifecycle actions
└── website.tsx                  # Public website layout builder & theme customizer
```

### Core Architecture Components
- **Platform Control Plane & Tenant Management ([`frontend/src/pages/admin/tenants.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/tenants.tsx))**: Dedicated operator console for users with `isPlatformOwner`. Features a "+ Provision Tenant" modal with client-side subdomain validation (`^[a-z0-9-]+$`), instant one-time cryptographic owner onboarding URL generation (`/invite?token=...`) with one-click clipboard copy, and direct lifecycle actions (`/suspend` with mandatory reason capture and `/reactivate`).
- **Tenant Plan & Platform Billing ([`plan-billing.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/plan-billing.tsx), [`platform-billing-console.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/platform-billing-console.tsx))**: Tenant-facing subscription tier, quota, and billing portal surface paired with the platform-owner SaaS billing console for managing tenant grants, plans, and entitlement reconciliation.
- **Dynamic Navigation Filtering ([`frontend/src/components/navigation.ts`](file:///F:/Projects/fastapi_bookings/frontend/src/components/navigation.ts))**: The sidebar navigation items declare optional `moduleKey` and `platformOnly` attributes. The function `filterNavigationByModules(sections, enabledModules)` strips disabled modules dynamically, and `AppSidebar` hides `platformOnly` sections from non-platform owners.
- **Relationship Suite & Module-Aware Matrix ([`frontend/src/pages/admin/relationships-matrix.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships-matrix.tsx), [`relationships.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships.tsx), [`relationships-tree.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships-tree.tsx))**: Anchored under Operations in the main navigation. Fully functional in both single-provider and multi-provider modes. Automatically adapts to active tenant modules via `useTenantModules()`—cleanly hiding columns and tabs for disabled modules (such as Add-ons or Products) while keeping Services, Categories, and Locations completely operational, with an on-demand toggle to inspect inactive columns.
- **Tenant Modules Context ([`frontend/src/context/tenant-modules-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/tenant-modules-context.tsx))**: Exposes `modulesData`, `enabledModules`, and API actions `toggleModule()` and `updateTier()`. Manages the optimistic UI updates and validation guards.
- **Modular App Store ([`frontend/src/pages/admin/settings/modules.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/settings/modules.tsx))**: Visual marketplace allowing tenant admins to enable or disable add-on capabilities (e.g., Resident Agent, Advanced Finance, Cal.com Scheduling). Enforces tier limits with an upgrade modal when add-on quotas are exceeded.
- **Google Calendar OAuth 2-Way Sync & Busy Overlay ([`google-calendar-sync-card.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/settings/google-calendar-sync-card.tsx), [`calendar.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/calendar.tsx))**: Business Settings mounts `GoogleCalendarSyncCard` for OAuth connection, target calendar selection, sync toggle, manual sync, and disconnect. `calendar.tsx` fetches external busy blocks for the visible month window (±7 days) and renders non-draggable, hatched read-only `"Google Calendar Busy"` overlays across Month, Work Week, Week, and Day views.
- **Responsive Layout Shell ([`frontend/src/layouts/admin-layout.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/layouts/admin-layout.tsx))**: Houses the collapsible `AppSidebar`, mobile topbar (`app-header.tsx` with plain-English **App Guide** modal via `user-guide-modal.tsx`), tenant switch indicator, user profile dropdown, `<BusinessAssistantProvider>` + `<FieldPointerOverlay />` (single global assistant without duplicate `AgentSidebar`/`GhostCursor`), `<GlobalOperationalAlarm />`, and child page routing outlet.

---

## Setup, Configuration & Dependencies

### Required Context Providers
The admin views depend on:
1. `AuthProvider` ([`src/context/auth-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/auth-context.tsx)): Injects current user info, roles (`isAdmin`, `isProvider`), and session token.
2. `TenantModulesProvider` ([`src/context/tenant-modules-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/tenant-modules-context.tsx)): Loads module licenses from `/api/admin/tenant/modules`.

### Key Backend Endpoints
- `GET /api/admin/tenant/modules`: Retrieves tenant tier (`starter`, `growth`, `pro`, `enterprise`, `unlimited`), quota metrics (`addon_quota`, `used_addons`), and array of registered modules.
- `POST /api/admin/tenant/modules/{key}/toggle`: Enables or disables a specific modular capability.
- `POST /api/admin/tenant/modules/tier`: Upgrades or modifies tenant plan entitlements.
- `GET /api/admin/bookings`, `PATCH /api/bookings/{id}/admin-status`, `GET /api/admin/clients`, `GET /api/admin/catalog/*`: Core business resource feeds and booking status mutations.
- `GET/POST/PUT/DELETE /api/admin/integrations/google-calendar/*` (`status`, `calendars`, `connect`, `settings`, `sync-now`, `disconnect`, `busy-blocks`): Google Calendar OAuth 2-Way Sync configuration and read-only busy block feed.

---

## Core Workflows & Contracts

### 1. App Store & Entitlement Activation
```
[Admin Page: /admin/settings/modules]
                │
                ▼ (Toggle clicked on Add-On module)
        Check is_core flag?
         ├── Yes ──> Error: Core modules cannot be disabled
         └── No  ──> Check (used_addons < addon_quota)?
                       ├── No  ──> Open Quota Upgrade Modal
                       └── Yes ──> POST /api/admin/tenant/modules/{key}/toggle
                                     │
                                     ▼
                      Update TenantModulesContext state
                                     │
                                     ▼
                Sidebar automatically displays new navigation item
```

### 2. Provider Schedule Redirection
When a practitioner logs in who lacks full administrative rights (`isProvider = true`, `isAdmin = false`), `App.tsx` routes them automatically away from the main dashboard to `/admin/my-schedule`, restricting their navigation to assigned appointments and personal working hours.

### 3. Booking Forms Studio & Strict Tenant Module Enforcement
- **Tenant Entitlement Filtering**: The form designer (`booking-form-editor.tsx`) and forms manager (`booking-forms.tsx`) hook directly into `useTenantModules()`. Any capability disabled in the tenant's package (`locations`, `multiple_providers`, `categories`, `products`, `addons`) is strictly stripped from available form steps, relational pre-selection locks, embed code query filters, and live preview canvases.
- **Split-Canvas Live Preview**: Designers can toggle between Multi-Step Wizard and Single Page Scroll modes while previewing live responsive layouts across Desktop, Tablet (768px), and Mobile (390px) viewports with instant visual feedback.
- **Relational Funnel Locks**: Pre-selecting a location, staff member, or service auto-locks that step and causes incoming clients on that public URL to bypass selection steps directly into slot scheduling.
- **Widget Distribution**: Forms can be copied as 1-click shareable public links (`/book/{slug}`), embedded responsive iframes, or modal button scripts.

### 4. Google Calendar 2-Way Sync, External Busy Overlay & BookingResponse Unwrap
- **OAuth Add-On Management (`settings/google-calendar-sync-card.tsx`)**: Mounted inside `settings/business.tsx`, handles OAuth redirect query params (`?gcal=connected|error&reason=...`), fails closed when backend OAuth credentials (`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`) are missing, and manages target calendar selection, `sync_enabled` toggling, manual `Sync Now`, and disconnection.
- **External `"Google Calendar Busy"` Calendar Overlay (`calendar.tsx`)**: `loadBusyBlocks()` queries `GET /api/admin/integrations/google-calendar/busy-blocks?start=...&end=...` for the active month ±7 days whenever the active month/year changes, surfacing a toast error on failure instead of failing silently. Both `MonthGrid` and `TimeGrid` filter busy blocks by `filterProvider` (when `provider_id` is set) and render them as read-only, non-draggable hatched overlays (`GCal Busy` / `Google Calendar Busy`) with a read-only info toast on click.
- **`BookingResponse` Envelope Unwrap (`calendar.tsx`)**: `handleUpdateAdminStatus()` unwraps the `BookingResponse` envelope (`res && "data" in res && res.data ? res.data : res`) returned by `PATCH /api/bookings/{id}/admin-status` so `status`, `arrived`, and `arrived_at` update accurately in the selected booking modal without losing envelope fields.

---

## Data Safety, Multi-Tenancy & PII Isolation

- **Staff Authorization Boundaries**: All admin API requests pass `Authorization: Bearer <admin_token>`. The backend verifies the JWT role and rejects non-admin users with 403 Forbidden.
- **Tenant Separation**: Admin API endpoints scoped to a tenant cannot query or mutate data belonging to other tenants. The tenant context is pinned by the authenticated admin's session.
- **PII Scrubbing in Audit Logs**: The audit viewer ([`audit.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/audit.tsx)) masks passwords, payment tokens, and cryptographic salts before rendering log lines.

---

## Known Issues, Edge Cases & Outstanding Work

- **Initial Module Hydration**: Before `GET /api/admin/tenant/modules` returns, navigation falls back to `DEFAULT_FALLBACK_MODULES` to prevent visual flicker. If a network failure occurs, add-on features may remain hidden until a manual refresh.
- **Real-Time Calendar Websockets**: The calendar view ([`calendar.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/calendar.tsx)) polls on tab focus; WebSocket integration for concurrent multi-dispatcher schedule editing is slated for a future release.

---

## Verification & Testing Commands

To verify admin modules:
```bash
# Typecheck admin pages and build bundle
cd frontend
npx tsc -p tsconfig.app.json --noEmit
npm run build

# Lint admin TypeScript files
npx oxlint src/pages/admin
```
