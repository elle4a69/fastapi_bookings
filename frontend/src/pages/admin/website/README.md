# Admin Website Builder Review & Publication Gate (`frontend/src/pages/admin/website/`)

## 1. Purpose & Scope

The `frontend/src/pages/admin/website/` directory provides the diffing, staleness detection, rebasing, review drawer UI, and owner-only publication gate for the admin Website Builder and Business Assistant website proposal workflow.

Its scope covers comparing current draft website configurations against proposed AI or manual edits, preventing stale or unauthorized automated publications, rendering a before/after review sheet with revision rollback controls, and executing two-phase owner publication confirmation calls. The main Website Builder editor page (`frontend/src/pages/admin/website.tsx` — supporting `editorial_noir` / `crimson_noir`, Header Admin Login toggle, Hero eyebrow, Portrait Gallery up to 8 photo/video slots, and real Booking Form selector backed by `GET /api/admin/booking-forms`) and public website renderers (`@/pages/public/website-page` and `@/pages/public/editorial-noir-website`) live outside this directory.

## 2. Architecture & Key Files

| File | Lines | Primary Exports & Responsibility |
| :--- | :---: | :--- |
| `proposal-diff.ts` | 381 | Pure TypeScript diffing and rebasing engine: `computeWebsiteDiff()`, `isProposalStale()`, `rebaseProposalOnCurrentConfig()`, `SECTION_TITLES`, `FIELD_LABELS`, and types `FieldDiff`, `SectionDiff`, `ProposalDiffResult`. |
| `publication-gate.ts` | 164 | Security and owner-publication enforcement module: `validatePublicationGate()`, `executeOwnerPublishProposal()`, `executeOwnerPublishToggle()`, and types `PublicationGateCheckOptions`, `PublicationGateValidationResult`, `PublishProposalResult`. |
| `proposal-review-drawer.tsx` | 579 | Slide-over `Sheet` component `ProposalReviewDrawer` (with types `ProposalDetail`, `WebsiteRevisionItem`, `ProposalReviewDrawerProps`) displaying section-filtered before/after diffs, stale-proposal warnings with re-sync action, draft apply, owner publish confirmation, and revision history rollback. |
| `proposal-diff.test.ts` | Unit tests | Node native test runner suite verifying `computeWebsiteDiff`, `isProposalStale`, and `rebaseProposalOnCurrentConfig`. |
| `publication-gate.test.ts` | Unit tests | Node native test runner suite verifying `validatePublicationGate` and owner-only / non-automated publication enforcement. |

## 3. Setup, Configuration & Dependencies

- **Frontend Stack**: React 19, TypeScript (`~6.0.2`), Vite 8 (`npm run dev` on port `7070`), Node.js native test runner with `--experimental-strip-types` (`npm test`).
- **Internal Dependencies**:
  - `../../../lib/api.ts` (`apiClient`, imported with explicit `.ts` extension in `publication-gate.ts` for Node `--experimental-strip-types` test compatibility).
  - `@/pages/public/website-page` (`WebsiteConfigData` type).
  - `@/components/ui/sheet`, `@/components/ui/button`, `@/components/ui/badge`, `@/components/ui/tabs`, `lucide-react`.
- **Backend Endpoints Consumed (`publication-gate.ts` & `website.tsx`)**:
  - `POST /api/business-assistant/website/proposals/{proposalId}/request-publish` (Phase 1: issues `confirmation_token`).
  - `POST /api/business-assistant/website/proposals/{proposalId}/publish` (Phase 2: submits `{ confirmation_token }` under owner credentials).
  - `POST /api/admin/website/publish` (direct header toggle with `{ is_published: boolean }`).
  - `GET /api/admin/booking-forms` (populates the native Booking Form `<select>` in `website.tsx` bound to `sections_data.booking.booking_form_slug`).

## 4. Core Workflows & Contracts

1. **Section-Aware Diffing (`computeWebsiteDiff`)**:
   - Accepts `currentConfig` and `proposedPayload` (supporting wrapped `.sections_data`, `.content_payload.sections_data`, or direct section keys).
   - Compares 9 standard sections (`hero`, `about`, `services`, `gallery`, `booking`, `testimonials`, `contact`, `footer`, `chat_widget`) plus any dynamic section keys, `styling` (`template_id`, `theme_id`, `custom_colors`), and `seo` (`seo_title`, `seo_description`), classifying field changes as `'added' | 'modified' | 'removed'`.
