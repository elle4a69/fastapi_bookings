import { useState, useEffect, useRef, useCallback, type FormEvent } from "react";
import {
  AlertCircle,
  Bell,
  BellOff,
  BellRing,
  Bot,
  CheckCircle2,
  Clock,
  MessageSquare,
  Mic,
  MicOff,
  Phone,
  PhoneIncoming,
  PhoneOff,
  RefreshCw,
  Send,
  Sparkles,
  UserCheck,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { apiClient, getAuthenticatedAdminHeaders } from "@/lib/api";
import {
  ArrivalWebRtcManager,
  connectHeaderSse,
  type ArrivalCallSignalEvent,
  type ArrivalCallState,
} from "@/lib/arrival-webrtc";
import {
  getExistingPushSubscription,
  isWebPushSupported,
  sendTestWebPush,
  subscribeToWebPush,
  unsubscribeFromWebPush,
} from "@/lib/web-push";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

/**
 * Structural, PII-free arrival list contract matching GET /api/admin/sms/arrivals.
 * Deliberately excludes raw bearer tokens and customer PII.
 */
export interface ArrivalSessionItem {
  id: number;
  booking_id: number;
  conversation_id: number;
  provider_id: number;
  sms_account_id: number;
  service_id: number;
  location_id: number | null;
  state: "invited" | "arrived" | "acknowledged" | "expired";
  arrived_at: string | null;
  acknowledged_at: string | null;
  created_at: string;
  expires_at: string;
  booking_time: string;
}

export interface ArrivalChatMessage {
  id: number;
  sender_type: "customer" | "staff" | "concierge" | "system";
  body: string;
  created_at: string;
}

export interface ArrivalDetailItem extends ArrivalSessionItem {
  concierge_enabled: boolean;
  last_customer_activity_at: string | null;
  service_name: string | null;
  provider_name: string | null;
  location_name: string | null;
  client_name: string | null;
  messages: ArrivalChatMessage[];
}

export function SmsArrivalsTab() {
  const [arrivals, setArrivals] = useState<ArrivalSessionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [soundEnabled, setSoundEnabled] = useState(true);
  const [acknowledgedIds, setAcknowledgedIds] = useState<number[]>([]);
  const [selectedArrivalId, setSelectedArrivalId] = useState<number | null>(null);
  const [selectedDetail, setSelectedDetail] = useState<ArrivalDetailItem | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [replyDraft, setReplyDraft] = useState("");
  const [sendingReply, setSendingReply] = useState(false);
  const [pushSupported] = useState<boolean>(() => isWebPushSupported());
  const [pushSubscribed, setPushSubscribed] = useState(false);
  const [pushBusy, setPushBusy] = useState(false);
  const [callState, setCallState] = useState<ArrivalCallState>("idle");
  const [callArrivalId, setCallArrivalId] = useState<number | null>(null);
  const [callMuted, setCallMuted] = useState(false);
  const previousUnacknowledgedCount = useRef<number>(0);
  const selectedArrivalIdRef = useRef<number | null>(null);
  const callArrivalIdRef = useRef<number | null>(null);
  const rtcManagerRef = useRef<ArrivalWebRtcManager | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);

  useEffect(() => {
    selectedArrivalIdRef.current = selectedArrivalId;
  }, [selectedArrivalId]);

  useEffect(() => {
    callArrivalIdRef.current = callArrivalId;
  }, [callArrivalId]);

  useEffect(() => {
    if (!pushSupported) return;
    void getExistingPushSubscription()
      .then((sub) => setPushSubscribed(Boolean(sub)))
      .catch(() => setPushSubscribed(false));
  }, [pushSupported]);

  useEffect(() => {
    const manager = new ArrivalWebRtcManager({
      sendSignal: async (payload) => {
        const targetId = callArrivalIdRef.current ?? selectedArrivalIdRef.current;
        if (!targetId) {
          throw new Error("No arrival session selected for audio call.");
        }
        await apiClient.post(`/api/admin/sms/arrivals/${targetId}/call/signal`, payload);
      },
      onStateChange: (nextState, detail) => {
        setCallState(nextState);
        if (nextState === "idle" || nextState === "ended") {
          setCallMuted(false);
          if (nextState === "idle") {
            setCallArrivalId(null);
          }
        }
        if (nextState === "error" && detail) {
          toast.error(detail);
        }
      },
      onRemoteStream: (stream) => {
        if (remoteAudioRef.current) {
          remoteAudioRef.current.srcObject = stream;
        }
      },
    });
    rtcManagerRef.current = manager;
    return () => {
      manager.cleanup("idle");
      rtcManagerRef.current = null;
    };
  }, []);

  // Synthesize crystal-clear chime using Web Audio API
  const playArrivalChime = useCallback(() => {
    if (!soundEnabled) return;
    try {
      const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const now = ctx.currentTime;

      const osc1 = ctx.createOscillator();
      const gain1 = ctx.createGain();
      osc1.type = "sine";
      osc1.frequency.setValueAtTime(587.33, now);
      gain1.gain.setValueAtTime(0.3, now);
      gain1.gain.exponentialRampToValueAtTime(0.001, now + 0.9);
      osc1.connect(gain1);
      gain1.connect(ctx.destination);
      osc1.start(now);
      osc1.stop(now + 0.9);

      const osc2 = ctx.createOscillator();
      const gain2 = ctx.createGain();
      osc2.type = "sine";
      osc2.frequency.setValueAtTime(880, now + 0.16);
      gain2.gain.setValueAtTime(0.35, now + 0.16);
      gain2.gain.exponentialRampToValueAtTime(0.001, now + 1.2);
      osc2.connect(gain2);
      gain2.connect(ctx.destination);
      osc2.start(now + 0.16);
      osc2.stop(now + 1.2);
    } catch (e) {
      console.error("Failed to play arrival chime audio:", e);
    }
  }, [soundEnabled]);

  const loadArrivals = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiClient.get<ArrivalSessionItem[]>("/api/admin/sms/arrivals");
      if (!Array.isArray(res)) {
        throw new Error("Unexpected response format from arrivals endpoint");
      }
      setError(null);
      setArrivals(res);

      const waitingCount = res.filter((a) => a.arrived_at && !a.acknowledged_at).length;
      if (waitingCount > previousUnacknowledgedCount.current) {
        playArrivalChime();
        toast.info("Customer Arrival Detected!", {
          description: "A customer just confirmed their arrival at your venue.",
        });
      }
      previousUnacknowledgedCount.current = waitingCount;
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to load customer arrivals";
      setError(message);
      setArrivals([]);
    } finally {
      setLoading(false);
    }
  }, [playArrivalChime]);

  const loadArrivalDetail = useCallback(async (arrivalId: number, silent = false) => {
    if (!silent) {
      setDetailLoading(true);
    }
    try {
      const detail = await apiClient.get<ArrivalDetailItem>(`/api/admin/sms/arrivals/${arrivalId}`);
      setSelectedDetail(detail);
      setDetailError(null);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to load arrival details";
      setDetailError(message);
    } finally {
      if (!silent) {
        setDetailLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    void loadArrivals();
    const timer = setInterval(() => {
      void loadArrivals();
    }, 30000);
    return () => clearInterval(timer);
  }, [loadArrivals]);

  // Header-authenticated SSE stream (never uses query-string tokens).
  useEffect(() => {
    const controller = new AbortController();
    const headers = getAuthenticatedAdminHeaders("");
    headers.set("Accept", "text/event-stream");

    void connectHeaderSse({
      url: "/api/admin/sms/arrivals/events",
      headers,
      signal: controller.signal,
      onEvent: (eventType, data) => {
        if (eventType === "arrival_checked_in" || eventType === "arrival_alert") {
          playArrivalChime();
          toast.info("Customer Arrival Alert", {
            description: "A guest has checked in and is waiting at your venue.",
          });
          void loadArrivals();
          if (selectedArrivalIdRef.current !== null) {
            void loadArrivalDetail(selectedArrivalIdRef.current, true);
          }
          return;
        }
        if (eventType === "arrival_acknowledged" || eventType === "arrival_message") {
          void loadArrivals();
          const payload = data as { arrival_session_id?: number } | null;
          if (
            selectedArrivalIdRef.current !== null &&
            (!payload?.arrival_session_id || payload.arrival_session_id === selectedArrivalIdRef.current)
          ) {
            void loadArrivalDetail(selectedArrivalIdRef.current, true);
          }
          return;
        }
        if (eventType === "call_signal") {
          const signal = data as ArrivalCallSignalEvent | null;
          if (!signal || signal.sender_role !== "customer") return;
          if (signal.signal_type === "offer") {
            setCallArrivalId(signal.arrival_session_id);
            setSelectedArrivalId(signal.arrival_session_id);
            playArrivalChime();
            toast.info("Incoming Anonymous Audio Call", {
              description: `Guest on Arrival #${signal.arrival_session_id} is calling.`,
            });
          }
          void rtcManagerRef.current?.handleSignal(signal);
        }
      },
    });

    return () => {
      controller.abort();
    };
  }, [loadArrivals, loadArrivalDetail, playArrivalChime]);

  useEffect(() => {
    if (selectedArrivalId === null) {
      setSelectedDetail(null);
      setDetailError(null);
      return;
    }
    void loadArrivalDetail(selectedArrivalId, false);
    const timer = setInterval(() => {
      void loadArrivalDetail(selectedArrivalId, true);
    }, 15000);
    return () => clearInterval(timer);
  }, [selectedArrivalId, loadArrivalDetail]);

  const handleTogglePush = async () => {
    if (!pushSupported || pushBusy) return;
    setPushBusy(true);
    try {
      if (pushSubscribed) {
        await unsubscribeFromWebPush();
        setPushSubscribed(false);
        toast.success("Browser push notifications disabled.");
      } else {
        await subscribeToWebPush();
        setPushSubscribed(true);
        toast.success("Browser push notifications enabled for arrival alerts.");
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update push notifications");
    } finally {
      setPushBusy(false);
    }
  };

  const handleTestPush = async () => {
    if (!pushSubscribed || pushBusy) return;
    setPushBusy(true);
    try {
      const result = await sendTestWebPush();
      if (result.sent > 0) {
        toast.success("Test push notification dispatched.");
      } else {
        toast.info("No active push devices received the test notification.");
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to send test push");
    } finally {
      setPushBusy(false);
    }
  };

  const handleStartAudioCall = async (arrivalId: number) => {
    if (!rtcManagerRef.current) return;
    setCallArrivalId(arrivalId);
    callArrivalIdRef.current = arrivalId;
    try {
      await rtcManagerRef.current.startCall();
      toast.info("Calling guest via anonymized audio...");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Unable to start audio call");
    }
  };

  const handleAnswerAudioCall = async () => {
    if (!rtcManagerRef.current) return;
    try {
      await rtcManagerRef.current.answerCall();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Unable to answer audio call");
    }
  };

  const handleHangupAudioCall = async () => {
    if (!rtcManagerRef.current) return;
    await rtcManagerRef.current.hangup(true);
    setCallArrivalId(null);
  };

  const handleToggleMute = () => {
    const nextMuted = !callMuted;
    setCallMuted(nextMuted);
    rtcManagerRef.current?.setMuted(nextMuted);
  };

  const handleAcknowledge = async (arrivalId: number) => {
    try {
      await apiClient.post(`/api/admin/sms/arrivals/${arrivalId}/acknowledge`);
      const nowIso = new Date().toISOString();
      setAcknowledgedIds((prev) => [...prev, arrivalId]);
      setArrivals((prev) =>
        prev.map((a) =>
          a.id === arrivalId ? { ...a, acknowledged_at: nowIso, state: "acknowledged" } : a,
        ),
      );
      if (selectedArrivalId === arrivalId) {
        setSelectedDetail((prev) =>
          prev ? { ...prev, acknowledged_at: nowIso, state: "acknowledged" } : prev,
        );
      }
      toast.success("Arrival acknowledged! Notification alert cleared.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to acknowledge arrival");
    }
  };

  const handleSendStaffReply = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = replyDraft.trim();
    if (selectedArrivalId === null || !trimmed || sendingReply) return;
    setSendingReply(true);
    try {
      const res = await apiClient.post<{
        message: ArrivalChatMessage;
        concierge_enabled: boolean;
      }>(`/api/admin/sms/arrivals/${selectedArrivalId}/messages`, {
        body: trimmed,
      });
      setSelectedDetail((prev) =>
        prev
          ? {
              ...prev,
              concierge_enabled: res.concierge_enabled,
              messages: [...prev.messages, res.message],
            }
          : prev,
      );
      setReplyDraft("");
      toast.success("Reply sent to guest (AI concierge paused).");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to send arrival reply");
    } finally {
      setSendingReply(false);
    }
  };

  const getElapsedMinutes = (arrivedAt: string | null) => {
    if (!arrivedAt) return 0;
    const diff = Date.now() - new Date(arrivedAt).getTime();
    return Math.max(0, Math.floor(diff / 60000));
  };

  const waitingArrivals = arrivals.filter(
    (a) => a.arrived_at && !a.acknowledged_at && !acknowledgedIds.includes(a.id),
  );
  const invitedArrivals = arrivals.filter(
    (a) => !a.arrived_at && !a.acknowledged_at && a.state === "invited",
  );
  const completedArrivals = arrivals.filter(
    (a) => a.acknowledged_at || acknowledgedIds.includes(a.id),
  );

  return (
    <div className="space-y-4 text-xs">
      <audio ref={remoteAudioRef} autoPlay playsInline className="hidden" />
      {/* Header controls & stats bar */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3 p-3 sm:p-4 rounded-xl border bg-card shadow-xs">
        <div className="flex items-center gap-3">
          <div className="p-2.5 rounded-xl bg-amber-500/10 text-amber-600 border border-amber-500/20">
            <BellRing className="w-5 h-5 animate-bounce" />
          </div>
          <div>
            <h2 className="text-base font-bold flex items-center gap-2">
              Customer Arrival Alerts
              {waitingArrivals.length > 0 && (
                <Badge className="bg-amber-500 hover:bg-amber-600 text-white font-bold animate-pulse text-[11px]">
                  {waitingArrivals.length} Waiting
                </Badge>
              )}
            </h2>
            <p className="text-xs text-muted-foreground">
              Real-time &ldquo;I&apos;m here&rdquo; notifications and live arrival lobby chat with
              automatic audio alerts.
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="xs"
            variant={soundEnabled ? "default" : "outline"}
            onClick={() => setSoundEnabled((prev) => !prev)}
            className="h-8 text-xs gap-1.5"
          >
            {soundEnabled ? <Volume2 className="w-3.5 h-3.5" /> : <VolumeX className="w-3.5 h-3.5" />}
            <span>Chime {soundEnabled ? "On" : "Muted"}</span>
          </Button>

          {pushSupported && (
            <Button
              type="button"
              size="xs"
              variant={pushSubscribed ? "default" : "outline"}
              disabled={pushBusy}
              onClick={() => void handleTogglePush()}
              className="h-8 text-xs gap-1.5"
            >
              {pushSubscribed ? <Bell className="w-3.5 h-3.5" /> : <BellOff className="w-3.5 h-3.5" />}
              <span>{pushSubscribed ? "Push On" : "Enable Push"}</span>
            </Button>
          )}

          {pushSupported && pushSubscribed && (
            <Button
              type="button"
              size="xs"
              variant="outline"
              disabled={pushBusy}
              onClick={() => void handleTestPush()}
              className="h-8 text-xs gap-1"
            >
              Test Push
            </Button>
          )}

          <Button
            type="button"
            size="xs"
            variant="outline"
            onClick={playArrivalChime}
            className="h-8 text-xs gap-1"
          >
            <Sparkles className="w-3 h-3 text-amber-500" />
            Test Chime
          </Button>

          <Button
            type="button"
            size="xs"
            variant="ghost"
            onClick={() => void loadArrivals()}
            className="h-8 text-xs text-muted-foreground"
          >
            <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin" : ""}`} />
          </Button>
        </div>
      </div>

      {error && (
        <div className="p-4 rounded-xl border border-destructive/40 bg-destructive/5 flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3">
          <div className="flex items-start gap-2.5">
            <AlertCircle className="w-4 h-4 text-destructive shrink-0 mt-0.5" />
            <div>
              <p className="font-semibold text-destructive">Unable to load arrival alerts</p>
              <p className="text-[11px] text-muted-foreground mt-0.5">{error}</p>
            </div>
          </div>
          <Button
            type="button"
            size="xs"
            variant="outline"
            onClick={() => void loadArrivals()}
            className="h-7 text-xs gap-1"
          >
            <RefreshCw className="w-3 h-3" /> Retry
          </Button>
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
        {/* Left column: Arrival cards & history */}
        <div className={selectedArrivalId !== null ? "lg:col-span-7 space-y-4" : "lg:col-span-12 space-y-4"}>
          {/* Waiting Arrivals Section */}
          <div className="space-y-3">
            <div className="flex items-center justify-between">
              <span className="font-bold text-xs uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
                <Clock className="w-3.5 h-3.5 text-amber-600" /> Currently Waiting in Lobby (
                {waitingArrivals.length})
              </span>
            </div>

            {waitingArrivals.length === 0 ? (
              <div className="p-8 rounded-xl border border-dashed bg-muted/20 text-center space-y-2">
                <CheckCircle2 className="w-8 h-8 text-emerald-500/60 mx-auto" />
                <p className="text-sm font-semibold text-foreground">No customers currently waiting</p>
                <p className="text-xs text-muted-foreground max-w-sm mx-auto">
                  When a client taps &ldquo;I&apos;m Here&rdquo; on their arrival link, they will
                  appear here with an audio alert and live arrival chat.
                </p>
              </div>
            ) : (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                {waitingArrivals.map((arr) => {
                  const elapsed = getElapsedMinutes(arr.arrived_at);
                  const isSelected = selectedArrivalId === arr.id;
                  return (
                    <Card
                      key={arr.id}
                      className={`border-amber-500/40 bg-amber-500/5 shadow-xs overflow-hidden transition-all ${
                        isSelected ? "ring-2 ring-primary" : ""
                      }`}
                    >
                      <div className="h-1 bg-amber-500 animate-pulse" />
                      <CardHeader className="pb-2 pt-3 px-4 flex flex-row items-start justify-between space-y-0">
                        <div>
                          <div className="flex items-center gap-2">
                            <CardTitle className="text-sm font-bold text-foreground">
                              Booking #{arr.booking_id}
                            </CardTitle>
                            <Badge className="bg-amber-500 text-white font-bold text-[10px] animate-pulse">
                              I&apos;m Here
                            </Badge>
                          </div>
                          <p className="text-[11px] text-muted-foreground mt-0.5">
                            Arrival Session #{arr.id}
                          </p>
                        </div>
                        <Badge
                          variant="outline"
                          className="text-[10px] text-amber-700 bg-amber-100 border-amber-300"
                        >
                          Waiting {elapsed}m
                        </Badge>
                      </CardHeader>

                      <CardContent className="px-4 pb-3 pt-0 space-y-3">
                        <div className="p-2.5 rounded-lg bg-background/80 border text-[11px] space-y-1">
                          <div className="flex justify-between">
                            <span className="text-muted-foreground">Booking Time:</span>
                            <span className="font-mono text-foreground">
                              {new Date(arr.booking_time).toLocaleTimeString([], {
                                hour: "2-digit",
                                minute: "2-digit",
                              })}
                            </span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-muted-foreground">Arrival Registered:</span>
                            <span className="font-mono text-foreground">
                              {arr.arrived_at
                                ? new Date(arr.arrived_at).toLocaleTimeString([], {
                                    hour: "2-digit",
                                    minute: "2-digit",
                                    second: "2-digit",
                                  })
                                : "Just now"}
                            </span>
                          </div>
                        </div>

                        <div className="flex gap-2">
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            onClick={() => setSelectedArrivalId(arr.id)}
                            className="flex-1 text-xs h-8 gap-1.5"
                          >
                            <MessageSquare className="w-3.5 h-3.5" /> Open Chat
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            onClick={() => void handleAcknowledge(arr.id)}
                            className="flex-1 bg-amber-600 hover:bg-amber-700 text-white font-semibold text-xs h-8 gap-1.5"
                          >
                            <CheckCircle2 className="w-3.5 h-3.5" /> Acknowledge
                          </Button>
                        </div>
                      </CardContent>
                    </Card>
                  );
                })}
              </div>
            )}
          </div>

          {/* Invited / Pending Check-in Sessions */}
          {invitedArrivals.length > 0 && (
            <div className="space-y-2 pt-3 border-t">
              <span className="font-bold text-xs uppercase tracking-wider text-muted-foreground">
                Invited / En Route ({invitedArrivals.length})
              </span>
              <div className="rounded-xl border bg-card divide-y overflow-hidden">
                {invitedArrivals.map((arr) => (
                  <div
                    key={arr.id}
                    className="p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 hover:bg-muted/30 transition-colors"
                  >
                    <div className="space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-xs text-foreground">
                          Booking #{arr.booking_id}
                        </span>
                        <Badge variant="outline" className="text-[10px]">
                          Invited
                        </Badge>
                      </div>
                      <p className="text-[11px] text-muted-foreground">
                        Scheduled:{" "}
                        {new Date(arr.booking_time).toLocaleTimeString([], {
                          hour: "2-digit",
                          minute: "2-digit",
                        })}
                      </p>
                    </div>
                    <Button
                      type="button"
                      size="xs"
                      variant="outline"
                      onClick={() => setSelectedArrivalId(arr.id)}
                      className="h-7 text-xs gap-1"
                    >
                      <MessageSquare className="w-3 h-3" /> Open Chat
                    </Button>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Acknowledged / Past Arrivals History */}
          {completedArrivals.length > 0 && (
            <div className="space-y-2 pt-4 border-t">
              <span className="font-bold text-xs uppercase tracking-wider text-muted-foreground">
                Acknowledged Arrivals ({completedArrivals.length})
              </span>

              <div className="rounded-xl border bg-card divide-y overflow-hidden">
                {completedArrivals.map((arr) => (
                  <div
                    key={arr.id}
                    className="p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 hover:bg-muted/30 transition-colors"
                  >
                    <div className="space-y-0.5">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-xs text-foreground">
                          Booking #{arr.booking_id}
                        </span>
                        <Badge
                          variant="outline"
                          className="text-[10px] text-emerald-700 border-emerald-300 bg-emerald-50"
                        >
                          ✓ Acknowledged
                        </Badge>
                      </div>
                      <p className="text-[11px] text-muted-foreground">
                        Session #{arr.id} · Arrived{" "}
                        {arr.arrived_at
                          ? new Date(arr.arrived_at).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                            })
                          : "-"}{" "}
                        · Ack&apos;d{" "}
                        {arr.acknowledged_at
                          ? new Date(arr.acknowledged_at).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                            })
                          : "-"}
                      </p>
                    </div>
                    <Button
                      type="button"
                      size="xs"
                      variant="ghost"
                      onClick={() => setSelectedArrivalId(arr.id)}
                      className="h-7 text-xs gap-1"
                    >
                      <MessageSquare className="w-3 h-3" /> Details
                    </Button>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* Right column: Authenticated Arrival Detail & Live Chat Drawer */}
        {selectedArrivalId !== null && (
          <Card className="lg:col-span-5 shadow-sm border-primary/20">
            <CardHeader className="pb-2.5 border-b flex flex-row items-start justify-between gap-2">
              <div className="space-y-1">
                <CardTitle className="text-sm font-bold flex items-center gap-2">
                  <span>{selectedDetail?.client_name || `Arrival #${selectedArrivalId}`}</span>
                  {selectedDetail && (
                    <Badge variant="outline" className="text-[10px] capitalize">
                      {selectedDetail.state}
                    </Badge>
                  )}
                </CardTitle>
                {selectedDetail && (
                  <p className="text-[11px] text-muted-foreground">
                    {selectedDetail.service_name || "Appointment"} ·{" "}
                    {selectedDetail.provider_name || "Specialist"}
                    {selectedDetail.location_name ? ` · ${selectedDetail.location_name}` : ""}
                  </p>
                )}
              </div>
              <Button
                type="button"
                size="xs"
                variant="ghost"
                onClick={() => setSelectedArrivalId(null)}
                className="h-7 w-7 p-0"
                aria-label="Close arrival chat"
              >
                <X className="w-4 h-4" />
              </Button>
            </CardHeader>

            <CardContent className="p-3.5 space-y-3">
              {detailLoading && !selectedDetail ? (
                <div className="py-10 text-center text-muted-foreground">
                  Loading arrival conversation...
                </div>
              ) : detailError ? (
                <div className="p-3 rounded-lg border border-destructive/40 bg-destructive/5 text-destructive text-xs">
                  {detailError}
                </div>
              ) : selectedDetail ? (
                <>
                  <div className="flex items-center justify-between gap-2 text-[11px]">
                    {selectedDetail.concierge_enabled ? (
                      <Badge variant="outline" className="gap-1 text-[10px]">
                        <Bot className="w-3 h-3 text-primary" /> AI Concierge Active
                      </Badge>
                    ) : (
                      <Badge
                        variant="outline"
                        className="gap-1 text-[10px] text-emerald-700 border-emerald-300 bg-emerald-50"
                      >
                        <UserCheck className="w-3 h-3" /> Concierge Paused (Staff Joined)
                      </Badge>
                    )}

                    {selectedDetail.arrived_at && !selectedDetail.acknowledged_at && (
                      <Button
                        type="button"
                        size="xs"
                        onClick={() => void handleAcknowledge(selectedDetail.id)}
                        className="h-7 bg-amber-600 hover:bg-amber-700 text-white text-[11px] gap-1"
                      >
                        <CheckCircle2 className="w-3 h-3" /> Acknowledge
                      </Button>
                    )}
                  </div>

                  {/* Anonymized Audio Call Controls */}
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-muted/30 px-3 py-2 text-[11px]">
                    <div className="flex items-center gap-2">
                      <Phone className="w-3.5 h-3.5 text-primary" />
                      <span className="font-medium">
                        {callArrivalId === selectedDetail.id && callState === "ringing"
                          ? "Incoming guest audio call..."
                          : callArrivalId === selectedDetail.id && callState === "calling"
                            ? "Calling guest..."
                            : callArrivalId === selectedDetail.id && callState === "connecting"
                              ? "Connecting audio..."
                              : callArrivalId === selectedDetail.id && callState === "connected"
                                ? "Anonymous audio call connected"
                                : "Anonymized Audio Call"}
                      </span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {callArrivalId === selectedDetail.id && callState === "ringing" ? (
                        <>
                          <Button
                            type="button"
                            size="xs"
                            onClick={() => void handleAnswerAudioCall()}
                            className="h-7 bg-emerald-600 hover:bg-emerald-700 text-white gap-1"
                          >
                            <PhoneIncoming className="w-3 h-3" /> Answer
                          </Button>
                          <Button
                            type="button"
                            size="xs"
                            variant="destructive"
                            onClick={() => void handleHangupAudioCall()}
                            className="h-7 gap-1"
                          >
                            <PhoneOff className="w-3 h-3" /> Decline
                          </Button>
                        </>
                      ) : callArrivalId === selectedDetail.id &&
                        (callState === "calling" ||
                          callState === "connecting" ||
                          callState === "connected") ? (
                        <>
                          <Button
                            type="button"
                            size="xs"
                            variant="outline"
                            onClick={handleToggleMute}
                            className="h-7 gap-1"
                          >
                            {callMuted ? <MicOff className="w-3 h-3" /> : <Mic className="w-3 h-3" />}
                            {callMuted ? "Unmute" : "Mute"}
                          </Button>
                          <Button
                            type="button"
                            size="xs"
                            variant="destructive"
                            onClick={() => void handleHangupAudioCall()}
                            className="h-7 gap-1"
                          >
                            <PhoneOff className="w-3 h-3" /> Hang Up
                          </Button>
                        </>
                      ) : (
                        <Button
                          type="button"
                          size="xs"
                          variant="outline"
                          onClick={() => void handleStartAudioCall(selectedDetail.id)}
                          className="h-7 gap-1"
                        >
                          <Phone className="w-3 h-3" /> Call Guest
                        </Button>
                      )}
                    </div>
                  </div>

                  {/* Live Arrival Chat Messages */}
                  <div className="max-h-72 min-h-40 overflow-y-auto rounded-lg border bg-muted/20 p-3 space-y-2.5">
                    {selectedDetail.messages.length === 0 ? (
                      <p className="text-center text-muted-foreground py-8 text-[11px]">
                        No arrival chat messages yet. Sending a reply below will pause the AI
                        Waiting Concierge and notify the guest.
                      </p>
                    ) : (
                      selectedDetail.messages.map((msg) => {
                        const isStaffOrBot = msg.sender_type !== "customer";
                        return (
                          <div
                            key={msg.id}
                            className={`flex flex-col ${isStaffOrBot ? "items-end" : "items-start"}`}
                          >
                            <span className="text-[10px] text-muted-foreground mb-0.5 px-1 capitalize">
                              {msg.sender_type} ·{" "}
                              {new Date(msg.created_at).toLocaleTimeString([], {
                                hour: "2-digit",
                                minute: "2-digit",
                              })}
                            </span>
                            <div
                              className={`max-w-[85%] rounded-xl px-3 py-2 text-xs whitespace-pre-wrap ${
                                msg.sender_type === "staff"
                                  ? "bg-primary text-primary-foreground"
                                  : msg.sender_type === "concierge"
                                    ? "bg-blue-600 text-white"
                                    : "bg-card border text-foreground"
                              }`}
                            >
                              {msg.body}
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>

                  {/* Staff Reply Composer */}
                  <form onSubmit={(e) => void handleSendStaffReply(e)} className="flex gap-2">
                    <input
                      type="text"
                      value={replyDraft}
                      onChange={(e) => setReplyDraft(e.target.value)}
                      maxLength={2000}
                      placeholder="Reply to arriving guest..."
                      disabled={sendingReply}
                      className="flex-1 h-9 rounded-lg border bg-background px-3 text-xs focus:outline-none focus:ring-2 focus:ring-primary/40"
                    />
                    <Button
                      type="submit"
                      size="sm"
                      disabled={sendingReply || !replyDraft.trim()}
                      className="h-9 px-3 gap-1.5 text-xs"
                    >
                      <Send className="w-3.5 h-3.5" />
                      <span>{sendingReply ? "Sending" : "Reply"}</span>
                    </Button>
                  </form>
                </>
              ) : null}
            </CardContent>
          </Card>
        )}
      </div>
    </div>
  );
}
export default SmsArrivalsTab;
