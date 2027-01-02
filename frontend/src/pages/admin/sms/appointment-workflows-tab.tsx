import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import {
  AlertCircle,
  BellRing,
  Bot,
  CalendarClock,
  CheckCircle2,
  Clock,
  History,
  Loader2,
  RefreshCw,
  Send,
  ShieldAlert,
  Sparkles,
  Timer,
  UserCheck,
  X,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import { ApiError, apiClient } from "@/lib/api";

export interface AppointmentWorkflowEventItem {
  id: number;
  case_id: number;
  tenant_id: number;
  event_type: string;
  actor_type: string;
  actor_user_id: number | null;
  idempotency_key: string;
  meta: Record<string, unknown> | null;
  created_at: string;
}

export interface OfferedSlotItem {
  index?: number;
  label?: string;
  start_time: string;
  end_time: string;
}

export interface AppointmentWorkflowCaseItem {
  id: number;
  tenant_id: number;
  booking_id: number;
  provider_id: number;
  client_id: number;
  conversation_id: number | null;
  state: string;
  automation_paused: boolean;
  check_in_prompt_sent_at: string | null;
  late_nudge_count: number;
  last_nudge_at: string | null;
  reported_eta_minutes: number | null;
  reported_eta_at: string | null;
  expected_arrival_at: string | null;
  escalated_at: string | null;
  escalation_reason: string | null;
  resolved_at: string | null;
  resolution_reason: string | null;
  next_check_at: string | null;
  monitored_start_time: string | null;
  proposed_start_time: string | null;
  proposed_end_time: string | null;
  offered_slots_json: OfferedSlotItem[] | null;
  requires_user_attention: boolean;
  user_alert_acked_at: string | null;
  lease_until: string | null;
  context_json: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  booking_start_time: string | null;
  booking_end_time: string | null;
  booking_status: string | null;
  service_name: string | null;
  provider_name: string | null;
  client_name: string | null;
  arrived_at: string | null;
}

export interface AppointmentWorkflowCaseDetail extends AppointmentWorkflowCaseItem {
  events: AppointmentWorkflowEventItem[];
}

export interface AssistantMessageActionOption {
  action: string;
  label: string;
  style?: "primary" | "secondary" | "danger" | string;
  case_id?: number;
  slot_index?: number;
  new_start?: string;
  new_end?: string;
}

export interface AppointmentAssistantMessageItem {
  id: number;
  tenant_id: number;
  provider_id: number | null;
  case_id: number | null;
  booking_id: number | null;
  sender: "user" | "assistant" | "system" | string;
  text: string;
  metadata_json: {
    actions?: AssistantMessageActionOption[];
    [key: string]: unknown;
  } | null;
  requires_alert: boolean;
  alert_acked_at: string | null;
  created_at: string;
}

interface AppointmentAssistantThreadResponse {
  messages: AppointmentAssistantMessageItem[];
  unacked_alert_count: number;
}

interface AppointmentAssistantMessageReplyResponse {
  user_message: AppointmentAssistantMessageItem;
  assistant_message: AppointmentAssistantMessageItem;
}

interface RunCheckSummary {
  checked_bookings: number;
  cases_created: number;
  check_ins_sent: number;
  late_nudges_sent: number;
  escalated: number;
  auto_resolved: number;
}

interface WorkflowOperationalSettings {
  appointment_workflow_enabled: boolean;
  appointment_grace_minutes: number;
  appointment_followup_interval_minutes: number;
  appointment_max_followups: number;
  appointment_no_show_threshold_minutes: number;
}

interface DisruptionParticipantItem {
  id: number;
  case_id: number;
  booking_id: number;
  booking_version_snapshot: number;
  role: string;
  original_start_time: string;
  original_end_time: string;
  projected_start_time: string;
  projected_end_time: string;
  predicted_wait_minutes: number;
  proposed_start_time: string | null;
  proposed_end_time: string | null;
  consent_status: string;
}

interface DisruptionPlanItem {
  id: number;
  case_id: number;
  plan_version: number;
  feasible: boolean;
  hard_constraint_violations_json: string[];
  score_tuple_json: number[];
  rationale: string;
  steps_json: Array<Record<string, unknown>>;
  status: string;
  created_at: string;
}

interface DisruptionCaseSummaryItem {
  id: number;
  tenant_id: number;
  provider_id: number;
  target_local_date: string;
  state: string;
  trigger_source: string;
  policy_version: number;
  escalation_reason: string | null;
  paused_at: string | null;
  created_at: string;
  updated_at: string;
}

interface DisruptionCaseDetailItem extends DisruptionCaseSummaryItem {
  participants: DisruptionParticipantItem[];
  plans: DisruptionPlanItem[];
}

interface ScheduledActionItem {
  id: number;
  tenant_id: number;
  provider_id: number | null;
  booking_id: number | null;
  disruption_case_id: number | null;
  action_type: string;
  due_at: string;
  expires_at: string | null;
  status: string;
  skip_or_error_reason: string | null;
  created_at: string;
}

type DisruptionOperatorAction = "approve" | "pause" | "resume" | "escalate" | "close" | "replan";

type CaseActionType =
  | "approve_reschedule"
  | "accept_slot"
  | "reject_reschedule"
  | "send_followup"
  | "keep_slot"
  | "cancel_booking"
  | "mark_arrived"
  | "dismiss";

const TERMINAL_WORKFLOW_STATES = new Set([
  "resolved",
  "resolved_arrived",
  "resolved_no_show",
  "resolved_cancelled",
  "resolved_dismissed",
]);

function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    const detail = err.data?.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    const nested = err.data?.error?.message;
    if (typeof nested === "string" && nested.trim()) return nested;
    if (err.message.trim()) return err.message;
  }
  if (err instanceof Error && err.message.trim()) {
    return err.message;
  }
  if (typeof err === "object" && err !== null) {
    const maybeErr = err as {
      data?: { detail?: string; error?: { message?: string } };
      message?: string;
    };
    if (typeof maybeErr.data?.detail === "string" && maybeErr.data.detail.trim()) {
      return maybeErr.data.detail;
    }
    if (typeof maybeErr.data?.error?.message === "string" && maybeErr.data.error.message.trim()) {
      return maybeErr.data.error.message;
    }
    if (typeof maybeErr.message === "string" && maybeErr.message.trim()) {
      return maybeErr.message;
    }
  }
  return fallback;
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
  });
}

function formatTime(value: string | null | undefined): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
    hour12: true,
  });
}

