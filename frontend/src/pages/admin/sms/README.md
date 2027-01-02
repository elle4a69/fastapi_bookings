# SMS Assistant Control Center

## Purpose & Scope
The `frontend/src/pages/admin/sms/` directory provides the command and operations center for the conversational SMS AI agent in **FastAPI Bookings**. It gives operational staff real-time visibility and intervention authority over inbound and outbound SMS communication.

Key responsibilities:
- **Live Two-Way Inbox**: Search and filter customer SMS threads, review unread and operational indicators, pause AI auto-replies, take over conversations, and dispatch manual responses.
- **Customer Arrivals Lobby**: Monitor check-ins, parking slot notices, and arrival timestamps with audio/visual alerts.
- **Draft Triage Queue**: Human-in-the-loop review station for pending AI drafts before message dispatch.
- **Persona Bootcamp & Prompt Playground**: Fine-tune agent tone, instructions, and business FAQs.
- **Canonical Studio Deep-Links**: Direct path-based navigation into `/admin/assistant-studio/<tab>` for prompt governance, simulator sandbox, and knowledge curation.

---

## Architecture & Key Files

### Directory Layout
```
frontend/src/pages/admin/sms/
├── accounts.tsx                # Tenant SMS lines & transport adapters (Simulator, MobileMessage, Android SMS Gateway), multi-line card-framed autoresponder textarea w/ live char & SMS segment counter, quiet hours, throughput, catch-up cutoff, autoresponder cooldown/delay, AI debounce bounds & AU mobile safety controls
├── agent-console-tab.tsx       # Honest unavailable-state notice; no coding-worker controls or generated activity
├── appointment-workflows-tab.tsx # Late-Client Appointment Assistant: status bar, horizontal monitored cases strip w/ 1-tap actions & inline audit drawer, persistent chat thread & real-time SSE refresh
├── arrivals-tab.tsx            # Customer arrivals monitoring & acknowledgement board
├── assistant-bootcamp-page.tsx # Dedicated Bootcamp workspace (3-pane layout, style lab, 12 personas)
├── assistant-messages-page.tsx # Dedicated mobile-first messages workspace
├── assistant-thread-panel.tsx  # Unified reusable thread workspace component (live messages & bootcamp simulation)
├── bootcamp-settings-tab.tsx   # Isolated Bootcamp settings (agent config, system prompts, learned facts, style preview)
├── campaigns-tab.tsx           # Rate-limited, time-windowed Bulk SMS Campaigns manager, create dialog & per-account Opt-Outs panel
├── diagnostics.tsx             # Carrier latency, webhook health & message delivery telemetry
├── inbox.tsx                   # 3-pane SMS triage workspace, timeline stream, context & notes panel
├── operations-state.ts         # Pure inbox filter and ordering rules
├── operations-state.test.ts    # Regression tests for operations list state
├── operational-settings-panel.tsx # Tenant Operational Settings panel (Daily Agent Note, Arrivals v2, min booking notice, 6 quick replies + photo upload, Late-Client Appointment Monitor + User Assistant AI toggle, Audio Quiet Rules, chime count 0–10, Live User Presence & Remote Manual Alarm, AI Photos MMS gallery, Custom Q&A Rules, Operational Utilities, WebRTC TURN, voice trigger, browser alarm & blocked contacts)
├── quick-tools-sheet.tsx       # Quick tools bottom sheet with 5 programmable macros & calendar slot picker
├── settings.tsx                # Assistant Studio path deep-link bridge + embedded OperationalSettingsPanel
└── triage-tab.tsx              # AI draft approval, rejection & modification interface
```

### Core Components & Sub-Tabs
- **SMS Assistant Master Shell ([`../sms-assistant.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms-assistant.tsx))**: Houses the consolidated operational tab navigator (`Messages`, `Arrivals`, `Workflows`, `Campaigns`, `Draft Triage`, `SMS Lines`, `Diagnostics`, `Bootcamp`, `SMS & Arrival Settings`). Normalizes legacy `?tab=inbox` and `?tab=console` links to `messages`, `?tab=bootcamp-settings` to `bootcamp`, and redirects `?tab=simulator` to `/admin/assistant-studio/simulator`. Supports event-driven cross-tab switching via the `sms-navigate-tab` custom event. Features an interactive horizontal tabs slider docked flush against the top border with a thin divider (`border-b border-border/80 bg-card/60 backdrop-blur-xs`), equipped with Left and Right slide/scroll buttons, edge gradient fade masks indicating off-screen overflow, strict non-wrapping tabs (`flex-nowrap shrink-0 whitespace-nowrap`), and automatic centering of active tabs. Docks flush within the route-aware operational viewport with zero outer padding (`p-0`) and zero tabs spacing bloat (`space-y-0`). Includes the persistent mobile bottom navigation bar (`data-testid="mobile-bottom-nav"`) spanning 6 operational tabs (`Messages`, `Arrivals`, `Triage`, `Lines`, `Bootcamp`, `Settings`) docking flush beneath the composer. Duplicate `inbox`, clinic-fixture `simulator`, hidden `bootcamp-settings`, and legacy `console` tabs have been removed from the shell.
- **Unified Assistant Thread Workspace ([`assistant-thread-panel.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/assistant-thread-panel.tsx))**: Reusable, theme-aware conversation stream component shared between the live Messages tab and Tori Boot Camp. Provides a unified active conversation workspace:
  - Header bar with title, subtitle, back button, pin/block badges, and AI On/Off takeover toggle with compact vertical padding (`px-3 py-2`).
  - Expandable high-visibility red Information Request Accordion (`bg-red-700 hover:bg-red-800 text-white`) labeled `"Missing Information Needed:"` displaying the conversation's specific `handoff_reason` (never falling back to `last_message_preview` or cross-conversation proposals), staff ground-truth textarea, and "Send reply and save learning" submission.
  - Authentic chat timeline with customer bubbles, staff manual reply bubbles, AI sent replies with AI Correction Flag button, AI draft cards (inline editing, approve, discard), arrival event pills, and simulation thinking pulse indicators:
    - **Header Timestamp Placement**: Timestamps are docked on the top-right of message bubbles across Customer Inbound, Staff Replies, AI Sent messages (with inline Flag button), and AI Draft cards (alongside "Pending approval"), removing legacy bottom timestamp rows.
    - **Compact Typography & Padding**: Standardized `text-[13px] leading-snug` body typography across all bubble types with tightened container padding (`px-3 py-2`).
  - Compact message composer & response input:
    - Outer container with slim padding (`p-2 space-y-1`).
    - Rounded auto-expanding textarea (`rounded-2xl px-3.5 py-1.5 text-[13px] min-h-[38px] max-h-32 leading-snug`) with auto-grow capped at 128px height.
    - Compact circular green send button (`h-[38px] w-[38px]` with `h-3.5 w-3.5` `<Send />` icon) supporting `Cmd+Enter` / `Ctrl+Enter`.
  - Mode-aware bottom 5-button toolbar (`showBottomToolbar?: boolean`, default `mode !== "bootcamp"`): Renders `AI On/Off`, `Tools` (`QuickToolsSheet`), `Booking` (deep-linking), `Pin/Unpin`, and `Block/Unblock` in Live SMS mode while cleanly suppressing the toolbar in Bootcamp mode.
  - AI Correction Flag Modal: Dialog prompting for correction reason and corrected ideal wording. Permits immediate saving when ideal wording is provided (with automatic fallback to `"Manual response correction"` if reason is omitted), updates message text locally and dispatches to learning queue endpoints, all styled with application primary theme tokens (`bg-primary`, `text-primary-foreground`).
