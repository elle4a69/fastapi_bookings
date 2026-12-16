# Admin Settings Pages (`frontend/src/pages/admin/settings/`)

## 1. Purpose & Scope

The `frontend/src/pages/admin/settings/` directory implements the tenant administration settings views for FastAPI Bookings: business identity and solo-provider/location configuration, Google Calendar OAuth 2-Way Sync add-on administration, modular feature/plan tier management, outbound webhook endpoint administration, and persisted plugin state toggles.

These pages manage tenant-level operational settings through authenticated `/api/admin/*` endpoints and React contexts (`useTenantModules`), while delegating shared UI primitives to `@/components/ui/*` and API transport to `@/lib/api`.

## 2. Architecture & Key Files

| File | Exported Component | Lines | Primary Responsibility |
| :--- | :--- | :---: | :--- |
| `business.tsx` | `BusinessSettings` | 1551 | Manages tenant business profile (including `website` / `information_url` synced with Assistant Studio), primary studio location (with `AddressAutocomplete`, `POPULAR_TIMEZONES`, client-hidden toggle), solo-provider profile/in-call/out-call travel settings, client-side WebP thumbnail compression (`createImageThumbnail`, max 400px / 120 KB), mounts `GoogleCalendarSyncCard`, and registers `BusinessSettingsAdapter` with `formAdapterRegistry` for Business Assistant form integration. |
| `google-calendar-sync-card.tsx` | `GoogleCalendarSyncCard` | 471 | Self-contained Google Calendar OAuth 2-Way Sync Add-On card mounted in `BusinessSettings`. Displays OAuth configuration/connection status, handles `?gcal=connected\|error&reason=...` OAuth callback query params, lets admins select the target Google Calendar, toggle 2-way sync, trigger manual `Sync Now`, inspect `busy_block_count` / `last_sync_error`, and disconnect. |
| `modules.tsx` | `TenantModulesPage` | 550 | Displays the tenant's subscription tier (`starter`, `growth`, `unlimited`), add-on quota progress bar, category-filtered module cards (deduplicating aliases `providers`/`packages`/`relationships_matrix`), module toggles (`toggleModule`), and plan tier upgrades (`updateTier`) via `useTenantModules()`. |
| `webhooks.tsx` | `WebhooksSettings` | 310 | Master-detail editor for tenant outbound webhook endpoints (`GET/POST/PUT/DELETE /api/admin/webhooks`), supporting event subscriptions (`AVAILABLE_EVENTS`), active/inactive toggles, and write-only signing secret entry (>= 32 characters). |
| `plugins.tsx` | `PluginsSettings` | 242 | Manages tenant-scoped persisted plugin state toggles via `GET/POST /api/admin/plugin-states` and `PUT /api/admin/plugin-states/{name}`, supporting live listing, registering/upserting plugin states, optimistic toggling with rollback + error toast on failure, and explicit load-error retry. |

## 3. Setup, Configuration & Dependencies

- **Frontend Stack**: React 19 (`react`, `react-dom`), TypeScript (`tsc -b`), Vite 8 dev server (`npm run dev` on port `7070` with `--strictPort --host`), Tailwind CSS v4, `lucide-react`, `sonner` toasts.
- **Internal Dependencies**:
  - `@/lib/api` (`apiClient` for authenticated tenant requests).
  - `@/context/tenant-modules-context` (`useTenantModules`, `TenantModuleInfo`).
  - `@/pages/admin/business-assistant/adapters/business-settings-adapter` (`BusinessSettingsAdapter`) and `registry` (`formAdapterRegistry`).
  - `@/components/ui/*` (`Card`, `Switch`, `Dialog`, `MobilePageShell`, `AddressAutocomplete`, `AutoSaveStatus`, `Skeleton`, `Badge`, `ScrollArea`, `Select`).
- **Backend Endpoints Consumed**:
  - `GET/PUT /api/admin/business-profile`
  - `GET/POST/PUT /api/admin/providers`, `GET /api/admin/providers/{id}`
  - `GET/POST/PUT /api/admin/locations`, `PUT /api/admin/locations/{id}`
  - `GET /api/admin/tenant/modules`, `POST /api/admin/tenant/modules/toggle`, `PUT /api/admin/tenant/modules/tier` (via `TenantModulesContext`)
  - `GET/POST /api/admin/webhooks`, `PUT/DELETE /api/admin/webhooks/{id}`
  - `GET/POST /api/admin/plugin-states`, `PUT /api/admin/plugin-states/{name}`
  - `GET /api/admin/integrations/google-calendar/status`, `GET /api/admin/integrations/google-calendar/calendars`, `POST /api/admin/integrations/google-calendar/connect`, `PUT /api/admin/integrations/google-calendar/settings`, `POST /api/admin/integrations/google-calendar/sync-now`, `DELETE /api/admin/integrations/google-calendar/disconnect`
- **Backend Environment Prerequisites**: Google Calendar OAuth connect requires `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` configured on the backend; when absent, `status.configured === false` and the card displays an explicit notice with a disabled connect button.

