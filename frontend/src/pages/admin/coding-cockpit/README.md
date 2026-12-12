# Codex Engineering Cockpit (`frontend/src/pages/admin/coding-cockpit`)

The Codex Engineering Cockpit provides a unified, mobile-first, production-grade operational command centre for software reliability, AST diagnostics, automated stress testing, skill discovery, and native Codex agent workflow orchestration inside FastAPI Bookings.

> **Legacy freeze and cutover notice:** This module is the current P0-hardened v1 cockpit at `/admin/coding-cockpit`, but it is frozen against new supervisor product features. The repository-root `frontend/` remains the sole canonical frontend. A ground-up v2 package will be built separately under `frontend/src/pages/admin/codex-supervisor/` and exposed temporarily at `/admin/coding-cockpit-v2/*` only after its durable backend prerequisites pass. V2 does not yet exist; the persisted server cutover contract and ownership rules are frozen in [`../../../../../docs/architecture/ADR_CODEX_SUPERVISOR_V2_FACADE.md`](../../../../../docs/architecture/ADR_CODEX_SUPERVISOR_V2_FACADE.md). The duplicate `codex-control-centre/frontend/` is reference/decommission-only and must not receive features or be imported here.

---

## 1. Purpose & Scope

- **Primary Purpose**: Consolidates the previously split and fragmented "Resident Agent" (with its broken 750px iframe on port 5180, static prompt copy cards, and competitor radar) and "Conversational Coding Studio" into a single, cohesive, mobile-first agent workspace mounted at `/admin/coding-cockpit`.
- **What it Owns**:
  - **Pixel-Perfect Aligned Slim Headers (Equal Height Across All 3 Columns)**:
    - Standardized slim height of `h-11` (44px) with `border-b border-slate-800` across `UnifiedSidebar.tsx` top header, `ThreadHeader.tsx` header, and `Inspector.tsx` header.
    - Ensures the horizontal divider line runs straight, uninterrupted, and unbroken across the entire screen from left to right.
  - **Draggable Resizable Side Panels**:
    - Vertical resizer splitter handles between Left Sidebar and Center Stage (resizes `sidebarWidth`, clamped between 220px and 480px, `cursor-col-resize`) and between Center Stage and Right Inspector (resizes `inspectorWidth`, clamped between 260px and 600px, `cursor-col-resize`).
    - Smooth visual feedback while dragging and persistent width storage in `localStorage` (`codex_sidebar_width`, `codex_inspector_width`) and `useWorkbenchStore`.
  - **Interactive Model Selector with Sticky Last-Used Default**:
    - All integrated selectors share the current catalog: `gpt-6.1-sol`, `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, and `gpt-5.6-luna`. Retired GPT-4 and unsupported third-party entries are excluded.
    - `modelCatalog.ts` validates and persists the selected model in `localStorage` (`codex_last_used_model`). Header, composer, new-thread dialog, automated remediation, turn dispatch, and live fallback rendering all use that same preference, so navigating between threads cannot silently replace it.
    - Reasoning selectors expose the variants supported by the chosen model (`low` through `ultra`, with Luna models capped at `max`).
  - **Full-Screen Modal Overlays for Secondary Tools (`SecondaryToolsModals.tsx`)**:
    - Clean launcher dropdown in `ThreadHeader.tsx` for secondary engineering tools:
      - SRE Health Sentinels (`HealthSentinels.tsx`)
      - Concurrency Stress Fuzzer (`StressFuzzer.tsx`)
      - AST Issues Studio (`IssuesStudio.tsx`)
      - Engineering Skills Library (`SkillsBrowser.tsx`)
      - Codex Plugin Manager (`PluginManager.tsx`)
      - Real-time Event Stream (`EventStream.tsx`)
    - Opens tools as spacious full-screen modal overlays over the top using Radix Dialog/DialogContent (`w-full max-w-[96vw] md:max-w-7xl h-[94vh]`), dark slate styling, ESC to close, and an 'X' close button.
  - **Support Ticket Management Center & Live Counters (`SupportTicketManagementStation.tsx`)**:
    - Elevates support ticket review from a secondary modal into a prominent, first-class, full-featured Management Center accessible directly on Center Stage or via full modal overlay.
    - **Prominent Navigation & Live Counters**: `UnifiedSidebar.tsx` and `ThreadHeader.tsx` display an amber counter badge (`⚠️ N Needs Auth`) for tickets in `received` status awaiting platform owner authorization.
    - **Center Stage Switcher**: Operators can toggle seamlessly between `timeline` (active conversational turns) and `tickets` (the Support Ticket Management Center).
    - **Top Action & Filter Bar**: Filter tabs with real-time counts for "All Tickets", "⚠️ Needs Authorization" (`received`), "⚡ Active Investigations" (`queued_for_codex`/`in_progress`), "💬 Waiting on Tenant" (`waiting_on_tenant`), and "✅ Resolved" (`resolved`/`closed`), plus priority selector and search.
    - **Left Master List**: Live cards with tenant badges, category chips, urgency dots, message counts, and prominent high-contrast status chips (`NEEDS AUTHORIZATION`, `INVESTIGATION RUNNING`, `WAITING ON TENANT`, `RESOLVED`).
    - **Right Management Station**: Detailed inspector with on-the-fly status and priority dropdowns, high-contrast Authorization Action Banner ("⚡ Authorization Required: Tenant Reported Issue") with one-click `[ Authorize & Launch Codex Investigation ]`, instant `[ Switch to Live Investigation Thread ]` button, error context inspector card, message history with yellow internal notes, and dual-tab composer with quick status transition shortcuts.
  - **Streamlined Bottom Console Dock (`BottomConsoleDock.tsx`)**:
    - Streamlined strictly to the Terminal / Live Output runner, preventing tab overflow or clipping. Features collapsible minimized (compact 38px status bar), expanded (340px), and maximized (80vh/580px) states.
  - **Unified Left Sidebar (`UnifiedSidebar.tsx`)**: Single unified left sidebar featuring project registration (`+ Project`), search & filter bar, and an expandable nested tree (using Radix Collapsible) of conversations/threads under each project.
  - **Active Agent HUD & Subagent Tab Bar (`ThreadHeader.tsx` & `SubagentTabBar.tsx`)**:
    - Live HUD: Top bar indicator displaying real-time agent status (`● Working on: ...` or `● Thinking...`), live ticking elapsed timer `(14s)`, and an inline stop/interrupt trigger.
    - Subagent Tab Switcher: Radix tab strip switching between `[ 👑 Main Agent ]` and child subagents `[ 🤖 Subagent: DB Worker ]` with status badges.
  - **Streamlined Timeline & Approvals**: Renders user instructions, live streaming responses, collapsible tool calls, reasoning process accordions, and one-click Approval cards (`once` / `session` scopes).
  - **Plugin Installation & Authorization**: `PluginManager.tsx` renders the live app-server catalog, prioritizes Codex Security, installs only catalog-resolved plugin identities, and exposes provider authorization links returned by `plugin/install`. Timeline input cards send real JSON-RPC responses for tool questions, MCP forms/URL flows, and permission requests instead of changing UI state locally.
  - **One-Click Diff Review Studio (`DiffReviewStudioModal.tsx`)**: Native file diff inspection and verdict recording modal with zero iframes.
  - **Mobile-First Responsiveness**: 100% screen width on mobile (< 768px down to 320px) for center chat, fixed/sticky composer with min 44px tap targets, zero horizontal scroll, and zero layout squishing.
- **What it Deliberately Avoids**:
  - No synthetic iframe embeds or mock port 5180 previews.
  - No competitor marketing radars or static prompt preset copy cards.
  - No redundant 2-column sidebar clutter.
  - No cramming complex multi-view tools into tiny bottom dock tabs.
  - No port 4500 hardcoding (uses same-origin `/api/admin/codex/...` reverse proxy).

---

## 2. Architecture & Key Files

The module is structured as a modular suite of embedded workspace components and consoles:

```
frontend/src/pages/admin/coding-cockpit/
├── index.tsx                                         # Barrel export for CodingCockpitPage
├── types.ts                                          # Shared contracts (issues, plans, metrics, fuzzer)
├── CodingCockpitPage.tsx                             # Full-viewport operational page shell with modal routing
├── CodexWorkbenchTab.tsx                             # Embedded Codex agent cockpit with resizable splitters
├── HealthSentinels.tsx                               # SRE health sentinels, OTel metrics, queue monitoring
├── StressFuzzer.tsx                                  # Concurrency race-condition load testing suite
├── IssuesStudio.tsx                                  # AST diagnostics & isolated sandbox fix executor
├── SkillsBrowser.tsx                                 # Port 8008 hybrid Skills RAG search and on-demand reader
├── PluginManager.tsx                                 # Live Codex plugin catalog, install, and app authorization UI
├── EventStream.tsx                                   # Filtered SSE event stream console
├── residentEventStream.ts                            # Header-authenticated resident stream retry/backoff transport
├── coding-cockpit.test.ts                            # Unit test suite verifying routing, headers, splitters, HUD
├── README.md                                         # This living architecture documentation
└── workbench/
    ├── api/client.ts                                 # Same-origin /api/admin/codex API client with admin tokens
    ├── api/codexApi.ts                               # Typed API methods for threads, turns, approvals, plugins, interactions
    ├── modelCatalog.ts                               # Current model variants and validated sticky preference
    ├── store/useWorkbenchStore.ts                    # Reactive store (projects, threads, dock, modals, widths)
    ├── types/workbench.ts                            # State contracts and event envelope interfaces
    └── components/
        ├── layout/UnifiedSidebar.tsx                 # Consolidated single left sidebar with h-11 header
        ├── layout/ThreadHeader.tsx                   # Top bar HUD, sticky Model Selector, Tools dropdown (h-11)
        ├── layout/ProjectRail.tsx                    # Backwards-compatible thin shim to UnifiedSidebar
        ├── layout/ThreadSidebar.tsx                  # Backwards-compatible thin shim to UnifiedSidebar
        ├── dock/BottomConsoleDock.tsx                # Streamlined Terminal / Live Output runner dock
        ├── tools/SecondaryToolsModals.tsx            # Full-screen modal overlays for SRE, Fuzzer, AST, Skills, Tickets
        ├── tools/SupportTicketManagementStation.tsx  # First-class Support Ticket Management Center & Live Station
        ├── tools/SupportTicketsReviewModal.tsx       # Platform owner support ticket review queue & Codex bridge
        ├── timeline/Timeline.tsx                     # Streaming conversation and activity timeline
        ├── timeline/SubagentTabBar.tsx               # Accessible subagent execution tab switcher
        ├── timeline/LiveActivityPulse.tsx            # Pulsing beacon and interrupt control
        ├── composer/Composer.tsx                     # Sticky multi-action composer with sticky model sync
        ├── inspector/Inspector.tsx                   # Right inspector panel with h-11 slim header
        ├── inspector/tabs/SettingsInspectorTab.tsx   # Workspace boundaries and OTel telemetry inspector
        ├── diff/DiffReviewStudioModal.tsx            # Fullscreen diff review studio overlay
        └── command-palette/CommandPalette.tsx        # Keyboard shortcut command palette
