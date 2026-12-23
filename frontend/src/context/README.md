# Frontend React Context Providers (`frontend/src/context/`)

## 1. Purpose & Scope

The `frontend/src/context/` directory holds the 5 application-wide React Context providers and custom hooks that manage admin authentication state, client-portal OTP sessions, tenant module entitlements, sandbox lifecycle simulation state, and localized industry terminology across the Vite/React frontend.

These providers wrap page trees, coordinate initial hydration against backend `/api/admin/*`, `/api/portal/*`, and `/api/public/*` endpoints, and expose memoized helper methods to components. Low-level HTTP transport and token storage helpers live in `@/lib/api`.

## 2. Architecture & Key Files

| File | Lines | Exported Provider & Hook(s) | Primary Responsibility |
| :--- | :---: | :--- | :--- |
| `auth-context.tsx` | 106 | `AuthContext`, `AuthProvider`, `useAuth` (types `UserRole`, `AuthUser`) | Hydrates `/api/admin/auth/me` fail-closed (`user: null`, `role: null` when unauthenticated or on error) and exposes `user`, `role` (`UserRole | null`), `provider_id`, role flags (`isOwner`, `isManager`, `isProvider`, `isPlatformOwner`), and `refreshUser()`. |
| `client-portal-context.tsx` | 222 | `ClientPortalProvider`, `useClientPortal` (type `ClientProfile`) | Manages passwordless OTP authentication (`/api/portal/auth/send-otp`, `/api/portal/auth/verify-otp`), hydrates `/api/portal/me`, resolves `tenantSlug` via `getActiveTenantFromHost()`, and exposes a scoped `clientApi()` fetch wrapper sending `X-Token` and `X-Tenant` headers. |
| `simulation-context.tsx` | 435 | `SimulationProvider`, `useSimulation` (type `SimulationContextValue`) | Probes `GET /api/admin/simulation/state` once on authenticated admin mount; stops polling and makes zero checkpoint calls when `is_sandbox === false`; polls every 2.5s (`running`) or 10s (`paused`/`stopped`) on sandbox tenants, hydrates `checkpoints`, and exposes `start`, `pause`, `stop`, `step`, `updateConfig`, `reset`, `createCheckpoint`, `rewindCheckpoint`, `deleteCheckpoint`, and `refresh` with `sonner` toasts (including explicit `409 Conflict` and `413 Payload Too Large` handling). |
| `tenant-modules-context.tsx` | 254 | `TenantModulesProvider`, `useTenantModules` (types `TenantModuleInfo`, `EntitlementSnapshotInfo`, `TenantModulesData`, `TenantModulesContextType`) | Fetches `/api/admin/tenant/modules`, evaluates boolean/numeric/expiring entitlements (`checkEntitlement`), resolves module aliases (`multiple_providers`/`providers`, `addons`/`packages`, `relationship_matrix`/`relationships_matrix`), and exposes `toggleModule()` and `updateTier()`. |
| `TranslationContext.tsx` | 154 | `TranslationProvider`, `useTranslation`, `useTerminology`, `DEFAULT_TERMINOLOGY` | Fetches `/api/public/translations`, exposes `t(key, fallback?)` for tenant-customized domain nouns (e.g., `client`, `provider`, `booking`, `service`, `location`), and updates settings via `PUT /api/admin/translations`. |

## 3. Setup, Configuration & Dependencies

- **Frontend Stack**: React 19 (`createContext`, `useContext`, `useEffect`, `useState`, `useCallback`, `useMemo`), TypeScript (`~6.0.2`), Vite 8 (`npm run dev` on port `7070`).
- **Internal Dependencies**:
  - `@/lib/api`: `apiClient`, `ApiError`, `getAdminAccessToken`, `getClientAccessToken`, `setClientAccessToken`, `clearClientAccessToken`, `getActiveTenantFromHost`.
  - `@/lib/simulation-api`: typed simulation harness client functions and payload interfaces consumed by `simulation-context.tsx`.
- **Browser Storage Keys Accessed**:
  - `localStorage.getItem/setItem('client_portal_client')` in `client-portal-context.tsx` (in addition to token keys managed by `@/lib/api`).
- **Backend Endpoints Consumed**:
  - `GET /api/admin/auth/me`
  - `GET /api/portal/me`, `POST /api/portal/auth/send-otp`, `POST /api/portal/auth/verify-otp`
  - `GET /api/admin/tenant/modules`, `POST /api/admin/tenant/modules/toggle`, `PUT /api/admin/tenant/modules/tier`
  - `GET /api/admin/simulation/state`, `POST /api/admin/simulation/{start,pause,stop,step,reset}`, `PATCH /api/admin/simulation/config`, `GET /api/admin/simulation/checkpoints`, `POST /api/admin/simulation/checkpoints`, `POST /api/admin/simulation/checkpoints/{id}/rewind`, `DELETE /api/admin/simulation/checkpoints/{id}`
  - `GET /api/public/translations`, `PUT /api/admin/translations`

## 4. Core Workflows & Contracts

