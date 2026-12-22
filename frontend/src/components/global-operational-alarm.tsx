import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { BellRing, Check, ExternalLink, VolumeX } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { useAuth } from "@/context/auth-context";
import {
  authenticatedAdminFetch,
  getAdminAccessToken,
  getAuthenticatedAdminHeaders,
} from "@/lib/api";
import { isAndroidApp } from "@/lib/android-bridge";
import { connectHeaderSse } from "@/lib/arrival-webrtc";
import { isStaleArrivalActivation, rememberArrivalAcknowledgement } from "@/lib/arrival-alert-order";
import {
  getIncomingAlarmSettings,
  playBookingAlarm,
  playDeferredArrivalChime,
  startBookingEndRingtone,
  startContinuousArrivalSiren,
  startPiercingPiezoSqueal,
  stopIncomingAlarm,
  unlockVoiceRingtoneAudio,
} from "@/lib/incoming-message-alarm";

interface ActiveOperationalAlert {
  alertId: string;
  eventType: string;
  category: string;
  behavior: string;
  title: string;
  bodyLines: string[];
  ackEndpoint: string | null;
  deepLinkPath: string;
  allowAck: boolean;
  maxDurationMs: number | null;
  caseId: number | null;
  tone: string | null;
  audioSuppressed: boolean;
  audioSuppressReason: string | null;
  forceMaxAlarmVolume: boolean;
}

function parseOptionalInt(value: unknown): number | null {
  if (typeof value === "number" && Number.isInteger(value) && value > 0) {
    return value;
  }
  if (typeof value === "string" && /^\d+$/.test(value.trim())) {
    const parsed = Number.parseInt(value.trim(), 10);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
}

function parseAlertEnvelope(raw: unknown): ActiveOperationalAlert | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const alertId = typeof obj.alertId === "string" ? obj.alertId.trim() : "";
  const behavior = typeof obj.behavior === "string" ? obj.behavior.trim().toLowerCase() : "";
  if (!alertId || !behavior) return null;
  const eventType = typeof obj.eventType === "string" ? obj.eventType : "alert";
  const category = typeof obj.category === "string" ? obj.category : "general";
  const bodyLines = Array.isArray(obj.bodyLines)
    ? obj.bodyLines.filter((line): line is string => typeof line === "string" && line.trim().length > 0)
    : [];
  const rawDeepLink = typeof obj.deepLinkPath === "string" ? obj.deepLinkPath.trim() : "";
  const defaultDeepLink =
    category === "sms_delivery"
      ? "/admin/sms-assistant"
      : category === "appointment_workflow"
        ? "/admin/sms-assistant?tab=workflows"
        : category === "manual_user_alarm"
          ? "/admin/sms-assistant?tab=settings"
          : "/admin/sms-assistant?tab=arrivals";
  const deepLinkPath = rawDeepLink.startsWith("/") ? rawDeepLink : defaultDeepLink;
  const rawAck = typeof obj.ackEndpoint === "string" ? obj.ackEndpoint.trim() : "";
  const ackEndpoint =
    category === "appointment_workflow"
      ? "/api/admin/appointment-workflows/alerts/ack"
      : rawAck.startsWith("/")
        ? rawAck
        : null;
  const workflowCaseMatch =
    category === "appointment_workflow" ? /^workflow:(\d+)$/.exec(alertId) : null;
  const caseId =
    parseOptionalInt(obj.caseId ?? obj.case_id) ??
    (workflowCaseMatch ? parseOptionalInt(workflowCaseMatch[1]) : null);
  const rawTone = typeof obj.tone === "string" ? obj.tone.trim().toLowerCase() : null;
  const audioSuppressed = Boolean(obj.audioSuppressed ?? obj.audioMuted);
  const rawReason = obj.audioSuppressReason ?? obj.audioQuietReason;
  const audioSuppressReason =
    typeof rawReason === "string" && rawReason.trim() ? rawReason.trim() : null;
  const forceMaxAlarmVolume = Boolean(obj.forceMaxAlarmVolume);
  return {
    alertId,
    eventType,
    category,
    behavior,
    title: typeof obj.title === "string" && obj.title.trim() ? obj.title.trim() : "Operational Alert",
    bodyLines,
    ackEndpoint,
    deepLinkPath,
    allowAck: typeof obj.allowAck === "boolean" ? obj.allowAck : true,
    maxDurationMs: typeof obj.maxDurationMs === "number" && obj.maxDurationMs > 0 ? obj.maxDurationMs : null,
    caseId,
    tone: rawTone || null,
    audioSuppressed,
    audioSuppressReason,
    forceMaxAlarmVolume,
  };
}