```

---

## 3. Setup, Configuration & Dependencies

- **Vite Reverse Proxy Rule**:
  - `frontend/vite.config.ts` proxies `/api` directly to `http://localhost:7080` (overridable via `VITE_API_PROXY_TARGET`). Native Codex endpoints are mounted directly in FastAPI Bookings under `/api/admin/codex` (eliminating the legacy standalone port 4500 rewrite rule).
- **Admin Shell Integration**:
  - Mounted inside `AdminLayout.tsx` at `/admin/coding-cockpit`.
  - Registered as an operational route in `admin-layout.tsx` (`min-h-0 flex-1 flex flex-col p-0 overflow-hidden`), giving full height to the workspace without clipping or duplicate outer scrollbars.
- **Design System & Theme Tokens**:
  - Radix UI primitives (`@radix-ui/react-tabs`, `@radix-ui/react-collapsible`, `@radix-ui/react-dialog`, `@radix-ui/react-dropdown-menu`, `@radix-ui/react-tooltip`).
  - Tailwind CSS dark theme tokens (`bg-slate-900`, `border-slate-800`, `text-slate-100`, `bg-slate-950`).
  - Standardized `h-11 border-b border-slate-800` header styling across all three columns.
- **Authentication**:
  - Uses the same-origin admin session bearer and tenant headers retrieved via `getAuthenticatedAdminHeaders()` and `getAdminAccessToken()` from `src/lib/api.ts` (natively normalized via the Fetch `Headers` API to guarantee case-insensitive uniqueness and prevent duplicate `X-Tenant`/`X-Token` header emissions).
  - The integrated cockpit is platform-owner-only. Mounted Codex ticket minting resolves the native FastAPI Bookings identity, never the standalone `TOKEN_SECRET`; the stream consumes only the returned one-use ticket.
  - `EventStream.tsx` reads the resident SSE response with authenticated request headers and a streaming reader. It never places the admin token in a URL or query string. The transport permits only one active request, retries transient EOF/network failures with bounded exponential backoff, aborts requests/timers on unmount, and presents authorization or exhausted-retry failures as explicit terminal UI state.