## 4. Core Workflows & Contracts

1. **Business & Solo-Operator Configuration (`business.tsx`)**:
   - Loads `/api/admin/business-profile`, `/api/admin/providers`, and `/api/admin/locations` concurrently on mount, hydrates structured address components (`parseAddressParts` / `composeAddress`), and persists edits via `PUT` or initial `POST` when creating the first provider/location.
   - Mounts `BusinessSettingsAdapter` into `formAdapterRegistry` under `'business_settings'` so Business Assistant tools can inspect or propose settings updates.
2. **Module & Quota Management (`modules.tsx`)**:
   - Prevents disabling `is_core` modules and enforces the `relationship_matrix` prerequisite (`multipleProvidersEnabled`).
   - Checks `available_addons <= 0` on non-`unlimited` tiers and opens the upgrade dialog before calling `toggleModule()`.
3. **Webhook Lifecycle (`webhooks.tsx`)**:
   - Supports creating local unsaved drafts (`id = "new_<timestamp>"`), validating 32-character minimum secrets on create or rotation, and saving via `POST /api/admin/webhooks` or `PUT /api/admin/webhooks/{id}`.
4. **Plugin State Management (`plugins.tsx`)**:
   - Loads persisted tenant plugin states from `GET /api/admin/plugin-states` and displays an explicit error banner with Retry if the request fails.
   - Allows registering or updating a plugin state via `POST /api/admin/plugin-states` (`{ name, is_enabled }`) and toggling existing entries via `PUT /api/admin/plugin-states/{name}` (`{ is_enabled }`), reverting local state and surfacing `toast.error` if the server rejects the mutation.
5. **Google Calendar 2-Way Sync Add-On (`google-calendar-sync-card.tsx`)**:
   - Mounted inside `business.tsx` for both solo and multi-provider/location layouts. On mount, inspects URL query params (`gcal=connected|error`, `reason`), displays a corresponding toast, strips those params via `window.history.replaceState`, and loads `GET /api/admin/integrations/google-calendar/status`.
   - When `configured === false`, renders a non-blocking configuration banner instructing operators to set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` and disables the Connect button.
   - When `connected === false` and `configured === true`, `Connect Google Calendar` calls `POST /api/admin/integrations/google-calendar/connect` and redirects the browser to `auth_url`.
   - When `connected === true`, loads the user's calendars (`GET .../calendars`), displays `google_account_email`, `busy_block_count`, `last_synced_at`, and any `last_sync_error` banner, and supports updating `calendar_id` or `sync_enabled` (`PUT .../settings`), triggering an immediate sync (`POST .../sync-now`), and revoking/disconnecting (`DELETE .../disconnect`).

## 5. Data Safety & Isolation

- **Write-Only Webhook Secrets (`webhooks.tsx:53-56`)**: `fetchWebhooks()` never copies a returned secret into React state—it tracks only `hasSecret: boolean` and resets `secretInput: ""` after every load and save, enforcing a 32-character minimum on creation and rotation.
- **Tenant Isolation**: All live API calls in `business.tsx`, `google-calendar-sync-card.tsx`, `modules.tsx`, `plugins.tsx`, and `webhooks.tsx` go through `apiClient`, which attaches the authenticated admin session token and active tenant context.
- **Zero OAuth Token Exposure (`google-calendar-sync-card.tsx`)**: Google OAuth access and refresh tokens remain exclusively on the backend; the frontend only reads and renders connection metadata (`google_account_email`, `calendar_id`, `sync_enabled`, `last_synced_at`, `last_sync_error`, `busy_block_count`) and redirects via backend-issued `auth_url`.
- **Client-Side Image Compression (`business.tsx:106-154`)**: Validates `file.type.startsWith("image/")`, resizes to <= 400px WebP, iteratively compresses toward 120 KB, and revokes temporary object URLs in a `finally` block.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Single-Event Payload Serialization in `webhooks.tsx:87`**: Although the UI renders multi-select checkboxes (`AVAILABLE_EVENTS`) and tracks `events: string[]`, `handleSave()` sends only `event: webhook.events[0] || "booking.created"` (a single event string) to `/api/admin/webhooks`, silently dropping any second or subsequent selected events.
- **Swallowed Initial Load Errors in `business.tsx:466-468`**: Initial `GET` requests for `/api/admin/business-profile`, `/api/admin/providers`, and `/api/admin/locations` attach `.catch(() => null)`, which can mask backend failures as empty forms instead of surfacing an explicit load error banner.

## 7. Verification & Testing Commands

Run frontend typecheck, production build, and lint from `f:\Projects\fastapi_bookings\frontend`:

```bash
cd frontend
npx tsc -p tsconfig.app.json --noEmit
npm run build
npm run lint
```

Run related backend tests for modules and webhooks from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_tenant_modules.py tests/test_webhook_safety.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path frontend/src/pages/admin/settings/README.md
```
