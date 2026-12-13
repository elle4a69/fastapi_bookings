import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { BellRing, Check, ExternalLink, VolumeX } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  authenticatedAdminFetch,
  getAdminAccessToken,
  getAuthenticatedAdminHeaders,
} from "@/lib/api";
import { connectHeaderSse } from "@/lib/arrival-webrtc";
import {
  getIncomingAlarmSettings,
  playBookingAlarm,
  playDeferredArrivalChime,
  startBookingEndRingtone,
  startContinuousArrivalSiren,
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
}

function parseAlertEnvelope(raw: unknown): ActiveOperationalAlert | null {
  if (!raw || typeof raw !== "object") return null;
  const obj = raw as Record<string, unknown>;
  const alertId = typeof obj.alertId === "string" ? obj.alertId.trim() : "";
  const behavior = typeof obj.behavior === "string" ? obj.behavior.trim().toLowerCase() : "";
  if (!alertId || !behavior) return null;
  const bodyLines = Array.isArray(obj.bodyLines)
    ? obj.bodyLines.filter((line): line is string => typeof line === "string" && line.trim().length > 0)
    : [];
  const rawDeepLink = typeof obj.deepLinkPath === "string" ? obj.deepLinkPath.trim() : "";
  const deepLinkPath = rawDeepLink.startsWith("/") ? rawDeepLink : "/admin/sms-assistant?tab=arrivals";
  const rawAck = typeof obj.ackEndpoint === "string" ? obj.ackEndpoint.trim() : "";
  const ackEndpoint = rawAck.startsWith("/") ? rawAck : null;
  return {
    alertId,
    eventType: typeof obj.eventType === "string" ? obj.eventType : "alert",
    category: typeof obj.category === "string" ? obj.category : "general",
    behavior,
    title: typeof obj.title === "string" && obj.title.trim() ? obj.title.trim() : "Operational Alert",
    bodyLines,
    ackEndpoint,
    deepLinkPath,
    allowAck: typeof obj.allowAck === "boolean" ? obj.allowAck : true,
    maxDurationMs: typeof obj.maxDurationMs === "number" && obj.maxDurationMs > 0 ? obj.maxDurationMs : null,
  };
}

/**
 * Mounted once inside AdminLayout. Subscribes to tenant-scoped `/api/mobile/events`
 * over header-authenticated SSE (`connectHeaderSse`), drives the Web Audio operational
 * alarm engine, and renders a floating acknowledge / silence banner.
 */
export function GlobalOperationalAlarm() {
  const navigate = useNavigate();
  const [alerts, setAlerts] = useState<ActiveOperationalAlert[]>([]);
  const [acknowledgingId, setAcknowledgingId] = useState<string | null>(null);

  // Unlock Web Audio on first user interaction
  useEffect(() => {
    const unlock = () => unlockVoiceRingtoneAudio();
    window.addEventListener("pointerdown", unlock, { once: true, passive: true });
    window.addEventListener("keydown", unlock, { once: true, passive: true });
    return () => {
      window.removeEventListener("pointerdown", unlock);
      window.removeEventListener("keydown", unlock);
    };
  }, []);

  const triggerAudioForAlert = useCallback((alert: ActiveOperationalAlert) => {
    const prefs = getIncomingAlarmSettings();
    if (!prefs.enabled) return;

    if (alert.behavior === "continuous_until_ack") {
      if (alert.category === "booking_end_warning") {
        startBookingEndRingtone(alert.maxDurationMs ?? 30_000);
      } else {
        startContinuousArrivalSiren(prefs.volume);
      }
      return;
    }

    if (alert.behavior === "burst") {
      if (alert.category === "new_booking") {
        void playBookingAlarm(4500).catch(() => {});
      } else {
        void playDeferredArrivalChime(prefs.volume).catch(() => {});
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
    const token = getAdminAccessToken();
    if (!token) {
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

        const behavior = typeof payload.behavior === "string" ? payload.behavior.toLowerCase() : "";
        if (
          behavior === "silence" ||
          eventType === "arrival_acknowledged" ||
          eventType === "arrival_closed" ||
          eventType === "booking_end_warning_acked"
        ) {
          const targetId =
            (typeof payload.targetAlertId === "string" && payload.targetAlertId.trim()) ||
            (typeof payload.alertId === "string" && payload.alertId.trim()) ||
            "";
          setAlerts((prev) => {
            if (!targetId) return [];
            return prev.filter((item) => item.alertId !== targetId);
          });
          return;
        }

        const parsed = parseAlertEnvelope(payload);
        if (!parsed) return;

        triggerAudioForAlert(parsed);
        if (parsed.behavior === "continuous_until_ack") {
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
  }, [triggerAudioForAlert]);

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
      const resp = await authenticatedAdminFetch(alert.ackEndpoint, { method: "POST" });
      if (resp.ok) {
        stopIncomingAlarm();
        setAlerts((prev) => prev.filter((item) => item.alertId !== alert.alertId));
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
