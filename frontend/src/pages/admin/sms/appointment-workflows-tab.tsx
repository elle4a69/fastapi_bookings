import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  Clock,
  Pause,
  Play,
  RefreshCw,
  Send,
  ShieldAlert,
  Timer,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { ApiError, apiClient } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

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

export interface AppointmentWorkflowCaseItem {
  id: number;
  tenant_id: number;
  booking_id: number;
  provider_id: number;
  client_id: number;
  conversation_id: number | null;
  state:
    | "monitoring"
    | "check_in_sent"
    | "running_late"
    | "eta_received"
    | "escalated"
    | "resolved"
    | string;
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

interface RunCheckSummary {
  checked_bookings: number;
  cases_created: number;
  check_ins_sent: number;
  late_nudges_sent: number;
  escalated: number;
  auto_resolved: number;
}

type QueueBucket = "active" | "escalated" | "eta_received" | "resolved";

const BUCKET_OPTIONS: { id: QueueBucket; label: string }[] = [
  { id: "active", label: "Active" },
  { id: "escalated", label: "Escalated" },
  { id: "eta_received", label: "ETA Received" },
  { id: "resolved", label: "Resolved" },
];

function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    const detail = err.data?.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    const nested = err.data?.error?.message;
    if (typeof nested === "string" && nested.trim()) return nested;
    if (err.message.trim()) return err.message;
  }
  if (typeof err === "object" && err !== null) {
    const maybeErr = err as {
      data?: { detail?: string; error?: { message?: string } };
      message?: string;
    };
    const detail = maybeErr.data?.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    const nested = maybeErr.data?.error?.message;
    if (typeof nested === "string" && nested.trim()) return nested;
    if (typeof maybeErr.message === "string" && maybeErr.message.trim()) {
      return maybeErr.message;
    }
  }
  return fallback;
}