- **Runtime Services**:
  - FastAPI Bookings backend on `http://127.0.0.1:7080` with native Codex routers mounted directly under `/api/admin/codex` (including `/health`, `/diagnostics/deep`, `/projects`, `/threads`, `/turns`, `/events`, `/settings`, and `/models`).

---

## 4. Core Workflows & Contracts

1. **Unified Navigation & Routing**:
   - Accessing legacy `/admin/resident-agent` or `/admin/coding-studio` cleanly redirects to `/admin/coding-cockpit`.
   - Sidebar displays `Engineering Cockpit` under the `Compliance & System` category.
2. **Project & Thread Hierarchy & Auto-Provisioning**:
   - Operator clicks **"+ Project"** in `UnifiedSidebar.tsx` to register a local directory target.
   - Expanding the project shows its conversations. Clicking a thread selects it and sets the worktree context.
   - Clicking **"+"** on any project row creates a new conversation under that project.
   - **Empty Thread Composer Fallback**: Submitting a message in `useWorkbenchStore.sendUserMessage` when `activeThreadId` is null automatically provisions a new conversation under the selected project with the sticky model, preventing dropped inputs or silent state failures.
3. **Sticky Model Selection**:
   - On first use, the Model Selector defaults to `gpt-6.1-sol`. Every later explicit selection becomes the application default through `localStorage` (`codex_last_used_model`).
   - A shared browser event keeps the header and composer synchronized immediately, while thread navigation and hydration do not overwrite the preference.
   - Invalid or retired saved values are migrated back to `gpt-6.1-sol`; every turn sends the resolved model explicitly to the FastAPI Codex endpoint.