- **Dedicated Assistant Messages Workspace ([`assistant-messages-page.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/assistant-messages-page.tsx))**: Consolidated single live SMS inbox and messages workspace with dark-theme and semantic-token compliance. Features a centered card layout (`max-w-3xl bg-card text-card-foreground border-x border-border shadow-md`), compact list header with debounced server-side historical message-body search (`GET /api/admin/sms/conversations?search=...`), `?conversation=<id>` deep-link selection, `Opted-Out` badges on bulk-opted-out threads (`is_opted_out`), real Catch-up action (`POST /api/admin/sms/conversations/catch-up`), real persisted Global AI and Training Mode toggle pills hydrated from `GET /api/admin/operational-settings` and updated via `PATCH /api/admin/operational-settings/ai-toggles` with fail-closed error toasts, and live `"fb:sms-delivery-event"` SSE refresh listeners. In active conversation mode, provides a header context bar with a slide-over **Client Context & Internal Notes** drawer (`Sheet` showing client profile, state badge, linked booking/arrival badges, chronological `internal_note` stream, and inline note composer posting to `POST /api/admin/sms/conversations/{id}/notes`) above `<AssistantThreadPanel mode="live" ... />` wired to live SMS endpoints, inline contact-name rename (`PATCH /api/admin/sms/conversations/{id}/contact`), single-message delete with confirmation (`DELETE /api/admin/sms/conversations/{id}/messages/{message_id}`), honest outbound delivery status labels (`Queued`, `Sending`, `Pending`, `Sent`, `Delivered`, `Stalled`, `Failed`, `Cancelled`), Retry button on `failed`/`stalled` messages (`POST /api/admin/sms/conversations/{id}/messages/{message_id}/retry`), soft-delete confirmation (`DELETE /api/admin/sms/conversations/{id}`), MMS photo uploads via `authenticatedAdminFetch` (`POST /api/admin/sms/conversations/{id}/messages/mms`), authenticated MMS media previews (`GET /api/admin/sms/conversations/{id}/messages/{message_id}/media` via `blob()` + `URL.createObjectURL`/`URL.revokeObjectURL`), and draft review actions.
- **Live Inbox ([`inbox.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/inbox.tsx))**: Full 3-pane triage workspace. Features Pane 1 (searchable, state-filtered conversation list), Pane 2 (timeline stream with AI draft card moderation, audit events, manual composer with quick-tools trigger `<Zap />`, and `Cmd+Enter`/`Ctrl+Enter` dispatch), and Pane 3 (persistent right client context, linked booking/arrival snippet, chronological internal notes stream, and inline note composer). Supports desktop collapse/expand toggle and responsive mobile overlay drawer.
- **Quick Tools Bottom Sheet ([`quick-tools-sheet.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/quick-tools-sheet.tsx))**: Bottom sheet overlay providing 5 programmable macro buttons (with long-press customization up to 8 chars) and real-time calendar availability inspection grouped by day and service duration (15m–90m). Selecting any macro or slot automatically pastes text into the composer and closes the sheet.
- **Arrivals Board ([`arrivals-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/arrivals-tab.tsx))**: Consumes the structural PII-free `GET /api/admin/sms/arrivals` list (with zero raw tokens), renders persistent `ARRIVED` badges alongside lifecycle badges via `frontend/src/lib/arrival-status-badges.ts` (`confirmed_arrived` + lifecycle state), maintains a header-authenticated `fetch()` SSE stream (`GET /api/admin/sms/arrivals/events`), delegates operational alarm audio solely to `<GlobalOperationalAlarm />` (zero duplicate local chime, with Web Audio suppressed inside Android WebView via `frontend/src/lib/android-bridge.ts`), hides Web Push registration controls inside the native Android WebView wrapper where native SSE ForegroundService handles alerts, manages browser Web Push subscriptions (`frontend/src/lib/web-push.ts` + `frontend/public/push-sw.js` via `/api/admin/push/*`), provides one-click Acknowledge, Ack End Warning (`POST /api/admin/sms/arrivals/{id}/ack-end-warning`), Close Session (`POST /api/admin/sms/arrivals/{id}/close`), 6-slot Quick Reply buttons with inline Quick-Reply text/photo editing (`PUT /api/admin/operational-settings` + `/api/admin/operational-settings/quick-replies/{slot}/image`), ad-hoc MMS photo uploads in the manual arrival composer (`POST /api/admin/sms/arrivals/{id}/messages/mms`), live arrival chat with media previews, and stateful WebRTC audio calls backed by `SmsArrivalCallSession` (`/api/admin/sms/arrivals/{id}/call/*`) + tenant ICE servers.
- **Appointment Assistant & Late-Client Workflows ([`appointment-workflows-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/appointment-workflows-tab.tsx))**: 1-for-1 Late-Client Appointment Assistant backed by `/api/admin/appointment-workflows/*` featuring a top status bar (`Autonomous Active`/`Paused` pill, unacknowledged alerts badge, `Acknowledge Alerts`, `Refresh`, `Run Check Now`), a horizontal **Active Monitored Cases** strip sorted by `requires_user_attention` desc then `booking_start_time` (with state pill, `late_nudge_count / max_followups`, ETA badge, proposed slot, conflict/escalation reason, 1-tap action buttons `approve_reschedule`, `reject_reschedule`, `send_followup`, `keep_slot`, `cancel_booking`, `mark_arrived`, `dismiss`, and an inline **Audit Trail** drawer), a live **Disruptions & Scheduled Actions** panel wired to `/api/admin/booking-operations/disruptions*` and `/api/admin/booking-operations/scheduled-actions*` (case list, participant & ranked plan inspector, `approve`/`pause`/`resume`/`escalate`/`close`/`replan` actions, and durable scheduled action cancellation), and a persistent **Appointment Assistant Chat Thread** with inline action buttons, booking context selector pills (`All Bookings` + active cases), and real-time refresh via `window` `"fb:appointment-workflow-event"` events dispatched by `<GlobalOperationalAlarm />` plus an 8s visibility-aware polling fallback.
- **Bulk SMS Campaigns & Opt-Outs ([`campaigns-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/campaigns-tab.tsx))**: Tenant-scoped bulk SMS broadcast manager backed by `/api/admin/bulk-sms/*` with campaign progress bars, Start/Pause/Cancel/Retry-Failed lifecycle controls, recipient delivery inspector, Create Campaign dialog (line selector, `{name}` template, full paginated client picker via `fetchAllPaginated`, client-side `.csv`/`.txt` recipient file upload, manual phones, IANA timezone including `Australia/Hobart`, send window, 1–30/min rate cap), Historical Audience Search & Preview (`GET /api/admin/bulk-sms/audience-preview`) with "Load into Recipients" transfer, filtered UTF-8 CSV message export (`GET /api/admin/bulk-sms/messages/export.csv` via `authenticatedAdminFetch`), and per-account Opt-Outs registry panel.
- **Public Arrival Check-In Page ([`../../public/arrival-page.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/public/arrival-page.tsx))**: Public customer SPA mounted at `/arrive`, `/arrive/:token`, `/call`, and `/call/:token` (with Vite proxy & Workbox denylist for `/c/*`) that reads capability tokens from `#<token>`, authenticates via `X-Arrival-Token` header, connects to the header-authenticated SSE stream (`GET /api/public/arrival/events`), displays venue address, Google Maps link, parking instructions, parking photo (`/api/public/arrival/media/*`), and welcome message, enforces check-in window & chat/call gating until checked in, offers zero-login Reschedule (1-reschedule limit) & Cancel modals, and supports stateful WebRTC calls (`/api/public/arrival/call/*`) with `/call` auto-answer mode.
- **Triage Queue ([`triage-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/triage-tab.tsx))**: Human-in-the-loop draft triage workspace consuming `GET /api/admin/sms/conversations/drafts/queue`. Displays customer speech bubbles for inbound inquiry context, amber-dashed proposed AI drafts with character/segment counters, individual approve (`/messages/{id}/approve`), discard (`/messages/{id}/discard`), inline editing with single-turn review (`/drafts/{id}/review`), and multi-select bulk discard (`/drafts/bulk/discard`) with audited reasons.
- **Dedicated Assistant Bootcamp Page ([`assistant-bootcamp-page.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/assistant-bootcamp-page.tsx))**: Responsive 3-column Bootcamp layout:
  - **Header Toolbar**: Title **"Tori Boot Camp"**, subtitle *"Simulated only · paced updates · no SMS or bookings"*, run status pill (`running` [emerald], `paused` [amber], `failed` [red], `completed`/`stopped` [slate], `idle`), action buttons (`Start`, `Pause`, `Resume`, `Stop`, `Reset`), "Bootcamp Settings" shortcut button (opens the isolated settings sheet or navigates to settings), and real-time notice banner.
  - **Left Column (Personas & Turn Controls)**: Header with dynamic thread counter, select all/clear controls, mobile-responsive persona selector for screens `< lg`, scrollable list of 12 persona cards (`cranky-carl`, `sarcastic-sam`, `deadpan-dave`, `passive-paul`, `happy-harry`, `nervous-neil`, `time-waster-terry`, `chatty-charlie`, `budget-bob`, `curious-colin`, `discreet-dominic`, `pushy-pete`) with category badges, description snippets, selection checkboxes, active thread highlights (`border-primary bg-primary/10`), warning icons (`AlertTriangle`) when handoff is required, compact inline turns-per-thread slider (`Turns/Thread: (X)`), segmented 3-button autonomy level group (`L1 Review`, `L2 Semi`, `L3 Full`), and compact test scenario selector.
  - **Middle Column (Interactive Conversation Stream)**: Embeds the unified `<AssistantThreadPanel mode="bootcamp" ... />`, rendering authentic bubble styling with primary theme tokens, live thinking pulse animation during turn processing, the high-visibility red Information Request Accordion for ground-truth learning capture (`POST /api/admin/sms/bootcamp/conversations/{id}/information-request/respond`), AI Correction Flagging (`POST /api/admin/sms/bootcamp/conversations/{id}/corrections`), and staff manual prompt injection.
  - **Right Column (Style Laboratory)**: Calibrate sandbox simulation traits across 8 sliders (0 to 5 scale, step 1) aligned with `TRAIT_KEYS` and Assistant Studio Tier 6 Style Lab: `Warmth`, `Directness`, `Wit`, `Sarcasm`, `Patience`, `Flirtiness`, `Cheerfulness`, `Chattiness`. Values affect Boot Camp only until deliberately applied. Canonical baseline prompt policies and Style Lab priors are bridged directly to Assistant Studio (`/admin/assistant-studio/prompt-composer`) via the `"Open in Studio"` header button.
  - **Live Authentic Backend Wiring & Polling (Zero Client Mocks)**: Fetches live persona metadata from `GET /api/admin/sms/bootcamp/personas` and scenario packs from `GET /api/admin/sms/bootcamp/scenarios` (with zero hardcoded `dialogueScript`, `handoffResolvedReply`, or client-side playback fallbacks). Connects directly to `POST /api/admin/sms/bootcamp/runs` (displaying real error banners and toasts on HTTP `503`/5xx or `run.status === "failed"`), polls `GET /api/admin/sms/bootcamp/runs/latest` every 2.5 seconds, and keeps polling active after information-request resolution (`POST /api/admin/sms/bootcamp/conversations/{id}/information-request/respond`) while the backend resumes remaining turns.
  - **Single Bootcamp implementation**: This page is the only supported Bootcamp UI. The former `bootcamp-tab.tsx` local simulator was removed because it fabricated availability, prices, responses, metrics, and save outcomes instead of using tenant-scoped APIs. Do not reintroduce a local simulation path; extend this page and its backend contract when Bootcamp behaviour changes.
- **Isolated Bootcamp Settings ([`bootcamp-settings-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/bootcamp-settings-tab.tsx))**:
  Clean settings view completely isolated from FastAPI Bookings's main business settings:
  - **Agent Configuration**: Agent name (default "Tori"), synthetic model identifier (`gpt-4o-mini`, etc.), and active role description.
  - **Prompts & Instructions**: Monospace system prompt template editor supporting template variables (`{agent_name}`, `{traits}`, `{business_name}`).
  - **Training & Reference Data**: Custom training notes and learned facts editor captured during bootcamp information requests (defaults to empty strings `""` with zero hardcoded clinic fixtures).
  - **Behavioral Settings Preview**: Readout comparing current active calibration vs prior applied profile across the 8 style dimensions.
  - **Save & Reset Actions**: Consumes `GET /api/admin/sms/bootcamp/settings` and `PUT /api/admin/sms/bootcamp/settings` with sandboxed fallback.
  - **Partial Profile Safety**: API and local-storage settings are normalized against `DEFAULT_STYLE_PROFILE`; missing persona traits render as safe defaults rather than crashing the preview.
- **Assistant Studio Governance Bridge & Operational Settings ([`settings.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/settings.tsx), [`operational-settings-panel.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/operational-settings-panel.tsx))**: Seamless guidance banner and path-parameter deep-link bridge directing operators to canonical **Assistant Studio** (`/admin/assistant-studio/prompt-composer`, `/api/admin/assistant-studio/...`) alongside the embedded `<OperationalSettingsPanel />` for **Today's Temporary Agent Note** (`GET/PUT /api/admin/operational-settings/daily-agent-note` with 2,000-char note, active/expiry badge, and `end_of_today`/`24h`/`48h`/`7d`/`never` auto-expire presets), Arrivals v2 check-in windows, minimum booking advance notice (`min_booking_notice_minutes`, 0–1440), instructions, parking photo & 6 quick-reply photo uploads (`authenticatedAdminFetch`), **Late-Client Appointment Monitor** (including `user_assistant_ai_enabled` plus the 8 tenant workflow settings), **User Audio Notification Quiet Rules** (`notify_only_during_scheduled_hours`, `audio_notify_before_shift_minutes` 0–240, `mute_audio_during_active_booking`, and `new_booking_chime_count` 0–10), **Live User Presence & Remote Manual Alarm** (`GET /api/admin/operational-settings/user-presence`, `POST /api/admin/operational-settings/user-alarm/trigger`, `POST /api/admin/operational-settings/user-alarm/silence` with optional 240-char custom message and `piezo`/`siren` tone), **AI Photos (for MMS) Gallery** (`GET/POST/PATCH/DELETE /api/admin/operational-settings/ai-photos` with ≤1.5 MB JPG/PNG/WebP validation, authenticated blob previews via `/ai-photos/{id}/image`, inline labels, and `OK to share` vs `Library only` gating), **Custom Q&A Rules Engine** (up to 50 deterministic `{id, trigger, reply, enabled}` rules), **Operational Utilities** (`show_message_avatars` wired into `assistant-messages-page.tsx` and `assistant-thread-panel.tsx`, plus bulk `POST /api/admin/sms/conversations/clear-pending-drafts` and `POST /api/admin/sms/conversations/clear-review-tags`), WebRTC STUN/TURN configuration (write-only password), mobile voice-deterrence triggers, live Web Audio browser alarm controls (`frontend/src/lib/incoming-message-alarm.ts` including `startPiercingPiezoSqueal` + `<GlobalOperationalAlarm />` mounted once in `admin-layout.tsx` over header-authenticated SSE, respecting quiet-rule `audioSuppressed` metadata while never suppressing `booking_end_warning` or `manual_user_alarm`, and handling `manual_user_alarm_silenced`), centralized blocked contacts with audit-preserving unblock, and **Booking Operations Policy** (`GET/PUT /api/admin/booking-operations/policy` surfacing all 21 `BookingOperationsPolicy` settings + live `policy_version` badge).
- **Coding Worker Status ([`agent-console-tab.tsx`](file:///F:/Projects/fastapi_bookings/frontend/src/pages/admin/sms/agent-console-tab.tsx))**: Displays an unavailable state only. It does not show fabricated logs, accept commands, or report coding-worker execution until a separately approved isolated worker and ticket handoff exist. Legacy console tab has been cleanly removed from the active SMS tabs list.

---

## Setup, Configuration & Dependencies

### External Integrations
- **SMS Gateways**: Tenant-scoped `simulator`, `mobilemessage` (SMS-only AU), and `android_gateway` (SMS + MMS with `base_url`, optional `sim_number` 1–3, `username`, `password`, and `webhook_secret`) lines registered under `/admin/sms-assistant` (`SMS Lines` tab). Credentials are stored Fernet-encrypted server-side and never returned in plaintext.

### Backend Endpoints
- `GET /api/admin/sms/conversations`: Lists active (non-soft-deleted) SMS threads.
- `POST /api/admin/sms/conversations/catch-up`: Runs one safe AI catch-up turn for the oldest unanswered recent conversation (fails closed with HTTP `409` if AI is off or in draft/training mode).
- `DELETE /api/admin/sms/conversations/{id}`: Soft-deletes a conversation (`deleted_at`), cancels pending AI jobs, and automatically reopens if the customer sends a new inbound SMS.
- `GET /api/admin/sms/conversations/{id}/timeline`: Returns chronological messages (including MMS attachment metadata, `error_message`, and `outbound_job_id`), internal notes, and structural audit events.
- `POST /api/admin/sms/conversations/{id}/messages/{message_id}/retry`: Requeues a `failed` or `stalled` outbound SMS/MMS message with an incremented `retry_generation` idempotency key.
- `PATCH /api/admin/operational-settings/ai-toggles`: Persists tenant-scoped `global_ai_enabled` and `training_mode_enabled` flags and broadcasts `config_updated` SSE.
- `POST /api/admin/sms/conversations/{id}/messages`: Dispatches manual staff SMS without forcing auto-takeover (`ai_enabled` preserved; cancels pending AI jobs and logs `staff_replied`).
- `POST /api/admin/sms/conversations/{id}/messages/mms`: Uploads a validated MMS image (<=5MB, JPEG/PNG/WebP magic-byte check) stored on disk under UUID filename and enqueues outbound MMS.
- `GET /api/admin/sms/conversations/{id}/messages/{message_id}/media`: Serves tenant-scoped MMS image bytes with `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`.
- `POST /api/admin/sms/conversations/{id}/takeover`: Suspends automated AI responses.
- `POST /api/admin/sms/conversations/{id}/release`: Returns an eligible conversation to automated handling.
- `POST /api/admin/sms/conversations/{id}/escalate`: Escalates with a required reason.
- `POST /api/admin/sms/conversations/{id}/resolve`: Resolves with a required note.
- `POST /api/admin/sms/conversations/{id}/notes`: Adds an internal staff note.
- `POST /api/admin/sms/conversations/{id}/corrections`: Records correction evidence without changing live knowledge.
- `POST /api/admin/sms/conversations/{id}/review-state/clear`: Clears review-only state without deleting drafts.
- `PATCH /api/admin/sms/conversations/{id}/controls`: Persists pin, block, and per-conversation AI settings.
- `GET /api/admin/sms/conversations/drafts/queue`: Lists drafts pending staff sign-off.
- `POST /api/admin/sms/conversations/drafts/{id}/review`: Edits, approves, or discards one draft.
- `POST /api/admin/sms/conversations/drafts/bulk/discard`: Discards multiple drafts in bulk with an audited reason.
- `POST /api/admin/sms/conversations/messages/{id}/approve`: Approves and queues a draft for dispatch.
- `POST /api/admin/sms/conversations/messages/{id}/discard`: Discards a single draft.
- `GET /api/admin/sms/arrivals`: Polls structural PII-free active arrivals lobby sessions.
- `POST /api/admin/sms/arrivals`: Creates a digest-backed arrival session for a booking and returns the one-time fragment invitation path `/arrive#<token>`.
- `GET /api/admin/sms/arrivals/{id}`: Fetches authenticated tenant-scoped arrival detail and live arrival chat messages.
- `POST /api/admin/sms/arrivals/{id}/messages`: Posts a staff reply into `arrival_messages` and auto-pauses the AI Waiting Concierge.
- `POST /api/admin/sms/arrivals/{id}/acknowledge`: Clears arrival alert.
- `GET /api/admin/sms/arrivals/events`: Header-authenticated SSE stream of PII-free tenant arrival, alert, and call-signal events.
- `POST /api/admin/sms/arrivals/{id}/call/signal`: Persists and relays anonymized staff WebRTC audio signaling frames (100 KB cap).
- `GET /api/admin/push/vapid-public-key`, `POST /api/admin/push/subscribe`, `DELETE /api/admin/push/subscribe`, `POST /api/admin/push/test`: Authenticated VAPID Web Push subscription and self-test endpoints (fail-closed `503` when VAPID keys are unset).
- `GET /api/public/arrival/session`, `POST /api/public/arrival/arrive`, `GET /api/public/arrival/messages`, `POST /api/public/arrival/messages`, `GET /api/public/arrival/events`, `POST /api/public/arrival/call/signal`: Capability-authenticated (`X-Arrival-Token` header) public Arrival v2 customer endpoints.
- `GET /api/admin/operational-settings`, `PUT /api/admin/operational-settings`, `GET/PUT /api/admin/operational-settings/daily-agent-note`, `GET /api/admin/operational-settings/user-presence`, `POST /api/admin/operational-settings/user-alarm/trigger`, `POST /api/admin/operational-settings/user-alarm/silence`, `GET/POST /api/admin/operational-settings/ai-photos`, `PATCH/DELETE /api/admin/operational-settings/ai-photos/{id}`, `GET /api/admin/operational-settings/ai-photos/{id}/image`, `POST/GET/DELETE /api/admin/operational-settings/quick-replies/{slot}/image`, `POST/GET/DELETE /api/admin/operational-settings/parking-image`, `GET/DELETE /api/admin/operational-settings/blocked-contacts`: Tenant-scoped operational settings (including Daily Agent Note, audio quiet rules, `min_booking_notice_minutes`, `user_assistant_ai_enabled`, `show_message_avatars`, custom Q&A rules, and Late-Client Appointment Monitor), live presence & remote manual alarm, AI photo MMS gallery, quick-reply & parking media, and centralized blocked-contacts management.
- `POST /api/admin/sms/conversations/clear-pending-drafts`, `POST /api/admin/sms/conversations/clear-review-tags`: Bulk tenant-scoped utilities to discard pending AI drafts and clear `needs-review` tags.
- `GET /api/admin/appointment-workflows`, `GET /api/admin/appointment-workflows/{case_id}`, `GET /api/admin/appointment-workflows/assistant/thread`, `POST /api/admin/appointment-workflows/assistant/message`, `POST /api/admin/appointment-workflows/{case_id}/actions/{action}`, `POST /api/admin/appointment-workflows/alerts/ack`, `POST /api/admin/appointment-workflows/run-check`, `POST /api/admin/appointment-workflows/{case_id}/nudge`, `POST /api/admin/appointment-workflows/{case_id}/resolve`: Tenant- and provider-scoped Late-Client Appointment Monitor, persistent Assistant chat thread, 1-tap actions, and alert acknowledgement endpoints.
- `GET /api/admin/booking-operations/policy`, `PUT /api/admin/booking-operations/policy`, `GET /api/admin/booking-operations/disruptions`, `GET /api/admin/booking-operations/disruptions/{case_id}`, `POST /api/admin/booking-operations/disruptions/{case_id}/actions`, `GET /api/admin/booking-operations/scheduled-actions`, `DELETE /api/admin/booking-operations/scheduled-actions/{action_id}`: Versioned Booking Operations Policy (21 settings), multi-booking disruption case controls, and durable scheduled action management.
- `GET /api/mobile/events`, `GET /api/mobile/app-config`, `GET/PUT /api/mobile/voice-trigger-settings`, `POST /api/mobile/arrivals/{id}/acknowledge`, `POST /api/mobile/arrivals/{id}/ack-end-warning`: Header-authenticated SSE stream (`DeclarativeAlertEnvelope.kt` wire format with Redis-backed monotonic integer `id:`, initial `snapshot` frame, and immediate individual replay of active unacked arrivals, end-warnings, and ringing `SmsArrivalCallSession` calls) consumed by both `<GlobalOperationalAlarm />` (including `new_booking` and `calendar_refresh` live calendar sync) and the Android companion app.
- `GET /api/admin/sms/conversations/quick-tools`: Fetches the 5 programmable macro slots (0-4) for the active tenant/operator.
- `POST /api/admin/sms/conversations/quick-tools`: Saves or updates an individual macro slot (`{ slot_index, label, content }`).
- `GET /api/admin/sms/knowledge/proposals`: Lists pending knowledge proposals awaiting human curator review.
- `POST /api/admin/sms/knowledge/proposals/{id}/resolve`: Resolves a proposal with `{ action: 'approve' | 'dismiss' }`.
- `GET /api/admin/sms/curator/status`: Retrieves autonomous curation statistics (active memories, superseded memories, pending proposals, processed learning events).
- `POST /api/admin/sms/curator/process`: Triggers autonomous curation on pending learning events for the active tenant.
- `POST /api/admin/sms/conversations/{id}/answer-info-request`: Submits staff answer to an information request, queuing learning proposals for curator review.
- `GET /api/admin/sms/bootcamp/personas`: Returns the 12 canonical Boot Camp persona definitions (id, name, category, description).
- `GET /api/admin/sms/bootcamp/scenarios`: Returns available scenario packs (`basic_communication`, `booking`, `knowledge_gaps`, etc.) and scenarios for targeted testing.
- `POST /api/admin/sms/bootcamp/runs`: Initiates a simulated test run with selected personas, turns, autonomy level, scenario IDs, and style calibration (fails closed with HTTP `503` when OpenAI is unconfigured).
- `POST /api/admin/sms/bootcamp/runs/{run_id}/control`: Controls active test run execution (`pause`, `resume`, `stop`).
- `DELETE /api/admin/sms/bootcamp/runs`: Clears all simulated test run threads and resets state.
- `GET /api/admin/sms/bootcamp/runs/latest`: Polls current test run state and conversation progress.
- `POST /api/admin/sms/bootcamp/conversations/{id}/information-request/respond`: Submits owner ground-truth lesson for an information request handoff, clears handoff state, and resumes remaining turns via `BootcampRunner.resume_conversation` when `current_turn < max_turns` (fails closed with HTTP `503` when OpenAI is unconfigured).
- `POST /api/admin/sms/bootcamp/conversations/{id}/drafts/{message_id}/review`: Reviews, approves, edits, or discards simulation drafts, advancing the turn upon approval.
- `POST /api/admin/sms/bootcamp/profile/apply`: Applies Style Laboratory calibration to Tori.
- `POST /api/admin/sms/bootcamp/profile/undo`: Reverts to the previous style calibration.
- `GET /api/admin/sms/bootcamp/settings`: Fetches isolated Bootcamp agent settings and prompt templates.
- `PUT /api/admin/sms/bootcamp/settings`: Persists isolated Bootcamp agent settings and prompt templates.

---

## Core Workflows & Contracts

### 1. Human Takeover Workflow
1. Inbound SMS arrives; AI begins conversation under `state: 'auto-reply'`.
2. Staff clicks **Take Over** in `inbox.tsx`.
3. Frontend posts to `/api/admin/sms/conversations/{id}/takeover`.
4. Conversation transitions to `state: 'taken-over'`. The AI engine halts automated responses, leaving the channel entirely in staff control until explicitly released.
5. Release is disabled in the UI while a contact is blocked or a conversation is in review, escalated, or resolved state. The server performs the final line/account safety check.

### 2. Conversation Controls and Draft Review

1. Pin, block, and AI enablement are persisted with `PATCH /api/admin/sms/conversations/{id}/controls`; browser-local state is not authoritative.
2. Blocking a contact disables the composer and the backend pauses automated handling.
3. Drafts are visually distinct from sent messages. Approve/discard use the draft moderation endpoints.
4. An edited draft is submitted once through `POST /api/admin/sms/conversations/drafts/{id}/review` with `action: approve`; the UI does not create a second staff message and then discard the original draft.
5. The inbox links to the authoritative FastAPI Bookings client, booking, and arrival workspaces. It does not create a booking from local form state or claim a booking is confirmed.

### 3. Standalone Draft Triage Queue & Bulk Actions Workflow

1. **Direct Queue Ingestion**: The standalone triage tab loads pending drafts directly via `GET /api/admin/sms/conversations/drafts/queue`, eliminating previous N+1 query loops over conversations.
2. **Empty State Integrity**: When no drafts are pending, renders an authoritative empty state ("All caught up! No pending AI drafts to review.") with zero mock fallback data.
3. **Customer Inbound Context**: Inbound inquiries (`inbound_snippet` or `customer_message`) are rendered in dedicated customer speech bubbles above the proposed AI draft. Missing context on selected drafts is lazily populated from the conversation timeline.
4. **Draft Moderation & Amber-Dashed Styling**: Proposed drafts mirror inbox styling (`bg-amber-500/10 border-dashed border-amber-500/40`), display "AI Draft" badges, and include character and segment counters (160 characters per SMS segment, max 1600 characters).
5. **Audited Single-Turn Edits**: In-place edits are submitted and approved via `POST /api/admin/sms/conversations/drafts/{id}/review` with `{ action: 'approve', text }`. This maintains draft audit lineage, dispatches the edited message, and avoids unintended human takeover transitions.
6. **Individual & Bulk Moderation Actions**:
   - Single approval: `POST /api/admin/sms/conversations/messages/{id}/approve`
   - Single discard: `POST /api/admin/sms/conversations/messages/{id}/discard`
   - Multi-select bulk discard: Operators select multiple draft cards or click "Select All" to trigger `POST /api/admin/sms/conversations/drafts/bulk/discard` with `{ message_ids, reason }`. A mandatory modal dialog captures the audited reason before execution.

### 4. Arrival Notification Flow
```
Client sends SMS ("I'm here in bay 4")
                 │
                 ▼
  Backend extracts arrival intent
                 │
                 ▼
  Arrivals Lobby Board (arrivals-tab.tsx)
  - Flashes amber badge
  - Plays chime (if audio unmuted)
  - Displays client name, provider, and elapsed timer
                 │
                 ▼
  Staff clicks "Acknowledge"
  - Records acknowledgement
  - Clears the active arrival alert
```

### 5. 3-Pane Workspace & Internal Notes Workflow
1. **Persistent 3-Pane Layout**:
   - **Pane 1 (Left Sidebar, `w-80 border-r`)**: Real-time conversation list with search, status filters (`All`, `Automatic`, `Needs review`, `Human`, `Escalated`, `Resolved`), unread counters, pin badges, and SLA/booking indicators.
   - **Pane 2 (Center Workspace, `flex-1 min-w-0`)**: Conversation header with AI auto-reply toggling, quick action buttons, chronological message/event/note timeline, and manual SMS composer.
   - **Pane 3 (Right Panel, `w-80 border-l bg-muted/10`)**: Persistent client profile (name, phone, client ID, provider, line/account badges), active booking and arrival lobby snippets with deep links, dedicated internal staff notes stream, and inline note composer.
2. **Desktop Collapse & Mobile Drawer**:
   - On desktop viewports (`lg+`), Pane 3 is displayed inline and can be collapsed/expanded via the `PanelRight` header button (`showNotesPanel`).
   - On mobile and narrow viewports, the header provides a dedicated notes button that opens a slide-over notes drawer (`showNotesMobile`) without crowding message history.
3. **Internal Notes Stream & Submission**:
   - Filtered from the timeline (`kind === 'internal_note'`), notes display author/staff badges, precise timestamps, and note content in a scrollable list.
   - Inline composer allows staff to enter internal notes with a `Ctrl+Enter` / `Cmd+Enter` keyboard shortcut.
   - Note dispatch calls `POST /api/admin/sms/conversations/{id}/notes`, appends the note optimistically, and refreshes the timeline. Notes remain strictly internal to staff and are never dispatched to customer carriers.
4. **AI Draft Card Moderation & Keyboard Parity**:
   - AI drafts stand out with amber dashed borders (`bg-amber-500/10 border-dashed border-amber-500/40`), clear "AI Draft" badge, and one-click actions: **Approve & Send** (`POST /api/admin/sms/conversations/messages/{id}/approve`), **Edit Draft** (inline textarea with single-turn approval submission), and **Discard** (`POST /api/admin/sms/conversations/messages/{id}/discard`).
   - Manual SMS composer supports `Cmd+Enter` / `Ctrl+Enter` or `Enter` for rapid keyboard dispatch.

### 6. Assistant Quick Tools & Calendar Availability Insertion

1. **Programmable Macros (5 Slots)**:
   - Operators access 5 programmable macro keys (`0` to `4`) backed by `GET /api/admin/sms/conversations/quick-tools`.
   - Macros provide instantaneous standard responses (e.g. Pricing, Location, Hours, Cancellation Policy, Thanks).
   - Tapping any macro calls `onInsert(macro.content)`, pastes the snippet cleanly into the manual SMS composer (`composeText`), and immediately dismisses the sheet for rapid dispatch.
   - Long-pressing (500ms) or right-clicking any macro card triggers the macro editor modal dialog.
   - The label is strictly validated and capped at 8 characters (`maxLength={8}`) to preserve grid aesthetics on both desktop and mobile viewports.
   - Updates post individually to `POST /api/admin/sms/conversations/quick-tools` with payload `{ slot_index, label, content }`, persisting per-operator overrides in PostgreSQL while mirroring to `localStorage` as an offline fallback.

2. **Live Calendar Availability Inspector**:
   - The expanding calendar drawer fetches live catalog services and existing bookings to generate real-time opening slots across the next 5 days.
   - Operators can toggle service duration filters (15m, 30m, 45m, 60m, 90m) to recalculate slot conflicts dynamically.
   - Clicking an available slot immediately formats a natural client booking invitation (*"We have an available appointment slot on {day} ({date}) at {time} for a {duration}-min session. Would you like me to book this for you?"*), inserts it into the composer, and closes the quick tools drawer.

3. **Composer Trigger Button**:
   - A dedicated quick tools trigger button (`<Button variant="ghost" size="icon" onClick={() => setShowQuickTools(true)}><Zap className="h-4 w-4" /></Button>`) is embedded directly in the message composer toolbar next to the Send button.

### 7. Governed Knowledge Curator Review Workflow

1. **Governed Knowledge Ingestion**:
   - In accordance with Section 3 of `AGENTS.md`, conversation transcripts and operator corrections *never* silently or automatically mutate durable AI knowledge.
   - Candidate facts, ambiguities, and business changes detected during conversation analysis enter a review queue via `GET /api/admin/sms/knowledge/proposals`.
2. **Proposal Taxonomy & Visual Differentiation**:
   - `gap`: Missing operational or domain knowledge identified from unanswered customer inquiries (amber badge).
   - `conflict`: Contradictory business rules or schedule collisions requiring explicit staff resolution (rose badge).
   - `duplicate`: Redundant knowledge variations detected against existing durable memory (slate badge).
   - `add`: New candidate durable facts proposed for general RAG retrieval (emerald badge).
   - `stale` / `supersede`: Outdated information candidates flagged for archival or replacement (purple badge).
3. **Autonomous Curator Engine Status Card in `settings.tsx`**:
   - Docked prominently at the top of the **Curator Proposals** tab, consuming `GET /api/admin/sms/curator/status`.
   - Real-time 4-metric telemetry grid:
     - **Active Memories**: Approved facts actively informing AI responder context.
     - **Superseded Memories**: Outdated knowledge versions safely archived with provenance preserved.
     - **Pending Proposals**: Proposals awaiting operator sign-off.
     - **Processed Learning Events**: Total ingested learning events evaluated by the governance pipeline.
   - **Run Autonomous Curation Action**: Operators trigger batch evaluation of pending learning events via `POST /api/admin/sms/curator/process` with `{ limit: 50 }`. Emits a toast notification summarizing processed events and curated/superseded memory counts, then reactively refreshes curator status and proposal lists.
4. **Curator Review Station & Audited Resolution**:
   - Displayed under the **Curator Proposals** tab with real-time pending counter badge and a notification callout on the Shared Knowledge tab.
   - Each pending proposal card renders the original customer inquiry, proposed durable response text, reason code, and curator confidence score.
   - **Approve**: Calls `POST /api/admin/sms/knowledge/proposals/{id}/resolve` with `{ action: 'approve' }`. Promotes the proposed text into durable memory and automatically refreshes the active knowledge base.
   - **Dismiss**: Calls `POST /api/admin/sms/knowledge/proposals/{id}/resolve` with `{ action: 'dismiss' }`. Closes the proposal without altering tenant RAG context.

### 8. Assistant Messages Replica & Mobile Bottom Navigation Workflow

1. **Standalone 1:1 Messages View (`assistant-messages-page.tsx`)**:
   - Uses strict semantic theme tokens supporting light and dark modes.
   - **Mobile-First Card Container**: Centered card (`max-w-3xl bg-card text-card-foreground border-x border-border shadow-md`) nested inside an outer wrapper (`flex-1 w-full flex flex-col overflow-hidden bg-background text-foreground`), filling vertical height cleanly without floating gaps.
   - **Header State**: Renders compact list header (`px-3 py-2`) with search bar (`bg-muted/60 dark:bg-muted/30 border-border text-foreground placeholder:text-muted-foreground`), global Catch-up refresh button (`border-border bg-muted/40 hover:bg-muted text-foreground`), global AI toggle pill, and Train toggle pill when viewing the conversation list; renders round back button (`bg-muted text-foreground hover:bg-muted/80`), customer contact header (`SMS · Active Chat`, title `text-foreground`), and thread AI status pill with compact padding (`px-3 py-2`) when inside an active thread.
   - **Thread List**: Renders gradient avatars (`from-indigo-500 to-violet-600`), customer name/phone (`text-foreground font-semibold`), preview snippet (`text-muted-foreground`), time, unread badge pill (`bg-emerald-500`), and badges with theme-aware borders for `SMS`, `Arrived`, `Draft`, and `Blocked`.
   - **Chat Timeline Viewport**: Structured viewport (`flex min-h-0 flex-1 flex-col bg-muted/30 dark:bg-background/80 overflow-y-auto px-3 py-3 space-y-2.5`) with authentic theme-aware bubble styling:
     - Customer inbound SMS: `self-start max-w-[82%] rounded-2xl rounded-bl-md bg-card dark:bg-muted/80 text-foreground border border-border/80 shadow-xs px-3.5 py-2.5 text-[14px]`
     - Staff manual reply: `self-end max-w-[82%] rounded-2xl rounded-br-md bg-slate-700 dark:bg-slate-800 text-white shadow-xs px-3.5 py-2.5 text-[14px]`
     - AI auto-reply (sent): `self-end max-w-[82%] rounded-2xl rounded-br-md bg-blue-600 dark:bg-blue-700 text-white shadow-xs px-3.5 py-2.5 text-[14px]` with top label `AI` and flag button opening the correction evidence modal (`POST /api/admin/sms/conversations/{id}/corrections`).
     - AI draft (unsent/pending): `self-end max-w-[85%] rounded-2xl rounded-br-md border border-blue-400/60 dark:border-blue-700/60 bg-blue-50/80 dark:bg-blue-950/40 text-foreground shadow-xs px-3.5 py-2.5` with top label `AI draft—not sent`, inline editable textarea, and action buttons: `[Edit]`, `[Discard]`, `[Send]`.
     - Client Arrived notification pill: Centered badge `border border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 rounded-full px-3 py-1 text-xs font-bold shadow-xs`.
   - **Information Request Accordion**:
     - High-visibility red accordion bar (`bg-red-700 hover:bg-red-800 text-white text-xs font-black uppercase tracking-wider py-2.5 px-4 rounded-lg cursor-pointer flex justify-between items-center`) displayed when a thread requires staff information input.
     - Expanding drawer with prompt, staff ground-truth textarea, `[Send reply and save learning]`, and `[Remove request]`. Submissions call `POST /api/admin/sms/conversations/{id}/answer-info-request`.
   - **Composer**: Auto-expanding textarea (`bg-card dark:bg-muted/30 border-border text-foreground placeholder:text-muted-foreground focus:border-indigo-500 focus:bg-card focus:outline-none leading-snug flex-1 rounded-3xl border px-4 py-2.5 text-[14px] max-h-36 min-h-11 resize-none`) with circular green send button (`grid h-11 w-11 shrink-0 place-items-center rounded-full bg-emerald-600 text-white shadow-sm active:scale-95`) supporting `Cmd+Enter` / `Ctrl+Enter` dispatch.
   - **Bottom 5-Button Toolbar**: 5-column grid (`grid grid-cols-5 gap-1 pt-1 pb-1 border-t border-border/60`) providing buttons styled with `bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted` for `AI On / AI Off` takeover toggle, `Tools` (`QuickToolsSheet`), `Booking` (deep-linking to `/admin/bookings`), `Pin / Unpin`, and `Block / Unblock`.

2. **Mobile Bottom Navigation Bar & Horizontal Tabs Slider (`sms-assistant.tsx`)**:
   - Fixed mobile bottom navigation bar (`data-testid="mobile-bottom-nav"`, `sm:hidden z-40 flex h-16 w-full shrink-0 border-t border-slate-800 bg-slate-900 text-white shadow-lg select-none`).
   - 6 primary mobile operational destinations:
     - `messages` -> "Messages" (`MessagesSquare`)
     - `arrivals` -> "Arrivals" (`DoorOpen`)
     - `triage` -> "Triage" (`Sparkles`)
     - `accounts` -> "Lines" (`Smartphone`)
     - `bootcamp` -> "Bootcamp" (`Bot`)
     - `settings` -> "Settings" (`Settings`)
   - Container layout uses `flex-1 min-h-0` so the message composer docks directly atop the bottom navigation bar without overlapping, clipping, or requiring manual padding spacers.
   - Interactive Horizontal Tabs Slider:
     - Wraps the top `<TabsList>` in a smooth-scrolling horizontal container with Left and Right chevron buttons (`scrollBy({ left: +/-200, behavior: 'smooth' })`).
     - Includes dynamic edge gradient fade masks that visually signal off-screen overflow when tabs can be scrolled.
     - Enforces strict non-wrapping tabs (`flex-nowrap shrink-0 whitespace-nowrap`).
     - Employs a `ResizeObserver` and scroll listener to enable/disable arrow controls reactively.
     - Automatically centers any active tab into view when selected via URL parameter or programmatic event (`activeEl.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'center' })`).
   - Vertically streamlined layout: Redundant page title/subtitle header panel was removed to eliminate duplicate branding and reclaim vertical viewport real-estate for conversation timelines, queues, and composers.

### 9. Assistant Bootcamp Simulation & Information Request Learning Loop

1. **Provider Scoping & Toolbar Controls**:
   - The Bootcamp toolbar provides a **Provider Selector** dropdown populated dynamically from `/api/admin/providers`.
   - Selecting a provider scopes the entire Bootcamp context: run creation (`provider_id`), conversation threads, Style Lab traits, settings loading/saving, and active prompt assembly.
   - Run status is prominently tracked via the header Status Pill (`running` [emerald], `paused` [amber], `failed` [red], `completed`/`stopped` [slate]).
   - **Active Run Controls & UUID Handling**: Bootcamp run IDs are stored as raw string UUIDs (`String(runData.id) | null`) rather than being converted to numbers (which yielded `NaN` and skipped API calls).
   - Clicking **Pause**, **Resume**, or **Stop** requires an active run ID (displaying an error toast if absent) and dispatches `POST /api/admin/sms/bootcamp/runs/{run_id}/control` with `{ operation: "pause" | "resume" | "stop" }` using the UUID string. UI state updates reactively from the returned backend run object, preventing optimistic drift.
   - **Provider-Scoped Reset**: Clicking **Reset** deletes simulation runs scoped to the selected provider (`DELETE /api/admin/sms/bootcamp/runs?provider_id={id}`), updating button labels dynamically ("Reset Provider Runs" vs "Reset All Runs"). If runs are active (`running` or `paused`), the backend returns a 409 Conflict, which the UI reports cleanly to the user without silent failure or error swallowing.

2. **Persona Selection, Multi-Turn Setup & Multiple Scenarios**:
   - Operators select from 12 distinct customer personas covering diverse customer behaviors (`cranky-carl`, `sarcastic-sam`, `deadpan-dave`, `passive-paul`, `happy-harry`, `nervous-neil`, `time-waster-terry`, `chatty-charlie`, `budget-bob`, `curious-colin`, `discreet-dominic`, `pushy-pete`).
   - **Scenario Catalogs & Multiple Scenarios per Persona**: Conversations are indexed and keyed by `conversationId` rather than `personaId`. Selecting multiple scenarios alongside personas generates distinct parallel conversations per scenario without collision.
   - **Turns per Thread**: Sleek horizontal inline row pairing the label and live numeric readout (`Turns/Thread: (X)`) directly with the range slider (`accent-primary`, min 2, max 12, default 5).
   - **Autonomy Level Selector**: Ultra-compact segmented 3-button bar (`L1 Review`, `L2 Semi`, `L3 Full`).
     - `L1 Review` (Review Every Turn): Pauses on drafts for operator sign-off.
     - `L2 Semi` (Semi-Autonomous, Default): Automatically dispatches replies, pausing on handoffs and knowledge gaps.
     - `L3 Full` (Full Simulation): Fully autonomous execution across all turns.

3. **Style Laboratory Calibration & Persistence**:
   - Calibrates 8 personality traits on a 0 to 5 scale: `Flirtiness`, `Cheerfulness`, `Wit`, `Sarcasm`, `Warmth`, `Directness`, `Chattiness`, and `Patience`.
   - On component mount or provider selection change, the active style profile is fetched from `GET /api/admin/sms/bootcamp/profile?provider_id={id}`.
   - **Apply to Tori**: Posts `{ styleProfile: values, provider_id: selectedProviderId }` to `/api/admin/sms/bootcamp/profile/apply`.
   - **Undo**: Posts `{ provider_id: selectedProviderId }` to `/api/admin/sms/bootcamp/profile/undo` to revert to previous calibration.

4. **Bootcamp Settings & Model Configuration (`BootcampSettingsTab`)**:
   - Dedicated provider-scoped settings interface persisting `agent_name`, `model` (e.g. `gpt-4o-mini`, `gpt-4o`), `role_description`, `training_notes`, and `learned_facts`.
   - Supports prompt template placeholders: `{agent_name}`, `{traits}`, `{business_name}`, and `{provider_name}` with quick-insert badge buttons.
   - Automatically synchronizes with provider selection and handles server response errors with explicit error toasts.
   - **Reset Defaults Persistence**: Clicking "Reset Defaults" issues a `PUT /api/admin/sms/bootcamp/settings` call persisting cleared values to the database before updating local component state and cache, ensuring defaults survive browser refreshes.

5. **Unified Thread Panel & Tori Information Request Workflow**:
   - The middle column of Bootcamp embeds the shared `<AssistantThreadPanel mode="bootcamp" ... />`.
   - When a persona probes an unconfirmed policy or boundary, Tori flags `needsHandoff: true`.
   - The thread workspace triggers the high-visibility red **Information Request Accordion** (`bg-red-700 hover:bg-red-800 text-white`).
   - Submitting an answer calls `POST /api/admin/sms/bootcamp/conversations/{id}/information-request/respond` with `{ information: answer }`, which creates reviewable knowledge proposals, logs learning events with provider scoping, generates Tori's reply, and clears the handoff state.

6. **Draft Turn Progression in Level 1 & Staff Injection**:
   - In Level 1 autonomy, Tori generates draft responses rendered as interactive draft cards.
   - **Approve Draft**: Dispatches `action: 'approve'` to `POST /api/admin/sms/bootcamp/conversations/{id}/drafts/{message_id}/review`, transitions the draft to sent, updates local state, and advances the simulation to the next turn via `BOOTCAMP_RUNNER.advance_turn`.
   - **Discard Draft**: Discarding marks the draft as discarded and stops the thread.
   - **Edit & Send Draft**: Submits edited draft text, saving learning diffs and advancing the turn.

7. **Sandbox Isolation & Safety**:
   - All Bootcamp conversations, runs, and settings are strictly sandboxed.
   - Zero carrier SMS messages are dispatched, and no live bookings or database records are modified.

### 10. Operational Viewport & Vertical Space Architecture

1. **Global Header Slimming (`app-header.tsx`)**:
   - The global application header height is slimmed from `h-16` (64px) to `h-12` (48px).
   - Horizontal padding is tightened from `px-3 sm:gap-3 sm:px-6` to `px-3 sm:gap-2 sm:px-4`.
   - Child components (SidebarTrigger, notification bell, action buttons) are standardized to compact sizes (`h-8 w-8`, `size="sm"`), reclaiming 16px of vertical screen real-estate across all admin viewports.

2. **Route-Aware Operational Mode in Global Shell (`admin-layout.tsx`)**:
   - The global layout detects high-density operational routes (`/admin/sms-assistant`, `/admin/calendar`, `/admin/messages`):
     ```typescript
     const isOperationalRoute = location.pathname.startsWith('/admin/sms-assistant') ||
                                location.pathname.startsWith('/admin/calendar') ||
                                location.pathname.startsWith('/admin/messages');
     ```
   - For operational routes, `#main-content` adopts a full-bleed, edge-to-edge vertical canvas with ZERO outer padding:
     `"min-h-0 flex-1 flex flex-col p-0 overflow-hidden"`.
     This completely eliminates redundant outer margins, padding, and nested duplicate scrollbars, allowing operational workspaces to dock flush against the header.
   - For standard document/form pages, padding is reduced from bloated `p-8` (32px) to compact responsive bounds:
     `"min-h-0 flex-1 overflow-y-auto p-3 sm:p-4 md:p-5 min-w-0 overflow-x-hidden pb-[calc(1.5rem+env(safe-area-inset-bottom))]"`

3. **SMS Assistant Flush Docking (`sms-assistant.tsx`)**:
   - Root `<section>` outer padding is eliminated (`p-0` instead of `p-0 sm:p-3 md:p-4`).
   - Tabs container top margin bloat is eliminated (`space-y-0` instead of `space-y-1.5 sm:space-y-3`).
   - Horizontal slider tabs bar docks cleanly against the top border with a thin border-b:
     `<div className="border-b border-border/80 bg-card/60 backdrop-blur-xs shrink-0">`.
   - All `<TabsContent>` elements use `flex-1 min-h-0 overflow-hidden flex flex-col` so sub-tabs (Messages, Inbox, Bootcamp, Arrivals, Triage, Settings) span the full available viewport height without awkward double padding or viewport clipping.

4. **Messages Viewport Optimization (`assistant-messages-page.tsx`)**:
   - Centered card container fills vertical height cleanly without floating gaps (`mx-auto flex h-full w-full max-w-3xl flex-col bg-card text-card-foreground border-x border-border shadow-md relative overflow-hidden`).
   - List header uses compact vertical padding (`px-3 py-2`), reducing search and global control bar height from ~54px to ~40px.
   - Active chat header inside `AssistantThreadPanel` utilizes compact `px-3 py-2` padding for seamless vertical continuity.

---

## Data Safety, Multi-Tenancy & PII Isolation

- **Provider & Tenant Isolation**: SMS accounts and conversations are strictly segmented by `tenant_id` and `provider_id`. Staff members only view messaging streams permitted by their organizational role.
- **Customer Address Visibility**: Customer SMS addresses are visible only inside the authenticated administrative workspace; they are not written to browser logs or telemetry by the inbox.
- **Server-Owned Controls**: Pin, block, and automated-response settings come from the tenant-scoped API. They are not stored in `localStorage`, preventing stale or cross-session policy state.
- **No Silent Learning**: The correction endpoint records audit and learning evidence only. It never changes live AI knowledge; any later curator promotion is a separate, explicitly reviewed workflow.
- **Booking Authority**: Messaging UI navigates to FastAPI Bookings booking management. It does not issue a direct booking write from incomplete conversation context.
- **Stale-response Protection**: Timeline responses carry a local request sequence and are applied only if the same conversation remains selected, preventing A-to-B selection races from displaying or addressing the wrong customer.
- **Idempotent Manual Send**: One stable `client_request_id` is retained for a failed/retried manual-send attempt, and the composer is locked while a send is in flight.

---

## Known Issues, Edge Cases & Outstanding Work

- **Polling vs WebSockets**: The inbox and arrivals tabs currently use interval polling (4s to 10s intervals). Migration to a unified WebSocket stream for lower latency updates is planned.
- **Audio Autoplay Restrictions**: Certain modern browsers block the arrival chime until the user interacts with the page (clicks anywhere on the document). An explicit audio toggle is provided in the header.
- **CSV export**: Conversation/audit CSV export remains unavailable pending an approved tenant-scoped backend contract and reporting authorization model.
- **List enrichment**: Durable priority/SLA, last-message preview, and booking/arrival indicator fields are optional UI capabilities but are not yet present in the base conversation response.
- **Review filter enrichment**: The `Needs review` filter recognises the authoritative `needs-review` lifecycle state and consumes `needs_review` if a future list aggregate supplies it.
- **Simulator isolation**: The legacy clinic-fixture `sms/simulator.tsx` tab has been removed; all conversational simulation is consolidated in Assistant Studio (`/admin/assistant-studio/simulator`), with `?tab=simulator` redirecting there automatically.
- **Backend integration dependency**: Timeline and audited staff action UI depends on the corresponding FastAPI routes landing in the backend commit. Verify the combined tree before release.

---

## Verification & Testing Commands

```bash
# Typecheck SMS module components
cd frontend
npm run build

# Run Oxlint across SMS assistant files
npx oxlint src/pages/admin/sms

# Run focused operations-list regression tests
node --experimental-strip-types --test src/pages/admin/sms/operations-state.test.ts

# Run SMS prompt/knowledge dialog layout regression tests
node --experimental-strip-types --test src/pages/admin/sms/settings-dialog-layout.test.ts
```

Campaign recipient selection uses client IDs and phone numbers; it does not accept or display a shared client name. Existing {name} templates use the neutral greeting “there”.


Website chat contacts are displayed in the staff inbox as unverified visitor-supplied information. They are not client identity or an authorization to use another conversation.

Mobile Message line settings accept its optional webhook signing secret in a masked field. When configured, the server requires signed callbacks and does not fall back to the legacy token; blank updates preserve the existing secret.
