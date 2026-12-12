import { useEffect, useState, useCallback } from "react";
import { apiClient } from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Badge } from "@/components/ui/badge";
import { Plus, Clock, Save, Trash2, ChevronRight } from "lucide-react";
import { toast } from "sonner";
import { MobilePageShell, MobileBackButton } from "@/components/ui/mobile-page-shell";

interface ReminderRule {
  id: string;
  name: string;
  channel: "sms" | "email" | "push";
  event_type: "booking.start" | "booking.confirmed";
  timing: "before" | "after";
  offset_minutes: number;
  template_id: string;
  active: boolean;
}

interface Template {
  id: string;
  name: string;
  channel?: string;
}

function formatRuleSummary(rule: ReminderRule): string {
  if (rule.event_type === "booking.confirmed") {
    return `${rule.channel.toUpperCase()} • On booking confirmed`;
  }
  const mins = rule.offset_minutes;
  const durationLabel =
    mins >= 60 && mins % 60 === 0
      ? `${mins / 60} hr${mins === 60 ? "" : "s"}`
      : `${mins} min`;
  return `${rule.channel.toUpperCase()} • ${durationLabel} ${rule.timing} start`;
}

export default function RemindersPage() {
  const [rules, setRules] = useState<ReminderRule[]>([]);
  const [templates, setTemplates] = useState<Template[]>([]);
  const [selectedRule, setSelectedRule] = useState<ReminderRule | null>(null);
  const [mobileDetailView, setMobileDetailView] = useState<boolean>(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const fetchData = useCallback(async (selectId?: string) => {
    try {
      setLoading(true);
      const [rulesRes, templatesRes] = await Promise.all([
        apiClient.get<any>("/api/admin/reminder-rules"),
        apiClient.get<any>("/api/admin/notification-templates"),
      ]);
      const rList = Array.isArray(rulesRes) ? rulesRes : rulesRes?.data || [];
      const tList = Array.isArray(templatesRes) ? templatesRes : templatesRes?.data || [];

      const normalizedRules: ReminderRule[] = rList.map((r: any) => ({
        id: String(r.id),
        name: r.name || "Untitled Rule",
        channel: (r.channel === "sms" || r.channel === "push" ? r.channel : "email") as ReminderRule["channel"],
        event_type: (r.event_type === "booking.confirmed" ? "booking.confirmed" : "booking.start") as ReminderRule["event_type"],
        timing: (r.timing === "after" ? "after" : "before") as ReminderRule["timing"],
        offset_minutes: Number(r.offset_minutes ?? 60),
        template_id: r.template_id != null ? String(r.template_id) : "",
        active: Boolean(r.active ?? true),
      }));

      const normalizedTemplates: Template[] = tList.map((t: any) => ({
        id: String(t.id),
        name: t.name || t.code || `Template ${t.id}`,
        channel: t.channel,
      }));

      setRules(normalizedRules);
      setTemplates(normalizedTemplates);
      setSelectedRule((prev) => {
        const targetId = selectId ?? prev?.id;
        if (targetId) {
          const found = normalizedRules.find((r) => r.id === targetId);
          if (found) return found;
        }
        return normalizedRules.length > 0 ? normalizedRules[0] : null;
      });
    } catch {
      toast.error("Failed to fetch reminder rules");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  const handleSave = async () => {
    if (!selectedRule) return;
    if (!selectedRule.name.trim()) {
      toast.error("Rule name is required");
      return;
    }
    setSaving(true);
    try {
      const isConfirmation = selectedRule.event_type === "booking.confirmed";
      const payload = {
        name: selectedRule.name.trim(),
        channel: selectedRule.channel,
        event_type: selectedRule.event_type,
        timing: isConfirmation ? "after" : selectedRule.timing,
        offset_minutes: isConfirmation ? 0 : Math.max(1, Number(selectedRule.offset_minutes) || 60),
        template_id: selectedRule.template_id ? Number(selectedRule.template_id) : null,
        active: selectedRule.active,
      };

      let savedId: string | undefined;
      if (selectedRule.id.startsWith("new_")) {
        const res = await apiClient.post<any>("/api/admin/reminder-rules", payload);
        const created = res?.data ?? res;
        if (created?.id != null) {
          savedId = String(created.id);
        }
      } else {
        await apiClient.put(`/api/admin/reminder-rules/${selectedRule.id}`, payload);
        savedId = selectedRule.id;
      }
      toast.success("Reminder rule saved successfully");
      await fetchData(savedId);
    } catch {
      toast.error("Failed to save reminder rule");
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!selectedRule) return;
    if (selectedRule.id.startsWith("new_")) {
      const remaining = rules.filter((r) => r.id !== selectedRule.id);
      setRules(remaining);
      setSelectedRule(remaining.length > 0 ? remaining[0] : null);
      setMobileDetailView(false);
      return;
    }
    if (!confirm(`Delete reminder rule "${selectedRule.name}"?`)) return;
    setDeleting(true);
    try {
      await apiClient.delete(`/api/admin/reminder-rules/${selectedRule.id}`);
      toast.success("Reminder rule deleted");
      setMobileDetailView(false);
      await fetchData();
    } catch {
      toast.error("Failed to delete reminder rule");
    } finally {
      setDeleting(false);
    }
  };

  const handleNewRule = () => {
    const newRule: ReminderRule = {
      id: `new_${Date.now()}`,
      name: "60-Min SMS Reminder",
      channel: "sms",
      event_type: "booking.start",
      timing: "before",
      offset_minutes: 60,
      template_id: "",
      active: true,
    };
    setRules([newRule, ...rules]);
    setSelectedRule(newRule);
    setMobileDetailView(true);
  };

  const handleSelectRule = (rule: ReminderRule) => {
    setSelectedRule(rule);
    setMobileDetailView(true);
  };

  return (
    <MobilePageShell
      title="Reminder Rules"
      description="Configure automated booking confirmations and reminder schedules."
      actions={
        <Button
          onClick={handleNewRule}
          className="h-10 min-h-[44px] w-full sm:w-auto touch-manipulation gap-1.5 text-xs sm:text-sm font-medium"
        >
          <Plus className="w-4 h-4 shrink-0" />
          <span>New Rule</span>
        </Button>
      }
    >
      <div className="flex flex-col sm:flex-row flex-1 gap-4 sm:gap-6 min-h-[520px]">
        {/* Master List: Hidden on mobile when viewing detail */}
        <Card className={`w-full sm:w-80 md:w-96 flex flex-col shrink-0 ${mobileDetailView ? "hidden sm:flex" : "flex"}`}>
          <CardHeader className="py-3 px-4 border-b">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm font-bold">Scheduled Triggers</CardTitle>
              <Badge variant="secondary" className="text-xs font-mono">
                {rules.length}
              </Badge>
            </div>
          </CardHeader>
          <CardContent className="flex-1 p-0">
            <ScrollArea className="h-[420px] sm:h-[500px]">
              {loading ? (
                <div className="p-6 text-center text-xs text-muted-foreground">Loading rules...</div>
              ) : rules.length === 0 ? (
                <div className="p-6 text-center text-xs text-muted-foreground">No reminder rules defined.</div>
              ) : (
                <div className="flex flex-col p-2 space-y-1">
                  {rules.map((rule) => (
                    <button
                      key={rule.id}
                      type="button"
                      onClick={() => handleSelectRule(rule)}
                      className={`w-full text-left p-3 rounded-lg min-h-[44px] transition-colors flex items-center justify-between gap-2 touch-manipulation ${
                        selectedRule?.id === rule.id
                          ? "bg-primary text-primary-foreground shadow-xs"
                          : "hover:bg-muted/60 text-foreground"
                      }`}
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex items-center gap-2">
                          <span className="font-semibold text-xs sm:text-sm truncate">{rule.name}</span>
                          {!rule.active && (
                            <Badge variant="outline" className="text-[10px] px-1.5 py-0">
                              Paused
                            </Badge>
                          )}
                        </div>
                        <div className="flex items-center gap-1.5 mt-0.5 text-[11px] opacity-80">
                          <Clock className="w-3 h-3 shrink-0" />
                          <span>{formatRuleSummary(rule)}</span>
                        </div>
                      </div>
                      <ChevronRight className="w-4 h-4 shrink-0 opacity-60 sm:hidden" />
                    </button>
                  ))}
                </div>
              )}
            </ScrollArea>
          </CardContent>
        </Card>

        {/* Detail Editor: Visible on desktop always, or on mobile when a rule is selected */}
        <Card className={`flex-1 min-w-0 flex flex-col ${!mobileDetailView ? "hidden sm:flex" : "flex"}`}>
          {selectedRule ? (
            <>
              <CardHeader className="py-3 px-4 border-b flex flex-row items-center justify-between gap-2">
                <div className="flex items-center gap-2 min-w-0">
                  <div className="sm:hidden">
                    <MobileBackButton
                      label="Rules"
                      onClick={() => setMobileDetailView(false)}
                      className="px-1.5 -ml-2"
                    />
                  </div>
                  <CardTitle className="text-sm font-bold truncate">
                    {selectedRule.id.startsWith("new_") ? "Create Reminder Rule" : "Edit Rule"}
                  </CardTitle>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  <Label htmlFor="active-status" className="text-xs text-muted-foreground hidden sm:inline">
                    Active
                  </Label>
                  <Switch
                    id="active-status"
                    checked={selectedRule.active}
                    onCheckedChange={(checked) => setSelectedRule({ ...selectedRule, active: checked })}
                  />
                </div>
              </CardHeader>
              <CardContent className="space-y-4 p-4 flex-1">
                <div className="space-y-1.5">
                  <Label className="text-xs font-semibold">Rule Name</Label>
                  <Input
                    value={selectedRule.name}
                    onChange={(e) => setSelectedRule({ ...selectedRule, name: e.target.value })}
                    placeholder="e.g. 60-Min SMS Reminder"
                    className="h-10 min-h-[44px] text-xs sm:text-sm"
                  />
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 sm:gap-4">
                  <div className="space-y-1.5">
                    <Label className="text-xs font-semibold">Channel</Label>
                    <select
                      className="flex h-10 min-h-[44px] w-full rounded-md border border-input bg-background px-3 py-2 text-xs sm:text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 touch-manipulation"
                      value={selectedRule.channel}
                      onChange={(e) =>
                        setSelectedRule({ ...selectedRule, channel: e.target.value as ReminderRule["channel"] })
                      }
                    >
                      <option value="sms">SMS</option>
                      <option value="email">Email</option>
                      <option value="push">Push</option>
                    </select>
                  </div>
                  <div className="space-y-1.5">
                    <Label className="text-xs font-semibold">Trigger Event</Label>
                    <select
                      className="flex h-10 min-h-[44px] w-full rounded-md border border-input bg-background px-3 py-2 text-xs sm:text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 touch-manipulation"
                      value={selectedRule.event_type}
                      onChange={(e) => {
                        const nextEvent = e.target.value as ReminderRule["event_type"];
                        setSelectedRule({
                          ...selectedRule,
                          event_type: nextEvent,
                          timing: nextEvent === "booking.confirmed" ? "after" : "before",
                          offset_minutes: nextEvent === "booking.confirmed" ? 0 : Math.max(1, selectedRule.offset_minutes || 60),
                        });
                      }}
                    >
                      <option value="booking.start">Booking Start (Scheduled Reminder)</option>
                      <option value="booking.confirmed">Booking Confirmed (Instant Confirmation)</option>
                    </select>
                  </div>
                </div>

                {selectedRule.event_type === "booking.start" && (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 sm:gap-4">
                    <div className="space-y-1.5">
                      <Label className="text-xs font-semibold">Offset (Minutes)</Label>
                      <Input
                        type="number"
                        min={1}
                        value={selectedRule.offset_minutes}
                        onChange={(e) =>
                          setSelectedRule({
                            ...selectedRule,
                            offset_minutes: Math.max(0, parseInt(e.target.value, 10) || 0),
                          })
                        }
                        className="h-10 min-h-[44px] text-xs sm:text-sm"
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label className="text-xs font-semibold">Timing</Label>
                      <select
                        className="flex h-10 min-h-[44px] w-full rounded-md border border-input bg-background px-3 py-2 text-xs sm:text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 touch-manipulation"
                        value={selectedRule.timing}
                        onChange={(e) =>
                          setSelectedRule({ ...selectedRule, timing: e.target.value as "before" | "after" })
                        }
                      >
                        <option value="before">Before Booking Start</option>
                        <option value="after">After Booking Start</option>
                      </select>
                    </div>
                  </div>
                )}

                <div className="space-y-1.5">
                  <Label className="text-xs font-semibold">Associated Template</Label>
                  <select
                    className="flex h-10 min-h-[44px] w-full rounded-md border border-input bg-background px-3 py-2 text-xs sm:text-sm ring-offset-background focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 touch-manipulation"
                    value={selectedRule.template_id}
                    onChange={(e) => setSelectedRule({ ...selectedRule, template_id: e.target.value })}
                  >
                    <option value="">Built-in default template</option>
                    {templates.map((tpl) => (
                      <option key={tpl.id} value={tpl.id}>
                        {tpl.name}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="flex flex-col sm:flex-row justify-between gap-2 pt-4 border-t mt-auto">
                  <Button
                    type="button"
                    variant="destructive"
                    onClick={handleDelete}
                    disabled={deleting || saving}
                    className="h-10 min-h-[44px] w-full sm:w-auto touch-manipulation gap-1.5 text-xs sm:text-sm font-medium"
                  >
                    <Trash2 className="w-4 h-4 shrink-0" />
                    <span>{deleting ? "Deleting..." : "Delete Rule"}</span>
                  </Button>
                  <div className="flex flex-col sm:flex-row gap-2">
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() => setMobileDetailView(false)}
                      className="sm:hidden h-10 min-h-[44px] w-full touch-manipulation text-xs"
                    >
                      Back to Rules
                    </Button>
                    <Button
                      onClick={handleSave}
                      disabled={saving || deleting}
                      className="h-10 min-h-[44px] w-full sm:w-auto touch-manipulation gap-1.5 text-xs sm:text-sm font-medium"
                    >
                      <Save className="w-4 h-4 shrink-0" />
                      <span>{saving ? "Saving..." : "Save Rule"}</span>
                    </Button>
                  </div>
                </div>
              </CardContent>
            </>
          ) : (
            <div className="flex items-center justify-center h-full p-8 text-xs text-muted-foreground text-center">
              Select a reminder rule from the list to view or edit configuration.
            </div>
          )}
        </Card>
      </div>
    </MobilePageShell>
  );
}
