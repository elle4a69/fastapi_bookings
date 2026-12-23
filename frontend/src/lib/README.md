# Shared frontend libraries

## Purpose & Scope

This directory contains shared browser utilities: the authenticated API client
and tenant-host resolver (`api.ts`), the typed Lifecycle Simulation Harness API
client (`simulation-api.ts`), the privacy-safe frontend telemetry forwarder
(`telemetry.ts`), the Tailwind class-name merge helper (`utils.ts`), arrival
status badge derivation (`arrival-status-badges.ts`), and multi-tenant booking
totals & admin-status helpers (`booking-totals.ts`). It does not own backend
authentication, tenant membership, booking mutations, or Cloudflare
configuration.

## Architecture & Key Files

- `api.ts`: same-origin HTTP requests, tenant headers, token handling, and safe
  session/error navigation.
- `simulation-api.ts`: strongly typed API client, virtual-clock timezone
  formatters, and checkpoint size formatter for
  `/api/admin/simulation/{state,start,pause,stop,step,config,reset}` and
  `/api/admin/simulation/checkpoints` (`GET`, `POST`, `POST /{id}/rewind`,
  `DELETE /{id}`) built on `apiClient`.
- `api.test.ts`: regression tests for hostname classification, header selection,
  fail-closed local auth bypass, fail-closed quick-tunnel tenant handling,
  logout, and error handling.
- `telemetry.ts`: privacy-safe frontend telemetry forwarder posting structural
  error metadata and Web Vitals to `/api/public/diagnostics/telemetry` while
  stripping query strings, hashes, and PII.
- `telemetry.test.ts`: unit tests verifying route sanitization and telemetry
  payload safety.
- `arrival-status-badges.ts`: pure helper computing persistent `ARRIVED` badges
  (`confirmed_arrived === true`) alongside session lifecycle badges
  (`WAITING (IN-ROOM DEFERRED)`, `ACTIVE`, `ACKNOWLEDGED`, `INVITED`, `CLOSED`,
  `EXPIRED`) for the Arrivals board.
- `booking-totals.ts`: pure multi-tenant helper computing `Gross`, `Extras`,
  `Net`, `40% Net`, `formatAudAmount()`, and `AdminBookingStatus` derivation for
  the Calendar modal, Bookings list totals bar, and Daily Tally page.
- `utils.ts`: exports `cn(...inputs)` combining `clsx` and `tailwind-merge` for
  deterministic Tailwind CSS class merging across Shadcn/Radix UI components.
- The login page and client portal reuse `getActiveTenantFromHost`; admin requests
  reuse `getAuthenticatedAdminHeaders`.

## Setup, Configuration & Dependencies

Use the existing frontend Node/TypeScript toolchain and `package.json` commands.
API traffic is same-origin; the existing Vite development proxy forwards `/api`
to the configured backend. Optional local-development environment variables
(declared in `frontend/.env.example`, read via optional chaining on
`import.meta.env` so Node's native test runner does not crash):

- `VITE_ENABLE_LOCAL_AUTH_BYPASS`: set to `true` only when explicitly opting
  into the `local-development-bypass` token in Vite `DEV` mode on
  `localhost`/`127.0.0.1` (defaults to fail-closed).
- `VITE_DEV_TENANT`: optional local-development-only tenant slug fallback used
  by `getAuthenticatedAdminHeaders()` only when `import.meta.env?.DEV === true`
  on `localhost`/`127.0.0.1`.

## Core Workflows & Contracts

Tenant-style hosts such as `tenant.localhost` and `tenant.example.com` retain
their existing tenant-label interpretation. Cloud Run (`*.run.app`) and exact
`*.trycloudflare.com` routing hostnames are not interpreted as tenant slugs and
do not receive a hardcoded `simplydemo` fallback; `getActiveTenantFromHost()`
and `getAuthenticatedAdminHeaders()` fail closed (`X-Tenant` omitted) unless a
permitted tenant hostname is used or `VITE_DEV_TENANT` is configured in Vite
`DEV` mode on `localhost`/`127.0.0.1`.

`getAdminAccessToken()` returns a real stored `localStorage` token first
(clearing the retired `mock-admin-token` if present) and otherwise fails closed
(`null`) unless all of the following hold: not on `/login`,
`disable_local_auth_bypass !== 'true'`, `import.meta.env?.DEV === true`,
`import.meta.env?.VITE_ENABLE_LOCAL_AUTH_BYPASS === 'true'`, and the host is
`localhost` or `127.0.0.1`.

The suffix comparison uses a domain boundary, not a substring: a host such as
`tenant.trycloudflare.com.example.com` retains its normal tenant interpretation.
Case and a trailing DNS dot are normalised by the existing resolver.

## Data Safety & Isolation

A tenant selector is not authentication or authorisation. Backend token,
tenant-membership and role checks remain authoritative and unchanged. Both
`getAdminAccessToken()` and `getAuthenticatedAdminHeaders()` fail closed by
default: localhost sessions do not auto-bypass authentication without explicit
`DEV` + `VITE_ENABLE_LOCAL_AUTH_BYPASS=true` opt-in, and quick tunnels
(`*.trycloudflare.com`) receive neither the local auth bypass nor a hardcoded
`simplydemo` tenant header. Do not log tokens or request credentials.

## Known Issues, Edge Cases & Outstanding Work

- `VITE_DEV_TENANT` is strictly a local-development fallback on `localhost` /
  `127.0.0.1` in Vite `DEV` mode; production and preview deployments must use a
  real tenant subdomain (e.g., `tenant.<base-domain>`).
- Google sign-in still requires the exact public origin registered on the
  existing OAuth client. Temporary tunnel URLs can change on restart.
- `api.ts` uses optional chaining on `import.meta.env` so `node --test` (where
  `import.meta.env` is `undefined`) executes cleanly in fail-closed mode.

## Verification & Testing Commands

From `frontend/`:

```powershell
node --experimental-strip-types --test src/lib/api.test.ts src/lib/telemetry.test.ts
npm test
npm run build
```

From the repository root:

```powershell
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path frontend/src/lib/README.md
```

Runtime checks confirm `getActiveTenantFromHost()` returns `null` for
`*.trycloudflare.com` and bare `localhost`, `getAuthenticatedAdminHeaders()`
omits `X-Tenant` when no valid tenant host or `DEV` `VITE_DEV_TENANT` is set,
and an anonymous `/api/admin/auth/me` request remains HTTP 401. Do not use real
account credentials or create business records for this check.

### Arrival alert ordering

`arrival-alert-order.ts` provides a bounded current-session acknowledgement/closure tombstone for delayed arrival activation events. It leaves later arrival messages and workflow-case alerts untouched. Run `node --experimental-strip-types --test src/lib/arrival-alert-order.test.ts`.