4. **Resilient Real-Time SSE Stream Architecture (`connectThreadEvents`)**:
   - Query-based streaming routing: Supports `GET /stream?thread_id={id}` and `GET /events/stream?thread_id={id}`.
   - **Single-Use Ticket Renegotiation**: Because standard browser `EventSource` cannot pass custom `Authorization: Bearer` headers, `codexApi.ts` fetches a scoped, single-use ticket from `/api/admin/codex/events/ticket`.
   - **Auto-Reconnection with Exponential Backoff**: On disconnect or stream error, the connection handler acquires a fresh ticket and reconnects using exponential backoff (`Math.min(1000 * Math.pow(1.5, retryCount), 10000)`), cleanly clearing timers on close.
   - **Continuous Event ID Tracking**: `currentLastEventId` updates with every incoming frame (message, pulse, approval, reasoning) to guarantee no message loss across reconnections.
5. **Defensive Streaming Property Guards**:
   - All timeline and inspector components (`CommandExecutionItem`, `ReasoningSummaryItem`, `AgentMessageItem`, `FileChangeItem`, `PlanItem`, `SubAgentCard`, `TestRunItem`, `WebResearchItem`, `UserInputFormItem`, `FailureItem`, `TerminalTab`, `LiveActivityPulse`, `Timeline`) defensively guard against `undefined`, `null`, non-string, and empty array inputs during streaming state transitions.
6. **Secondary Tool Modals**:
   - Operator accesses secondary tools (SRE Health, Concurrency Stress Fuzzer, AST Issues Studio, Skills Library, Plugin Manager, Event Stream) via the "Tools" dropdown in `ThreadHeader.tsx`.
   - Clicking any tool opens a spacious, full-screen dialog overlay (`SecondaryToolsModals.tsx`) with ESC and 'X' close handling.
7. **Streamlined Terminal Runner**:
   - The bottom dock is strictly dedicated to the Terminal / Live Output runner, avoiding cramped tab strips or UI clipping.
8. **Draggable Resizable Side Panels**:
   - Desktop operators drag the splitter between Left Sidebar and Center (clamped 220px - 480px) or between Center and Right Inspector (clamped 260px - 600px).
   - Widths persist in `localStorage` under `codex_sidebar_width` and `codex_inspector_width`.