function formatStateLabel(state: string): string {
  return state
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function getStatePillClasses(state: string, requiresAttention?: boolean): string {
  if (state === "awaiting_user_decision" || state === "escalated" || requiresAttention) {
    return "border-amber-500/40 bg-amber-500/15 text-amber-600 dark:text-amber-300";
  }
  if (state === "failed" || state === "resolved_no_show" || state === "resolved_cancelled") {
    return "border-rose-500/40 bg-rose-500/15 text-rose-600 dark:text-rose-300";
  }
  if (state === "resolved_arrived" || state === "resolved") {
    return "border-emerald-500/40 bg-emerald-500/15 text-emerald-600 dark:text-emerald-300";
  }
  if (
    state === "awaiting_client_reply" ||
    state === "eta_received" ||
    state === "negotiating" ||
    state === "running_late"
  ) {
    return "border-indigo-500/40 bg-indigo-500/15 text-indigo-600 dark:text-indigo-300";
  }
  return "border-border bg-muted text-muted-foreground";
}

function getCaseSummaryLabel(item: AppointmentWorkflowCaseItem): string {
  const parts = [item.client_name, item.service_name].filter(
    (part): part is string => typeof part === "string" && part.trim().length > 0,
  );
  if (parts.length > 0) return parts.join(" · ");
  return `Booking #${item.booking_id}`;
}

export function AppointmentWorkflowsTab() {
  const [cases, setCases] = useState<AppointmentWorkflowCaseItem[]>([]);
  const [messages, setMessages] = useState<AppointmentAssistantMessageItem[]>([]);
  const [unackedAlertCount, setUnackedAlertCount] = useState(0);
  const [settings, setSettings] = useState<WorkflowOperationalSettings | null>(null);

  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [runningCheck, setRunningCheck] = useState(false);
  const [ackingAlerts, setAckingAlerts] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [draft, setDraft] = useState("");
  const [selectedCaseId, setSelectedCaseId] = useState<number | null>(null);
  const [sending, setSending] = useState(false);
  const [runningActionKey, setRunningActionKey] = useState<string | null>(null);

  // Inline Audit Trail drawer state
  const [auditCaseId, setAuditCaseId] = useState<number | null>(null);
  const [auditLabel, setAuditLabel] = useState("");
  const [auditEvents, setAuditEvents] = useState<AppointmentWorkflowEventItem[]>([]);
  const [auditLoading, setAuditLoading] = useState(false);
  const [auditError, setAuditError] = useState<string | null>(null);

  // Disruptions & Scheduled Actions state (Phase 7)
  const [disruptions, setDisruptions] = useState<DisruptionCaseSummaryItem[]>([]);
  const [selectedDisruptionId, setSelectedDisruptionId] = useState<number | null>(null);
  const [disruptionDetail, setDisruptionDetail] = useState<DisruptionCaseDetailItem | null>(null);
  const [disruptionDetailLoading, setDisruptionDetailLoading] = useState(false);
  const [disruptionActionBusy, setDisruptionActionBusy] = useState<string | null>(null);
  const [scheduledActions, setScheduledActions] = useState<ScheduledActionItem[]>([]);
  const [cancellingActionId, setCancellingActionId] = useState<number | null>(null);
  const [opsSectionExpanded, setOpsSectionExpanded] = useState(false);

  const messagesEndRef = useRef<HTMLDivElement | null>(null);
  const prevMessageCountRef = useRef(0);

  const loadWorkspace = useCallback(async (isInitial = false) => {
    if (isInitial) {
      setLoading(true);
    } else {
      setRefreshing(true);
    }
    try {
      const [caseList, threadData] = await Promise.all([
        apiClient.get<AppointmentWorkflowCaseItem[]>(
          "/api/admin/appointment-workflows?bucket=active",
        ),
        apiClient.get<AppointmentAssistantThreadResponse>(
          "/api/admin/appointment-workflows/assistant/thread?limit=100",
        ),
      ]);

      setCases(Array.isArray(caseList) ? caseList : []);
      setMessages(Array.isArray(threadData?.messages) ? threadData.messages : []);
      setUnackedAlertCount(
        typeof threadData?.unacked_alert_count === "number" ? threadData.unacked_alert_count : 0,
      );
      setError(null);

      // Load Disruptions & Scheduled Actions (Phase 7)
      try {
        const [disruptionResp, scheduledResp] = await Promise.all([
          apiClient.get<{ items: DisruptionCaseSummaryItem[]; total: number }>(
            "/api/admin/booking-operations/disruptions",
          ),
          apiClient.get<{ items: ScheduledActionItem[]; total: number }>(
            "/api/admin/booking-operations/scheduled-actions?limit=50",
          ),
        ]);
        setDisruptions(Array.isArray(disruptionResp?.items) ? disruptionResp.items : []);
        setScheduledActions(Array.isArray(scheduledResp?.items) ? scheduledResp.items : []);
      } catch (opsErr) {
        if (!(opsErr instanceof ApiError && opsErr.status === 403)) {
          setError(extractErrorMessage(opsErr, "Failed to load disruptions and scheduled actions."));
        }
      }

      // Fetch operational settings for status pill & policy thresholds (admin-scoped)
      if (isInitial) {
        try {
          const cfg = await apiClient.get<WorkflowOperationalSettings>(
            "/api/admin/operational-settings",
          );
          setSettings(cfg);
        } catch (cfgErr) {
          if (!(cfgErr instanceof ApiError && cfgErr.status === 403)) {
            setError(
              extractErrorMessage(cfgErr, "Failed to load workflow operational settings."),
            );
          }
        }
      }
    } catch (err) {
      setError(extractErrorMessage(err, "Failed to load Appointment Assistant workspace."));
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadWorkspace(true);
  }, [loadWorkspace]);

  // Real-time refresh on GlobalOperationalAlarm SSE event + 8s visibility-aware polling
  useEffect(() => {
    const refreshIfVisible = () => {
      if (document.visibilityState === "visible") {
        void loadWorkspace(false);
      }
    };
    const intervalId = window.setInterval(refreshIfVisible, 8000);
    const handleWorkflowEvent = () => {
      void loadWorkspace(false);
    };
    document.addEventListener("visibilitychange", refreshIfVisible);
    window.addEventListener("fb:appointment-workflow-event", handleWorkflowEvent);
    return () => {
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", refreshIfVisible);
      window.removeEventListener("fb:appointment-workflow-event", handleWorkflowEvent);
    };
  }, [loadWorkspace]);

  useEffect(() => {
    if (messages.length > prevMessageCountRef.current) {
      messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
    }
    prevMessageCountRef.current = messages.length;
  }, [messages.length]);

  const sortedCases = useMemo(() => {
    return [...cases].sort((a, b) => {
      const aUrgent = a.requires_user_attention || a.state === "awaiting_user_decision" ? 1 : 0;
      const bUrgent = b.requires_user_attention || b.state === "awaiting_user_decision" ? 1 : 0;
      if (aUrgent !== bUrgent) return bUrgent - aUrgent;
      const aTime = Date.parse(a.booking_start_time || a.monitored_start_time || a.updated_at || "") || 0;
      const bTime = Date.parse(b.booking_start_time || b.monitored_start_time || b.updated_at || "") || 0;
      return aTime - bTime;
    });
  }, [cases]);

  const caseById = useMemo(() => {
    const map = new Map<number, AppointmentWorkflowCaseItem>();
    for (const item of cases) {
      map.set(item.id, item);
    }
    return map;
  }, [cases]);

  const handleRunCheck = async () => {
    setRunningCheck(true);
    setError(null);
    try {
      const summary = await apiClient.post<RunCheckSummary>(
        "/api/admin/appointment-workflows/run-check",
      );
      toast.success(
        `Checked ${summary.checked_bookings} booking(s): ${summary.cases_created} opened, ${summary.late_nudges_sent} follow-ups, ${summary.escalated} escalated, ${summary.auto_resolved} resolved.`,
      );
      await loadWorkspace(false);
    } catch (err) {
      const msg = extractErrorMessage(err, "Failed to run appointment workflow check.");
      setError(msg);
      toast.error(msg);
    } finally {
      setRunningCheck(false);
    }
  };

  const handleAckAllAlerts = async () => {
    if (ackingAlerts || unackedAlertCount === 0) return;
    setAckingAlerts(true);
    setError(null);
    try {
      await apiClient.post("/api/admin/appointment-workflows/alerts/ack", {});
      setUnackedAlertCount(0);
      toast.success("Appointment Assistant alerts acknowledged.");
      await loadWorkspace(false);
    } catch (err) {
      const msg = extractErrorMessage(err, "Failed to acknowledge alerts.");
      setError(msg);
      toast.error(msg);
    } finally {
      setAckingAlerts(false);
    }
  };

  const handleSendMessage = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed || sending) return;
    setSending(true);
    setError(null);
    try {
      const response = await apiClient.post<AppointmentAssistantMessageReplyResponse>(
        "/api/admin/appointment-workflows/assistant/message",
        {
          text: trimmed,
          case_id: selectedCaseId,
        },
      );
      setDraft("");
      setMessages((current) => {
        const next = [...current];
        if (response.user_message && !next.some((m) => m.id === response.user_message.id)) {
          next.push(response.user_message);
        }
        if (
          response.assistant_message &&
          !next.some((m) => m.id === response.assistant_message.id)
        ) {
          next.push(response.assistant_message);
        }
        return next;
      });
      await loadWorkspace(false);
    } catch (err) {
      const msg = extractErrorMessage(err, "Failed to send message to Appointment Assistant.");
      setError(msg);
      toast.error(msg);
    } finally {
      setSending(false);
    }
  };

  const handleCaseAction = async (
    caseId: number,
    action: CaseActionType | string,
    opts?: { slotIndex?: number; newStart?: string | null; newEnd?: string | null },
  ) => {
    const key = `${caseId}:${action}:${opts?.slotIndex ?? ""}`;
    if (runningActionKey) return;
    setRunningActionKey(key);
    setError(null);
    try {
      if (action === "send_followup") {
        await apiClient.post<AppointmentWorkflowCaseDetail>(
          `/api/admin/appointment-workflows/${caseId}/nudge`,
          { message: null },
        );
        toast.success("Follow-up SMS queued.");
      } else if (action === "reject_reschedule") {
        await apiClient.post<AppointmentWorkflowCaseDetail>(
          `/api/admin/appointment-workflows/${caseId}/resolve`,
          { resolution_reason: "reschedule_rejected", mark_no_show: false },
        );
        toast.success("Reschedule rejected and case closed.");
      } else if (action === "mark_arrived") {
        await apiClient.post<AppointmentWorkflowCaseDetail>(
          `/api/admin/appointment-workflows/${caseId}/resolve`,
          { resolution_reason: "arrived_marked_by_staff", mark_no_show: false },
        );
        toast.success("Client marked as arrived.");
      } else {
        const body: Record<string, unknown> = {};
        if (opts?.slotIndex !== undefined) body.slot_index = opts.slotIndex;
        if (opts?.newStart) body.new_start = opts.newStart;
        if (opts?.newEnd) body.new_end = opts.newEnd;
        await apiClient.post<AppointmentWorkflowCaseDetail>(
          `/api/admin/appointment-workflows/${caseId}/actions/${encodeURIComponent(action)}`,
          Object.keys(body).length > 0 ? body : undefined,
        );
        toast.success(`Action "${formatStateLabel(action)}" completed.`);
      }

      await loadWorkspace(false);
      if (auditCaseId === caseId) {
        const refreshedDetail = await apiClient.get<AppointmentWorkflowCaseDetail>(
          `/api/admin/appointment-workflows/${caseId}`,
        );
        setAuditEvents(Array.isArray(refreshedDetail.events) ? refreshedDetail.events : []);
      }
    } catch (err) {
      const msg = extractErrorMessage(err, `Failed to execute "${formatStateLabel(action)}".`);
      setError(msg);
      toast.error(msg);
    } finally {
      setRunningActionKey(null);
    }
  };

  const handleToggleAudit = async (workflowCase: AppointmentWorkflowCaseItem) => {
    if (auditCaseId === workflowCase.id) {
      setAuditCaseId(null);
      return;
    }
    setAuditCaseId(workflowCase.id);
    setAuditLabel(getCaseSummaryLabel(workflowCase));
    setAuditLoading(true);
    setAuditError(null);
    setAuditEvents([]);
    try {
      const detail = await apiClient.get<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${workflowCase.id}`,
      );
      setAuditEvents(Array.isArray(detail.events) ? detail.events : []);
    } catch (err) {
      setAuditError(extractErrorMessage(err, "Failed to load audit trail."));
    } finally {
      setAuditLoading(false);
    }
  };

  const handleSelectDisruptionCase = async (caseId: number) => {
    if (selectedDisruptionId === caseId) {
      setSelectedDisruptionId(null);
      setDisruptionDetail(null);
      return;
    }
    setSelectedDisruptionId(caseId);
    setDisruptionDetailLoading(true);
    try {
      const detail = await apiClient.get<DisruptionCaseDetailItem>(
        `/api/admin/booking-operations/disruptions/${caseId}`,
      );
      setDisruptionDetail(detail);
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to load disruption case detail."));
      setSelectedDisruptionId(null);
      setDisruptionDetail(null);
    } finally {
      setDisruptionDetailLoading(false);
    }
  };

  const handleDisruptionAction = async (
    caseId: number,
    action: DisruptionOperatorAction,
    options?: { expectedPlanVersion?: number; planId?: number },
  ) => {
    const busyKey = `${caseId}:${action}:${options?.planId ?? ""}`;
    setDisruptionActionBusy(busyKey);
    try {
      const updated = await apiClient.post<DisruptionCaseDetailItem>(
        `/api/admin/booking-operations/disruptions/${caseId}/actions`,
        {
          action,
          ...(options?.expectedPlanVersion !== undefined
            ? { expected_plan_version: options.expectedPlanVersion }
            : {}),
          ...(options?.planId !== undefined ? { plan_id: options.planId } : {}),
        },
      );
      setDisruptionDetail(updated);
      toast.success(`Disruption #${caseId} action '${action}' completed.`);
      await loadWorkspace(false);
    } catch (err) {
      toast.error(extractErrorMessage(err, `Failed to execute '${action}' on disruption #${caseId}.`));
    } finally {
      setDisruptionActionBusy(null);
    }
  };

  const handleCancelScheduledAction = async (actionId: number) => {
    setCancellingActionId(actionId);
    try {
      await apiClient.delete<ScheduledActionItem>(
        `/api/admin/booking-operations/scheduled-actions/${actionId}`,
      );
      toast.success(`Scheduled action #${actionId} cancelled.`);
      await loadWorkspace(false);
    } catch (err) {
      toast.error(extractErrorMessage(err, `Failed to cancel scheduled action #${actionId}.`));
    } finally {
      setCancellingActionId(null);
    }
  };

  const renderMessageActionButton = (
    option: AssistantMessageActionOption,
    msg: AppointmentAssistantMessageItem,
    idx: number,
  ) => {
    const targetCaseId = option.case_id ?? msg.case_id;
    if (!targetCaseId) return null;
    const key = `${targetCaseId}:${option.action}:${option.slot_index ?? ""}`;
    const busy = runningActionKey === key;
    const styleClass =
      option.style === "danger"
        ? "border-rose-500/40 bg-rose-500/15 text-rose-700 dark:text-rose-200 hover:bg-rose-500/25"
        : option.style === "primary"
          ? "border-amber-500/50 bg-amber-500/20 text-amber-800 dark:text-amber-200 hover:bg-amber-500/30"
          : "border-border bg-muted text-foreground hover:bg-accent";

    return (
      <button
        key={`${msg.id}-action-${idx}-${option.action}`}
        type="button"
        disabled={Boolean(runningActionKey)}
        onClick={() =>
          void handleCaseAction(targetCaseId, option.action, {
            slotIndex: option.slot_index,
            newStart: option.new_start,
            newEnd: option.new_end,
          })
        }
        className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-bold transition-colors disabled:opacity-50 cursor-pointer ${styleClass}`}
      >
        {busy && <Loader2 className="h-3 w-3 animate-spin" />}
        {option.label}
      </button>
    );
  };

  return (
    <div
      data-testid="appointment-assistant-view"
      className="flex min-h-[calc(100vh-11rem)] flex-col overflow-hidden rounded-xl border border-border bg-card text-card-foreground shadow-sm"
    >
      {/* Top Status Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-muted/30 px-4 py-3 shrink-0">
        <div className="flex items-center gap-3 min-w-0">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-amber-500/30 bg-amber-500/15 text-amber-600 dark:text-amber-300">
            <Sparkles className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-2 flex-wrap">
              <h2 className="text-sm font-bold tracking-tight text-foreground">
                Appointment Assistant
              </h2>
              {settings && (
                <span
                  data-testid="assistant-workflow-status-pill"
                  className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider ${
                    settings.appointment_workflow_enabled
                      ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                      : "border-border bg-muted text-muted-foreground"
                  }`}
                >
                  <span
                    className={`h-1.5 w-1.5 rounded-full ${
                      settings.appointment_workflow_enabled
                        ? "bg-emerald-500 animate-pulse"
                        : "bg-muted-foreground"
                    }`}
                  />
                  {settings.appointment_workflow_enabled ? "Autonomous Active" : "Paused"}
                </span>
              )}
              {unackedAlertCount > 0 && (
                <span
                  data-testid="assistant-workflow-alert-badge"
                  className="inline-flex items-center gap-1 rounded-full border border-amber-500/40 bg-amber-500/20 px-2 py-0.5 text-[10px] font-extrabold text-amber-800 dark:text-amber-200"
                >
                  <BellRing className="h-3 w-3" />
                  {unackedAlertCount} Alert{unackedAlertCount === 1 ? "" : "s"}
                </span>
              )}
            </div>
            <p className="text-[11px] text-muted-foreground truncate">
              Monitors late arrivals, coordinates client follow-ups &amp; reschedules, and answers booking enquiries.
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {unackedAlertCount > 0 && (
            <button
              type="button"
              onClick={() => void handleAckAllAlerts()}
              disabled={ackingAlerts}
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-[11px] font-bold text-amber-800 dark:text-amber-200 hover:bg-amber-500/25 disabled:opacity-50 cursor-pointer"
            >
              {ackingAlerts ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <CheckCircle2 className="h-3.5 w-3.5" />
              )}
              Acknowledge Alerts
            </button>
          )}
          <button
            type="button"
            onClick={() => void loadWorkspace(false)}
            disabled={refreshing}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-background px-3 py-1.5 text-[11px] font-semibold text-foreground hover:bg-accent disabled:opacity-50 cursor-pointer"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${refreshing ? "animate-spin" : ""}`} />
            Refresh
          </button>
          <button
            type="button"
            onClick={() => void handleRunCheck()}
            disabled={runningCheck}
            className="inline-flex items-center gap-1.5 rounded-lg bg-primary px-3 py-1.5 text-[11px] font-semibold text-primary-foreground hover:bg-primary/90 disabled:opacity-50 cursor-pointer"
          >
            {runningCheck ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Timer className="h-3.5 w-3.5" />
            )}
            {runningCheck ? "Running..." : "Run Check Now"}
          </button>
        </div>
      </div>

      {/* Inline Error Banner (Fail-Closed Visibility) */}
      {error && (
        <div
          role="alert"
          data-testid="appointment-assistant-error"
          className="mx-4 mt-3 flex items-center justify-between gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3.5 py-2.5 text-xs font-semibold text-rose-700 dark:text-rose-200 shrink-0"
        >
          <div className="flex items-center gap-2 min-w-0">
            <AlertCircle className="h-4 w-4 shrink-0 text-rose-500" />
            <span className="truncate">{error}</span>
          </div>
          <button
            type="button"
            onClick={() => setError(null)}
            className="rounded p-1 hover:bg-rose-500/20 cursor-pointer"
            aria-label="Dismiss error"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
      )}

      {/* Horizontal Active Monitored Cases Strip */}
      <section
        aria-label="Active monitored bookings"
        data-testid="appointment-assistant-cases-strip"
        className="border-b border-border bg-muted/20 px-4 py-3 shrink-0"
      >
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <CalendarClock className="h-3.5 w-3.5 text-amber-500" />
            <h3 className="text-[11px] font-extrabold uppercase tracking-wider text-foreground">
              Active Monitored Cases ({sortedCases.length})
            </h3>
          </div>
          {settings && (
            <span className="text-[10px] text-muted-foreground">
              Grace {settings.appointment_grace_minutes}m · Follow-up every{" "}
              {settings.appointment_followup_interval_minutes}m (max{" "}
              {settings.appointment_max_followups}) · No-show{" "}
              {settings.appointment_no_show_threshold_minutes}m
            </span>
          )}
        </div>

        {loading && sortedCases.length === 0 ? (
          <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
            <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
            Loading monitored appointments…
          </div>
        ) : sortedCases.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border bg-background/60 px-3.5 py-2.5 text-xs text-muted-foreground">
            No active monitored or escalated booking cases right now. Use &ldquo;Run Check Now&rdquo; to scan confirmed bookings.
          </div>
        ) : (
          <div className="flex gap-3 overflow-x-auto pb-1">
            {sortedCases.map((item) => {
              const needsDecision =
                item.requires_user_attention || item.state === "awaiting_user_decision";
              const isTerminal = TERMINAL_WORKFLOW_STATES.has(item.state);
              const summaryLabel = getCaseSummaryLabel(item);
              const maxFollowups = settings?.appointment_max_followups ?? 2;

              return (
                <div
                  key={item.id}
                  data-testid={`assistant-case-card-${item.id}`}
                  className={`flex w-80 shrink-0 flex-col justify-between gap-2.5 rounded-2xl border p-3.5 transition-colors ${
                    needsDecision
                      ? "border-amber-500/50 bg-amber-500/5 shadow-sm"
                      : "border-border bg-background"
                  }`}
                >
                  <div className="space-y-1.5">
                    <div className="flex items-start justify-between gap-2">
                      <div className="min-w-0">
                        <p className="truncate text-xs font-bold text-foreground">{summaryLabel}</p>
                        {item.booking_start_time && (
                          <p className="text-[11px] font-medium text-muted-foreground">
                            {formatDateTime(item.booking_start_time)}
                            {item.provider_name ? ` · ${item.provider_name}` : ""}
                          </p>
                        )}
                      </div>
                      <span
                        className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold ${getStatePillClasses(
                          item.state,
                          item.requires_user_attention,
                        )}`}
                      >
                        {formatStateLabel(item.state)}
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-2 text-[10px] font-semibold text-muted-foreground">
                      <span className="inline-flex items-center gap-1 rounded-md bg-muted px-2 py-0.5 text-foreground">
                        Follow-ups: {item.late_nudge_count}/{maxFollowups}
                      </span>
                      {item.reported_eta_minutes !== null && (
                        <span className="inline-flex items-center gap-1 rounded-md border border-indigo-500/30 bg-indigo-500/10 px-2 py-0.5 text-indigo-700 dark:text-indigo-200">
                          <Clock className="h-3 w-3" />
                          ETA {item.reported_eta_minutes}m
                        </span>
                      )}
                      {item.expected_arrival_at && item.reported_eta_minutes === null && (
                        <span className="inline-flex items-center gap-1 rounded-md border border-indigo-500/30 bg-indigo-500/10 px-2 py-0.5 text-indigo-700 dark:text-indigo-200">
                          <Clock className="h-3 w-3" />
                          ETA {formatTime(item.expected_arrival_at)}
                        </span>
                      )}
                    </div>

                    {item.proposed_start_time && (
                      <p className="rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1.5 text-[11px] font-semibold text-amber-800 dark:text-amber-200">
                        Proposed slot: {formatDateTime(item.proposed_start_time)}
                      </p>
                    )}

                    {item.escalation_reason && (
                      <p className="flex items-start gap-1.5 rounded-lg border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-700 dark:text-rose-200">
                        <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0 text-rose-500" />
                        <span>{formatStateLabel(item.escalation_reason)}</span>
                      </p>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-border/70">
                    {needsDecision ? (
                      <>
                        {item.proposed_start_time && (
                          <>
                            <button
                              type="button"
                              disabled={Boolean(runningActionKey)}
                              onClick={() =>
                                void handleCaseAction(item.id, "approve_reschedule", {
                                  newStart: item.proposed_start_time,
                                  newEnd: item.proposed_end_time,
                                })
                              }
                              className="inline-flex items-center gap-1 rounded-lg bg-amber-500 px-2.5 py-1.5 text-[11px] font-bold text-slate-950 hover:bg-amber-400 disabled:opacity-50 cursor-pointer"
                            >
                              {runningActionKey === `${item.id}:approve_reschedule:` && (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              )}
                              Approve Reschedule
                            </button>
                            <button
                              type="button"
                              disabled={Boolean(runningActionKey)}
                              onClick={() => void handleCaseAction(item.id, "reject_reschedule")}
                              className="inline-flex items-center gap-1 rounded-lg border border-border bg-muted px-2.5 py-1.5 text-[11px] font-semibold text-foreground hover:bg-accent disabled:opacity-50 cursor-pointer"
                            >
                              Reject Reschedule
                            </button>
                          </>
                        )}
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "keep_slot")}
                          className="inline-flex items-center gap-1 rounded-lg border border-border bg-muted px-2.5 py-1.5 text-[11px] font-semibold text-foreground hover:bg-accent disabled:opacity-50 cursor-pointer"
                        >
                          Keep Slot
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "send_followup")}
                          className="inline-flex items-center gap-1 rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-2.5 py-1.5 text-[11px] font-semibold text-indigo-700 dark:text-indigo-200 hover:bg-indigo-500/25 disabled:opacity-50 cursor-pointer"
                        >
                          Send Follow-up
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "mark_arrived")}
                          className="inline-flex items-center gap-1 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-200 hover:bg-emerald-500/25 disabled:opacity-50 cursor-pointer"
                        >
                          <UserCheck className="h-3 w-3" />
                          Arrived
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "cancel_booking")}
                          className="inline-flex items-center gap-1 rounded-lg border border-rose-500/40 bg-rose-500/15 px-2.5 py-1.5 text-[11px] font-semibold text-rose-700 dark:text-rose-200 hover:bg-rose-500/25 disabled:opacity-50 cursor-pointer"
                        >
                          <XCircle className="h-3 w-3" />
                          Cancel
                        </button>
                      </>
                    ) : !isTerminal ? (
                      <>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "send_followup")}
                          className="inline-flex items-center gap-1 rounded-lg border border-indigo-500/40 bg-indigo-500/15 px-2.5 py-1.5 text-[11px] font-semibold text-indigo-700 dark:text-indigo-200 hover:bg-indigo-500/25 disabled:opacity-50 cursor-pointer"
                        >
                          Send Follow-up
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "mark_arrived")}
                          className="inline-flex items-center gap-1 rounded-lg border border-emerald-500/40 bg-emerald-500/15 px-2.5 py-1.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-200 hover:bg-emerald-500/25 disabled:opacity-50 cursor-pointer"
                        >
                          <UserCheck className="h-3 w-3" />
                          Arrived
                        </button>
                        <button
                          type="button"
                          disabled={Boolean(runningActionKey)}
                          onClick={() => void handleCaseAction(item.id, "dismiss")}
                          className="inline-flex items-center gap-1 rounded-lg border border-border bg-muted px-2.5 py-1.5 text-[11px] font-semibold text-muted-foreground hover:text-foreground hover:bg-accent disabled:opacity-50 cursor-pointer"
                        >
                          Dismiss
                        </button>
                      </>
                    ) : null}

                    <button
                      type="button"
                      data-testid={`assistant-case-audit-${item.id}`}
                      onClick={() => void handleToggleAudit(item)}
                      className={`ml-auto inline-flex items-center gap-1 rounded-lg border px-2.5 py-1.5 text-[11px] font-semibold transition-colors cursor-pointer ${
                        auditCaseId === item.id
                          ? "border-amber-500/50 bg-amber-500/20 text-amber-800 dark:text-amber-200"
                          : "border-border bg-background text-muted-foreground hover:text-foreground hover:bg-accent"
                      }`}
                    >
                      <History className="h-3 w-3" />
                      Audit Trail
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Inline Audit Trail Drawer */}
      {auditCaseId !== null && (
        <section
          data-testid="appointment-audit-drawer"
          className="border-b border-amber-500/30 bg-muted/40 px-4 py-3 shrink-0 max-h-56 overflow-y-auto"
        >
          <div className="mb-2 flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <History className="h-4 w-4 text-amber-500 shrink-0" />
              <h4 className="text-xs font-bold text-foreground truncate">
                Audit Trail — {auditLabel}
              </h4>
            </div>
            <button
              type="button"
              onClick={() => setAuditCaseId(null)}
              className="rounded-lg p-1 text-muted-foreground hover:bg-accent hover:text-foreground cursor-pointer"
              aria-label="Close audit trail"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          {auditLoading ? (
            <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
              Loading audit trail…
            </div>
          ) : auditError ? (
            <p
              role="alert"
              className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs font-semibold text-rose-700 dark:text-rose-200"
            >
              {auditError}
            </p>
          ) : auditEvents.length === 0 ? (
            <p className="text-xs text-muted-foreground">
              No audit entries recorded for this case yet.
            </p>
          ) : (
            <div className="space-y-1.5">
              {auditEvents.map((entry) => (
                <div
                  key={entry.id}
                  className="flex flex-wrap items-baseline justify-between gap-2 rounded-lg border border-border bg-background px-3 py-2 text-[11px]"
                >
                  <div className="flex flex-wrap items-baseline gap-2 min-w-0">
                    <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[10px] font-bold text-amber-700 dark:text-amber-300">
                      {entry.event_type}
                    </span>
                    <span className="text-[10px] text-muted-foreground">
                      by {entry.actor_type}
                    </span>
                    {entry.meta && Object.keys(entry.meta).length > 0 && (
                      <span className="font-mono text-[10px] text-muted-foreground break-all">
                        {JSON.stringify(entry.meta)}
                      </span>
                    )}
                  </div>
                  <span className="text-[10px] font-mono text-muted-foreground shrink-0">
                    {formatDateTime(entry.created_at)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Disruptions & Scheduled Actions Panel (Phase 7) */}
      <section
        aria-label="Disruptions and scheduled actions"
        data-testid="disruptions-scheduled-actions-panel"
        className="border-b border-border bg-muted/15 px-4 py-2.5 shrink-0"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => setOpsSectionExpanded((prev) => !prev)}
            className="flex items-center gap-2 text-left cursor-pointer"
          >
            <ShieldAlert className="h-3.5 w-3.5 text-amber-500" />
            <h3 className="text-[11px] font-extrabold uppercase tracking-wider text-foreground">
              Disruptions &amp; Scheduled Actions
            </h3>
            <span className="rounded-full border border-border bg-background px-2 py-0.5 text-[10px] font-semibold text-muted-foreground">
              {disruptions.length} disruption{disruptions.length === 1 ? "" : "s"} ·{" "}
              {scheduledActions.filter((a) => a.status === "pending").length} pending action
              {scheduledActions.filter((a) => a.status === "pending").length === 1 ? "" : "s"}
            </span>
          </button>
          <button
            type="button"
            onClick={() => setOpsSectionExpanded((prev) => !prev)}
            className="rounded-md border border-border bg-background px-2.5 py-1 text-[10px] font-semibold text-muted-foreground hover:text-foreground cursor-pointer"
          >
            {opsSectionExpanded ? "Collapse" : "Expand"}
          </button>
        </div>

        {opsSectionExpanded && (
          <div className="mt-3 grid grid-cols-1 lg:grid-cols-2 gap-4 max-h-96 overflow-y-auto pr-1">
            {/* Disruption Cases */}
            <div className="space-y-2">
              <h4 className="text-[11px] font-bold text-foreground">
                Disruption Cases ({disruptions.length})
              </h4>
              {disruptions.length === 0 ? (
                <p className="rounded-lg border border-dashed border-border bg-background/60 px-3 py-2 text-xs text-muted-foreground">
                  No disruption cases recorded.
                </p>
              ) : (
                <div className="space-y-2">
                  {disruptions.map((dCase) => {
                    const isSelected = selectedDisruptionId === dCase.id;
                    return (
                      <div
                        key={dCase.id}
                        data-testid={`disruption-case-${dCase.id}`}
                        className="rounded-lg border border-border bg-background p-2.5 text-xs space-y-2"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => void handleSelectDisruptionCase(dCase.id)}
                            className="font-semibold text-foreground hover:underline cursor-pointer"
                          >
                            Case #{dCase.id} · Provider #{dCase.provider_id} · {dCase.target_local_date}
                          </button>
                          <div className="flex items-center gap-1.5">
                            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-bold uppercase text-amber-700 dark:text-amber-300">
                              {dCase.state}
                            </span>
                            <span className="font-mono text-[10px] text-muted-foreground">
                              v{dCase.policy_version}
                            </span>
                          </div>
                        </div>
                        <p className="text-[11px] text-muted-foreground">
                          Trigger: {dCase.trigger_source}
                          {dCase.escalation_reason ? ` · ${dCase.escalation_reason}` : ""}
                        </p>

                        <div className="flex flex-wrap gap-1.5">
                          {(dCase.state === "paused"
                            ? (["resume", "replan", "escalate", "close"] as const)
                            : (["pause", "replan", "escalate", "close"] as const)
                          ).map((act) => (
                            <button
                              key={act}
                              type="button"
                              disabled={Boolean(disruptionActionBusy)}
                              onClick={() => void handleDisruptionAction(dCase.id, act)}
                              className="rounded border border-border bg-muted px-2 py-0.5 text-[10px] font-semibold capitalize hover:bg-accent disabled:opacity-50 cursor-pointer"
                            >
                              {disruptionActionBusy === `${dCase.id}:${act}:` ? "..." : act}
                            </button>
                          ))}
                        </div>

                        {isSelected && (
                          <div className="mt-2 border-t border-border/70 pt-2 space-y-2">
                            {disruptionDetailLoading || !disruptionDetail ? (
                              <p className="text-[11px] text-muted-foreground">
                                Loading participants &amp; ranked plans...
                              </p>
                            ) : (
                              <>
                                <div className="space-y-1">
                                  <p className="text-[10px] font-bold uppercase text-muted-foreground">
                                    Participants ({disruptionDetail.participants.length})
                                  </p>
                                  {disruptionDetail.participants.map((p) => (
                                    <div
                                      key={p.id}
                                      className="rounded border border-border/60 bg-muted/20 px-2 py-1 text-[10px] flex flex-wrap justify-between gap-1"
                                    >
                                      <span>
                                        Booking #{p.booking_id} ({p.role}) · wait {p.predicted_wait_minutes}m
                                      </span>
                                      <span className="font-mono text-muted-foreground">
                                        {formatDateTime(p.original_start_time)} →{" "}
                                        {formatDateTime(p.proposed_start_time ?? p.projected_start_time)} ·{" "}
                                        {p.consent_status}
                                      </span>
                                    </div>
                                  ))}
                                </div>

                                <div className="space-y-1">
                                  <p className="text-[10px] font-bold uppercase text-muted-foreground">
                                    Candidate Plans ({disruptionDetail.plans.length})
                                  </p>
                                  {disruptionDetail.plans.map((plan) => (
                                    <div
                                      key={plan.id}
                                      className="rounded border border-border/60 bg-muted/20 px-2 py-1.5 text-[10px] space-y-1"
                                    >
                                      <div className="flex items-center justify-between gap-2">
                                        <span className="font-semibold">
                                          Plan v{plan.plan_version} · {plan.status} ·{" "}
                                          {plan.feasible ? "feasible" : "infeasible"}
                                        </span>
                                        {plan.feasible && (
                                          <button
                                            type="button"
                                            disabled={Boolean(disruptionActionBusy)}
                                            onClick={() =>
                                              void handleDisruptionAction(dCase.id, "approve", {
                                                expectedPlanVersion: plan.plan_version,
                                                planId: plan.id,
                                              })
                                            }
                                            className="rounded bg-amber-500 px-2 py-0.5 text-[10px] font-bold text-slate-950 hover:bg-amber-400 disabled:opacity-50 cursor-pointer"
                                          >
                                            Approve Plan
                                          </button>
                                        )}
                                      </div>
                                      {plan.rationale && (
                                        <p className="text-muted-foreground">{plan.rationale}</p>
                                      )}
                                      {plan.hard_constraint_violations_json.length > 0 && (
                                        <p className="text-rose-600 dark:text-rose-300 font-mono">
                                          Violations: {plan.hard_constraint_violations_json.join(", ")}
                                        </p>
                                      )}
                                    </div>
                                  ))}
                                </div>
                              </>
                            )}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Durable Scheduled Actions */}
            <div className="space-y-2">
              <h4 className="text-[11px] font-bold text-foreground">
                Durable Scheduled Actions ({scheduledActions.length})
              </h4>
              {scheduledActions.length === 0 ? (
                <p className="rounded-lg border border-dashed border-border bg-background/60 px-3 py-2 text-xs text-muted-foreground">
                  No scheduled actions queued.
                </p>
              ) : (
                <div className="space-y-1.5">
                  {scheduledActions.map((act) => (
                    <div
                      key={act.id}
                      data-testid={`scheduled-action-${act.id}`}
                      className="flex items-center justify-between gap-2 rounded-lg border border-border bg-background px-2.5 py-2 text-xs"
                    >
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center gap-1.5 flex-wrap">
                          <span className="font-mono text-[11px] font-semibold">
                            #{act.id} {act.action_type}
                          </span>
                          <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] font-bold uppercase">
                            {act.status}
                          </span>
                        </div>
                        <p className="text-[10px] text-muted-foreground">
                          Due: {formatDateTime(act.due_at)}
                          {act.booking_id ? ` · Booking #${act.booking_id}` : ""}
                          {act.disruption_case_id ? ` · Case #${act.disruption_case_id}` : ""}
                          {act.skip_or_error_reason ? ` · ${act.skip_or_error_reason}` : ""}
                        </p>
                      </div>
                      {act.status === "pending" && (
                        <button
                          type="button"
                          disabled={cancellingActionId === act.id}
                          onClick={() => void handleCancelScheduledAction(act.id)}
                          className="rounded border border-rose-500/40 bg-rose-500/10 px-2 py-1 text-[10px] font-semibold text-rose-700 dark:text-rose-200 hover:bg-rose-500/20 disabled:opacity-50 cursor-pointer shrink-0"
                        >
                          {cancellingActionId === act.id ? "Cancelling..." : "Cancel"}
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}
      </section>

      {/* Persistent Continuous Chat Thread */}
      <div
        data-testid="appointment-assistant-thread"
        className="flex-1 overflow-y-auto px-4 py-4 space-y-3 bg-muted/10"
      >
        {loading && messages.length === 0 ? (
          <div className="flex h-48 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
            Loading conversation…
          </div>
        ) : messages.length === 0 ? (
          <div className="mx-auto my-8 max-w-md rounded-2xl border border-border bg-background p-6 text-center shadow-xs">
            <div className="mx-auto mb-3 flex h-11 w-11 items-center justify-center rounded-2xl border border-amber-500/30 bg-amber-500/10 text-amber-600 dark:text-amber-300">
              <Bot className="h-6 w-6" />
            </div>
            <h3 className="text-sm font-bold text-foreground">
              Your Autonomous Appointment Assistant
            </h3>
            <p className="mt-1.5 text-xs leading-relaxed text-muted-foreground">
              Ask about any booking status, late client follow-ups, or reschedule options — for example:
              <span className="mt-2 block font-semibold text-amber-700 dark:text-amber-300">
                &ldquo;Have you heard from the 11am booking?&rdquo;
              </span>
            </p>
          </div>
        ) : (
          messages.map((msg) => {
            if (msg.sender === "system") {
              return (
                <div key={msg.id} className="flex justify-center">
                  <div className="max-w-xl rounded-full border border-border bg-muted/70 px-3.5 py-1 text-center text-[11px] text-muted-foreground">
                    <span>{msg.text}</span>
                    <span className="ml-2 text-[10px] opacity-75">
                      {formatTime(msg.created_at)}
                    </span>
                  </div>
                </div>
              );
            }

            const isOutgoing = msg.sender === "user";
            const actions = Array.isArray(msg.metadata_json?.actions)
              ? msg.metadata_json.actions
              : [];
            const linkedCase = msg.case_id !== null ? caseById.get(msg.case_id) : undefined;
            const badgeLabel = linkedCase
              ? getCaseSummaryLabel(linkedCase)
              : msg.booking_id !== null
                ? `Booking #${msg.booking_id}`
                : null;

            return (
              <div
                key={msg.id}
                className={`flex flex-col ${isOutgoing ? "items-end" : "items-start"}`}
              >
                <div
                  className={`max-w-[85%] sm:max-w-[72%] rounded-2xl px-4 py-3 text-xs leading-relaxed shadow-xs ${
                    isOutgoing
                      ? "bg-indigo-600 text-white rounded-br-sm"
                      : "border border-border bg-background text-foreground rounded-bl-sm"
                  }`}
                >
                  {badgeLabel && (
                    <div className="mb-1.5 flex items-center gap-1.5">
                      <span
                        className={`inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-bold ${
                          isOutgoing
                            ? "bg-indigo-500/60 text-indigo-100"
                            : "border border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                        }`}
                      >
                        <CalendarClock className="h-3 w-3" />
                        {badgeLabel}
                      </span>
                    </div>
                  )}

                  <p className="whitespace-pre-wrap break-words">{msg.text}</p>

                  {actions.length > 0 && (
                    <div className="mt-2.5 flex flex-wrap gap-1.5 pt-2 border-t border-border/70">
                      {actions.map((option, idx) => renderMessageActionButton(option, msg, idx))}
                    </div>
                  )}

                  <div
                    className={`mt-1.5 text-[10px] ${
                      isOutgoing ? "text-indigo-200/80 text-right" : "text-muted-foreground"
                    }`}
                  >
                    {formatDateTime(msg.created_at)}
                  </div>
                </div>
              </div>
            );
          })
        )}
        <div ref={messagesEndRef} />
      </div>

      {/* Chat Composer */}
      <form
        onSubmit={(e) => void handleSendMessage(e)}
        className="border-t border-border bg-muted/30 px-4 py-3 shrink-0"
      >
        <div className="mx-auto flex max-w-4xl flex-col gap-2">
          {sortedCases.length > 0 && (
            <div className="flex items-center gap-2 overflow-x-auto pb-0.5">
              <span className="text-[10px] font-bold uppercase tracking-wider text-muted-foreground shrink-0">
                Context:
              </span>
              <button
                type="button"
                onClick={() => setSelectedCaseId(null)}
                className={`rounded-full border px-2.5 py-0.5 text-[10px] font-bold whitespace-nowrap cursor-pointer ${
                  selectedCaseId === null
                    ? "border-amber-500/50 bg-amber-500/20 text-amber-800 dark:text-amber-200"
                    : "border-border bg-background text-muted-foreground hover:text-foreground"
                }`}
              >
                All Bookings
              </button>
              {sortedCases.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => setSelectedCaseId(item.id)}
                  className={`rounded-full border px-2.5 py-0.5 text-[10px] font-bold whitespace-nowrap cursor-pointer ${
                    selectedCaseId === item.id
                      ? "border-amber-500/50 bg-amber-500/20 text-amber-800 dark:text-amber-200"
                      : "border-border bg-background text-muted-foreground hover:text-foreground"
                  }`}
                >
                  {getCaseSummaryLabel(item)}
                </button>
              ))}
            </div>
          )}

          <div className="flex items-center gap-2">
            <input
              type="text"
              data-testid="appointment-assistant-input"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              placeholder='Ask about a booking, e.g. "Have you heard from the 11am booking?"'
              disabled={sending}
              className="flex-1 rounded-xl border border-input bg-background px-3.5 py-2.5 text-xs text-foreground placeholder:text-muted-foreground focus:border-amber-500/60 focus:outline-none focus:ring-2 focus:ring-amber-500/20 disabled:opacity-60"
            />
            <button
              type="submit"
              data-testid="appointment-assistant-send"
              disabled={sending || !draft.trim()}
              className="inline-flex items-center gap-1.5 rounded-xl bg-amber-500 px-4 py-2.5 text-xs font-bold text-slate-950 hover:bg-amber-400 disabled:opacity-50 cursor-pointer shrink-0"
            >
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />}
              Send
            </button>
          </div>
        </div>
      </form>
    </div>
  );
}

export default AppointmentWorkflowsTab;