function toDatetimeLocalValue(iso: string | null): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours()
  )}:${pad(date.getMinutes())}`;
}

function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString();
}

function stateBadgeVariant(
  state: string
): "default" | "secondary" | "destructive" | "outline" {
  if (state === "escalated") return "destructive";
  if (state === "resolved") return "secondary";
  if (state === "eta_received") return "default";
  return "outline";
}

export function AppointmentWorkflowsTab() {
  const [bucket, setBucket] = useState<QueueBucket>("active");
  const [cases, setCases] = useState<AppointmentWorkflowCaseItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [runningCheck, setRunningCheck] = useState(false);

  const [selectedCaseId, setSelectedCaseId] = useState<number | null>(null);
  const [detail, setDetail] = useState<AppointmentWorkflowCaseDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  // Action form states
  const [etaMinutes, setEtaMinutes] = useState("10");
  const [nudgeMessage, setNudgeMessage] = useState("");
  const [newStartLocal, setNewStartLocal] = useState("");
  const [newEndLocal, setNewEndLocal] = useState("");
  const [notifyClient, setNotifyClient] = useState(false);
  const [rescheduleError, setRescheduleError] = useState<string | null>(null);
  const [resolveReason, setResolveReason] = useState("handled_by_staff");
  const [actionBusy, setActionBusy] = useState(false);

  const fetchCases = useCallback(async (targetBucket: QueueBucket) => {
    setLoading(true);
    setError(null);
    try {
      const items = await apiClient.get<AppointmentWorkflowCaseItem[]>(
        `/api/admin/appointment-workflows?bucket=${encodeURIComponent(targetBucket)}`
      );
      setCases(Array.isArray(items) ? items : []);
    } catch (err) {
      setError(extractErrorMessage(err, "Failed to load appointment workflows."));
    } finally {
      setLoading(false);
    }
  }, []);

  const fetchCaseDetail = useCallback(async (caseId: number) => {
    setDetailLoading(true);
    setDetailError(null);
    setRescheduleError(null);
    try {
      const item = await apiClient.get<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${caseId}`
      );
      setDetail(item);
      setNewStartLocal(toDatetimeLocalValue(item.booking_start_time));
      setNewEndLocal(toDatetimeLocalValue(item.booking_end_time));
    } catch (err) {
      setDetailError(extractErrorMessage(err, "Failed to load workflow case detail."));
    } finally {
      setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchCases(bucket);
  }, [bucket, fetchCases]);

  useEffect(() => {
    if (selectedCaseId !== null) {
      void fetchCaseDetail(selectedCaseId);
    } else {
      setDetail(null);
    }
  }, [selectedCaseId, fetchCaseDetail]);

  const handleRunCheck = async () => {
    setRunningCheck(true);
    try {
      const s = await apiClient.post<RunCheckSummary>(
        "/api/admin/appointment-workflows/run-check"
      );
      toast.success(
        `Checked ${s.checked_bookings} booking(s): ${s.cases_created} opened, ${s.check_ins_sent} check-ins, ${s.late_nudges_sent} nudges, ${s.escalated} escalated, ${s.auto_resolved} resolved.`
      );
      await fetchCases(bucket);
      if (selectedCaseId !== null) {
        await fetchCaseDetail(selectedCaseId);
      }
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to run workflow check."));
    } finally {
      setRunningCheck(false);
    }
  };

  const handleRecordEta = async (e: FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    const mins = Number.parseInt(etaMinutes, 10);
    if (Number.isNaN(mins) || mins < 1 || mins > 240) {
      toast.error("ETA must be between 1 and 240 minutes.");
      return;
    }
    setActionBusy(true);
    try {
      const updated = await apiClient.post<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${detail.id}/eta`,
        { eta_minutes: mins }
      );
      setDetail(updated);
      toast.success(`Recorded ${mins} min ETA.`);
      await fetchCases(bucket);
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to record ETA."));
    } finally {
      setActionBusy(false);
    }
  };

  const handleSendNudge = async (e: FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    setActionBusy(true);
    try {
      const updated = await apiClient.post<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${detail.id}/nudge`,
        { message: nudgeMessage.trim() || null }
      );
      setDetail(updated);
      setNudgeMessage("");
      toast.success("Operational check-in nudge queued.");
      await fetchCases(bucket);
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to send nudge."));
      await fetchCaseDetail(detail.id);
      await fetchCases(bucket);
    } finally {
      setActionBusy(false);
    }
  };

  const handleReschedule = async (e: FormEvent) => {
    e.preventDefault();
    if (!detail) return;
    setRescheduleError(null);
    if (!newStartLocal || !newEndLocal) {
      setRescheduleError("Please select both a new start time and end time.");
      return;
    }
    const startIso = new Date(newStartLocal).toISOString();
    const endIso = new Date(newEndLocal).toISOString();
    setActionBusy(true);
    try {
      const updated = await apiClient.post<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${detail.id}/reschedule`,
        {
          new_start: startIso,
          new_end: endIso,
          notify_client: notifyClient,
        }
      );
      setDetail(updated);
      toast.success("Booking rescheduled atomically (CONFIRMED status preserved).");
      await fetchCases(bucket);
    } catch (err) {
      const msg = extractErrorMessage(err, "Failed to reschedule booking.");
      setRescheduleError(msg);
      toast.error(msg);
    } finally {
      setActionBusy(false);
    }
  };

  const handleResolve = async (markNoShow: boolean) => {
    if (!detail) return;
    setActionBusy(true);
    try {
      const updated = await apiClient.post<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${detail.id}/resolve`,
        {
          resolution_reason: markNoShow ? "no_show" : resolveReason.trim() || "handled_by_staff",
          mark_no_show: markNoShow,
        }
      );
      setDetail(updated);
      toast.success(
        markNoShow ? "Booking marked as No-Show and case resolved." : "Workflow case resolved."
      );
      await fetchCases(bucket);
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to resolve case."));
    } finally {
      setActionBusy(false);
    }
  };

  const handleTogglePause = async () => {
    if (!detail) return;
    setActionBusy(true);
    try {
      const updated = await apiClient.post<AppointmentWorkflowCaseDetail>(
        `/api/admin/appointment-workflows/${detail.id}/pause`,
        { paused: !detail.automation_paused }
      );
      setDetail(updated);
      toast.success(
        updated.automation_paused
          ? "Automation paused for this case."
          : "Automation resumed for this case."
      );
      await fetchCases(bucket);
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to toggle automation pause."));
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-base font-semibold tracking-tight flex items-center gap-2">
            <CalendarClock className="w-4 h-4 text-amber-500" />
            Appointment Monitoring Workflows
          </h2>
          <p className="text-xs text-muted-foreground">
            Track upcoming check-ins, late clients, reported ETAs, escalations, and atomic operational reschedules.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void fetchCases(bucket)}
            disabled={loading}
          >
            <RefreshCw className={`w-3.5 h-3.5 mr-1.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={() => void handleRunCheck()}
            disabled={runningCheck}
          >
            <Timer className="w-3.5 h-3.5 mr-1.5" />
            {runningCheck ? "Running..." : "Run Check Now"}
          </Button>
        </div>
      </div>

      {/* Queue Filter Pills */}
      <div className="flex flex-wrap gap-1.5">
        {BUCKET_OPTIONS.map((opt) => (
          <Button
            key={opt.id}
            type="button"
            size="sm"
            variant={bucket === opt.id ? "default" : "outline"}
            onClick={() => setBucket(opt.id)}
          >
            {opt.label}
          </Button>
        ))}
      </div>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-xs text-destructive flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        {/* Queue List */}
        <div className={selectedCaseId !== null ? "lg:col-span-6 space-y-2" : "lg:col-span-12 space-y-2"}>
          {loading ? (
            <Card>
              <CardContent className="p-6 text-center text-muted-foreground text-xs">
                Loading appointment workflow cases...
              </CardContent>
            </Card>
          ) : cases.length === 0 ? (
            <Card>
              <CardContent className="p-6 text-center text-muted-foreground text-xs">
                No workflow cases in this queue. Use &ldquo;Run Check Now&rdquo; to evaluate confirmed bookings in the active window.
              </CardContent>
            </Card>
          ) : (
            cases.map((item) => {
              const isSelected = selectedCaseId === item.id;
              return (
                <Card
                  key={item.id}
                  onClick={() => setSelectedCaseId(item.id)}
                  className={`cursor-pointer transition-colors ${
                    isSelected
                      ? "border-primary bg-accent/30"
                      : "hover:border-primary/40"
                  }`}
                >
                  <CardContent className="p-3 space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <div className="font-medium text-xs truncate">
                        {item.client_name || `Client #${item.client_id}`} &middot;{" "}
                        {item.service_name || `Booking #${item.booking_id}`}
                      </div>
                      <div className="flex items-center gap-1.5 shrink-0">
                        {item.automation_paused && (
                          <Badge variant="outline" className="text-[10px]">
                            Paused
                          </Badge>
                        )}
                        <Badge variant={stateBadgeVariant(item.state)} className="text-[10px] capitalize">
                          {item.state.replace(/_/g, " ")}
                        </Badge>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                      <span className="flex items-center gap-1">
                        <Clock className="w-3 h-3" />
                        {formatDateTime(item.booking_start_time)}
                      </span>
                      {item.provider_name && <span>Provider: {item.provider_name}</span>}
                      {item.reported_eta_minutes !== null && (
                        <span className="text-foreground font-medium">
                          ETA: {item.reported_eta_minutes}m
                        </span>
                      )}
                      {item.escalation_reason && (
                        <span className="text-destructive flex items-center gap-1">
                          <ShieldAlert className="w-3 h-3" />
                          {item.escalation_reason}
                        </span>
                      )}
                    </div>
                  </CardContent>
                </Card>
              );
            })
          )}
        </div>

        {/* Case Detail Drawer */}
        {selectedCaseId !== null && (
          <div className="lg:col-span-6">
            <Card>
              <CardHeader className="p-3 pb-2 flex flex-row items-center justify-between space-y-0 border-b">
                <CardTitle className="text-sm font-semibold">
                  Workflow Case #{selectedCaseId}
                </CardTitle>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="h-7 w-7"
                  onClick={() => setSelectedCaseId(null)}
                  aria-label="Close detail drawer"
                >
                  <X className="w-4 h-4" />
                </Button>
              </CardHeader>
              <CardContent className="p-3 space-y-4">
                {detailLoading ? (
                  <div className="text-xs text-muted-foreground py-4 text-center">
                    Loading case detail...
                  </div>
                ) : detailError ? (
                  <div className="text-xs text-destructive py-2">{detailError}</div>
                ) : detail ? (
                  <>
                    {/* Summary + Pause Toggle */}
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="space-y-0.5">
                        <div className="text-xs font-medium">
                          {detail.client_name || `Client #${detail.client_id}`} &middot;{" "}
                          {detail.service_name || `Booking #${detail.booking_id}`}
                        </div>
                        <div className="text-[11px] text-muted-foreground">
                          Start: {formatDateTime(detail.booking_start_time)} &middot; Status:{" "}
                          <span className="font-medium text-foreground">
                            {detail.booking_status || "unknown"}
                          </span>
                        </div>
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={actionBusy}
                        onClick={() => void handleTogglePause()}
                      >
                        {detail.automation_paused ? (
                          <>
                            <Play className="w-3.5 h-3.5 mr-1" /> Resume Automation
                          </>
                        ) : (
                          <>
                            <Pause className="w-3.5 h-3.5 mr-1" /> Pause Automation
                          </>
                        )}
                      </Button>
                    </div>

                    {detail.state !== "resolved" && (
                      <div className="space-y-3 border-t pt-3">
                        {/* Record ETA */}
                        <form onSubmit={handleRecordEta} className="flex items-end gap-2">
                          <div className="flex-1">
                            <label className="block text-[11px] font-medium mb-1">
                              Record Client ETA (minutes)
                            </label>
                            <input
                              type="number"
                              min={1}
                              max={240}
                              value={etaMinutes}
                              onChange={(e) => setEtaMinutes(e.target.value)}
                              className="w-full h-8 rounded-md border bg-background px-2 text-xs"
                            />
                          </div>
                          <Button type="submit" size="sm" disabled={actionBusy}>
                            Record ETA
                          </Button>
                        </form>

                        {/* Send Manual Nudge */}
                        <form onSubmit={handleSendNudge} className="space-y-1.5">
                          <label className="block text-[11px] font-medium">
                            Send Operational Check-In Nudge (SMS)
                          </label>
                          <div className="flex gap-2">
                            <input
                              type="text"
                              value={nudgeMessage}
                              onChange={(e) => setNudgeMessage(e.target.value)}
                              placeholder="Optional custom message (leave blank for standard check-in)"
                              maxLength={500}
                              className="flex-1 h-8 rounded-md border bg-background px-2 text-xs"
                            />
                            <Button type="submit" size="sm" variant="secondary" disabled={actionBusy}>
                              <Send className="w-3.5 h-3.5 mr-1" /> Nudge
                            </Button>
                          </div>
                        </form>

                        {/* Atomic Reschedule */}
                        <form
                          onSubmit={handleReschedule}
                          className="space-y-2 rounded-md border p-2.5 bg-muted/20"
                        >
                          <div className="text-[11px] font-semibold">
                            Atomic Operational Reschedule (preserves CONFIRMED)
                          </div>
                          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                            <div>
                              <label className="block text-[10px] text-muted-foreground mb-0.5">
                                New Start
                              </label>
                              <input
                                type="datetime-local"
                                value={newStartLocal}
                                onChange={(e) => setNewStartLocal(e.target.value)}
                                className="w-full h-8 rounded-md border bg-background px-2 text-xs"
                              />
                            </div>
                            <div>
                              <label className="block text-[10px] text-muted-foreground mb-0.5">
                                New End
                              </label>
                              <input
                                type="datetime-local"
                                value={newEndLocal}
                                onChange={(e) => setNewEndLocal(e.target.value)}
                                className="w-full h-8 rounded-md border bg-background px-2 text-xs"
                              />
                            </div>
                          </div>
                          <label className="flex items-center gap-2 text-[11px]">
                            <input
                              type="checkbox"
                              checked={notifyClient}
                              onChange={(e) => setNotifyClient(e.target.checked)}
                            />
                            Notify client via SMS after reschedule
                          </label>
                          {rescheduleError && (
                            <div className="rounded border border-destructive/40 bg-destructive/10 p-2 text-[11px] text-destructive">
                              {rescheduleError}
                            </div>
                          )}
                          <Button type="submit" size="sm" disabled={actionBusy}>
                            <CalendarClock className="w-3.5 h-3.5 mr-1" />
                            Reschedule Atomically
                          </Button>
                        </form>

                        {/* Resolve / Mark No-Show */}
                        <div className="flex flex-wrap items-end gap-2 border-t pt-3">
                          <div className="flex-1 min-w-[160px]">
                            <label className="block text-[11px] font-medium mb-1">
                              Resolution Reason
                            </label>
                            <input
                              type="text"
                              value={resolveReason}
                              onChange={(e) => setResolveReason(e.target.value)}
                              maxLength={64}
                              className="w-full h-8 rounded-md border bg-background px-2 text-xs"
                            />
                          </div>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            disabled={actionBusy}
                            onClick={() => void handleResolve(false)}
                          >
                            <CheckCircle2 className="w-3.5 h-3.5 mr-1" /> Resolve
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="destructive"
                            disabled={actionBusy}
                            onClick={() => void handleResolve(true)}
                          >
                            Mark No-Show
                          </Button>
                        </div>
                      </div>
                    )}

                    {/* Audit Timeline */}
                    <div className="border-t pt-3 space-y-2">
                      <div className="text-[11px] font-semibold">Audit Timeline</div>
                      {detail.events.length === 0 ? (
                        <div className="text-[11px] text-muted-foreground">
                          No events recorded yet.
                        </div>
                      ) : (
                        <div className="space-y-1.5 max-h-60 overflow-y-auto pr-1">
                          {detail.events.map((ev) => (
                            <div
                              key={ev.id}
                              className="rounded border bg-background p-2 text-[11px] space-y-0.5"
                            >
                              <div className="flex items-center justify-between gap-2">
                                <span className="font-medium">
                                  {ev.event_type.replace(/_/g, " ")}
                                </span>
                                <span className="text-[10px] text-muted-foreground">
                                  {ev.actor_type} &middot; {formatDateTime(ev.created_at)}
                                </span>
                              </div>
                              {ev.meta && Object.keys(ev.meta).length > 0 && (
                                <div className="text-[10px] text-muted-foreground font-mono break-all">
                                  {JSON.stringify(ev.meta)}
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </>
                ) : null}
              </CardContent>
            </Card>
          </div>
        )}
      </div>
    </div>
  );
}

export default AppointmentWorkflowsTab;
