import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";
import {
  Activity,
  Ban,
  BellRing,
  CalendarClock,
  ChevronDown,
  ChevronUp,
  Clock,
  Eraser,
  Image as ImageIcon,
  Loader2,
  MapPin,
  MessageSquare,
  MessageSquareText,
  Mic,
  Plus,
  RefreshCw,
  Save,
  ShieldAlert,
  Siren,
  StickyNote,
  Trash2,
  Upload,
  Volume2,
  VolumeX,
  Wrench,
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

interface CustomQaRuleItem {
  id: string;
  trigger: string;
  reply: string;
  enabled: boolean;
}

interface DailyAgentNoteDto {
  note: string;
  expires_at: string | null;
  updated_at: string | null;
  is_active: boolean;
}

type DailyNoteExpirePreset = "end_of_today" | "24h" | "48h" | "7d" | "never";

interface AiPhotoAssetItem {
  id: number;
  filename: string;
  content_type: string;
  size_bytes: number;
  label: string;
  ok_to_share: boolean;
  provider_id: number | null;
  image_url: string;
  created_at: string;
  updated_at: string;
}

interface UserPresenceEvent {
  event?: string;
  type?: string;
  timestamp?: string;
  user_id?: number | null;
  username?: string | null;
  client_type?: string | null;
}

interface UserPresenceDto {
  online: boolean;
  active_connections: number;
  active_users?: Array<{
    user_id?: number | null;
    username?: string | null;
    connected_at?: string | null;
    client_type?: string | null;
  }>;
  recent_events?: UserPresenceEvent[];
  last_login_at?: string | null;
}

type BookingOperationsAutonomyLevel =
  | "observe"
  | "propose"
  | "auto_notify"
  | "auto_reschedule_with_consent";

interface BookingOperationsPolicyDto {
  tenant_id: number;
  provider_id: number | null;
  policy_version: number;
  source: string;
  autonomy_level: BookingOperationsAutonomyLevel;
  delay_intervention_threshold_minutes: number;
  delay_threshold_strict_gt: boolean;
  max_auto_pushback_minutes: number;
  max_affected_bookings: number;
  planning_horizon_scope: "local_day";
  require_explicit_client_consent: boolean;
  allow_no_show_auto_cancel: boolean;
  allow_shortened_service: boolean;
  allow_provider_reassignment: boolean;
  eta_cooldown_minutes: number;
  checkin_window_before_minutes: number;
  checkin_window_after_minutes: number;
  no_show_threshold_minutes: number;
  wait_initial_debounce_seconds: number;
  wait_followup_debounce_seconds: number;
  arrival_followup_minutes: number;
  service_end_warning_minutes: number;
  manual_takeover_minutes: number;
  scheduled_action_min_seconds: number;
  scheduled_action_max_days: number;
}

const AI_PHOTO_MAX_BYTES = 1_572_864;

function AuthenticatedPhotoPreview({ url, alt }: { url: string; alt: string }) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    let createdUrl: string | null = null;

    const load = async () => {
      try {
        const res = await authenticatedAdminFetch(url);
        if (!res.ok) {
          if (active) setFailed(true);
          return;
        }
        const blob = await res.blob();
        createdUrl = URL.createObjectURL(blob);
        if (active) {
          setObjectUrl(createdUrl);
        } else {
          URL.revokeObjectURL(createdUrl);
        }
      } catch {
        if (active) setFailed(true);
      }
    };

    void load();
    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [url]);

  if (failed) {
    return (
      <div className="flex h-32 w-full items-center justify-center rounded-md border border-border/60 bg-muted/40 text-[11px] text-muted-foreground">
        Preview unavailable
      </div>
    );
  }
  if (!objectUrl) {
    return <div className="h-32 w-full animate-pulse rounded-md bg-muted/50" />;
  }
  return (
    <img
      src={objectUrl}
      alt={alt}
      className="h-32 w-full rounded-md border border-border/60 object-cover bg-muted/20"
    />
  );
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
  user_assistant_ai_enabled?: boolean;
  notify_only_during_scheduled_hours?: boolean;
  audio_notify_before_shift_minutes?: number;
  mute_audio_during_active_booking?: boolean;
  min_booking_notice_minutes?: number;
  show_message_avatars?: boolean;
  custom_qa_rules?: CustomQaRuleItem[];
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

  // Daily Agent Note (P1-14)
  const [dailyNoteText, setDailyNoteText] = useState("");
  const [dailyNotePreset, setDailyNotePreset] = useState<DailyNoteExpirePreset>("end_of_today");
  const [dailyNoteMeta, setDailyNoteMeta] = useState<DailyAgentNoteDto | null>(null);
  const [dailyNoteSaving, setDailyNoteSaving] = useState(false);

  // Live User Presence & Manual User Alarm
  const [presence, setPresence] = useState<UserPresenceDto | null>(null);
  const [presenceLoading, setPresenceLoading] = useState(false);
  const [presenceExpanded, setPresenceExpanded] = useState(false);
  const [manualAlarmMessage, setManualAlarmMessage] = useState("");
  const [manualAlarmTone, setManualAlarmTone] = useState<"piezo" | "siren">("piezo");
  const [manualAlarmBusy, setManualAlarmBusy] = useState(false);

  // AI Photo Gallery (P1-3)
  const [aiPhotos, setAiPhotos] = useState<AiPhotoAssetItem[]>([]);
  const [aiPhotoUploadLabel, setAiPhotoUploadLabel] = useState("");
  const [aiPhotoUploadOkToShare, setAiPhotoUploadOkToShare] = useState(false);
  const [aiPhotoUploading, setAiPhotoUploading] = useState(false);
  const [aiPhotoLabelDrafts, setAiPhotoLabelDrafts] = useState<Record<number, string>>({});
  const [aiPhotoBusyId, setAiPhotoBusyId] = useState<number | null>(null);

  // Custom Q&A Rules
  const [qaRules, setQaRules] = useState<CustomQaRuleItem[]>([]);
  const [qaRulesSaving, setQaRulesSaving] = useState(false);

  // Bulk Operational Utilities
  const [bulkActionBusy, setBulkActionBusy] = useState<"drafts" | "review" | null>(null);

  // Versioned Booking Operations Policy (Phase 7)
  const [opsPolicy, setOpsPolicy] = useState<BookingOperationsPolicyDto | null>(null);
  const [opsPolicySaving, setOpsPolicySaving] = useState(false);
  const [opsPolicyError, setOpsPolicyError] = useState<string | null>(null);

  const loadPresence = useCallback(async () => {
    setPresenceLoading(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/user-presence");
      if (resp.ok) {
        const data = (await resp.json()) as UserPresenceDto;
        setPresence(data);
      }
    } catch {
      // Fail quietly on background presence refresh; explicit refresh shows toast
    } finally {
      setPresenceLoading(false);
    }
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    try {
      const [cfgResp, blockedResp, noteResp, photosResp, presenceResp, opsPolicyResp] = await Promise.all([
        authenticatedAdminFetch("/api/admin/operational-settings"),
        authenticatedAdminFetch("/api/admin/operational-settings/blocked-contacts"),
        authenticatedAdminFetch("/api/admin/operational-settings/daily-agent-note").catch(() => null),
        authenticatedAdminFetch("/api/admin/operational-settings/ai-photos").catch(() => null),
        authenticatedAdminFetch("/api/admin/operational-settings/user-presence").catch(() => null),
        authenticatedAdminFetch("/api/admin/booking-operations/policy").catch(() => null),
      ]);

      if (cfgResp.ok) {
        const cfg = (await cfgResp.json()) as OperationalSettingsDto;
        setSettingsData({
          ...cfg,
          user_assistant_ai_enabled: cfg.user_assistant_ai_enabled ?? true,
          notify_only_during_scheduled_hours: cfg.notify_only_during_scheduled_hours ?? true,
          audio_notify_before_shift_minutes: cfg.audio_notify_before_shift_minutes ?? 30,
          mute_audio_during_active_booking: cfg.mute_audio_during_active_booking ?? true,
          min_booking_notice_minutes: cfg.min_booking_notice_minutes ?? 30,
          show_message_avatars: cfg.show_message_avatars ?? true,
          custom_qa_rules: Array.isArray(cfg.custom_qa_rules) ? cfg.custom_qa_rules : [],
        });
        setQaRules(Array.isArray(cfg.custom_qa_rules) ? cfg.custom_qa_rules : []);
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
      if (noteResp && noteResp.ok) {
        const noteData = (await noteResp.json()) as DailyAgentNoteDto;
        setDailyNoteMeta(noteData);
        setDailyNoteText(noteData.note || "");
      }
      if (photosResp && photosResp.ok) {
        const photosJson = (await photosResp.json()) as { items?: AiPhotoAssetItem[] };
        const items = Array.isArray(photosJson.items) ? photosJson.items : [];
        setAiPhotos(items);
        const drafts: Record<number, string> = {};
        items.forEach((p) => {
          drafts[p.id] = p.label || "";
        });
        setAiPhotoLabelDrafts(drafts);
      }
      if (presenceResp && presenceResp.ok) {
        const presenceData = (await presenceResp.json()) as UserPresenceDto;
        setPresence(presenceData);
      }
      if (opsPolicyResp && opsPolicyResp.ok) {
        const policyData = (await opsPolicyResp.json()) as BookingOperationsPolicyDto;
        setOpsPolicy(policyData);
        setOpsPolicyError(null);
      } else if (opsPolicyResp && !opsPolicyResp.ok) {
        const errBody = await opsPolicyResp.json().catch(() => ({}));
        setOpsPolicyError(
          typeof errBody?.detail === "string"
            ? errBody.detail
            : `Failed to load booking operations policy (HTTP ${opsPolicyResp.status}).`,
        );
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
        user_assistant_ai_enabled: settingsData.user_assistant_ai_enabled ?? true,
        notify_only_during_scheduled_hours: settingsData.notify_only_during_scheduled_hours ?? true,
        audio_notify_before_shift_minutes: settingsData.audio_notify_before_shift_minutes ?? 30,
        mute_audio_during_active_booking: settingsData.mute_audio_during_active_booking ?? true,
        min_booking_notice_minutes: settingsData.min_booking_notice_minutes ?? 30,
        show_message_avatars: settingsData.show_message_avatars ?? true,
        custom_qa_rules: qaRules
          .filter((r) => r.trigger.trim().length > 0 && r.reply.trim().length > 0)
          .map((r) => ({
            id: r.id,
            trigger: r.trigger.trim(),
            reply: r.reply.trim(),
            enabled: Boolean(r.enabled),
          })),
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

  const handleSaveOpsPolicy = async () => {
    if (!opsPolicy) return;
    setOpsPolicySaving(true);
    setOpsPolicyError(null);
    try {
      // Exclude tenant_id, policy_version, and source (OperationsPolicyUpdateRequest has extra="forbid").
      const payload = {
        ...(opsPolicy.provider_id !== null ? { provider_id: opsPolicy.provider_id } : {}),
        autonomy_level: opsPolicy.autonomy_level,
        delay_intervention_threshold_minutes: opsPolicy.delay_intervention_threshold_minutes,
        delay_threshold_strict_gt: opsPolicy.delay_threshold_strict_gt,
        max_auto_pushback_minutes: opsPolicy.max_auto_pushback_minutes,
        max_affected_bookings: opsPolicy.max_affected_bookings,
        planning_horizon_scope: opsPolicy.planning_horizon_scope,
        require_explicit_client_consent: opsPolicy.require_explicit_client_consent,
        allow_no_show_auto_cancel: opsPolicy.allow_no_show_auto_cancel,
        allow_shortened_service: opsPolicy.allow_shortened_service,
        allow_provider_reassignment: opsPolicy.allow_provider_reassignment,
        eta_cooldown_minutes: opsPolicy.eta_cooldown_minutes,
        checkin_window_before_minutes: opsPolicy.checkin_window_before_minutes,
        checkin_window_after_minutes: opsPolicy.checkin_window_after_minutes,
        no_show_threshold_minutes: opsPolicy.no_show_threshold_minutes,
        wait_initial_debounce_seconds: opsPolicy.wait_initial_debounce_seconds,
        wait_followup_debounce_seconds: opsPolicy.wait_followup_debounce_seconds,
        arrival_followup_minutes: opsPolicy.arrival_followup_minutes,
        service_end_warning_minutes: opsPolicy.service_end_warning_minutes,
        manual_takeover_minutes: opsPolicy.manual_takeover_minutes,
        scheduled_action_min_seconds: opsPolicy.scheduled_action_min_seconds,
        scheduled_action_max_days: opsPolicy.scheduled_action_max_days,
      };

      const resp = await authenticatedAdminFetch("/api/admin/booking-operations/policy", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        const msg =
          typeof errBody?.detail === "string"
            ? errBody.detail
            : `Failed to save booking operations policy (HTTP ${resp.status}).`;
        setOpsPolicyError(msg);
        toast.error(msg);
        return;
      }

      const updated = (await resp.json()) as BookingOperationsPolicyDto;
      setOpsPolicy(updated);
      toast.success(`Booking operations policy saved (v${updated.policy_version}).`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Failed to save booking operations policy.";
      setOpsPolicyError(msg);
      toast.error(msg);
    } finally {
      setOpsPolicySaving(false);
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

  // Daily Agent Note (P1-14) handlers
  const handleSaveDailyNote = async () => {
    setDailyNoteSaving(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/daily-agent-note", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          note: dailyNoteText.trim(),
          expire_preset: dailyNotePreset,
          clear: false,
        }),
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to save daily agent note.");
        return;
      }
      const updated = (await resp.json()) as DailyAgentNoteDto;
      setDailyNoteMeta(updated);
      setDailyNoteText(updated.note || "");
      toast.success("Today's temporary agent note saved.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save daily agent note.");
    } finally {
      setDailyNoteSaving(false);
    }
  };

  const handleClearDailyNote = async () => {
    setDailyNoteSaving(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/daily-agent-note", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ clear: true }),
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to clear daily agent note.");
        return;
      }
      const updated = (await resp.json()) as DailyAgentNoteDto;
      setDailyNoteMeta(updated);
      setDailyNoteText("");
      toast.success("Daily agent note cleared.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to clear daily agent note.");
    } finally {
      setDailyNoteSaving(false);
    }
  };

  // Manual User Alarm handlers
  const handleTriggerManualAlarm = async () => {
    setManualAlarmBusy(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/user-alarm/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: manualAlarmMessage.trim() || undefined,
          tone: manualAlarmTone,
        }),
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to trigger user phone alarm.");
        return;
      }
      toast.success("Remote user alarm triggered.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to trigger user phone alarm.");
    } finally {
      setManualAlarmBusy(false);
    }
  };

  const handleSilenceManualAlarm = async () => {
    setManualAlarmBusy(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/user-alarm/silence", {
        method: "POST",
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to silence user alarm.");
        return;
      }
      stopIncomingAlarm();
      toast.success("Remote user alarm silenced.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to silence user alarm.");
    } finally {
      setManualAlarmBusy(false);
    }
  };

  // AI Photo Gallery (P1-3) handlers
  const handleAiPhotoUpload = async (file: File) => {
    if (file.size > AI_PHOTO_MAX_BYTES) {
      toast.error("Photo must be 1.5 MB or smaller (JPG, PNG, or WebP).");
      return;
    }
    setAiPhotoUploading(true);
    try {
      const formData = new FormData();
      formData.append("file", file);
      if (aiPhotoUploadLabel.trim()) {
        formData.append("label", aiPhotoUploadLabel.trim().slice(0, 120));
      }
      formData.append("ok_to_share", aiPhotoUploadOkToShare ? "true" : "false");
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings/ai-photos", {
        method: "POST",
        body: formData,
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to upload AI photo.");
        return;
      }
      const created = (await resp.json()) as AiPhotoAssetItem;
      setAiPhotos((prev) => [created, ...prev]);
      setAiPhotoLabelDrafts((prev) => ({ ...prev, [created.id]: created.label || "" }));
      setAiPhotoUploadLabel("");
      setAiPhotoUploadOkToShare(false);
      toast.success("AI photo uploaded to gallery.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to upload AI photo.");
    } finally {
      setAiPhotoUploading(false);
    }
  };

  const handleAiPhotoPatch = async (
    photoId: number,
    patch: { label?: string; ok_to_share?: boolean },
  ) => {
    setAiPhotoBusyId(photoId);
    try {
      const resp = await authenticatedAdminFetch(
        `/api/admin/operational-settings/ai-photos/${photoId}`,
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(patch),
        },
      );
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to update AI photo.");
        return;
      }
      const updated = (await resp.json()) as AiPhotoAssetItem;
      setAiPhotos((prev) => prev.map((p) => (p.id === photoId ? updated : p)));
      setAiPhotoLabelDrafts((prev) => ({ ...prev, [photoId]: updated.label || "" }));
      toast.success(
        patch.ok_to_share !== undefined
          ? updated.ok_to_share
            ? "Photo marked OK to share via MMS."
            : "Photo restricted to library only."
          : "Photo label saved.",
      );
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update AI photo.");
    } finally {
      setAiPhotoBusyId(null);
    }
  };

  const handleAiPhotoDelete = async (photoId: number) => {
    setAiPhotoBusyId(photoId);
    try {
      const resp = await authenticatedAdminFetch(
        `/api/admin/operational-settings/ai-photos/${photoId}`,
        { method: "DELETE" },
      );
      if (!resp.ok) {
        toast.error("Failed to delete AI photo.");
        return;
      }
      setAiPhotos((prev) => prev.filter((p) => p.id !== photoId));
      toast.success("AI photo deleted.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to delete AI photo.");
    } finally {
      setAiPhotoBusyId(null);
    }
  };

  // Custom Q&A Rules handlers
  const handleAddQaRule = () => {
    if (qaRules.length >= 50) {
      toast.error("Maximum of 50 custom Q&A rules reached.");
      return;
    }
    const newId =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `qa-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
    setQaRules((prev) => [...prev, { id: newId, trigger: "", reply: "", enabled: true }]);
  };

  const handleSaveQaRules = async () => {
    const cleaned = qaRules
      .filter((r) => r.trigger.trim().length > 0 && r.reply.trim().length > 0)
      .map((r) => ({
        id: r.id,
        trigger: r.trigger.trim().slice(0, 200),
        reply: r.reply.trim().slice(0, 1000),
        enabled: Boolean(r.enabled),
      }));
    setQaRulesSaving(true);
    try {
      const resp = await authenticatedAdminFetch("/api/admin/operational-settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ custom_qa_rules: cleaned }),
      });
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to save custom Q&A rules.");
        return;
      }
      const updated = (await resp.json()) as OperationalSettingsDto;
      setSettingsData((prev) => (prev ? { ...prev, ...updated } : updated));
      setQaRules(Array.isArray(updated.custom_qa_rules) ? updated.custom_qa_rules : cleaned);
      toast.success(`Saved ${cleaned.length} custom Q&A rule${cleaned.length === 1 ? "" : "s"}.`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save custom Q&A rules.");
    } finally {
      setQaRulesSaving(false);
    }
  };

  // Bulk Operational Utilities handlers
  const handleClearPendingDrafts = async () => {
    setBulkActionBusy("drafts");
    try {
      const resp = await authenticatedAdminFetch(
        "/api/admin/sms/conversations/clear-pending-drafts",
        { method: "POST" },
      );
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to clear pending drafts.");
        return;
      }
      const data = (await resp.json()) as { cleared_drafts?: number };
      const count = Number(data.cleared_drafts ?? 0);
      toast.success(`Cleared ${count} pending draft${count === 1 ? "" : "s"}.`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to clear pending drafts.");
    } finally {
      setBulkActionBusy(null);
    }
  };

  const handleClearReviewTags = async () => {
    setBulkActionBusy("review");
    try {
      const resp = await authenticatedAdminFetch(
        "/api/admin/sms/conversations/clear-review-tags",
        { method: "POST" },
      );
      if (!resp.ok) {
        const errBody = await resp.json().catch(() => ({}));
        toast.error(errBody?.detail || "Failed to clear review tags.");
        return;
      }
      const data = (await resp.json()) as { cleared_conversations?: number };
      const count = Number(data.cleared_conversations ?? 0);
      toast.success(`Cleared review tag on ${count} conversation${count === 1 ? "" : "s"}.`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to clear review tags.");
    } finally {
      setBulkActionBusy(null);
    }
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

      {/* 0. Today's Temporary Agent Note (P1-14) */}
      <Card data-testid="settings-daily-agent-note-card">
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm flex items-center gap-2">
                <StickyNote className="h-4 w-4 text-amber-500" />
                Today&apos;s Temporary Agent Note
              </CardTitle>
              <CardDescription className="text-xs">
                Injects a temporary operational instruction directly into live SMS AI replies until it expires or is cleared.
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Badge
                variant={dailyNoteMeta?.is_active ? "default" : "secondary"}
                className="text-[10px]"
              >
                {dailyNoteMeta?.is_active ? "Active" : "Inactive"}
              </Badge>
              {dailyNoteMeta?.is_active && dailyNoteMeta.expires_at && (
                <span className="text-[11px] text-muted-foreground font-mono">
                  Expires {new Date(dailyNoteMeta.expires_at).toLocaleString()}
                </span>
              )}
              {dailyNoteMeta?.is_active && !dailyNoteMeta.expires_at && (
                <span className="text-[11px] text-muted-foreground">No expiry</span>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <Label htmlFor="daily-agent-note" className="text-xs">
                Temporary Note (max 2,000 chars)
              </Label>
              <span className="text-[11px] font-mono text-muted-foreground">
                {dailyNoteText.length}/2000
              </span>
            </div>
            <Textarea
              id="daily-agent-note"
              rows={3}
              maxLength={2000}
              value={dailyNoteText}
              placeholder="e.g. Running 15 minutes behind today; side gate is locked so please ask clients to use the main lobby entrance."
              onChange={(e) => setDailyNoteText(e.target.value)}
            />
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2">
              <Label htmlFor="daily-note-preset" className="text-xs whitespace-nowrap">
                Auto-expire
              </Label>
              <select
                id="daily-note-preset"
                value={dailyNotePreset}
                onChange={(e) => setDailyNotePreset(e.target.value as DailyNoteExpirePreset)}
                className="h-8 rounded-md border border-input bg-background px-2.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
              >
                <option value="end_of_today">End of today</option>
                <option value="24h">In 24 hours</option>
                <option value="48h">In 48 hours</option>
                <option value="7d">In 7 days</option>
                <option value="never">Never</option>
              </select>
            </div>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={dailyNoteSaving || (!dailyNoteText.trim() && !dailyNoteMeta?.is_active)}
                onClick={() => void handleClearDailyNote()}
                className="h-8 gap-1.5 text-xs"
              >
                <Eraser className="h-3.5 w-3.5" />
                Clear
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={dailyNoteSaving || !dailyNoteText.trim()}
                onClick={() => void handleSaveDailyNote()}
                className="h-8 gap-1.5 text-xs"
              >
                {dailyNoteSaving ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Save className="h-3.5 w-3.5" />
                )}
                Save Note
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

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
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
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
            <div className="space-y-1.5">
              <Label htmlFor="min-booking-notice" className="text-xs flex items-center gap-1">
                <Clock className="h-3 w-3 text-muted-foreground" />
                Min Booking Advance Notice (mins)
              </Label>
              <Input
                id="min-booking-notice"
                data-testid="settings-min-booking-notice"
                type="number"
                min={0}
                max={1440}
                value={settingsData.min_booking_notice_minutes ?? 30}
                onChange={(e) => {
                  const parsed = Number.parseInt(e.target.value, 10);
                  setSettingsData({
                    ...settingsData,
                    min_booking_notice_minutes: Number.isFinite(parsed)
                      ? Math.max(0, Math.min(1440, parsed))
                      : 0,
                  });
                }}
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
                New Booking Chime Count (0–10, 0 = silent)
              </Label>
              <Input
                id="chime-count"
                type="number"
                min={0}
                max={10}
                value={settingsData.new_booking_chime_count}
                onChange={(e) => {
                  const parsed = Number.parseInt(e.target.value, 10);
                  setSettingsData({
                    ...settingsData,
                    new_booking_chime_count: Number.isFinite(parsed)
                      ? Math.max(0, Math.min(10, parsed))
                      : 0,
                  });
                }}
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

          {/* User Audio Notification Quiet Rules */}
          <div className="border-t border-border/60 pt-4 space-y-3">
            <p className="text-xs font-semibold text-foreground">
              User Audio Notification Quiet Rules
            </p>
            <p className="text-[11px] text-muted-foreground">
              Suppresses non-critical alert audio outside scheduled shifts or during active bookings. Booking-end warnings and manual admin alarms always bypass quiet rules.
            </p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4 items-end">
              <label className="flex items-center gap-2.5 text-xs cursor-pointer rounded-lg border border-border/70 bg-muted/20 p-3">
                <input
                  id="notify-only-scheduled-hours"
                  type="checkbox"
                  checked={settingsData.notify_only_during_scheduled_hours ?? true}
                  onChange={(e) =>
                    setSettingsData({
                      ...settingsData,
                      notify_only_during_scheduled_hours: e.target.checked,
                    })
                  }
                />
                <span>Only play alert audio during scheduled shift hours</span>
              </label>
              <div className="space-y-1.5">
                <Label htmlFor="audio-notify-before-shift" className="text-xs">
                  Pre-Shift Lead Window (0–240 mins)
                </Label>
                <Input
                  id="audio-notify-before-shift"
                  type="number"
                  min={0}
                  max={240}
                  disabled={!(settingsData.notify_only_during_scheduled_hours ?? true)}
                  value={settingsData.audio_notify_before_shift_minutes ?? 30}
                  onChange={(e) => {
                    const parsed = Number.parseInt(e.target.value, 10);
                    setSettingsData({
                      ...settingsData,
                      audio_notify_before_shift_minutes: Number.isFinite(parsed)
                        ? Math.max(0, Math.min(240, parsed))
                        : 0,
                    });
                  }}
                />
              </div>
              <label className="flex items-center gap-2.5 text-xs cursor-pointer rounded-lg border border-border/70 bg-muted/20 p-3">
                <input
                  id="mute-audio-during-booking"
                  type="checkbox"
                  checked={settingsData.mute_audio_during_active_booking ?? true}
                  onChange={(e) =>
                    setSettingsData({
                      ...settingsData,
                      mute_audio_during_active_booking: e.target.checked,
                    })
                  }
                />
                <span>Mute non-critical audio during an active booking</span>
              </label>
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

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 pt-1">
            <div className="flex items-start justify-between gap-3 rounded-lg border border-border/70 bg-muted/20 p-3">
              <div className="space-y-0.5">
                <Label
                  htmlFor="user-assistant-ai-enabled"
                  className="text-xs font-semibold leading-snug"
                >
                  User Assistant AI Replies
                </Label>
                <p className="text-[11px] text-muted-foreground leading-snug">
                  Enable AI replies in the Appointment Assistant operator chat thread.
                </p>
              </div>
              <Switch
                id="user-assistant-ai-enabled"
                data-testid="settings-user-assistant-ai-enabled"
                checked={settingsData.user_assistant_ai_enabled ?? true}
                onCheckedChange={(checked) =>
                  setSettingsData({
                    ...settingsData,
                    user_assistant_ai_enabled: checked,
                  })
                }
              />
            </div>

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

      {/* 5b. Live User Online Light, Session Activity Log & Remote Manual User Alarm */}
      <Card data-testid="settings-user-presence-alarm-card">
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm flex items-center gap-2">
                <Activity className="h-4 w-4 text-emerald-500" />
                Live User Presence & Remote Manual Alarm
              </CardTitle>
              <CardDescription className="text-xs">
                Monitor active companion/browser SSE connections, review recent session activity, and trigger or silence an urgent attention alarm.
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Badge
                variant={presence?.online ? "default" : "secondary"}
                className={`gap-1.5 text-[11px] ${
                  presence?.online
                    ? "bg-emerald-600 hover:bg-emerald-600 text-white"
                    : ""
                }`}
              >
                <span
                  className={`h-2 w-2 rounded-full ${
                    presence?.online ? "bg-white animate-pulse" : "bg-muted-foreground/60"
                  }`}
                />
                {presence?.online ? "Online" : "Offline"}
              </Badge>
              <Badge variant="outline" className="text-[11px] font-mono">
                {presence?.active_connections ?? 0} active
              </Badge>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={presenceLoading}
                onClick={() => void loadPresence()}
                className="h-7 px-2 text-xs gap-1"
              >
                <RefreshCw className={`h-3 w-3 ${presenceLoading ? "animate-spin" : ""}`} />
                Refresh
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
            <span>
              Last login:{" "}
              <span className="font-mono text-foreground">
                {presence?.last_login_at
                  ? new Date(presence.last_login_at).toLocaleString()
                  : presence?.recent_events?.find((ev) => (ev.event || ev.type) === "login")
                        ?.timestamp
                    ? new Date(
                        String(
                          presence.recent_events.find((ev) => (ev.event || ev.type) === "login")
                            ?.timestamp,
                        ),
                      ).toLocaleString()
                    : "No recent login recorded"}
              </span>
            </span>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => setPresenceExpanded((prev) => !prev)}
              className="h-7 gap-1 text-xs"
            >
              {presenceExpanded ? (
                <>
                  <ChevronUp className="h-3.5 w-3.5" />
                  Hide Session Activity ({presence?.recent_events?.length ?? 0})
                </>
              ) : (
                <>
                  <ChevronDown className="h-3.5 w-3.5" />
                  Recent Session Activity ({presence?.recent_events?.length ?? 0})
                </>
              )}
            </Button>
          </div>

          {presenceExpanded && (
            <div className="rounded-lg border border-border/70 bg-muted/20 p-2.5 max-h-48 overflow-y-auto space-y-1.5">
              {!presence?.recent_events || presence.recent_events.length === 0 ? (
                <p className="text-xs text-muted-foreground text-center py-2">
                  No recent session activity events.
                </p>
              ) : (
                presence.recent_events.map((ev, idx) => (
                  <div
                    key={`${ev.timestamp || idx}-${idx}`}
                    className="flex flex-wrap items-center justify-between gap-2 text-[11px] border-b border-border/40 last:border-b-0 pb-1 last:pb-0"
                  >
                    <div className="flex items-center gap-2">
                      <Badge variant="outline" className="text-[10px] uppercase font-mono">
                        {ev.event || ev.type || "event"}
                      </Badge>
                      <span className="font-medium text-foreground">
                        {ev.username || (ev.user_id ? `User #${ev.user_id}` : "Session")}
                      </span>
                      {ev.client_type && (
                        <span className="text-muted-foreground">({ev.client_type})</span>
                      )}
                    </div>
                    <span className="font-mono text-muted-foreground">
                      {ev.timestamp ? new Date(ev.timestamp).toLocaleString() : ""}
                    </span>
                  </div>
                ))
              )}
            </div>
          )}

          {/* Remote Manual User Alarm */}
          <div className="border-t border-border/60 pt-4 space-y-3">
            <p className="text-xs font-semibold text-foreground flex items-center gap-1.5">
              <Siren className="h-3.5 w-3.5 text-destructive" />
              Remote Manual User Alarm (Bypasses Quiet Rules)
            </p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <div className="md:col-span-2 space-y-1">
                <Label htmlFor="manual-alarm-msg" className="text-xs">
                  Optional Custom Alert Message (max 240 chars)
                </Label>
                <Input
                  id="manual-alarm-msg"
                  maxLength={240}
                  value={manualAlarmMessage}
                  placeholder="e.g. Urgent client arrival — please check in immediately."
                  onChange={(e) => setManualAlarmMessage(e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="manual-alarm-tone" className="text-xs">
                  Alert Tone
                </Label>
                <select
                  id="manual-alarm-tone"
                  value={manualAlarmTone}
                  onChange={(e) => setManualAlarmTone(e.target.value as "piezo" | "siren")}
                  className="h-9 w-full rounded-md border border-input bg-background px-2.5 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-ring"
                >
                  <option value="piezo">Piercing Piezo Squeal</option>
                  <option value="siren">Continuous Air-Raid Siren</option>
                </select>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={manualAlarmBusy}
                onClick={() => void handleTriggerManualAlarm()}
                className="gap-1.5 text-xs"
              >
                {manualAlarmBusy ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Siren className="h-3.5 w-3.5" />
                )}
                Trigger Phone Alarm
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={manualAlarmBusy}
                onClick={() => void handleSilenceManualAlarm()}
                className="gap-1.5 text-xs"
              >
                <VolumeX className="h-3.5 w-3.5" />
                Silence Alarm
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* 6. AI Photos (for MMS) Gallery (P1-3) */}
      <Card data-testid="settings-ai-photos-card">
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <ImageIcon className="h-4 w-4 text-primary" />
            AI Photos (for MMS) Gallery
          </CardTitle>
          <CardDescription className="text-xs">
            Upload JPG, PNG, or WebP photos (up to 1.5 MB). Only photos explicitly marked &ldquo;OK to share&rdquo; can be sent by the live SMS AI via MMS.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-end gap-3 rounded-lg border border-border/70 bg-muted/20 p-3">
            <div className="flex-1 min-w-[200px] space-y-1">
              <Label htmlFor="ai-photo-upload-label" className="text-xs">
                Optional Label (max 120 chars)
              </Label>
              <Input
                id="ai-photo-upload-label"
                maxLength={120}
                value={aiPhotoUploadLabel}
                placeholder="e.g. Studio waiting room entrance"
                onChange={(e) => setAiPhotoUploadLabel(e.target.value)}
              />
            </div>
            <label className="flex items-center gap-2 text-xs pb-2 cursor-pointer">
              <input
                type="checkbox"
                checked={aiPhotoUploadOkToShare}
                onChange={(e) => setAiPhotoUploadOkToShare(e.target.checked)}
              />
              <span>OK to share via AI MMS</span>
            </label>
            <label className="inline-flex cursor-pointer items-center gap-1.5 rounded-md border border-input bg-background px-3 py-2 text-xs font-medium hover:bg-accent">
              {aiPhotoUploading ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              <span>{aiPhotoUploading ? "Uploading..." : "Upload Photo (≤1.5 MB)"}</span>
              <input
                type="file"
                accept="image/jpeg,image/png,image/webp"
                className="hidden"
                disabled={aiPhotoUploading}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  if (file) void handleAiPhotoUpload(file);
                  e.target.value = "";
                }}
              />
            </label>
          </div>

          {aiPhotos.length === 0 ? (
            <p className="text-xs text-muted-foreground py-4 text-center">
              No AI photos uploaded yet. Upload a photo above to build your tenant MMS gallery.
            </p>
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
              {aiPhotos.map((photo) => {
                const draftLabel = aiPhotoLabelDrafts[photo.id] ?? photo.label ?? "";
                const busy = aiPhotoBusyId === photo.id;
                return (
                  <div
                    key={photo.id}
                    className="rounded-lg border border-border/70 bg-card p-3 space-y-2.5 flex flex-col justify-between"
                  >
                    <div className="space-y-2">
                      <AuthenticatedPhotoPreview
                        url={`/api/admin/operational-settings/ai-photos/${photo.id}/image`}
                        alt={photo.label || photo.filename}
                      />
                      <div className="flex items-center justify-between gap-2">
                        <Badge
                          variant={photo.ok_to_share ? "default" : "secondary"}
                          className={`text-[10px] ${
                            photo.ok_to_share
                              ? "bg-emerald-600 hover:bg-emerald-600 text-white"
                              : ""
                          }`}
                        >
                          {photo.ok_to_share ? "OK to share" : "Library only"}
                        </Badge>
                        <span className="text-[10px] font-mono text-muted-foreground">
                          {(photo.size_bytes / 1024).toFixed(0)} KB
                        </span>
                      </div>
                      <div className="flex items-center gap-1.5">
                        <Input
                          maxLength={120}
                          value={draftLabel}
                          placeholder="Photo label..."
                          className="h-8 text-xs"
                          onChange={(e) =>
                            setAiPhotoLabelDrafts((prev) => ({
                              ...prev,
                              [photo.id]: e.target.value,
                            }))
                          }
                        />
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busy || draftLabel === (photo.label || "")}
                          onClick={() =>
                            void handleAiPhotoPatch(photo.id, {
                              label: draftLabel.trim().slice(0, 120),
                            })
                          }
                          className="h-8 px-2.5 text-xs shrink-0"
                        >
                          Save
                        </Button>
                      </div>
                    </div>
                    <div className="flex items-center justify-between gap-2 pt-2 border-t border-border/60">
                      <div className="flex items-center gap-2">
                        <Switch
                          id={`ai-photo-share-${photo.id}`}
                          disabled={busy}
                          checked={photo.ok_to_share}
                          onCheckedChange={(checked) =>
                            void handleAiPhotoPatch(photo.id, { ok_to_share: checked })
                          }
                        />
                        <Label htmlFor={`ai-photo-share-${photo.id}`} className="text-[11px]">
                          {photo.ok_to_share ? "OK to share" : "Library only"}
                        </Label>
                      </div>
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        disabled={busy}
                        onClick={() => void handleAiPhotoDelete(photo.id)}
                        className="h-7 px-2 text-xs text-destructive hover:text-destructive"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </CardContent>
      </Card>

      {/* 7. Custom Q&A Rules Engine */}
      <Card data-testid="settings-custom-qa-rules-card">
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm flex items-center gap-2">
                <MessageSquareText className="h-4 w-4 text-primary" />
                Custom Q&amp;A Rules Engine
              </CardTitle>
              <CardDescription className="text-xs">
                Deterministic keyword triggers that send an exact reply before invoking the LLM (case-insensitive substring match, up to 50 rules).
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handleAddQaRule}
                className="h-8 gap-1 text-xs"
              >
                <Plus className="h-3.5 w-3.5" />
                Add Rule
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={qaRulesSaving}
                onClick={() => void handleSaveQaRules()}
                className="h-8 gap-1.5 text-xs"
              >
                {qaRulesSaving ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Save className="h-3.5 w-3.5" />
                )}
                Save Rules
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {qaRules.length === 0 ? (
            <p className="text-xs text-muted-foreground py-4 text-center">
              No custom Q&amp;A rules configured. Click &ldquo;Add Rule&rdquo; to create a deterministic trigger-reply pair.
            </p>
          ) : (
            <div className="space-y-3">
              {qaRules.map((rule, index) => (
                <div
                  key={rule.id}
                  className="rounded-lg border border-border/70 bg-muted/20 p-3 space-y-2.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2">
                      <Badge variant="outline" className="text-[10px] font-mono">
                        Rule #{index + 1}
                      </Badge>
                      <div className="flex items-center gap-1.5">
                        <Switch
                          id={`qa-rule-enabled-${rule.id}`}
                          checked={rule.enabled}
                          onCheckedChange={(checked) =>
                            setQaRules((prev) =>
                              prev.map((item) =>
                                item.id === rule.id ? { ...item, enabled: checked } : item,
                              ),
                            )
                          }
                        />
                        <Label htmlFor={`qa-rule-enabled-${rule.id}`} className="text-[11px]">
                          {rule.enabled ? "Enabled" : "Disabled"}
                        </Label>
                      </div>
                    </div>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      onClick={() =>
                        setQaRules((prev) => prev.filter((item) => item.id !== rule.id))
                      }
                      className="h-7 px-2 text-xs text-destructive"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                  <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
                    <div className="space-y-1">
                      <Label className="text-[11px]">Trigger Phrase (max 200 chars)</Label>
                      <Input
                        maxLength={200}
                        value={rule.trigger}
                        placeholder="e.g. parking code"
                        onChange={(e) => {
                          const val = e.target.value;
                          setQaRules((prev) =>
                            prev.map((item) =>
                              item.id === rule.id ? { ...item, trigger: val } : item,
                            ),
                          );
                        }}
                      />
                    </div>
                    <div className="md:col-span-2 space-y-1">
                      <Label className="text-[11px]">Exact Reply (max 1,000 chars)</Label>
                      <Textarea
                        rows={2}
                        maxLength={1000}
                        value={rule.reply}
                        placeholder="e.g. Free visitor parking is behind the building off Oak St."
                        onChange={(e) => {
                          const val = e.target.value;
                          setQaRules((prev) =>
                            prev.map((item) =>
                              item.id === rule.id ? { ...item, reply: val } : item,
                            ),
                          );
                        }}
                      />
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* 8. Operational Utilities */}
      <Card data-testid="settings-operational-utilities-card">
        <CardHeader className="pb-3">
          <CardTitle className="text-sm flex items-center gap-2">
            <Wrench className="h-4 w-4 text-primary" />
            Operational Utilities
          </CardTitle>
          <CardDescription className="text-xs">
            Inbox display preferences and bulk cleanup utilities for pending AI drafts and review tags.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center justify-between gap-4 rounded-lg border border-border/70 bg-muted/20 p-3">
            <div className="space-y-0.5">
              <Label htmlFor="show-message-avatars" className="text-xs font-semibold">
                Show Message Avatars in SMS Inbox
              </Label>
              <p className="text-[11px] text-muted-foreground">
                Toggle circular initials/sender avatars in the SMS conversation list and message timeline.
              </p>
            </div>
            <Switch
              id="show-message-avatars"
              data-testid="settings-show-message-avatars"
              checked={settingsData.show_message_avatars ?? true}
              onCheckedChange={(checked) =>
                setSettingsData({ ...settingsData, show_message_avatars: checked })
              }
            />
          </div>

          <div className="flex flex-wrap items-center gap-3 pt-1">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={bulkActionBusy !== null}
              onClick={() => void handleClearPendingDrafts()}
              className="gap-1.5 text-xs"
            >
              {bulkActionBusy === "drafts" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Eraser className="h-3.5 w-3.5" />
              )}
              Clear All Pending Drafts
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={bulkActionBusy !== null}
              onClick={() => void handleClearReviewTags()}
              className="gap-1.5 text-xs"
            >
              {bulkActionBusy === "review" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Eraser className="h-3.5 w-3.5" />
              )}
              Clear Review Tags
            </Button>
          </div>
        </CardContent>
      </Card>

      {/* 9. Centralized Blocked Contacts */}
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
      {/* 10. Versioned Booking Operations Policy (Phase 7) */}
      <Card data-testid="settings-booking-operations-policy-card">
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm flex items-center gap-2">
                <CalendarClock className="h-4 w-4 text-primary" />
                Booking Operations Policy
                {opsPolicy && (
                  <Badge variant="secondary" className="text-[10px] font-mono">
                    v{opsPolicy.policy_version} · {opsPolicy.source}
                  </Badge>
                )}
              </CardTitle>
              <CardDescription className="text-xs">
                Versioned autonomy, disruption thresholds, negotiation bounds, and scheduled-action guardrails.
              </CardDescription>
            </div>
            <Button
              type="button"
              size="sm"
              data-testid="save-booking-operations-policy-btn"
              disabled={opsPolicySaving || !opsPolicy}
              onClick={() => void handleSaveOpsPolicy()}
              className="gap-1.5"
            >
              {opsPolicySaving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
              <span>{opsPolicySaving ? "Saving..." : "Save Policy"}</span>
            </Button>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          {opsPolicyError && (
            <div
              role="alert"
              className="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
            >
              {opsPolicyError}
            </div>
          )}
          {!opsPolicy ? (
            <p className="text-xs text-muted-foreground py-3">
              {opsPolicyError ? "Policy unavailable." : "Loading booking operations policy..."}
            </p>
          ) : (
            <div className="space-y-4">
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
                <div className="space-y-1.5">
                  <Label htmlFor="ops-autonomy-level" className="text-xs">
                    Autonomy Level
                  </Label>
                  <select
                    id="ops-autonomy-level"
                    value={opsPolicy.autonomy_level}
                    onChange={(e) =>
                      setOpsPolicy({
                        ...opsPolicy,
                        autonomy_level: e.target.value as BookingOperationsAutonomyLevel,
                      })
                    }
                    className="h-9 w-full rounded-md border border-input bg-background px-2.5 text-xs"
                  >
                    <option value="observe">observe</option>
                    <option value="propose">propose</option>
                    <option value="auto_notify">auto_notify</option>
                    <option value="auto_reschedule_with_consent">auto_reschedule_with_consent</option>
                  </select>
                </div>

                <div className="space-y-1.5">
                  <Label htmlFor="ops-planning-horizon" className="text-xs">
                    Planning Horizon Scope
                  </Label>
                  <select
                    id="ops-planning-horizon"
                    value={opsPolicy.planning_horizon_scope}
                    onChange={(e) =>
                      setOpsPolicy({
                        ...opsPolicy,
                        planning_horizon_scope: e.target.value as "local_day",
                      })
                    }
                    className="h-9 w-full rounded-md border border-input bg-background px-2.5 text-xs"
                  >
                    <option value="local_day">local_day</option>
                  </select>
                </div>

                {(
                  [
                    ["delay_intervention_threshold_minutes", "Delay Intervention Threshold (min)", 1, 180],
                    ["max_auto_pushback_minutes", "Max Auto Pushback (min)", 0, 240],
                    ["max_affected_bookings", "Max Affected Bookings", 1, 20],
                    ["eta_cooldown_minutes", "ETA Cooldown (min)", 1, 240],
                    ["checkin_window_before_minutes", "Check-in Window Before (min)", 0, 240],
                    ["checkin_window_after_minutes", "Check-in Window After (min)", 0, 240],
                    ["no_show_threshold_minutes", "No-Show Threshold (min)", 5, 240],
                    ["wait_initial_debounce_seconds", "Wait Initial Debounce (sec)", 0, 600],
                    ["wait_followup_debounce_seconds", "Wait Follow-up Debounce (sec)", 0, 600],
                    ["arrival_followup_minutes", "Arrival Follow-up (min)", 0, 60],
                    ["service_end_warning_minutes", "Service End Warning (min)", 0, 60],
                    ["manual_takeover_minutes", "Manual Takeover (min)", 1, 480],
                    ["scheduled_action_min_seconds", "Scheduled Action Min Lead (sec)", 5, 3600],
                    ["scheduled_action_max_days", "Scheduled Action Max Horizon (days)", 1, 30],
                  ] as const
                ).map(([field, label, min, max]) => (
                  <div key={field} className="space-y-1.5">
                    <Label htmlFor={`ops-${field}`} className="text-xs">
                      {label}
                    </Label>
                    <Input
                      id={`ops-${field}`}
                      type="number"
                      min={min}
                      max={max}
                      value={opsPolicy[field]}
                      onChange={(e) => {
                        const parsed = Number.parseInt(e.target.value, 10);
                        setOpsPolicy({
                          ...opsPolicy,
                          [field]: Number.isNaN(parsed) ? min : parsed,
                        });
                      }}
                      className="h-9 text-xs"
                    />
                  </div>
                ))}
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 pt-1">
                {(
                  [
                    ["delay_threshold_strict_gt", "Delay Threshold Strict (>)" ],
                    ["require_explicit_client_consent", "Require Explicit Client Consent"],
                    ["allow_no_show_auto_cancel", "Allow No-Show Auto-Cancel"],
                    ["allow_shortened_service", "Allow Shortened Service"],
                    ["allow_provider_reassignment", "Allow Provider Reassignment"],
                  ] as const
                ).map(([field, label]) => (
                  <div
                    key={field}
                    className="flex items-center justify-between gap-3 rounded-lg border border-border/70 bg-muted/20 p-2.5"
                  >
                    <Label htmlFor={`ops-${field}`} className="text-xs font-medium cursor-pointer">
                      {label}
                    </Label>
                    <Switch
                      id={`ops-${field}`}
                      checked={Boolean(opsPolicy[field])}
                      onCheckedChange={(checked) =>
                        setOpsPolicy({
                          ...opsPolicy,
                          [field]: checked,
                        })
                      }
                    />
                  </div>
                ))}
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