9. **Diff Review Studio**:
   - Changed files are indexed in `Inspector.tsx` (Changes tab).
   - Clicking **"Diffs"** opens `DiffReviewStudioModal.tsx` for side-by-side hunk review and operator verdict approval.
10. **Plugin Installation and Authorization**:
   - Open **Tools → Plugin Manager**, search for **Codex Security**, review its apps and skills, and select **Install plugin**.
   - The browser calls the authenticated `/api/admin/codex/plugins/*` endpoints; the backend resolves the exact catalog entry and sends `plugin/install` to the local Codex app-server.
   - Any returned `appsNeedingAuth` entries become explicit **Connect** links. The plugin detail also retains its provider connection links after a page reload so an interrupted authorization can be resumed. In-turn `item/tool/requestUserInput`, `mcpServer/elicitation/request`, and `item/permissions/requestApproval` requests render in the timeline and send their response to the originating worker before being marked complete.

---

## 5. Data Safety & Isolation

- **Authority Boundary**: Cockpit and resident development operations require the active platform-owner session. Ordinary tenant administrators cannot access the global development control plane.
- **Filesystem Boundaries**: Tool executions are strictly bounded by authorized workspace boundaries configured in `SettingsInspectorTab.tsx`.
- **Isolated Worktrees**: Autonomous turns execute in dedicated Git branches or sandboxed worktrees, preventing uncontrolled mutations.
- **Human-in-the-Loop Approval**: Critical system mutations, command executions, and diff merges require manual operator sign-off via explicit approval cards.
- **Plugin Path Isolation**: The browser never supplies local marketplace paths. It submits a catalog plugin ID, and the backend derives the trusted marketplace selector from the app-server catalog while stripping local paths from API responses.
- **Secret Input Handling**: Secret question values remain component-local, are sent only to the originating app-server request, are cleared after submission, and are not included in SSE resolution events.

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Daemon Offline Handling**: When Codex Control Centre daemon (`port 4500`) is offline, the header connection status displays a reconnect banner with a retry trigger.
- **Mobile Keyboard Adjustment**: On small mobile viewports, opening the virtual keyboard shifts the sticky composer up; `env(safe-area-inset-bottom)` is enforced to avoid viewport cutoffs.
- **Skills RAG Availability**: Skills discovery and automatic turn context require the loopback service at `http://127.0.0.1:8008`. If unavailable, the browser reports the service failure and Codex turns continue without injected skill context rather than cascading into 500 errors.
- **Model Catalog Maintenance**: The catalog reflects the model variants enabled for the current Codex application environment. When the runtime adds or retires a family, update the shared frontend catalog and mounted backend catalog together and retain the regression parity checks.
- **Plugin API Stability**: OpenAI currently labels app-server `plugin/list`, `plugin/read`, and `plugin/install` as under development. The manager displays that status and the backend validates/sanitizes every response, but a future Codex CLI schema change may require an adapter update.

---

## 7. Verification & Testing Commands

To verify the Codex Engineering Cockpit module, run the following commands:

```powershell
python -c "import subprocess; raise SystemExit(subprocess.call(['node', '--experimental-strip-types', '--test', 'frontend/src/pages/admin/coding-cockpit/coding-cockpit.test.ts']))"
```

- **Current P0 contract gate**:
  ```powershell
  cd frontend
  node --experimental-strip-types --test src/pages/admin/coding-cockpit/coding-cockpit.test.ts
  npm test
  npm run build
  cd ..
  python scripts/verify_zero_console_errors.py
  ```

- **Targeted Unit Tests**:
  ```bash
  node --experimental-strip-types --test "src/pages/admin/coding-cockpit/coding-cockpit.test.ts"
  ```
- **Full Frontend Test Suite**:
  ```bash
  npm test --prefix frontend
  ```
- **TypeScript & Vite Production Build**:
  ```bash
  npm run build --prefix frontend
  ```
- **Automated Headless Zero-Console-Error Quality Gate**:
  ```bash
  python scripts/verify_zero_console_errors.py --url http://localhost:7070 --routes /admin/coding-cockpit
  ```
- **Living Documentation Compliance Verification (Rule 10)**:
  ```bash
  python scripts/verify_living_docs.py --path frontend/src/pages/admin/coding-cockpit/README.md
  ```