2. **Stale Proposal Detection & Rebasing (`isProposalStale`, `rebaseProposalOnCurrentConfig`)**:
   - Marks a proposal stale if `proposal.expected_version !== currentWebsite.version`, `currentWebsite.version > proposal.version`, `currentWebsite.hasUnsavedChanges` is `true`, or `currentWebsite.updated_at` is more than 500 ms newer than `proposal.created_at`.
   - `rebaseProposalOnCurrentConfig()` merges proposed section updates per section onto the latest `currentConfig`.
3. **Two-Phase Owner Publication Gate (`validatePublicationGate`, `executeOwnerPublishProposal`)**:
   - Rejects with structured error codes: `AUTOMATED_ATTEMPT_BLOCKED`, `UNAUTHORIZED_ROLE`, `STALE_PROPOSAL`, or `INVALID_PROPOSAL`.
   - When permitted, requests a signed `confirmation_token` from `/request-publish` and submits it to `/publish`. Direct toggling via `executeOwnerPublishToggle()` similarly blocks automated and non-owner callers before posting to `/api/admin/website/publish`.

## 5. Data Safety & Isolation

- **Prohibition of Automated Publishing**: `validatePublicationGate()`, `executeOwnerPublishProposal()`, and `executeOwnerPublishToggle()` explicitly block `isAutomated: true` calls so voice agents, LiveKit RPC commands, or background scripts cannot publish live website changes without direct manual owner confirmation.
- **Stale Overwrite Protection**: Publishing a stale proposal is blocked in both the drawer UI (`handleApprovePublish`) and `validatePublicationGate()`, requiring explicit re-sync against the latest website version first.
- **Backend Authority**: Client-side `isOwner` checks provide UI-layer defense-in-depth; server-side owner RBAC and confirmation-token verification on `/api/business-assistant/website/proposals/*` and `/api/admin/website/publish` remain authoritative.

## 6. Known Issues, Edge Cases & Outstanding Work

- **Shallow Section Overwrite in `ProposalReviewDrawer.handleApplyToDraft` (`proposal-review-drawer.tsx:142-151`)**: Applying a proposal to the local draft spreads `proposedPayload.sections_data` at the top section level rather than calling `rebaseProposalOnCurrentConfig()`. A partial section proposal (e.g., updating only `hero.headline`) can overwrite unspecified sibling fields in that section, and top-level `seo_title`, `seo_description`, and `custom_colors` are not merged in `handleApplyToDraft`.
- **Key-Order-Sensitive Object Equality (`proposal-diff.ts:85-87`)**: `areValuesEqual()` compares objects via `JSON.stringify(a) === JSON.stringify(b)`, which can report false-positive modifications when identical objects have keys in different orders.
- **Logical-OR Coalescing in `rebaseProposalOnCurrentConfig` (`proposal-diff.ts:374-378`)**: Uses `||` instead of nullish coalescing (`??`), preventing a proposal from intentionally clearing `seo_title`, `seo_description`, `template_id`, or `theme_id` with an empty string.
- **Client-Side `isOwner` Dependency on `useAuth()`**: Callers passing `isOwner` from `frontend/src/context/auth-context.tsx` inherit its null-user `'owner'` default bug (documented in `frontend/src/context/README.md`) if rendered while unauthenticated.

## 7. Verification & Testing Commands

Run the unit tests for `proposal-diff` and `publication-gate`, plus typecheck and build, from `f:\Projects\fastapi_bookings\frontend`:

```bash
cd frontend
npm test
npm run build
npm run lint
```

Run related backend website builder tests from the repository root (`f:\Projects\fastapi_bookings`):

```bash
.venv\Scripts\python.exe -m pytest tests/test_website_module.py tests/test_business_assistant_website_builder.py tests/test_website_initial_draft_service.py
```

Validate this Living Documentation file against Rule 10 standards:

```bash
.venv\Scripts\python.exe scripts/verify_living_docs.py --root . --path frontend/src/pages/admin/website/README.md
```
