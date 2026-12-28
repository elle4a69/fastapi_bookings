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
│   ├── business.tsx             # Tenant profile, logo, timezone, currency & optional Google Calendar booking-copy card
│   ├── google-calendar-sync-card.tsx # optional Google Calendar booking-copy card mounted in Business Settings
│   ├── modules.tsx              # Modular App Store & tier quota management
│   ├── plugins.tsx              # Third-party extensions
│   └── webhooks.tsx             # Outbound webhook registrations
├── sms/                         # SMS Assistant suite (consolidated messages with context & notes, arrivals, triage, bootcamp, settings)
├── audit.tsx                    # System audit trail viewer
├── booking-form-editor.tsx      # Split-canvas studio with live device viewport preview, Multi-Step Wizard / Editorial Tiles (`editorial_steps`) / Single Page Scroll layout mode switch, dark `#08080c` crimson 2-column tile blueprint & `layout=editorial_steps` iframe preview, Crimson Noir (`crimson_noir`) accent theme & strict tenant module suppression
├── booking-forms.tsx            # Modern card/table booking forms manager with search/filter, templates (including Editorial Tiles with `editorial_steps` + `crimson_noir`), Editorial Tiles badges, direct links & embed generator (locking `layout=editorial_steps` on editorial embeds)
├── bookings.tsx                 # Bookings tabular list with inline admin status selector (PATCH /api/bookings/{id}/admin-status) & Arrived/Completed Total, Net & 40% Net summary bar
├── dashboard.tsx                # Configurable operational dashboard with customizable cards and deep module linking
├── daily-tally.tsx              # Daily Tally view (/admin/daily-tally) showing arrived bookings with Arrived time, Net, Extras, Gross, 40% Net & fixed bottom totals footer
├── calendar.tsx                 # Full interactive agenda & timeline calendar with admin status selector (unwrapping BookingResponse envelope), 1-tap SMS/Arrival shortcuts & inline Extras amount editor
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
├── simulation-harness.tsx       # Sandbox-only Lifecycle Simulation Harness dashboard (/admin/simulation-harness)
├── sms-assistant.tsx            # Unified SMS command center shell
├── system.tsx                   # Health status, cache inspection & DB metrics
├── telemetry.tsx                # Real-time OpenTelemetry trace & span inspector
├── tenants.tsx                  # Super Admin Control Plane: Tenant directory, provision modal, invitation URL copy & lifecycle actions
└── website.tsx                  # Public website layout builder & theme customizer
```

### Core Architecture Components
- **Platform Control Plane & Tenant Management ([`frontend/src/pages/admin/tenants.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/tenants.tsx))**: Dedicated operator console for users with `isPlatformOwner`. Features a "+ Provision Tenant" modal with client-side subdomain validation (`^[a-z0-9-]+$`), instant one-time cryptographic owner onboarding URL generation (`/invite?token=...`) with one-click clipboard copy, and direct lifecycle actions (`/suspend` with mandatory reason capture and `/reactivate`).
- **Tenant Plan & Platform Billing ([`plan-billing.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/plan-billing.tsx), [`platform-billing-console.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/platform-billing-console.tsx))**: Tenant-facing subscription tier, quota, and billing portal surface paired with the platform-owner SaaS billing console for managing tenant grants, plans, and entitlement reconciliation.
- **Dynamic Navigation Filtering ([`frontend/src/components/navigation.ts`](file:///F:/Projects/fastapi_bookings/frontend/src/components/navigation.ts))**: The sidebar navigation items declare optional `moduleKey`, `platformOnly`, and `sandboxOnly` attributes. The function `filterNavigationByModules(sections, enabledModules)` strips disabled modules dynamically, and `AppSidebar` hides `platformOnly` sections from non-platform owners and hides `sandboxOnly` items (such as `Simulation Harness`) on non-sandbox tenants.
- **Lifecycle Simulation Harness ([`simulation-harness.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/simulation-harness.tsx), [`simulation-control-bar.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/components/simulation-control-bar.tsx))**: Sandbox-only admin dashboard at `/admin/simulation-harness` paired with a persistent top control bar mounted in `AdminLayout`. Renders only when `useSimulation().isSandbox === true`, exposing virtual clock playback, deterministic step controls (`+5m`, `+15m`, `+60m`), quick **Checkpoint** and confirmed **Rewind Last** buttons on the persistent control bar, speed and behavior-weight configuration, a **Checkpoints & Time-Travel Rewind** card (visual chronological timeline markers, manual/auto/pre-error badges, auto-checkpoint interval & max retention settings, deterministic client-turn replay toggle, confirmed per-checkpoint rewind, and deletion), a live synthetic client roster with deep links to SMS/Calendar/Arrivals, a filterable lifecycle event/error feed, and a confirmed sandbox reset flow.
- **Relationship Suite & Module-Aware Matrix ([`frontend/src/pages/admin/relationships-matrix.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships-matrix.tsx), [`relationships.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships.tsx), [`relationships-tree.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/relationships-tree.tsx))**: Anchored under Operations in the main navigation. Fully functional in both single-provider and multi-provider modes. Automatically adapts to active tenant modules via `useTenantModules()`—cleanly hiding columns and tabs for disabled modules (such as Add-ons or Products) while keeping Services, Categories, and Locations completely operational, with an on-demand toggle to inspect inactive columns.
- **Tenant Modules Context ([`frontend/src/context/tenant-modules-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/tenant-modules-context.tsx))**: Exposes `modulesData`, `enabledModules`, and API actions `toggleModule()` and `updateTier()`. Manages the optimistic UI updates and validation guards.
- **Modular App Store ([`frontend/src/pages/admin/settings/modules.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/settings/modules.tsx))**: Visual marketplace allowing tenant admins to enable or disable add-on capabilities (e.g., Resident Agent, Advanced Finance, Cal.com Scheduling). Enforces tier limits with an upgrade modal when add-on quotas are exceeded.
- **Optional Google Calendar booking copy**: Business Settings manages the optional outward copy. The application calendar, schedules and time-off settings remain authoritative.
- **Responsive Layout Shell ([`frontend/src/layouts/admin-layout.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/layouts/admin-layout.tsx))**: Houses the collapsible `AppSidebar`, mobile topbar (`app-header.tsx` with plain-English **App Guide** modal via `user-guide-modal.tsx`), `<SimulationProvider>` + `<SimulationControlBar />` (rendered only when `isSandbox === true`), tenant switch indicator, user profile dropdown, `<BusinessAssistantProvider>` + `<FieldPointerOverlay />` (single global assistant without duplicate `AgentSidebar`/`GhostCursor`), `<GlobalOperationalAlarm />`, and child page routing outlet.

---

## Setup, Configuration & Dependencies

### Required Context Providers
The admin views depend on:
1. `AuthProvider` ([`src/context/auth-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/auth-context.tsx)): Injects current user info, roles (`isAdmin`, `isProvider`), and session token.
2. `TenantModulesProvider` ([`src/context/tenant-modules-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/tenant-modules-context.tsx)): Loads module licenses from `/api/admin/tenant/modules`.
3. `SimulationProvider` ([`src/context/simulation-context.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/context/simulation-context.tsx)): Probes `GET /api/admin/simulation/state` once on mount and polls only when `is_sandbox === true`.

### Key Backend Endpoints
- `GET /api/admin/tenant/modules`: Retrieves tenant tier (`starter`, `growth`, `pro`, `enterprise`, `unlimited`), quota metrics (`addon_quota`, `used_addons`), and array of registered modules.
- `POST /api/admin/tenant/modules/{key}/toggle`: Enables or disables a specific modular capability.
- `POST /api/admin/tenant/modules/tier`: Upgrades or modifies tenant plan entitlements.
- `GET /api/admin/bookings`, `PATCH /api/bookings/{id}/admin-status`, `GET /api/admin/clients`, `GET /api/admin/catalog/*`: Core business resource feeds and booking status mutations.
- `GET /api/admin/simulation/state`, `POST /api/admin/simulation/{start,pause,stop,step,reset}`, `PATCH /api/admin/simulation/config`, `GET /api/admin/simulation/checkpoints`, `POST /api/admin/simulation/checkpoints`, `POST /api/admin/simulation/checkpoints/{id}/rewind`, `DELETE /api/admin/simulation/checkpoints/{id}`: Sandbox-only Lifecycle Simulation Harness control plane and point-in-time checkpoint/rewind API.
- Google Calendar status, calendars, connect, settings and disconnect endpoints manage the optional outbound copy.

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
- **Split-Canvas Live Preview**: Designers can toggle between Multi-Step Wizard (`wizard`), Editorial Tiles (`editorial_steps`, persisted to both `settings.layout_mode` and `settings.layout` with `crimson_noir` accent support, a dark `#08080c` 2-column real-catalog tile blueprint preview, and live iframe preview with `layout=editorial_steps` dispatched to `frontend/src/pages/public/editorial-steps-booking.tsx`), and Single Page Scroll (`single_page`) modes while previewing live responsive layouts across Desktop, Tablet (768px), and Mobile (390px) viewports with instant visual feedback.
- **Relational Funnel Locks**: Pre-selecting a location, staff member, or service auto-locks that step and causes incoming clients on that public URL to bypass selection steps directly into slot scheduling.
- **Widget Distribution**: Forms can be copied as 1-click shareable public links (`/book/{slug}`), embedded responsive iframes, or modal button scripts, automatically appending `layout=editorial_steps` for Editorial Tiles forms.

### 4. Optional Google Calendar copy & BookingResponse Unwrap
- **Optional Google Calendar copy**: Business Settings handles connection, target calendar, outbound status, toggle and disconnect; no connection is required for core booking.
- **Application calendar**: Displays native bookings and does not fetch or display Google busy blocks.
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

## Booking names and client identity

The calendar records the name entered for each appointment in `Booking.client_name`; an older booking without a recorded name is shown as “Name not recorded”. Client records are selected by ID and contact details, and new client creation from the calendar requires a phone number. The shared client-name field is retained for historical data but is not updated by the client create/update or public registration/profile endpoints. Legacy clients that submit a name to those endpoints will have that name ignored; they must submit appointment names with bookings instead.

The former SMS conversation contact-rename endpoint now returns HTTP 409 because a conversation does not identify one specific booking. The staff SMS chat no longer offers that control. Use the booking-specific name control for the appointment. Existing integrations that call the old endpoint need updating.

Client profiles use a client ID and phone/contact details; the clients page does not edit a shared name. Record names on the individual booking. Legacy shared name fields are excluded from client create/update submissions and remain preserved on existing records.

Daily tally displays the name saved on each booking, with a neutral label for historical bookings without a recorded name.

Workbench thread mapping explicitly preserves the defined Thread type during live state loading.

Dashboard client lists use client IDs, and bookings without a recorded name use a neutral label.