1. **Admin Session Hydration (`AuthProvider`)**:
   - Initializes `user` to `null` (never fabricating a role from client-side JWT decoding) and calls `GET /api/admin/auth/me` when `getAdminAccessToken()` returns a token.
   - Fails closed (`setUser(null)`, `role = null`, `isOwner = false`) when no token is present or `/api/admin/auth/me` fails. Calling `useAuth()` outside `AuthProvider` likewise returns `{ user: null, role: null, isOwner: false, ... }`.
2. **Client Portal OTP Flow (`ClientPortalProvider`)**:
   - `sendOtp(phoneOrEmail)` posts to `/api/portal/auth/send-otp`.
   - `verifyOtp(phoneOrEmail, code)` posts to `/api/portal/auth/verify-otp`, stores the returned `access_token` via `setClientAccessToken()`, caches `client` in `localStorage`, and sets `isAuthenticated = !!clientToken && !!client`.
   - `clientApi()` attaches `X-Token` (when present) and `X-Tenant: <tenantSlug>` to every portal request and throws `Error(resData.detail)` on non-2xx responses.
3. **Entitlement & Module Gating (`TenantModulesProvider`)**:
   - `isModuleEnabled()` checks prerequisite entitlements when `modulesData.entitlements` is present (`sms_assistant` requires `sms.enabled`; `multiple_providers` requires `providers.max >= 2`; `locations` requires `locations.max >= 2`; `relationshipMatrixEnabled` requires both `relationship_matrix` and `multipleProvidersEnabled`).
   - `toggleModule()` and `updateTier()` mutate server state and immediately call `refreshModules()` to synchronize quotas and flags.
4. **Terminology Lookup (`TranslationProvider`)**:
   - `t(key, fallback)` resolves normalized lowercase `terminology[key]`, then exact `terminology[key]`, then `fallback`, then `DEFAULT_TERMINOLOGY[normalizedKey]`, then `key`.
5. **Sandbox Simulation State, Checkpoints & Polling (`SimulationProvider`)**:
   - Mounted inside `AdminLayout` so `AppSidebar`, `SimulationControlBar`, and `/admin/simulation-harness` share a single state source with zero duplicate requests.
   - Issues one `GET /api/admin/simulation/state` probe after admin auth resolves. When `is_sandbox === false`, sets `isSandbox = false`, clears `checkpoints`, makes zero `/checkpoints` requests, and schedules no timers.
   - When `is_sandbox === true`, hydrates `checkpoints` via `GET /api/admin/simulation/checkpoints` alongside state refreshes, polls every `2500ms` while `session.status === "running"` and `10000ms` otherwise (pausing when the tab is hidden and guarding against overlapping in-flight requests), exposes `createCheckpoint`, `rewindCheckpoint`, and `deleteCheckpoint`, and surfaces API errors (including `409 Conflict` when a tick is mid-flight and `413 Payload Too Large` when a snapshot exceeds the size cap) via `sonner` toasts.

## 5. Data Safety & Isolation

- **Header-Based Tenant Scoping**: `ClientPortalProvider` attaches `X-Tenant` derived from the active host on every portal request, and `AuthProvider`/`TenantModulesProvider`/`TranslationProvider` route all calls through `apiClient`.
- **Token Clearing on Auth Failure**: `ClientPortalProvider.refreshClient()` clears the stored client token (`clearClientAccessToken()`) and resets state if `/api/portal/me` fails.
- **Server-Side Authorization Mandate**: Client-side role flags (`isOwner`, `isPlatformOwner`) and module flags (`isModuleEnabled`) control UI visibility only; backend routes must remain authoritative for RBAC and entitlement enforcement.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Stale PII in `localStorage` on Portal Logout (`client-portal-context.tsx:56`, `130`, `176`, `188-192`)**: `ClientPortalProvider` caches `ClientProfile` PII (name, email, phone, address) in `localStorage` under `"client_portal_client"`, and `logout()` clears only the access token via `clearClientAccessToken()` without removing `"client_portal_client"`.
- **Hardcoded Fallback Tenant Slug (`client-portal-context.tsx:66`)**: `tenantSlug` defaults to `"simplydemo"` when `getActiveTenantFromHost()` returns empty, which can silently route requests to a demo tenant if host resolution fails.
- **Silent Fallback Defaults Before/On Load Failure (`tenant-modules-context.tsx:59-64`, `117-119`; `TranslationContext.tsx:64-68`, `136-149`)**: `TenantModulesProvider` exposes `DEFAULT_CORE_MODULES` (`dashboard`, `calendar`, `bookings`, `website`) before load completes or on error; `TranslationProvider` silently falls back to `DEFAULT_TERMINOLOGY` on fetch failure or when `useTranslation()` is invoked outside a provider.

## 7. Verification & Testing Commands

Run frontend unit tests, TypeScript build, and linter from `f:\Projects\fastapi_bookings\frontend`:

```bash
cd frontend
npm test
npm run build
npm run lint
```

Run related backend auth, module, and translation contract tests from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_auth_contract.py tests/test_tenant_modules.py tests/test_tenant_translations.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path frontend/src/context/README.md
```

The client portal context passes provider ID when requesting a phone challenge and passes both provider ID and challenge ID when verifying it. It stores only the issued access token and profile; codes are not persisted by the context. Legacy portal tokens are rejected.