/**
 * Mounted once inside AdminLayout. Subscribes to tenant-scoped `/api/mobile/events`
 * over header-authenticated SSE (`connectHeaderSse`), drives the Web Audio operational
 * alarm engine, and renders a floating acknowledge / silence banner.
 */
export function GlobalOperationalAlarm() {
  const navigate = useNavigate();
  const { user } = useAuth();
  const isAuthenticated = Boolean(user || getAdminAccessToken());
  const [alerts, setAlerts] = useState<ActiveOperationalAlert[]>([]);
  const acknowledgedArrivals = useRef(new Set<string>());
  const [acknowledgingId, setAcknowledgingId] = useState<string | null>(null);

  // Unlock Web Audio on first user interaction (skipped inside Android WebView where native ForegroundService plays hardware audio)
  useEffect(() => {
    if (isAndroidApp()) return;
    const unlock = () => unlockVoiceRingtoneAudio();
    window.addEventListener("pointerdown", unlock, { once: true, passive: true });
    window.addEventListener("keydown", unlock, { once: true, passive: true });
    return () => {
      window.removeEventListener("pointerdown", unlock);
      window.removeEventListener("keydown", unlock);
    };
  }, []);

  const triggerAudioForAlert = useCallback((alert: ActiveOperationalAlert) => {
    if (isAndroidApp()) return;
    const bypassQuietRules =
      alert.category === "booking_end_warning" || alert.category === "manual_user_alarm";
    if (!bypassQuietRules && alert.audioSuppressed) return;

    const prefs = getIncomingAlarmSettings();
    if (!prefs.enabled && alert.category !== "manual_user_alarm") return;

    const effectiveVolume = alert.forceMaxAlarmVolume ? 100 : prefs.volume;

    if (alert.behavior === "continuous_until_ack") {
      if (alert.category === "booking_end_warning") {
        startBookingEndRingtone(alert.maxDurationMs ?? 30_000);
      } else if (alert.category === "manual_user_alarm") {
        if (alert.tone === "siren") {
          startContinuousArrivalSiren(effectiveVolume);
        } else {
          startPiercingPiezoSqueal(effectiveVolume);
        }
      } else {
        startContinuousArrivalSiren(effectiveVolume);
      }
      return;
    }

    if (alert.behavior === "burst") {
      if (alert.category === "new_booking") {
        void playBookingAlarm(4500).catch(() => {});
      } else {
        void playDeferredArrivalChime(effectiveVolume).catch(() => {});
      }
    }
  }, []);

  // Keep continuous audio stopped once no continuous alerts remain
  useEffect(() => {
    const hasContinuous = alerts.some((item) => item.behavior === "continuous_until_ack");
    if (!hasContinuous) {
      stopIncomingAlarm();
    }
  }, [alerts]);

  useEffect(() => {
    if (!isAuthenticated) {
      acknowledgedArrivals.current.clear();
      return;
    }

    const controller = new AbortController();
    const headers = getAuthenticatedAdminHeaders("");
    headers.set("Accept", "text/event-stream");

    void connectHeaderSse({
      url: "/api/mobile/events",
      headers,
      signal: controller.signal,
      onEvent: (eventType, data) => {
        if (!data || typeof data !== "object") return;
        const payload = data as Record<string, unknown>;

        if (eventType === "snapshot") {
          const snapshotArrivals = Array.isArray(payload.activeArrivals)
            ? payload.activeArrivals
                .map(parseAlertEnvelope)
                .filter((item): item is ActiveOperationalAlert => item !== null)
            : [];
          const snapshotEndWarnings = Array.isArray(payload.activeEndWarnings)
            ? payload.activeEndWarnings
                .map(parseAlertEnvelope)
                .filter((item): item is ActiveOperationalAlert => item !== null)
            : [];
          const merged = [...snapshotArrivals, ...snapshotEndWarnings];
          setAlerts(merged);
          if (merged.length > 0) {
            triggerAudioForAlert(merged[0]);
          }
          return;
        }

        if (
          eventType === "sms_delivery_failed" ||
          eventType === "sms_delivery_stalled"
        ) {
          window.dispatchEvent(
            new CustomEvent("fb:sms-delivery-event", {
              detail: { eventType, ...payload },
            }),
          );
        }

        if (
          eventType === "appointment_workflow_alert" ||
          eventType === "appointment_workflow_alert_acked" ||
          eventType === "calendar_refresh" ||
          eventType === "new_booking"
        ) {
          window.dispatchEvent(
            new CustomEvent("fb:appointment-workflow-event", {
              detail: { eventType, ...payload },
            }),
          );
        }

        const behavior = typeof payload.behavior === "string" ? payload.behavior.toLowerCase() : "";
        if (
          behavior === "silence" ||
          eventType === "arrival_acknowledged" ||
          eventType === "arrival_closed" ||
          eventType === "booking_end_warning_acked" ||
          eventType === "appointment_workflow_alert_acked" ||
          eventType === "manual_user_alarm_silenced"
        ) {
          const targetId =
            (typeof payload.targetAlertId === "string" && payload.targetAlertId.trim()) ||
            (typeof payload.alertId === "string" && payload.alertId.trim()) ||
            "";
          rememberArrivalAcknowledgement(eventType, targetId, acknowledgedArrivals.current);
          setAlerts((prev) => {
            if (targetId === "workflow:all") {
              return prev.filter((item) => item.category !== "appointment_workflow");
            }
            if (!targetId) {
              if (eventType === "appointment_workflow_alert_acked") {
                return prev.filter((item) => item.category !== "appointment_workflow");
              }
              if (eventType === "manual_user_alarm_silenced") {
                return prev.filter((item) => item.category !== "manual_user_alarm");
              }
              return [];
            }
            return prev.filter((item) => item.alertId !== targetId);
          });
          if (eventType === "manual_user_alarm_silenced") {
            stopIncomingAlarm();
          }
          return;
        }

        const parsed = parseAlertEnvelope(payload);
        if (!parsed || isStaleArrivalActivation(eventType, parsed.alertId, acknowledgedArrivals.current)) return;

        triggerAudioForAlert(parsed);
        if (
          parsed.category === "sms_delivery" ||
          eventType === "sms_delivery_failed" ||
          eventType === "sms_delivery_stalled"
        ) {
          const detailLine = parsed.bodyLines[0] || parsed.title;
          toast.error(`${parsed.title}: ${detailLine}`);
        }
        if (
          parsed.behavior === "continuous_until_ack" ||
          parsed.category === "appointment_workflow" ||
          parsed.category === "sms_delivery" ||
          parsed.category === "manual_user_alarm" ||
          eventType === "appointment_workflow_alert" ||
          eventType === "sms_delivery_failed" ||
          eventType === "sms_delivery_stalled" ||
          eventType === "manual_user_alarm"
        ) {
          setAlerts((prev) => {
            const exists = prev.some((item) => item.alertId === parsed.alertId);
            if (exists) {
              return prev.map((item) => (item.alertId === parsed.alertId ? parsed : item));
            }
            return [parsed, ...prev];
          });
        }
      },
    });

    return () => {
      controller.abort();
      stopIncomingAlarm();
    };
  }, [triggerAudioForAlert, isAuthenticated]);

  const handleSilence = useCallback((alertId: string) => {
    stopIncomingAlarm();
    setAlerts((prev) => prev.filter((item) => item.alertId !== alertId));
  }, []);

  const handleAcknowledge = useCallback(async (alert: ActiveOperationalAlert) => {
    if (!alert.ackEndpoint) {
      handleSilence(alert.alertId);
      return;
    }
    setAcknowledgingId(alert.alertId);
    try {
      const init: RequestInit =
        alert.category === "appointment_workflow"
          ? {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify(alert.caseId !== null ? { case_id: alert.caseId } : {}),
            }
          : { method: "POST" };
      const resp = await authenticatedAdminFetch(alert.ackEndpoint, init);
      if (resp.ok) {
        stopIncomingAlarm();
        setAlerts((prev) => prev.filter((item) => item.alertId !== alert.alertId));
        if (alert.category === "appointment_workflow") {
          window.dispatchEvent(
            new CustomEvent("fb:appointment-workflow-event", {
              detail: {
                eventType: "appointment_workflow_alert_acked",
                caseId: alert.caseId,
                targetAlertId: alert.alertId,
              },
            }),
          );
        }
      }
    } finally {
      setAcknowledgingId(null);
    }
  }, [handleSilence]);

  if (alerts.length === 0) {
    return null;
  }

  const current = alerts[0];

  return (
    <div
      role="alert"
      aria-live="assertive"
      className="fixed bottom-4 right-4 z-50 w-[min(26rem,calc(100vw-2rem))] rounded-xl border border-destructive/50 bg-background/95 p-4 shadow-2xl backdrop-blur supports-[backdrop-filter]:bg-background/90"
    >
      <div className="flex items-start gap-3">
        <div className="mt-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-destructive/15 text-destructive">
          <BellRing className="h-5 w-5 animate-bounce" />
        </div>
        <div className="min-w-0 flex-1 space-y-1">
          <div className="flex items-center justify-between gap-2">
            <p className="text-sm font-bold text-foreground truncate">{current.title}</p>
            {alerts.length > 1 && (
              <span className="rounded-full bg-destructive px-2 py-0.5 text-[10px] font-semibold text-destructive-foreground">
                +{alerts.length - 1} more
              </span>
            )}
          </div>
          {current.bodyLines.map((line, idx) => (
            <p key={idx} className="text-xs text-muted-foreground leading-snug">
              {line}
            </p>
          ))}
          {current.audioSuppressed &&
            current.category !== "booking_end_warning" &&
            current.category !== "manual_user_alarm" && (
              <p className="text-[11px] font-medium text-amber-600 dark:text-amber-400">
                Audio quieted
                {current.audioSuppressReason
                  ? ` (${current.audioSuppressReason.replace(/_/g, " ")})`
                  : ""}
              </p>
            )}
          <div className="flex flex-wrap items-center gap-2 pt-2">
            {current.allowAck && current.ackEndpoint && (
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={acknowledgingId === current.alertId}
                onClick={() => void handleAcknowledge(current)}
                className="h-7 gap-1.5 text-xs"
              >
                <Check className="h-3.5 w-3.5" />
                {acknowledgingId === current.alertId ? "Acknowledging..." : "Acknowledge"}
              </Button>
            )}
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => handleSilence(current.alertId)}
              className="h-7 gap-1.5 text-xs"
            >
              <VolumeX className="h-3.5 w-3.5" />
              Silence
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              onClick={() => {
                navigate(current.deepLinkPath);
              }}
              className="h-7 gap-1 text-xs"
            >
              <ExternalLink className="h-3.5 w-3.5" />
              Open
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
}
