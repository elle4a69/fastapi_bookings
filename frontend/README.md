# FastAPI Bookings — Frontend Application & PWA

The `frontend/` directory contains the modern Single Page Application (SPA) and Progressive Web App (PWA) for **FastAPI Bookings** built with React 18, TypeScript, Vite, Tailwind CSS, and Radix UI / Shadcn primitives.

---

## 1. Purpose & Scope

The frontend provides the complete client and administrative interface across multiple operational surfaces:
1. **Admin Workspace** (`/admin`, `/admin/dashboard`, `/admin/calendar`, `/admin/bookings`, etc.): Comprehensive staff and management control center.
2. **Practitioner Portal** (`/admin/my-schedule`, `/admin/my-jobs`, `/admin/my-profile`): Role-scoped self-service for individual providers.
3. **Client Self-Service Portal** (`/portal`): Passwordless appointment reschedule, cancellation, and dispute lodging.
4. **Public Single-Page Website** (`/site`): Multi-theme tenant website with embedded booking and chat widget.
5. **Umbrella Directory & Geo-Radius Marketplace** (`/directory`): Search and triage nearby clinics with geospatial discovery.
6. **Messaging Operations Workspace** (`/admin/sms-assistant`): Tenant-scoped SMS inbox, draft moderation, arrivals chime, synthetic simulator, and diagnostics.
7. **Assistant Studio** (`/admin/assistant-studio`): Unified prompt lab, model orchestration, and knowledge curation governance.

This module deliberately avoids direct SQL or database mutations, mock network fallbacks in production paths (Rule 3), or treating client-side browser state as the authority for availability or bookings.

---

## 2. Architecture & Key Files

```
frontend/
├── public/                      # PWA icons, manifest, favicon, apple-touch-icon
├── src/
│   ├── components/              # App header, sidebar, navigation, iOS install prompt
│   │   └── ui/                  # Shadcn primitives, MobilePageShell, ResponsiveDataTable
│   ├── context/                 # AuthContext, ClientPortalContext, TenantModulesContext, TranslationContext
│   ├── layouts/                 # AdminLayout with responsive padding & safe-area insets
│   ├── lib/                     # Axios API client, utils, auth tokens
│   ├── pages/                   # Admin, Portal, and Public route components
│   │   ├── admin/               # Admin dashboard, calendar, catalog, SMS, assistant studio, isolated GPT-Live voice page
│   │   ├── portal/              # Client self-service portal
│   │   └── public/              # Public booking flow and directory
│   ├── App.tsx                  # Main router and lazy route configurations
│   ├── main.tsx                 # React entrypoint & PWA service worker registration
│   └── index.css                # Tailwind base styles and theme tokens
├── vite.config.ts               # Vite build config with vite-plugin-pwa
└── package.json                 # Dependencies and build scripts
```

