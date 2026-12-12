import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  Ban,
  CheckCircle2,
  Clock,
  Megaphone,
  Pause,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  ShieldBan,
  Trash2,
  Users,
  X,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import { apiClient } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

interface SmsAccountOption {
  id: number;
  display_name: string;
  sender_address: string;
  transport_type: string;
  is_enabled: boolean;
}

interface ClientOption {
  id: number;
  name: string | null;
  phone: string | null;
  opted_out?: boolean;
  sms_consent?: boolean;
}

interface BulkSmsRecipient {
  id: number;
  campaign_id: number;
  client_id: number | null;
  phone_e164: string;
  recipient_name: string | null;
  rendered_body: string;
  position: number;
  status: string;
  attempt_count: number;
  provider_message_id: string | null;
  error_code: string | null;
  sent_at: string | null;
  created_at: string;
  updated_at: string;
}

interface BulkSmsCampaign {
  id: number;
  tenant_id: number;
  sms_account_id: number;
  created_by_id: number | null;
  name: string;
  body_template: string;
  include_opt_out_footer: boolean;
  hide_from_thread: boolean;
  status: string;
  timezone: string;
  send_window_start: string;
  send_window_end: string;
  rate_per_minute: number;
  scheduled_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  paused_at: string | null;
  cancelled_at: string | null;
  last_dispatched_at: string | null;
  next_send_at: string | null;
  pause_reason: string | null;
  total_recipients: number;
  sent_count: number;
  failed_count: number;
  skipped_opt_out_count: number;
  created_at: string;
  updated_at: string;
}

interface BulkSmsCampaignDetail extends BulkSmsCampaign {
  recipients: BulkSmsRecipient[];
}

interface SmsOptOutItem {
  id: number;
  tenant_id: number;
  sms_account_id: number;
  phone_e164: string;
  opted_out: boolean;
  source: string;
  last_keyword: string | null;
  opted_out_at: string | null;
  opted_in_at: string | null;
  created_at: string;
  updated_at: string;
}

const COMMON_TIMEZONES = [
  "Australia/Sydney",
  "Australia/Melbourne",
  "Australia/Brisbane",
  "Australia/Perth",
  "Pacific/Auckland",
  "America/New_York",
  "America/Chicago",
  "America/Los_Angeles",
  "Europe/London",
  "UTC",
];

function extractErrorMessage(err: unknown, fallback: string): string {
  if (typeof err === "object" && err !== null) {
    const maybeApiErr = err as {
      data?: {
        detail?: string | Array<{ msg?: string }>;
        error?: { message?: string };
      };
      message?: string;
    };
    const detail = maybeApiErr.data?.detail;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (Array.isArray(detail) && detail.length > 0 && detail[0]?.msg) {
      return detail[0].msg;
    }
    const nested = maybeApiErr.data?.error?.message;
    if (typeof nested === "string" && nested.trim()) return nested;
    if (typeof maybeApiErr.message === "string" && maybeApiErr.message.trim()) {
      return maybeApiErr.message;
    }
  }
  return fallback;
}

function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString();
}

function statusBadgeVariant(
  status: string
): "default" | "secondary" | "destructive" | "outline" {
  if (status === "running" || status === "completed" || status === "sent") {
    return "default";
  }
  if (status === "failed" || status === "cancelled") {
    return "destructive";
  }
  if (status === "paused" || status === "skipped_opt_out") {
    return "secondary";
  }
  return "outline";
}

