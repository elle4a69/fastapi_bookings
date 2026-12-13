import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";
import {
  Ban,
  BellRing,
  CalendarClock,
  Image as ImageIcon,
  Loader2,
  MapPin,
  MessageSquare,
  Mic,
  Save,
  ShieldAlert,
  Trash2,
  Upload,
  Volume2,
  VolumeX,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { authenticatedAdminFetch } from "@/lib/api";
import {
  getIncomingAlarmSettings,
  playAirRaidSiren,
  setIncomingAlarmEnabled,
  setIncomingAlarmVolume,
  stopIncomingAlarm,
  unlockIncomingAlarmAudio,
} from "@/lib/incoming-message-alarm";

interface QuickReplyItem {
  slot: number;
  label: string;
  message: string;
  has_image: boolean;
  image_url: string | null;
}

interface OperationalSettingsDto {
  tenant_id: number;
  arrival_window_before_minutes: number;
  arrival_window_after_minutes: number;
  client_manage_cutoff_minutes: number;
  voice_call_enabled: boolean;
  arrival_chat_enabled: boolean;
  allow_call_before_checkin: boolean;
  require_checkin_for_chat_and_call: boolean;
  arrival_address: string;
  arrival_parking_instructions: string;
  has_parking_image: boolean;
  parking_image_url: string | null;
  arrival_google_maps_url: string;
  arrival_welcome_message: string;
  arrival_quick_replies: QuickReplyItem[];
  arrival_trigger_sms_numbers: string[];
  arrival_trigger_sms_keywords: string[];
  new_booking_chime_count: number;
  webrtc_stun_urls: string[];
  webrtc_turn_urls: string[];
  webrtc_turn_username: string;
  has_webrtc_turn_password: boolean;
  webrtc_force_relay: boolean;
  voice_trigger_enabled: boolean;
  voice_trigger_phrase: string;
  voice_trigger_message_1: string;
  voice_trigger_message_2: string;
  browser_alarm_enabled: boolean;
  browser_alarm_volume: number;
  appointment_workflow_enabled: boolean;
  appointment_grace_minutes: number;
  appointment_followup_interval_minutes: number;
  appointment_max_followups: number;
  appointment_no_show_threshold_minutes: number;
  appointment_ignore_buffer_on_late_reschedule: boolean;
  appointment_auto_reschedule_enabled: boolean;
  appointment_escalate_on_conflict: boolean;
  config_version: number;
}

interface BlockedContactItem {
  phone_e164: string;
  client_name: string | null;
  sources: string[];
  conversation_ids: number[];
  opt_out_ids: number[];
  opt_out_source: string | null;
  last_keyword: string | null;
  blocked_at: string | null;
}

function splitCsv(raw: string): string[] {
  return raw
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
}

export function OperationalSettingsPanel() {
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [settingsData, setSettingsData] = useState<OperationalSettingsDto | null>(null);
  const [blockedContacts, setBlockedContacts] = useState<BlockedContactItem[]>([]);
  const [unblockingPhone, setUnblockingPhone] = useState<string | null>(null);
  const [uploadingKey, setUploadingKey] = useState<string | null>(null);

  // Editable text fields for comma-separated lists & write-only TURN password
  const [triggerNumbersText, setTriggerNumbersText] = useState("");
  const [triggerKeywordsText, setTriggerKeywordsText] = useState("");
  const [stunUrlsText, setStunUrlsText] = useState("");
  const [turnUrlsText, setTurnUrlsText] = useState("");
  const [turnPasswordInput, setTurnPasswordInput] = useState("");
  const [clearTurnPassword, setClearTurnPassword] = useState(false);

  // Local browser alarm state
  const [localAlarm, setLocalAlarm] = useState(() => getIncomingAlarmSettings());

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [cfgResp, blockedResp] = await Promise.all([
        authenticatedAdminFetch("/api/admin/operational-settings"),
        authenticatedAdminFetch("/api/admin/operational-settings/blocked-contacts"),
      ]);

      if (cfgResp.ok) {
        const cfg = (await cfgResp.json()) as OperationalSettingsDto;
        setSettingsData(cfg);
        setTriggerNumbersText((cfg.arrival_trigger_sms_numbers || []).join(", "));
        setTriggerKeywordsText((cfg.arrival_trigger_sms_keywords || []).join(", "));
        setStunUrlsText((cfg.webrtc_stun_urls || []).join(", "));
        setTurnUrlsText((cfg.webrtc_turn_urls || []).join(", "));
        setTurnPasswordInput("");
        setClearTurnPassword(false);
      }
      if (blockedResp.ok) {
        const blockedJson = (await blockedResp.json()) as { items?: BlockedContactItem[] };
        setBlockedContacts(Array.isArray(blockedJson.items) ? blockedJson.items : []);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to load operational settings.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleSave = async () => {
    if (!settingsData) return;
    setSaving(true);
    try {
      const payload = {
        arrival_window_before_minutes: settingsData.arrival_window_before_minutes,
        arrival_window_after_minutes: settingsData.arrival_window_after_minutes,
        client_manage_cutoff_minutes: settingsData.client_manage_cutoff_minutes,
        voice_call_enabled: settingsData.voice_call_enabled,
        arrival_chat_enabled: settingsData.arrival_chat_enabled,
        arrival_address: settingsData.arrival_address,
        arrival_parking_instructions: settingsData.arrival_parking_instructions,
        arrival_google_maps_url: settingsData.arrival_google_maps_url,
        arrival_welcome_message: settingsData.arrival_welcome_message,
        arrival_quick_replies: settingsData.arrival_quick_replies.map((item) => ({
          slot: item.slot,
          label: item.label,
          message: item.message,
        })),
        arrival_trigger_sms_numbers: splitCsv(triggerNumbersText),
        arrival_trigger_sms_keywords: splitCsv(triggerKeywordsText),
        new_booking_chime_count: settingsData.new_booking_chime_count,
        webrtc_stun_urls: splitCsv(stunUrlsText),
        webrtc_turn_urls: splitCsv(turnUrlsText),
        webrtc_turn_username: settingsData.webrtc_turn_username,
        webrtc_turn_password: turnPasswordInput.trim() || undefined,
        clear_webrtc_turn_password: clearTurnPassword,
        webrtc_force_relay: settingsData.webrtc_force_relay,
        voice_trigger_enabled: settingsData.voice_trigger_enabled,
        voice_trigger_phrase: settingsData.voice_trigger_phrase,
        voice_trigger_message_1: settingsData.voice_trigger_message_1,
        voice_trigger_message_2: settingsData.voice_trigger_message_2,
        browser_alarm_enabled: localAlarm.enabled,
        browser_alarm_volume: localAlarm.volume,
        appointment_workflow_enabled: settingsData.appointment_workflow_enabled,
        appointment_grace_minutes: settingsData.appointment_grace_minutes,
        appointment_followup_interval_minutes: settingsData.appointment_followup_interval_minutes,
        appointment_max_followups: settingsData.appointment_max_followups,
        appointment_no_show_threshold_minutes: settingsData.appointment_no_show_threshold_minutes,
        appointment_ignore_buffer_on_late_reschedule:
          settingsData.appointment_ignore_buffer_on_late_reschedule,
        appointment_auto_reschedule_enabled: settingsData.appointment_auto_reschedule_enabled,
        appointment_escalate_on_conflict: settingsData.appointment_escalate_on_conflict,
      };

      const resp = await authenticatedAdminFetch("/api/admin/operational-settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        const msg =
          typeof errBody?.detail === "string"
            ? errBody.detail
            : errBody?.error?.message || "Failed to save operational settings.";
        toast.error(msg);
        return;
      }

      const updated = (await resp.json()) as OperationalSettingsDto;
      setSettingsData(updated);
      setTurnPasswordInput("");
      setClearTurnPassword(false);
      toast.success(`Operational settings saved (v${updated.config_version}).`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save operational settings.");
    } finally {
      setSaving(false);
    }
  };

  const handleQuickReplyImageUpload = async (slot: number, file: File) => {
    setUploadingKey(`qr-${slot}`);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const resp = await authenticatedAdminFetch(
        `/api/admin/operational-settings/quick-replies/${slot}/image`,
        { method: "POST", body: formData },
      );
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to upload quick reply image.");
        return;
      }
      const updatedSlot = (await resp.json()) as QuickReplyItem;
      setSettingsData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          arrival_quick_replies: prev.arrival_quick_replies.map((item) =>
            item.slot === slot ? { ...item, ...updatedSlot } : item,
          ),
        };
      });
      toast.success(`Uploaded photo for Quick Reply #${slot + 1}.`);
    } finally {
      setUploadingKey(null);
    }
  };

  const handleQuickReplyImageDelete = async (slot: number) => {
    setUploadingKey(`qr-${slot}`);
    try {
      const resp = await authenticatedAdminFetch(
        `/api/admin/operational-settings/quick-replies/${slot}/image`,
        { method: "DELETE" },
      );
      if (!resp.ok) {
        toast.error("Failed to remove quick reply photo.");
        return;
      }
      setSettingsData((prev) => {
        if (!prev) return prev;
        return {
          ...prev,
          arrival_quick_replies: prev.arrival_quick_replies.map((item) =>
            item.slot === slot ? { ...item, has_image: false, image_url: null } : item,
          ),
        };
      });
      toast.success(`Removed photo for Quick Reply #${slot + 1}.`);
    } finally {
      setUploadingKey(null);
    }
  };

  const handleParkingImageUpload = async (file: File) => {
    setUploadingKey("parking");
    try {
      const formData = new FormData();
      formData.append("file", file);
      const resp = await authenticatedAdminFetch(
        "/api/admin/operational-settings/parking-image",
        { method: "POST", body: formData },
      );
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to upload parking image.");
        return;
      }
      const result = (await resp.json()) as {
        has_parking_image: boolean;
        parking_image_url: string | null;
      };
      setSettingsData((prev) =>
        prev
          ? {
              ...prev,
              has_parking_image: result.has_parking_image,
              parking_image_url: result.parking_image_url,
            }
          : prev,
      );
      toast.success("Parking image uploaded.");
    } finally {
      setUploadingKey(null);
    }
  };

  const handleParkingImageDelete = async () => {
    setUploadingKey("parking");
    try {
      const resp = await authenticatedAdminFetch(
        "/api/admin/operational-settings/parking-image",
        { method: "DELETE" },
      );
      if (!resp.ok) {
        toast.error("Failed to remove parking image.");
        return;
      }
      setSettingsData((prev) =>
        prev ? { ...prev, has_parking_image: false, parking_image_url: null } : prev,
      );
      toast.success("Parking image removed.");
    } finally {
      setUploadingKey(null);
    }
  };

  const handleUnblock = async (phoneE164: string) => {
    setUnblockingPhone(phoneE164);
    try {
      const resp = await authenticatedAdminFetch(
        `/api/admin/operational-settings/blocked-contacts?phone_e164=${encodeURIComponent(phoneE164)}`,
        { method: "DELETE" },
      );
      if (!resp.ok) {
        toast.error("Failed to unblock contact.");
        return;
      }
      setBlockedContacts((prev) => prev.filter((item) => item.phone_e164 !== phoneE164));
      toast.success(`Unblocked ${phoneE164}.`);
    } finally {
      setUnblockingPhone(null);
    }
  };

  const handleAlarmToggle = (enabled: boolean) => {
    setIncomingAlarmEnabled(enabled);
    setLocalAlarm((prev) => ({ ...prev, enabled }));
    if (enabled) {
      void unlockIncomingAlarmAudio().catch(() => {});
    } else {
      stopIncomingAlarm();
    }
  };

  const handleAlarmVolume = (volume: number) => {
    setIncomingAlarmVolume(volume);
    setLocalAlarm((prev) => ({ ...prev, volume }));
  };

  if (loading || !settingsData) {
    return (
      <Card>
        <CardContent className="flex items-center justify-center gap-2 py-10 text-sm text-muted-foreground">
          <Loader2 className="h-4 w-4 animate-spin" />
          <span>Loading operational settings...</span>
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h3 className="text-base font-bold tracking-tight text-foreground">
            Operational Settings & Arrivals v2
          </h3>
          <p className="text-xs text-muted-foreground">
            Configure guest check-in windows, arrival instructions, 6 quick replies, late-client appointment
            monitoring, mobile voice triggers, browser alarm audio, and blocked contacts. Config version v
            {settingsData.config_version}.
          </p>
        </div>
        <Button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving}
          className="gap-2 self-start sm:self-auto"
        >
          {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
          <span>{saving ? "Saving..." : "Save Operational Settings"}</span>
        </Button>
      </div>

      {/* 1. Arrivals v2 & WebRTC */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <MapPin className="h-4 w-4 text-primary" />
            Arrivals v2 & Guest Instructions
          </CardTitle>
          <CardDescription className="text-xs">
            Check-in timing window, arrival instructions, parking photo, and WebRTC audio call relay.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="arrival-window-before" className="text-xs">
                Check-in Window Before (mins)
              </Label>
              <Input
                id="arrival-window-before"
                type="number"
                min={0}
                max={240}
                value={settingsData.arrival_window_before_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    arrival_window_before_minutes: Number(e.target.value) || 0,
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="arrival-window-after" className="text-xs">
                Check-in Window After (mins)
              </Label>
              <Input
                id="arrival-window-after"
                type="number"
                min={0}
                max={240}
                value={settingsData.arrival_window_after_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    arrival_window_after_minutes: Number(e.target.value) || 0,
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="client-manage-cutoff" className="text-xs">
                Self-Reschedule Cutoff (mins)
              </Label>
              <Input
                id="client-manage-cutoff"
                type="number"
                min={0}
                max={1440}
                value={settingsData.client_manage_cutoff_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    client_manage_cutoff_minutes: Number(e.target.value) || 0,
                  })
                }
              />
            </div>
          </div>

          <div className="flex flex-wrap gap-6 pt-1">
            <div className="flex items-center gap-2.5">
              <Switch
                id="arrival-chat-enabled"
                checked={settingsData.arrival_chat_enabled}
                onCheckedChange={(checked) =>
                  setSettingsData({ ...settingsData, arrival_chat_enabled: checked })
                }
              />
              <Label htmlFor="arrival-chat-enabled" className="text-xs">
                Enable Arrival Live Chat
              </Label>
            </div>
            <div className="flex items-center gap-2.5">
              <Switch
                id="voice-call-enabled"
                checked={settingsData.voice_call_enabled}
                onCheckedChange={(checked) =>
                  setSettingsData({ ...settingsData, voice_call_enabled: checked })
                }
              />
              <Label htmlFor="voice-call-enabled" className="text-xs">
                Enable Anonymized WebRTC Voice Call
              </Label>
            </div>
            <div className="flex items-center gap-2.5">
              <Switch
                id="webrtc-force-relay"
                checked={settingsData.webrtc_force_relay}
                onCheckedChange={(checked) =>
                  setSettingsData({ ...settingsData, webrtc_force_relay: checked })
                }
              />
              <Label htmlFor="webrtc-force-relay" className="text-xs">
                Force TURN Relay (Hide IP)
              </Label>
            </div>
          </div>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="arrival-address" className="text-xs">
                Arrival Address
              </Label>
              <Input
                id="arrival-address"
                value={settingsData.arrival_address}
                placeholder="e.g. 123 Main St, Suite 4B"
                onChange={(e) =>
                  setSettingsData({ ...settingsData, arrival_address: e.target.value })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="arrival-maps-url" className="text-xs">
                Google Maps URL
              </Label>
              <Input
                id="arrival-maps-url"
                value={settingsData.arrival_google_maps_url}
                placeholder="https://maps.google.com/..."
                onChange={(e) =>
                  setSettingsData({ ...settingsData, arrival_google_maps_url: e.target.value })
                }
              />
            </div>
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="arrival-welcome" className="text-xs">
              Guest Welcome Message
            </Label>
            <Textarea
              id="arrival-welcome"
              rows={2}
              value={settingsData.arrival_welcome_message}
              onChange={(e) =>
                setSettingsData({ ...settingsData, arrival_welcome_message: e.target.value })
              }
            />
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="arrival-parking" className="text-xs">
              Parking Instructions
            </Label>
            <Textarea
              id="arrival-parking"
              rows={2}
              value={settingsData.arrival_parking_instructions}
              placeholder="Parking details shown on the guest arrival page..."
              onChange={(e) =>
                setSettingsData({
                  ...settingsData,
                  arrival_parking_instructions: e.target.value,
                })
              }
            />
          </div>

          <div className="flex flex-wrap items-center gap-3 rounded-lg border border-border/70 p-3">
            <ImageIcon className="h-4 w-4 text-muted-foreground" />
            <div className="flex-1 min-w-[180px]">
              <p className="text-xs font-medium">Parking / Entrance Photo</p>
              <p className="text-[11px] text-muted-foreground">
                {settingsData.has_parking_image
                  ? "Photo attached and ready for guests."
                  : "No parking photo uploaded yet (JPEG, PNG, or WebP up to 5 MB)."}
              </p>
            </div>
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-input bg-background px-3 py-1.5 text-xs font-medium hover:bg-accent">
              <Upload className="h-3.5 w-3.5" />
              <span>{uploadingKey === "parking" ? "Uploading..." : "Upload Photo"}</span>
              <input
                type="file"
                accept="image/jpeg,image/png,image/webp"
                className="hidden"
                disabled={uploadingKey === "parking"}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) void handleParkingImageUpload(file);
                  e.target.value = "";
                }}
              />
            </label>
            {settingsData.has_parking_image && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={uploadingKey === "parking"}
                onClick={() => void handleParkingImageDelete()}
                className="h-8 gap-1 text-xs text-destructive"
              >
                <Trash2 className="h-3.5 w-3.5" />
                Remove
              </Button>
            )}
          </div>

          {/* WebRTC STUN / TURN */}
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2 border-t border-border/60">
            <div className="space-y-1.5">
              <Label htmlFor="webrtc-stun" className="text-xs">
                WebRTC STUN URLs (comma-separated)
              </Label>
              <Input
                id="webrtc-stun"
                value={stunUrlsText}
                placeholder="stun:stun.l.google.com:19302"
                onChange={(e) => setStunUrlsText(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="webrtc-turn" className="text-xs">
                WebRTC TURN URLs (comma-separated)
              </Label>
              <Input
                id="webrtc-turn"
                value={turnUrlsText}
                placeholder="turn:turn.example.com:3478"
                onChange={(e) => setTurnUrlsText(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="webrtc-turn-user" className="text-xs">
                TURN Username
              </Label>
              <Input
                id="webrtc-turn-user"
                value={settingsData.webrtc_turn_username}
                onChange={(e) =>
                  setSettingsData({ ...settingsData, webrtc_turn_username: e.target.value })
                }
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label htmlFor="webrtc-turn-pass" className="text-xs">
                  TURN Password (write-only)
                </Label>
                {settingsData.has_webrtc_turn_password && (
                  <Badge variant="secondary" className="text-[10px]">
                    Configured
                  </Badge>
                )}
              </div>
              <Input
                id="webrtc-turn-pass"
                type="password"
                value={turnPasswordInput}
                placeholder={
                  settingsData.has_webrtc_turn_password
                    ? "Leave blank to keep existing password"
                    : "Enter TURN password"
                }
                onChange={(e) => setTurnPasswordInput(e.target.value)}
              />
              {settingsData.has_webrtc_turn_password && (
                <label className="flex items-center gap-2 text-[11px] text-muted-foreground pt-1">
                  <input
                    type="checkbox"
                    checked={clearTurnPassword}
                    onChange={(e) => setClearTurnPassword(e.target.checked)}
                  />
                  Clear stored TURN password on save
                </label>
              )}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 2. 6 Quick Replies */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <MessageSquare className="h-4 w-4 text-primary" />
            Arrival Quick Replies (6 Slots)
          </CardTitle>
          <CardDescription className="text-xs">
            One-tap staff responses for active arrivals, with optional photo attachments.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {settingsData.arrival_quick_replies.map((item) => (
            <div
              key={item.slot}
              className="rounded-lg border border-border/70 p-3 space-y-2.5 bg-muted/20"
            >
              <div className="flex items-center justify-between gap-2">
                <Badge variant="outline" className="text-[10px]">
                  Slot {item.slot + 1}
                </Badge>
                <div className="flex items-center gap-1.5">
                  <label className="inline-flex cursor-pointer items-center gap-1 rounded border border-input bg-background px-2 py-1 text-[11px] font-medium hover:bg-accent">
                    <Upload className="h-3 w-3" />
                    <span>
                      {uploadingKey === `qr-${item.slot}`
                        ? "Uploading..."
                        : item.has_image
                          ? "Replace Photo"
                          : "Add Photo"}
                    </span>
                    <input
                      type="file"
                      accept="image/jpeg,image/png,image/webp"
                      className="hidden"
                      disabled={uploadingKey === `qr-${item.slot}`}
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        if (file) void handleQuickReplyImageUpload(item.slot, file);
                        e.target.value = "";
                      }}
                    />
                  </label>
                  {item.has_image && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={uploadingKey === `qr-${item.slot}`}
                      onClick={() => void handleQuickReplyImageDelete(item.slot)}
                      className="h-6 px-2 text-[11px] text-destructive"
                    >
                      <Trash2 className="h-3 w-3" />
                    </Button>
                  )}
                </div>
              </div>
              <div className="space-y-1">
                <Label className="text-[11px]">Button Label (max 20 chars)</Label>
                <Input
                  maxLength={20}
                  value={item.label}
                  onChange={(e) => {
                    const nextLabel = e.target.value;
                    setSettingsData((prev) => {
                      if (!prev) return prev;
                      return {
                        ...prev,
                        arrival_quick_replies: prev.arrival_quick_replies.map((qr) =>
                          qr.slot === item.slot ? { ...qr, label: nextLabel } : qr,
                        ),
                      };
                    });
                  }}
                />
              </div>
              <div className="space-y-1">
                <Label className="text-[11px]">Message Text</Label>
                <Textarea
                  rows={2}
                  value={item.message}
                  onChange={(e) => {
                    const nextMsg = e.target.value;
                    setSettingsData((prev) => {
                      if (!prev) return prev;
                      return {
                        ...prev,
                        arrival_quick_replies: prev.arrival_quick_replies.map((qr) =>
                          qr.slot === item.slot ? { ...qr, message: nextMsg } : qr,
                        ),
                      };
                    });
                  }}
                />
              </div>
            </div>
          ))}
        </CardContent>
      </Card>

      {/* 3. Mobile App & Voice Trigger Settings */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <Mic className="h-4 w-4 text-primary" />
            Mobile App & Voice Deterrence Trigger
          </CardTitle>
          <CardDescription className="text-xs">
            Android companion alert chime count, SMS trigger overrides, and offline voice deterrence phrase.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="chime-count" className="text-xs">
                New Booking Chime Count (1–10)
              </Label>
              <Input
                id="chime-count"
                type="number"
                min={1}
                max={10}
                value={settingsData.new_booking_chime_count}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    new_booking_chime_count: Number(e.target.value) || 2,
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="trigger-numbers" className="text-xs">
                Trigger SMS Numbers (optional CSV)
              </Label>
              <Input
                id="trigger-numbers"
                value={triggerNumbersText}
                placeholder="Defaults to active tenant SMS lines"
                onChange={(e) => setTriggerNumbersText(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="trigger-keywords" className="text-xs">
                Trigger SMS Keywords (CSV)
              </Label>
              <Input
                id="trigger-keywords"
                value={triggerKeywordsText}
                placeholder="arrived, here, outside, lobby"
                onChange={(e) => setTriggerKeywordsText(e.target.value)}
              />
            </div>
          </div>

          <div className="border-t border-border/60 pt-4 space-y-3">
            <div className="flex items-center gap-2.5">
              <Switch
                id="voice-trigger-enabled"
                checked={settingsData.voice_trigger_enabled}
                onCheckedChange={(checked) =>
                  setSettingsData({ ...settingsData, voice_trigger_enabled: checked })
                }
              />
              <Label htmlFor="voice-trigger-enabled" className="text-xs font-medium">
                Enable Offline Voice Deterrence Trigger (Android App)
              </Label>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              <div className="space-y-1.5">
                <Label htmlFor="vt-phrase" className="text-xs">
                  Trigger Phrase (3–100 chars)
                </Label>
                <Input
                  id="vt-phrase"
                  value={settingsData.voice_trigger_phrase}
                  onChange={(e) =>
                    setSettingsData({ ...settingsData, voice_trigger_phrase: e.target.value })
                  }
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="vt-msg1" className="text-xs">
                  Spoken Message 1
                </Label>
                <Input
                  id="vt-msg1"
                  value={settingsData.voice_trigger_message_1}
                  onChange={(e) =>
                    setSettingsData({
                      ...settingsData,
                      voice_trigger_message_1: e.target.value,
                    })
                  }
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="vt-msg2" className="text-xs">
                  Spoken Message 2
                </Label>
                <Input
                  id="vt-msg2"
                  value={settingsData.voice_trigger_message_2}
                  onChange={(e) =>
                    setSettingsData({
                      ...settingsData,
                      voice_trigger_message_2: e.target.value,
                    })
                  }
                />
              </div>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 4. Late-Client Appointment Monitor */}
      <Card data-testid="settings-appointment-workflow-card">
        <CardHeader className="pb-3">
          <div className="flex items-start justify-between gap-3">
            <div className="space-y-1">
              <CardTitle className="text-sm flex items-center gap-2">
                <CalendarClock className="h-4 w-4 text-amber-500" />
                Late-Client Appointment Monitor
              </CardTitle>
              <CardDescription className="text-xs">
                Automatically monitor late arrivals, send client follow-ups, evaluate late reschedules,
                and escalate conflicts to the Appointment Assistant.
              </CardDescription>
            </div>
            <div className="flex items-center gap-2 shrink-0 pt-0.5">
              <Switch
                id="appointment-workflow-enabled"
                data-testid="settings-appointment-workflow-enabled"
                checked={settingsData.appointment_workflow_enabled}
                onCheckedChange={(checked) =>
                  setSettingsData({ ...settingsData, appointment_workflow_enabled: checked })
                }
              />
              <Label htmlFor="appointment-workflow-enabled" className="text-xs font-medium">
                {settingsData.appointment_workflow_enabled ? "Active" : "Paused"}
              </Label>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <div className="space-y-1.5">
              <Label htmlFor="appointment-grace-minutes" className="text-xs">
                Grace Period (mins)
              </Label>
              <Input
                id="appointment-grace-minutes"
                data-testid="settings-appointment-grace-minutes"
                type="number"
                min={1}
                max={60}
                value={settingsData.appointment_grace_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_grace_minutes: Math.max(
                      1,
                      Math.min(60, Number(e.target.value) || 5),
                    ),
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="appointment-followup-interval" className="text-xs">
                Follow-up Interval (mins)
              </Label>
              <Input
                id="appointment-followup-interval"
                data-testid="settings-appointment-followup-interval"
                type="number"
                min={2}
                max={60}
                value={settingsData.appointment_followup_interval_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_followup_interval_minutes: Math.max(
                      2,
                      Math.min(60, Number(e.target.value) || 10),
                    ),
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="appointment-max-followups" className="text-xs">
                Max Follow-ups
              </Label>
              <Input
                id="appointment-max-followups"
                data-testid="settings-appointment-max-followups"
                type="number"
                min={1}
                max={5}
                value={settingsData.appointment_max_followups}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_max_followups: Math.max(
                      1,
                      Math.min(5, Number(e.target.value) || 2),
                    ),
                  })
                }
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="appointment-noshow-threshold" className="text-xs">
                No-Show Threshold (mins)
              </Label>
              <Input
                id="appointment-noshow-threshold"
                data-testid="settings-appointment-noshow-threshold"
                type="number"
                min={5}
                max={120}
                value={settingsData.appointment_no_show_threshold_minutes}
                onChange={(e) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_no_show_threshold_minutes: Math.max(
                      5,
                      Math.min(120, Number(e.target.value) || 25),
                    ),
                  })
                }
              />
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 pt-1">
            <div className="flex items-start justify-between gap-3 rounded-lg border border-border/70 bg-muted/20 p-3">
              <div className="space-y-0.5">
                <Label
                  htmlFor="appointment-ignore-buffer"
                  className="text-xs font-semibold leading-snug"
                >
                  Ignore Buffer on Late Reschedule
                </Label>
                <p className="text-[11px] text-muted-foreground leading-snug">
                  Allow late shift into post-booking buffer (in-call only) if no booking collides.
                </p>
              </div>
              <Switch
                id="appointment-ignore-buffer"
                data-testid="settings-appointment-ignore-buffer"
                checked={settingsData.appointment_ignore_buffer_on_late_reschedule}
                onCheckedChange={(checked) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_ignore_buffer_on_late_reschedule: checked,
                  })
                }
              />
            </div>

            <div className="flex items-start justify-between gap-3 rounded-lg border border-border/70 bg-muted/20 p-3">
              <div className="space-y-0.5">
                <Label
                  htmlFor="appointment-auto-reschedule"
                  className="text-xs font-semibold leading-snug"
                >
                  Auto-Reschedule Enabled
                </Label>
                <p className="text-[11px] text-muted-foreground leading-snug">
                  Automatically shift appointment when client ETA fits cleanly.
                </p>
              </div>
              <Switch
                id="appointment-auto-reschedule"
                data-testid="settings-appointment-auto-reschedule"
                checked={settingsData.appointment_auto_reschedule_enabled}
                onCheckedChange={(checked) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_auto_reschedule_enabled: checked,
                  })
                }
              />
            </div>

            <div className="flex items-start justify-between gap-3 rounded-lg border border-border/70 bg-muted/20 p-3">
              <div className="space-y-0.5">
                <Label
                  htmlFor="appointment-escalate-conflict"
                  className="text-xs font-semibold leading-snug"
                >
                  Escalate on Conflict
                </Label>
                <p className="text-[11px] text-muted-foreground leading-snug">
                  Alert the operator in Appointment Assistant when a reschedule collides.
                </p>
              </div>
              <Switch
                id="appointment-escalate-conflict"
                data-testid="settings-appointment-escalate-conflict"
                checked={settingsData.appointment_escalate_on_conflict}
                onCheckedChange={(checked) =>
                  setSettingsData({
                    ...settingsData,
                    appointment_escalate_on_conflict: checked,
                  })
                }
              />
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 5. Browser Alarm Controls */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <BellRing className="h-4 w-4 text-primary" />
            Browser Operational Alarm
          </CardTitle>
          <CardDescription className="text-xs">
            Control the live Web Audio siren and volume for arrival and booking alerts in this browser.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-4">
            <div className="flex items-center gap-2.5">
              <Switch
                id="browser-alarm-enabled"
                checked={localAlarm.enabled}
                onCheckedChange={handleAlarmToggle}
              />
              <Label htmlFor="browser-alarm-enabled" className="text-xs font-medium">
                Enable Browser Operational Siren
              </Label>
            </div>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="gap-1.5 text-xs"
                onClick={() => {
                  void playAirRaidSiren(localAlarm.volume, 3000).catch(() => {
                    toast.error("Browser blocked audio playback. Click anywhere and try again.");
                  });
                }}
              >
                <Volume2 className="h-3.5 w-3.5" />
                Test Siren
              </Button>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="gap-1.5 text-xs"
                onClick={() => stopIncomingAlarm()}
              >
                <VolumeX className="h-3.5 w-3.5" />
                Stop
              </Button>
            </div>
          </div>

          <div className="space-y-1.5 max-w-md">
            <div className="flex items-center justify-between text-xs">
              <Label htmlFor="browser-alarm-volume">Alarm Volume</Label>
              <span className="font-mono text-muted-foreground">{localAlarm.volume}%</span>
            </div>
            <input
              id="browser-alarm-volume"
              type="range"
              min={0}
              max={100}
              value={localAlarm.volume}
              onChange={(e) => handleAlarmVolume(Number(e.target.value))}
              className="w-full accent-primary"
            />
          </div>
        </CardContent>
      </Card>

      {/* 5. Centralized Blocked Contacts */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <ShieldAlert className="h-4 w-4 text-primary" />
            Blocked Contacts & SMS Opt-Outs
          </CardTitle>
          <CardDescription className="text-xs">
            Unified view of blocked SMS conversations and active STOP opt-outs. Unblocking preserves opt-out audit history.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {blockedContacts.length === 0 ? (
            <p className="text-xs text-muted-foreground py-4 text-center">
              No blocked contacts or active SMS opt-outs for this tenant.
            </p>
          ) : (
            <div className="divide-y divide-border/70 rounded-lg border border-border/70">
              {blockedContacts.map((contact) => (
                <div
                  key={contact.phone_e164}
                  className="flex flex-wrap items-center justify-between gap-3 p-3 text-xs"
                >
                  <div className="space-y-1">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="font-mono font-semibold">{contact.phone_e164}</span>
                      {contact.client_name && (
                        <span className="text-muted-foreground">({contact.client_name})</span>
                      )}
                      {contact.sources.includes("conversation_block") && (
                        <Badge variant="destructive" className="text-[10px]">
                          Conversation Blocked
                        </Badge>
                      )}
                      {contact.sources.includes("sms_opt_out") && (
                        <Badge variant="secondary" className="text-[10px]">
                          SMS Opt-Out{contact.last_keyword ? ` (${contact.last_keyword})` : ""}
                        </Badge>
                      )}
                    </div>
                    {contact.blocked_at && (
                      <p className="text-[11px] text-muted-foreground">
                        Updated {new Date(contact.blocked_at).toLocaleString()}
                      </p>
                    )}
                  </div>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={unblockingPhone === contact.phone_e164}
                    onClick={() => void handleUnblock(contact.phone_e164)}
                    className="h-7 gap-1.5 text-xs"
                  >
                    <Ban className="h-3.5 w-3.5" />
                    {unblockingPhone === contact.phone_e164 ? "Unblocking..." : "Unblock"}
                  </Button>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