### Key Files:
- [src/App.tsx](file:///f:/Projects/fastapi_bookings/frontend/src/App.tsx): Root application routing tree, providers setup (`ThemeProvider`, `TranslationProvider`, `TenantModulesContext`, `AuthContext`), and lazy-loaded page routes.
- [src/lib/api.ts](file:///f:/Projects/fastapi_bookings/frontend/src/lib/api.ts): Axios API client configured with request interceptors for JWT injection, multi-tenant headers (`X-Tenant`), and global error handling.
- [src/context/auth-context.tsx](file:///f:/Projects/fastapi_bookings/frontend/src/context/auth-context.tsx): Manages authentication tokens, tenant administrative profiles, and permission roles.
- [src/context/TranslationContext.tsx](file:///f:/Projects/fastapi_bookings/frontend/src/context/TranslationContext.tsx): Dynamic industry terminology resolution hook (`useTranslation` / `useTerminology`).
- [src/context/tenant-modules-context.tsx](file:///f:/Projects/fastapi_bookings/frontend/src/context/tenant-modules-context.tsx): Single source of truth for modular tenant feature switches.
- [src/components/ui/address-autocomplete.tsx](file:///f:/Projects/fastapi_bookings/frontend/src/components/ui/address-autocomplete.tsx): Standardized typeahead address resolution with geocoding badges.

---

## 3. Setup, Configuration & Dependencies

### Prerequisites & Installation
- **Node.js**: Version 18+ LTS or 20+ LTS
- **Package Manager**: `npm` (v9+) or `pnpm`

```bash
cd frontend
npm install
```

### Environment Configuration
The frontend uses Vite environment variables defined in `.env` or `.env.local` (see `frontend/.env.example`):
```dotenv
VITE_GOOGLE_CLIENT_ID=
VITE_ENABLE_LOCAL_AUTH_BYPASS=false
VITE_DEV_TENANT=
```
- `VITE_GOOGLE_CLIENT_ID`: Google OAuth client ID for admin Google Sign-In.
- `VITE_ENABLE_LOCAL_AUTH_BYPASS`: Must be explicitly set to `true` (only honored when `import.meta.env?.DEV === true` on `localhost`/`127.0.0.1` and no real stored token is present) to emit the local development bypass token. Defaults to fail-closed.
- `VITE_DEV_TENANT`: Optional local-development-only tenant slug fallback on `localhost`/`127.0.0.1` in Vite `DEV` mode. Quick tunnels (`*.trycloudflare.com`) and production hosts never receive a hardcoded fallback tenant.

### Development Server & Proxy (`vite.config.ts`)
- **Canonical Vite Dev Port**: `7070` (`strictPort: true`, `host: true`, `allowedHosts: true`).
- **API & WebSocket Reverse Proxy**: Forwards `/api` requests (with `changeOrigin: true` and `ws: true`) to `http://localhost:7080` (overridable via `VITE_API_PROXY_TARGET`).

### Build Tooling & Core Libraries
- **Vite 5**: Blazing-fast HMR and ESM bundling.
- **React 18 & React Router 6**: Component architecture and declarative routing.
- **Tailwind CSS & PostCSS**: Utility-first CSS styling with custom theme CSS variables.
- **Lucide React & Radix UI**: Accessible UI component primitives and iconography.
- **Axios**: HTTP communication layer with backend FastAPI services.

---

## 4. Core Workflows & Contracts

### 4.0 Development Supervisor V2

`/admin/coding-cockpit-v2` is a separate native Control Centre planning
surface. It uses only the V2 facade and an actual signed-in tenant admin
context; it has no localhost/demo/tunnel identity fallback. It can create and
approve bounded planning records with explicit confirmation, current-version
preconditions, and server idempotency, but cannot execute, dispatch, approve a
run, collect evidence, or issue a verdict. See
[the module README](src/pages/admin/codex-supervisor/README.md).

### 4.1 Mobile-First & PWA Standards
- **Standalone PWA**: Configured with `display: 'standalone'` in `manifest.webmanifest`. Includes automatic update service worker (`sw.js`).
- **44x44px Touch Targets**: All buttons, inputs, switches, and navigation triggers adhere to the 44px minimum tap height in standard touch views.
- **Traditional Hamburger Menu**: The mobile header explicitly renders a visible, touch-safe `Menu` icon with direct sidebar toggle.
- **Column Visibility Picker**: `ResponsiveDataTable` lets users customize displayed columns on small screens to eliminate horizontal scrolling.
- **Compact Density Mode (`density="compact"`)**:
  - `MobilePageShell`: Supports `density="compact"` to reduce vertical margins, header gap, and title scale.
  - `ResponsiveDataTable`: Reduces padding and header height, increasing above-the-fold record density by ~50%.
- **Calendar Viewport Optimization**:
  - `CalendarPage` consolidates 3 stacked header tiers (~174px) into 2 clean, high-density bars (~76px total), reclaiming 80px–100px of vertical space.

### 4.2 Multi-Palette Luxury Themes & Glassmorphism
- **Midnight Executive (`midnight`)**: Deep navy-slate background (`oklch(0.12 0.025 258)`), cold slate cards, electric blue accents (`#3b82f6`).
- **Emerald Luxe (`emerald`)**: Obsidian black base with dark forest undertones, cold obsidian-slate cards, vibrant jewel emerald accents (`oklch(0.66 0.20 155)`).
- **BookMe Crimson (`crimson`)**: Velvet crimson and magenta styling (`oklch(0.52 0.24 350)` light / `oklch(0.62 0.24 350)` dark).
- **Logto Violet (`logto`)**: Signature Electric Purple & Obsidian Dark aesthetic inspired by Logto (`#6c47ff` / `oklch(0.58 0.26 278)` light / `oklch(0.66 0.25 278)` dark, cool paper light base `oklch(0.985 0.005 278)`, deep obsidian slate dark mode `oklch(0.12 0.02 278)`, sleek dark card surfaces `oklch(0.16 0.025 278)`).
- **Glassmorphic Utilities**: `.glass-panel` (16px backdrop blur, subtle borders), `.glass-card` (12px blur), `.glass-surface` (translucent background).

### 4.3 Modular Tenant Feature Controls (`/admin/settings/modules`)
Authority for optional tenant capabilities:
1. `multiple_providers`: Toggle between Solo Practitioner mode and Multi-Provider staff operations.
2. `locations`: Toggle between Single Studio and Multi-Location branch management.
3. `categories`: Hierarchical service categories vs. flat catalog.
4. `products`: Retail products and checkout upsells.
5. `addons`: Additional service options and packages.
6. `relationship_matrix`: 6-column interactive matrix strictly requiring `multiple_providers` to be active.

### 4.4 Assistant Studio Governance (`/admin/assistant-studio`)
The Knowledge Curator UI (`knowledge-curator-tab.tsx`) provides 4 dedicated interfaces for AI oversight:
- **Screen A (Learning Pipeline Flow)**: 6-stage interactive visualizer tracking events from raw conversation turns to runtime prompts.
- **Screen B (Epistemic Graph Canvas)**: Scalable Vector Graphics (SVG) ontological node-link diagram rendering active knowledge relationships (`PREFERS`, `AVOIDS`, `SUPERSEDES`).
- **Screen C (Knowledge Ledger)**: Paginated administrative CRUD table enforcing immutable fact supersession.
- **Screen D (Provenance Lifecycle Drawer)**: Radix sheet drawer for deep inspection of memory lineage, PII sanitization audits, and Graphiti projection states.

---

## 5. Data Safety & Isolation

- **Zero-Mock & Fail-Closed Compliance (Rule 3)**: In strict adherence to AGENTS.md Rule 3, no fake states, synthetic delays, or silent mock fallbacks exist in production UI code. Every action connects directly to real backend API endpoints and fails closed with explicit error banners/toasts on network or API failures.
- **Tenant Scope & Auth Fail-Closed Enforcement**: All API requests transmit the authenticated tenant context via stored tokens (`X-Token`) and host-derived `X-Tenant` headers. `AuthContext` initializes `user = null` and `role = null` until `/api/admin/auth/me` succeeds, and `getAdminAccessToken()` fails closed unless a real stored token exists or local dev bypass is explicitly opted in via `VITE_ENABLE_LOCAL_AUTH_BYPASS=true` in Vite `DEV` mode on localhost.
- **Client Storage Sanitization**: Auth tokens stored in `localStorage` or session cookies are cleared on logout, 401 unauthorized responses, or tenant switching.
- **PII Leakage Prevention**: Customer input fields (phone numbers, addresses) are validated client-side and sanitized before rendering in public views.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Mobile Safari Safe Area Insets**: iOS notch areas require `env(safe-area-inset-top)` and `env(safe-area-inset-bottom)` tuning on deep bottom sheet dialogs.
- **High Latency Graph Rendering**: On large knowledge graphs (>500 nodes), SVG rendering in the epistemic canvas should be transitioned to HTML5 Canvas or WebGL.
- **Bundle Size Optimization**: Heavy third-party dependencies (Mapbox GL, Lucide React icons) benefit from ongoing route-level code splitting and dynamic imports.

---

## 7. Verification & Testing Commands

To verify and test the frontend application:

```bash
# 1. Run Node.js unit tests for frontend navigation modules
npm test

# 2. Run TypeScript strict type-check without emitting output
npx tsc --noEmit

# 3. Run production build bundle verification
npm run build

# 4. Preview local production build
npm run preview

# 5. Run headless browser console and network failure verification gate
python ../scripts/verify_zero_console_errors.py
```

Frontend TypeScript uses DOM iterable types for browser collections; media upload tests exercise invalid null input at runtime.


The website chat widget retains its session token in memory and supplies it in a header when continuing a chat; a failed send is reported rather than claimed delivered.

Website chat sessions are held only in page memory; refreshing or closing the page starts a new conversation. Visitor contact supplied to website chat appears only in the staff SMS inbox as explicitly unverified information and is never assigned as client identity. The website-chat browser journey and broad console/network gate still require verification.

### Arrival acknowledgement ordering

The global operational alarm retains a bounded current-browser-session set of acknowledged or closed arrival IDs, so a delayed activation for that arrival does not restart the alarm. It applies only to arrival activation, deferral and repeat events; it does not suppress later arrival messages, voice signals or reusable workflow-case alerts. The server drops already-acknowledged captured alerts at dispatch and suppresses recent duplicate delivery IDs per connected broker. Pub/Sub is not a replayable queue and a workflow acknowledgement can still race a late alert; staff review messages remain in the appointment-workflow thread when opened.