export function CampaignsTab() {
  const [section, setSection] = useState<"campaigns" | "opt-outs">("campaigns");
  const [accounts, setAccounts] = useState<SmsAccountOption[]>([]);
  const [clients, setClients] = useState<ClientOption[]>([]);
  const [campaigns, setCampaigns] = useState<BulkSmsCampaign[]>([]);
  const [optOuts, setOptOuts] = useState<SmsOptOutItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selectedCampaignId, setSelectedCampaignId] = useState<number | null>(null);
  const [campaignDetail, setCampaignDetail] =
    useState<BulkSmsCampaignDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // Create Campaign dialog state
  const [createOpen, setCreateOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [formAccountId, setFormAccountId] = useState<string>("");
  const [formName, setFormName] = useState("");
  const [formBody, setFormBody] = useState(
    "Hi {name}, we have new appointment slots open this week!"
  );
  const [formIncludeFooter, setFormIncludeFooter] = useState(true);
  const [formHideFromThread, setFormHideFromThread] = useState(true);
  const [formTimezone, setFormTimezone] = useState("Australia/Sydney");
  const [formWindowStart, setFormWindowStart] = useState("09:00");
  const [formWindowEnd, setFormWindowEnd] = useState("19:00");
  const [formRatePerMin, setFormRatePerMin] = useState("6");
  const [formScheduledAt, setFormScheduledAt] = useState("");
  const [selectedClientIds, setSelectedClientIds] = useState<number[]>([]);
  const [clientSearch, setClientSearch] = useState("");
  const [manualPhonesText, setManualPhonesText] = useState("");

  // Opt-Outs filter & manual add state
  const [optOutAccountFilter, setOptOutAccountFilter] = useState<string>("all");
  const [manualOptOutAccountId, setManualOptOutAccountId] = useState<string>("");
  const [manualOptOutPhone, setManualOptOutPhone] = useState("");
  const [optOutSubmitting, setOptOutSubmitting] = useState(false);

  const accountsById = useMemo(() => {
    const map = new Map<number, SmsAccountOption>();
    for (const acc of accounts) {
      map.set(acc.id, acc);
    }
    return map;
  }, [accounts]);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [accRes, campRes, optRes] = await Promise.all([
        apiClient.get<SmsAccountOption[]>("/api/admin/sms/accounts"),
        apiClient.get<BulkSmsCampaign[]>("/api/admin/bulk-sms/campaigns"),
        apiClient.get<SmsOptOutItem[]>(
          "/api/admin/bulk-sms/opt-outs?only_active=true"
        ),
      ]);
      const accList = Array.isArray(accRes) ? accRes : [];
      setAccounts(accList);
      setCampaigns(Array.isArray(campRes) ? campRes : []);
      setOptOuts(Array.isArray(optRes) ? optRes : []);

      if (accList.length > 0) {
        const firstId = String(accList[0].id);
        setFormAccountId((prev) => prev || firstId);
        setManualOptOutAccountId((prev) => prev || firstId);
      }

      // Load clients for recipient picker (non-fatal if empty)
      try {
        const clientRes = await apiClient.get<{
          ok?: boolean;
          data?: ClientOption[];
        }>("/api/admin/clients?page=1&page_size=100");
        const rawClients = Array.isArray(clientRes?.data)
          ? clientRes.data
          : [];
        setClients(rawClients.filter((c) => Boolean(c.phone)));
      } catch {
        setClients([]);
      }
    } catch (err) {
      const msg = extractErrorMessage(
        err,
        "Failed to load bulk SMS campaigns."
      );
      setError(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  }, []);

  const loadCampaignDetail = useCallback(async (campaignId: number) => {
    setDetailLoading(true);
    try {
      const res = await apiClient.get<BulkSmsCampaignDetail>(
        `/api/admin/bulk-sms/campaigns/${campaignId}`
      );
      setCampaignDetail(res);
    } catch (err) {
      toast.error(
        extractErrorMessage(err, "Failed to load campaign recipient details.")
      );
    } finally {
      setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (selectedCampaignId !== null) {
      void loadCampaignDetail(selectedCampaignId);
    } else {
      setCampaignDetail(null);
    }
  }, [selectedCampaignId, loadCampaignDetail]);

  const handleCampaignAction = async (
    campaignId: number,
    action: "start" | "pause" | "cancel" | "retry-failed"
  ) => {
    try {
      await apiClient.post(
        `/api/admin/bulk-sms/campaigns/${campaignId}/${action}`
      );
      toast.success(`Campaign ${action.replace("-", " ")} succeeded.`);
      await loadAll();
      if (selectedCampaignId === campaignId) {
        await loadCampaignDetail(campaignId);
      }
    } catch (err) {
      toast.error(
        extractErrorMessage(err, `Failed to ${action} campaign.`)
      );
    }
  };

  const toggleClientSelection = (clientId: number) => {
    setSelectedClientIds((prev) =>
      prev.includes(clientId)
        ? prev.filter((id) => id !== clientId)
        : [...prev, clientId]
    );
  };

  const parseManualRecipients = (text: string) => {
    const lines = text
      .split(/\r?\n/)
      .map((l) => l.trim())
      .filter(Boolean);
    return lines.map((line) => {
      const parts = line.split(",").map((p) => p.trim());
      return {
        phone: parts[0],
        name: parts.length > 1 && parts[1] ? parts.slice(1).join(", ") : null,
      };
    });
  };

  const handleCreateCampaign = async (e: FormEvent) => {
    e.preventDefault();
    const smsAccountId = Number(formAccountId);
    if (!smsAccountId) {
      toast.error("Please select an SMS line.");
      return;
    }
    const manualRecipients = parseManualRecipients(manualPhonesText);
    if (selectedClientIds.length === 0 && manualRecipients.length === 0) {
      toast.error("Select at least one client or enter a manual phone number.");
      return;
    }
    const rate = Number(formRatePerMin);
    if (!Number.isFinite(rate) || rate < 1 || rate > 30) {
      toast.error("Rate per minute must be between 1 and 30.");
      return;
    }

    setSubmitting(true);
    try {
      const payload = {
        sms_account_id: smsAccountId,
        name: formName.trim(),
        body_template: formBody.trim(),
        include_opt_out_footer: formIncludeFooter,
        hide_from_thread: formHideFromThread,
        timezone: formTimezone.trim(),
        send_window_start: formWindowStart.trim(),
        send_window_end: formWindowEnd.trim(),
        rate_per_minute: rate,
        scheduled_at: formScheduledAt
          ? new Date(formScheduledAt).toISOString()
          : null,
        client_ids: selectedClientIds,
        manual_recipients: manualRecipients,
      };
      const res = await apiClient.post<BulkSmsCampaignDetail>(
        "/api/admin/bulk-sms/campaigns",
        payload
      );
      toast.success(`Campaign "${res.name}" created.`);
      setCreateOpen(false);
      setFormName("");
      setSelectedClientIds([]);
      setManualPhonesText("");
      setFormScheduledAt("");
      setSelectedCampaignId(res.id);
      await loadAll();
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to create campaign."));
    } finally {
      setSubmitting(false);
    }
  };

  const handleAddManualOptOut = async (e: FormEvent) => {
    e.preventDefault();
    const smsAccountId = Number(manualOptOutAccountId);
    if (!smsAccountId || !manualOptOutPhone.trim()) {
      toast.error("Select an SMS line and enter a phone number.");
      return;
    }
    setOptOutSubmitting(true);
    try {
      await apiClient.post("/api/admin/bulk-sms/opt-outs", {
        sms_account_id: smsAccountId,
        phone: manualOptOutPhone.trim(),
      });
      toast.success("Phone number added to opt-out list.");
      setManualOptOutPhone("");
      await loadAll();
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to add opt-out."));
    } finally {
      setOptOutSubmitting(false);
    }
  };

  const handleClearOptOut = async (optOutId: number) => {
    try {
      await apiClient.delete(`/api/admin/bulk-sms/opt-outs/${optOutId}`);
      toast.success("Recipient resubscribed on this SMS line.");
      await loadAll();
    } catch (err) {
      toast.error(extractErrorMessage(err, "Failed to clear opt-out."));
    }
  };

  const filteredClients = useMemo(() => {
    const q = clientSearch.trim().toLowerCase();
    if (!q) return clients;
    return clients.filter(
      (c) =>
        (c.name || "").toLowerCase().includes(q) ||
        (c.phone || "").toLowerCase().includes(q)
    );
  }, [clients, clientSearch]);

  const filteredOptOuts = useMemo(() => {
    if (optOutAccountFilter === "all") return optOuts;
    const targetId = Number(optOutAccountFilter);
    return optOuts.filter((o) => o.sms_account_id === targetId);
  }, [optOuts, optOutAccountFilter]);

  return (
    <div className="space-y-4">
      {/* Header Bar */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Megaphone className="h-4 w-4 text-emerald-500" />
          <h2 className="text-sm font-semibold">
            Bulk SMS Campaigns &amp; Per-Account Opt-Outs
          </h2>
        </div>

        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-md border border-border bg-muted/40 p-0.5">
            <Button
              type="button"
              size="sm"
              variant={section === "campaigns" ? "default" : "ghost"}
              className="h-7 px-2.5 text-xs"
              onClick={() => setSection("campaigns")}
            >
              Campaigns ({campaigns.length})
            </Button>
            <Button
              type="button"
              size="sm"
              variant={section === "opt-outs" ? "default" : "ghost"}
              className="h-7 px-2.5 text-xs"
              onClick={() => setSection("opt-outs")}
            >
              <ShieldBan className="mr-1 h-3.5 w-3.5" />
              Opt-Outs ({optOuts.length})
            </Button>
          </div>

          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-7 gap-1 text-xs"
            onClick={() => void loadAll()}
            disabled={loading}
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </Button>

          <Button
            type="button"
            size="sm"
            className="h-7 gap-1 text-xs"
            onClick={() => setCreateOpen(true)}
            disabled={accounts.length === 0}
          >
            <Plus className="h-3.5 w-3.5" />
            New Campaign
          </Button>
        </div>
      </div>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {error}
        </div>
      )}

      {accounts.length === 0 && !loading && (
        <Card>
          <CardContent className="py-6 text-center text-xs text-muted-foreground">
            No SMS lines configured yet. Create an SMS line in the SMS Lines tab
            before launching bulk campaigns.
          </CardContent>
        </Card>
      )}

      {/* Campaigns Section */}
      {section === "campaigns" && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          <div className="space-y-3 lg:col-span-7">
            {loading && campaigns.length === 0 ? (
              <Card>
                <CardContent className="py-8 text-center text-xs text-muted-foreground">
                  Loading campaigns…
                </CardContent>
              </Card>
            ) : campaigns.length === 0 ? (
              <Card>
                <CardContent className="py-8 text-center text-xs text-muted-foreground">
                  No bulk SMS campaigns yet. Click <strong>New Campaign</strong>{" "}
                  to create a rate-limited, time-windowed broadcast.
                </CardContent>
              </Card>
            ) : (
              campaigns.map((camp) => {
                const acc = accountsById.get(camp.sms_account_id);
                const processed =
                  camp.sent_count +
                  camp.failed_count +
                  camp.skipped_opt_out_count;
                const pct =
                  camp.total_recipients > 0
                    ? Math.min(
                        100,
                        Math.round((processed / camp.total_recipients) * 100)
                      )
                    : 0;
                const isSelected = selectedCampaignId === camp.id;

                return (
                  <Card
                    key={camp.id}
                    className={`transition-colors ${
                      isSelected ? "border-primary ring-1 ring-primary/30" : ""
                    }`}
                  >
                    <CardHeader className="pb-2">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <CardTitle className="text-sm font-semibold">
                            {camp.name}
                          </CardTitle>
                          <p className="mt-0.5 text-[11px] text-muted-foreground">
                            Line:{" "}
                            {acc
                              ? `${acc.display_name} (${acc.sender_address})`
                              : `#${camp.sms_account_id}`}{" "}
                            · Window: {camp.send_window_start}–
                            {camp.send_window_end} ({camp.timezone}) ·{" "}
                            {camp.rate_per_minute}/min
                          </p>
                        </div>
                        <div className="flex items-center gap-1.5">
                          <Badge variant={statusBadgeVariant(camp.status)}>
                            {camp.status}
                          </Badge>
                          {camp.pause_reason && (
                            <Badge variant="outline" className="text-[10px]">
                              {camp.pause_reason}
                            </Badge>
                          )}
                        </div>
                      </div>
                    </CardHeader>
                    <CardContent className="space-y-3">
                      <p className="line-clamp-2 rounded bg-muted/40 p-2 text-xs text-muted-foreground">
                        {camp.body_template}
                      </p>

                      {/* Progress bar */}
                      <div className="space-y-1">
                        <div className="flex justify-between text-[11px] text-muted-foreground">
                          <span>
                            Sent: <strong>{camp.sent_count}</strong> /{" "}
                            {camp.total_recipients}
                            {camp.failed_count > 0 && (
                              <span className="ml-2 text-destructive">
                                Failed: {camp.failed_count}
                              </span>
                            )}
                            {camp.skipped_opt_out_count > 0 && (
                              <span className="ml-2 text-amber-600">
                                Opted-out skipped: {camp.skipped_opt_out_count}
                              </span>
                            )}
                          </span>
                          <span>{pct}%</span>
                        </div>
                        <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                          <div
                            className="h-full bg-emerald-500 transition-all"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                      </div>

                      {/* Actions */}
                      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          {["draft", "scheduled", "paused"].includes(
                            camp.status
                          ) && (
                            <Button
                              type="button"
                              size="sm"
                              className="h-7 gap-1 text-xs"
                              onClick={() =>
                                void handleCampaignAction(camp.id, "start")
                              }
                            >
                              <Play className="h-3 w-3" />
                              {camp.status === "paused" ? "Resume" : "Start"}
                            </Button>
                          )}
                          {["running", "scheduled"].includes(camp.status) && (
                            <Button
                              type="button"
                              size="sm"
                              variant="outline"
                              className="h-7 gap-1 text-xs"
                              onClick={() =>
                                void handleCampaignAction(camp.id, "pause")
                              }
                            >
                              <Pause className="h-3 w-3" />
                              Pause
                            </Button>
                          )}
                          {["draft", "scheduled", "running", "paused"].includes(
                            camp.status
                          ) && (
                            <Button
                              type="button"
                              size="sm"
                              variant="destructive"
                              className="h-7 gap-1 text-xs"
                              onClick={() =>
                                void handleCampaignAction(camp.id, "cancel")
                              }
                            >
                              <XCircle className="h-3 w-3" />
                              Cancel
                            </Button>
                          )}
                          {["completed", "paused", "failed"].includes(
                            camp.status
                          ) &&
                            camp.failed_count > 0 && (
                              <Button
                                type="button"
                                size="sm"
                                variant="secondary"
                                className="h-7 gap-1 text-xs"
                                onClick={() =>
                                  void handleCampaignAction(
                                    camp.id,
                                    "retry-failed"
                                  )
                                }
                              >
                                <RotateCcw className="h-3 w-3" />
                                Retry Failed
                              </Button>
                            )}
                        </div>

                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          className="h-7 gap-1 text-xs"
                          onClick={() =>
                            setSelectedCampaignId(isSelected ? null : camp.id)
                          }
                        >
                          <Users className="h-3.5 w-3.5" />
                          {isSelected ? "Hide Recipients" : "View Recipients"}
                        </Button>
                      </div>
                    </CardContent>
                  </Card>
                );
              })
            )}
          </div>

          {/* Right Pane: Campaign Detail & Recipients */}
          <div className="lg:col-span-5">
            <Card className="sticky top-2">
              <CardHeader className="pb-2">
                <CardTitle className="text-sm font-semibold">
                  {campaignDetail
                    ? `Recipients — ${campaignDetail.name}`
                    : "Campaign Inspector"}
                </CardTitle>
              </CardHeader>
              <CardContent>
                {!selectedCampaignId ? (
                  <p className="py-6 text-center text-xs text-muted-foreground">
                    Select a campaign to inspect per-recipient delivery status,
                    rendered messages, and opt-out skips.
                  </p>
                ) : detailLoading && !campaignDetail ? (
                  <p className="py-6 text-center text-xs text-muted-foreground">
                    Loading recipients…
                  </p>
                ) : campaignDetail ? (
                  <div className="space-y-3">
                    <div className="grid grid-cols-2 gap-2 rounded-md border border-border bg-muted/30 p-2 text-[11px]">
                      <div>
                        <span className="text-muted-foreground">Created:</span>{" "}
                        {formatDateTime(campaignDetail.created_at)}
                      </div>
                      <div>
                        <span className="text-muted-foreground">
                          Scheduled:
                        </span>{" "}
                        {formatDateTime(campaignDetail.scheduled_at)}
                      </div>
                      <div>
                        <span className="text-muted-foreground">
                          Last Sent:
                        </span>{" "}
                        {formatDateTime(campaignDetail.last_dispatched_at)}
                      </div>
                      <div>
                        <span className="text-muted-foreground">
                          Hide from thread:
                        </span>{" "}
                        {campaignDetail.hide_from_thread ? "Yes" : "No"}
                      </div>
                    </div>

                    <div className="max-h-[420px] space-y-2 overflow-y-auto pr-1">
                      {campaignDetail.recipients.map((rcpt) => (
                        <div
                          key={rcpt.id}
                          className="rounded-md border border-border p-2 text-xs"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-medium">
                              {rcpt.recipient_name || "Recipient"}{" "}
                              <span className="font-mono text-[11px] text-muted-foreground">
                                ({rcpt.phone_e164})
                              </span>
                            </span>
                            <Badge variant={statusBadgeVariant(rcpt.status)}>
                              {rcpt.status}
                            </Badge>
                          </div>
                          <p className="mt-1 whitespace-pre-wrap text-[11px] text-muted-foreground">
                            {rcpt.rendered_body}
                          </p>
                          {rcpt.error_code && (
                            <p className="mt-1 text-[11px] text-destructive">
                              Code: {rcpt.error_code}
                            </p>
                          )}
                          {rcpt.sent_at && (
                            <p className="mt-1 flex items-center gap-1 text-[10px] text-muted-foreground">
                              <CheckCircle2 className="h-3 w-3 text-emerald-500" />
                              Sent {formatDateTime(rcpt.sent_at)}
                            </p>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}
              </CardContent>
            </Card>
          </div>
        </div>
      )}

      {/* Per-Account Opt-Outs Section */}
      {section === "opt-outs" && (
        <div className="space-y-4">
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-semibold">
                Add Manual Opt-Out
              </CardTitle>
            </CardHeader>
            <CardContent>
              <form
                onSubmit={handleAddManualOptOut}
                className="flex flex-wrap items-end gap-3"
              >
                <div className="min-w-[200px] flex-1">
                  <label className="mb-1 block text-[11px] font-medium">
                    SMS Line
                  </label>
                  <select
                    value={manualOptOutAccountId}
                    onChange={(e) => setManualOptOutAccountId(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                  >
                    {accounts.map((acc) => (
                      <option key={acc.id} value={acc.id}>
                        {acc.display_name} ({acc.sender_address})
                      </option>
                    ))}
                  </select>
                </div>
                <div className="min-w-[200px] flex-1">
                  <label className="mb-1 block text-[11px] font-medium">
                    Phone Number (E.164 or AU local)
                  </label>
                  <input
                    type="text"
                    value={manualOptOutPhone}
                    onChange={(e) => setManualOptOutPhone(e.target.value)}
                    placeholder="+61412345678"
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                </div>
                <Button
                  type="submit"
                  size="sm"
                  className="h-8 gap-1 text-xs"
                  disabled={optOutSubmitting || accounts.length === 0}
                >
                  <Ban className="h-3.5 w-3.5" />
                  Opt Out Number
                </Button>
              </form>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-sm font-semibold">
                  Active Per-Account Opt-Outs
                </CardTitle>
                <select
                  value={optOutAccountFilter}
                  onChange={(e) => setOptOutAccountFilter(e.target.value)}
                  className="h-7 rounded-md border border-input bg-background px-2 text-xs"
                >
                  <option value="all">All SMS Lines</option>
                  {accounts.map((acc) => (
                    <option key={acc.id} value={acc.id}>
                      {acc.display_name}
                    </option>
                  ))}
                </select>
              </div>
            </CardHeader>
            <CardContent>
              {filteredOptOuts.length === 0 ? (
                <p className="py-6 text-center text-xs text-muted-foreground">
                  No active opt-outs for this selection.
                </p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-border text-[11px] text-muted-foreground">
                        <th className="py-2 pr-3">Phone</th>
                        <th className="py-2 pr-3">SMS Line</th>
                        <th className="py-2 pr-3">Source</th>
                        <th className="py-2 pr-3">Keyword</th>
                        <th className="py-2 pr-3">Opted Out At</th>
                        <th className="py-2 text-right">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filteredOptOuts.map((item) => {
                        const acc = accountsById.get(item.sms_account_id);
                        return (
                          <tr
                            key={item.id}
                            className="border-b border-border/60"
                          >
                            <td className="py-2 pr-3 font-mono">
                              {item.phone_e164}
                            </td>
                            <td className="py-2 pr-3">
                              {acc
                                ? acc.display_name
                                : `Account #${item.sms_account_id}`}
                            </td>
                            <td className="py-2 pr-3">
                              <Badge variant="secondary">{item.source}</Badge>
                            </td>
                            <td className="py-2 pr-3">
                              {item.last_keyword || "—"}
                            </td>
                            <td className="py-2 pr-3 text-muted-foreground">
                              {formatDateTime(item.opted_out_at)}
                            </td>
                            <td className="py-2 text-right">
                              <Button
                                type="button"
                                size="sm"
                                variant="outline"
                                className="h-7 gap-1 text-xs"
                                onClick={() => void handleClearOptOut(item.id)}
                              >
                                <Trash2 className="h-3 w-3" />
                                Resubscribe
                              </Button>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      )}

      {/* Create Campaign Dialog */}
      {createOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Create Bulk SMS Campaign"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        >
          <div className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-lg border border-border bg-card p-4 shadow-xl">
            <div className="mb-3 flex items-center justify-between border-b border-border pb-2">
              <h3 className="text-sm font-semibold">
                Create Bulk SMS Campaign
              </h3>
              <Button
                type="button"
                size="icon"
                variant="ghost"
                className="h-7 w-7"
                onClick={() => setCreateOpen(false)}
                aria-label="Close dialog"
              >
                <X className="h-4 w-4" />
              </Button>
            </div>

            <form onSubmit={handleCreateCampaign} className="space-y-3">
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-[11px] font-medium">
                    SMS Line
                  </label>
                  <select
                    value={formAccountId}
                    onChange={(e) => setFormAccountId(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  >
                    {accounts.map((acc) => (
                      <option key={acc.id} value={acc.id}>
                        {acc.display_name} ({acc.sender_address})
                      </option>
                    ))}
                  </select>
                </div>

                <div>
                  <label className="mb-1 block text-[11px] font-medium">
                    Campaign Name
                  </label>
                  <input
                    type="text"
                    value={formName}
                    onChange={(e) => setFormName(e.target.value)}
                    placeholder="e.g. Spring Reminder Broadcast"
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                </div>
              </div>

              <div>
                <label className="mb-1 block text-[11px] font-medium">
                  Message Template (supports <code>{"{name}"}</code>)
                </label>
                <textarea
                  value={formBody}
                  onChange={(e) => setFormBody(e.target.value)}
                  rows={3}
                  className="w-full rounded-md border border-input bg-background p-2 text-xs"
                  required
                />
                <div className="mt-1.5 flex flex-wrap items-center gap-4 text-[11px]">
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={formIncludeFooter}
                      onChange={(e) => setFormIncludeFooter(e.target.checked)}
                    />
                    Append &ldquo;Reply STOP to opt out.&rdquo;
                  </label>
                  <label className="flex items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={formHideFromThread}
                      onChange={(e) => setFormHideFromThread(e.target.checked)}
                    />
                    Hide from 1:1 inbox threads
                  </label>
                </div>
              </div>

              {/* Timezone, Send Window & Rate */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-4">
                <div className="sm:col-span-2">
                  <label className="mb-1 block text-[11px] font-medium">
                    IANA Timezone
                  </label>
                  <input
                    list="bulk-sms-tz-list"
                    value={formTimezone}
                    onChange={(e) => setFormTimezone(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                  <datalist id="bulk-sms-tz-list">
                    {COMMON_TIMEZONES.map((tz) => (
                      <option key={tz} value={tz} />
                    ))}
                  </datalist>
                </div>
                <div>
                  <label className="mb-1 block text-[11px] font-medium">
                    Window Start
                  </label>
                  <input
                    type="time"
                    value={formWindowStart}
                    onChange={(e) => setFormWindowStart(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                </div>
                <div>
                  <label className="mb-1 block text-[11px] font-medium">
                    Window End
                  </label>
                  <input
                    type="time"
                    value={formWindowEnd}
                    onChange={(e) => setFormWindowEnd(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                </div>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div>
                  <label className="mb-1 block text-[11px] font-medium">
                    Rate Limit (messages / minute, 1–30)
                  </label>
                  <input
                    type="number"
                    min={1}
                    max={30}
                    value={formRatePerMin}
                    onChange={(e) => setFormRatePerMin(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                    required
                  />
                </div>
                <div>
                  <label className="mb-1 flex items-center gap-1 text-[11px] font-medium">
                    <Clock className="h-3 w-3" />
                    Optional Schedule Time
                  </label>
                  <input
                    type="datetime-local"
                    value={formScheduledAt}
                    onChange={(e) => setFormScheduledAt(e.target.value)}
                    className="h-8 w-full rounded-md border border-input bg-background px-2 text-xs"
                  />
                </div>
              </div>

              {/* Client Picker */}
              <div className="rounded-md border border-border p-2.5">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <span className="text-[11px] font-medium">
                    Select Clients ({selectedClientIds.length} selected)
                  </span>
                  <input
                    type="text"
                    value={clientSearch}
                    onChange={(e) => setClientSearch(e.target.value)}
                    placeholder="Filter clients…"
                    className="h-7 w-44 rounded-md border border-input bg-background px-2 text-xs"
                  />
                </div>
                {filteredClients.length === 0 ? (
                  <p className="py-2 text-[11px] text-muted-foreground">
                    No clients with phone numbers found. You can add manual
                    phone numbers below.
                  </p>
                ) : (
                  <div className="max-h-32 space-y-1 overflow-y-auto">
                    {filteredClients.map((c) => (
                      <label
                        key={c.id}
                        className="flex cursor-pointer items-center justify-between rounded px-1.5 py-1 text-xs hover:bg-muted/50"
                      >
                        <span className="flex items-center gap-2">
                          <input
                            type="checkbox"
                            checked={selectedClientIds.includes(c.id)}
                            onChange={() => toggleClientSelection(c.id)}
                          />
                          <span>{c.name || `Client #${c.id}`}</span>
                        </span>
                        <span className="font-mono text-[11px] text-muted-foreground">
                          {c.phone}
                        </span>
                      </label>
                    ))}
                  </div>
                )}
              </div>

              {/* Manual Phones */}
              <div>
                <label className="mb-1 block text-[11px] font-medium">
                  Manual Phone Numbers (one per line, optional{" "}
                  <code>phone, Name</code>)
                </label>
                <textarea
                  value={manualPhonesText}
                  onChange={(e) => setManualPhonesText(e.target.value)}
                  rows={3}
                  placeholder={"+61412345678, Alex\n+61498765432, Sam"}
                  className="w-full rounded-md border border-input bg-background p-2 font-mono text-xs"
                />
              </div>

              <div className="flex items-center justify-end gap-2 pt-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setCreateOpen(false)}
                >
                  Cancel
                </Button>
                <Button
                  type="submit"
                  size="sm"
                  disabled={submitting}
                >
                  {submitting ? "Creating…" : "Create Campaign"}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}

export default CampaignsTab;
