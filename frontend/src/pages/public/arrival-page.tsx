import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useParams } from "react-router-dom";
import {
  AlertCircle,
  Bot,
  CalendarClock,
  CheckCircle2,
  MapPin,
  MessageSquare,
  Mic,
  MicOff,
  Phone,
  PhoneIncoming,
  PhoneOff,
  Send,
  Sparkles,
  UserCheck,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  ArrivalWebRtcManager,
  connectHeaderSse,
  type ArrivalCallSignalEvent,
  type ArrivalCallState,
} from "@/lib/arrival-webrtc";

interface ArrivalMessage {
  id: number;
  sender_type: "customer" | "staff" | "concierge" | "system";
  body: string;
  created_at: string;
}

interface PublicArrivalSession {
  business_name: string;
  service_name: string;
  provider_name: string;
  location_name: string | null;
  booking_start_time: string;
  state: "invited" | "arrived" | "acknowledged" | "expired";
  arrived_at: string | null;
  acknowledged_at: string | null;
  concierge_enabled: boolean;
  messages: ArrivalMessage[];
}

interface PostArrivalMessageResponse {
  customer_message: ArrivalMessage;
  concierge_reply: ArrivalMessage | null;
  concierge_status: "replied" | "disabled" | "acknowledged";
}

function extractTokenFromLocation(pathToken?: string): string | null {
  if (typeof window !== "undefined") {
    const rawHash = window.location.hash.replace(/^#/, "").trim();
    if (rawHash) {
      if (rawHash.startsWith("invite=") || rawHash.startsWith("token=")) {
        const params = new URLSearchParams(rawHash);
        const fromParam = (params.get("invite") || params.get("token") || "").trim();
        if (fromParam) return fromParam;
      } else {
        return rawHash;
      }
    }
  }
  const normalizedPath = (pathToken || "").trim();
  return normalizedPath || null;
}

export default function ArrivalPage() {
  const { token: pathToken } = useParams<{ token?: string }>();
  const [arrivalToken] = useState<string | null>(() => extractTokenFromLocation(pathToken));
  const [session, setSession] = useState<PublicArrivalSession | null>(null);
  const [messages, setMessages] = useState<ArrivalMessage[]>([]);
  const [loading, setLoading] = useState<boolean>(() => Boolean(arrivalToken));
  const [error, setError] = useState<string | null>(null);
  const [checkingIn, setCheckingIn] = useState(false);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [conciergeNotice, setConciergeNotice] = useState<string | null>(null);
  const [callState, setCallState] = useState<ArrivalCallState>("idle");
  const [callMuted, setCallMuted] = useState(false);
  const [callNotice, setCallNotice] = useState<string | null>(null);
  const lastMessageIdRef = useRef<number>(0);
  const chatEndRef = useRef<HTMLDivElement | null>(null);
  const rtcManagerRef = useRef<ArrivalWebRtcManager | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);

  useEffect(() => {
    if (!arrivalToken) return;
    const manager = new ArrivalWebRtcManager({
      sendSignal: async (payload) => {
        const resp = await fetch("/api/public/arrival/call/signal", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Arrival-Token": arrivalToken,
          },
          body: JSON.stringify(payload),
        });
        if (!resp.ok) {
          throw new Error("Unable to send call signal.");
        }
      },
      onStateChange: (nextState, detail) => {
        setCallState(nextState);
        if (nextState === "idle" || nextState === "ended") {
          setCallMuted(false);
        }
        if (nextState === "error" && detail) {
          setCallNotice(detail);
        } else if (nextState === "connected") {
          setCallNotice(null);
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
  }, [arrivalToken]);

  // Immediately strip any capability token from the visible URL path or fragment.
  useEffect(() => {
    if (typeof window === "undefined") return;
    if (window.location.pathname !== "/arrive" || window.location.hash) {
      window.history.replaceState(null, "", "/arrive");
    }
  }, []);

  const mergeMessages = useCallback((incoming: ArrivalMessage[]) => {
    if (!incoming.length) return;
    setMessages((prev) => {
      const byId = new Map<number, ArrivalMessage>();
      for (const item of prev) byId.set(item.id, item);
      for (const item of incoming) byId.set(item.id, item);
      const merged = Array.from(byId.values()).sort((a, b) => a.id - b.id);
      if (merged.length > 0) {
        lastMessageIdRef.current = merged[merged.length - 1].id;
      }
      return merged;
    });
  }, []);

  const loadSession = useCallback(async () => {
    if (!arrivalToken) {
      setLoading(false);
      return;
    }
    setLoading(true);
    try {
      const response = await fetch("/api/public/arrival/session", {
        method: "GET",
        headers: {
          "X-Arrival-Token": arrivalToken,
        },
      });
      if (!response.ok) {
        if (response.status === 404) {
          setError("This arrival link is invalid or has expired.");
        } else if (response.status === 409) {
          setError("Arrival check-in is not available for this booking.");
        } else {
          setError("Unable to load your arrival session right now.");
        }
        setSession(null);
        return;
      }
      const data = (await response.json()) as PublicArrivalSession;
      setSession(data);
      setMessages(data.messages || []);
      lastMessageIdRef.current =
        data.messages && data.messages.length > 0
          ? data.messages[data.messages.length - 1].id
          : 0;
      setError(null);
    } catch {
      setError("Network error while loading your arrival session.");
    } finally {
      setLoading(false);
    }
  }, [arrivalToken]);

  useEffect(() => {
    if (!arrivalToken) return;
    void loadSession();
  }, [arrivalToken, loadSession]);

  // Header-authenticated SSE stream (X-Arrival-Token header only, never query params).
  useEffect(() => {
    if (!arrivalToken || !session || session.state === "expired") return;
    const controller = new AbortController();
    void connectHeaderSse({
      url: "/api/public/arrival/events",
      headers: {
        "X-Arrival-Token": arrivalToken,
        Accept: "text/event-stream",
      },
      signal: controller.signal,
      onEvent: (eventType, data) => {
        if (eventType === "arrival_checked_in") {
          const payload = data as { arrived_at?: string } | null;
          setSession((prev) =>
            prev
              ? {
                  ...prev,
                  state: prev.acknowledged_at ? "acknowledged" : "arrived",
                  arrived_at: payload?.arrived_at ?? prev.arrived_at,
                }
              : prev,
          );
          return;
        }
        if (eventType === "arrival_acknowledged") {
          const payload = data as { acknowledged_at?: string } | null;
          setSession((prev) =>
            prev
              ? {
                  ...prev,
                  state: "acknowledged",
                  acknowledged_at: payload?.acknowledged_at ?? prev.acknowledged_at,
                }
              : prev,
          );
          return;
        }
        if (eventType === "arrival_message") {
          const payload = data as (ArrivalMessage & { concierge_enabled?: boolean }) | null;
          if (payload && typeof payload.id === "number") {
            mergeMessages([
              {
                id: payload.id,
                sender_type: payload.sender_type,
                body: payload.body,
                created_at: payload.created_at,
              },
            ]);
            if (typeof payload.concierge_enabled === "boolean") {
              setSession((prev) =>
                prev ? { ...prev, concierge_enabled: payload.concierge_enabled! } : prev,
              );
            }
          }
          return;
        }
        if (eventType === "call_signal") {
          const signal = data as ArrivalCallSignalEvent | null;
          if (!signal || signal.sender_role !== "staff") return;
          void rtcManagerRef.current?.handleSignal(signal);
        }
      },
    });
    return () => {
      controller.abort();
    };
  }, [arrivalToken, session?.state, mergeMessages]);

  // Fallback low-frequency sync for messages while session is active.
  useEffect(() => {
    if (!arrivalToken || !session || session.state === "expired") return;
    const poll = async () => {
      try {
        const afterId = lastMessageIdRef.current;
        const url =
          afterId > 0
            ? `/api/public/arrival/messages?after_id=${afterId}`
            : "/api/public/arrival/messages";
        const response = await fetch(url, {
          method: "GET",
          headers: {
            "X-Arrival-Token": arrivalToken,
          },
        });
        if (!response.ok) return;
        const incoming = (await response.json()) as ArrivalMessage[];
        mergeMessages(incoming);
      } catch {
        // Transient polling failures will retry on the next interval.
      }
    };
    const timer = window.setInterval(() => {
      void poll();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [arrivalToken, session, mergeMessages]);

  const handleStartCall = async () => {
    if (!rtcManagerRef.current) return;
    setCallNotice(null);
    try {
      await rtcManagerRef.current.startCall();
    } catch (err) {
      setCallNotice(err instanceof Error ? err.message : "Could not start audio call.");
    }
  };

  const handleAnswerCall = async () => {
    if (!rtcManagerRef.current) return;
    setCallNotice(null);
    try {
      await rtcManagerRef.current.answerCall();
    } catch (err) {
      setCallNotice(err instanceof Error ? err.message : "Could not answer audio call.");
    }
  };

  const handleHangupCall = async () => {
    if (!rtcManagerRef.current) return;
    await rtcManagerRef.current.hangup(true);
  };

  const handleToggleMute = () => {
    const nextMuted = !callMuted;
    setCallMuted(nextMuted);
    rtcManagerRef.current?.setMuted(nextMuted);
  };

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length]);

  const handleCheckIn = async () => {
    if (!arrivalToken || checkingIn) return;
    setCheckingIn(true);
    try {
      const response = await fetch("/api/public/arrival/arrive", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
      });
      if (!response.ok) {
        setError("Unable to confirm your arrival. Please let reception know.");
        return;
      }
      const result = (await response.json()) as { status: string; arrived_at: string };
      setSession((prev) =>
        prev
          ? {
              ...prev,
              state: prev.acknowledged_at ? "acknowledged" : "arrived",
              arrived_at: result.arrived_at,
            }
          : prev,
      );
      setError(null);
    } catch {
      setError("Network error while confirming your arrival.");
    } finally {
      setCheckingIn(false);
    }
  };

  const handleSendMessage = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!arrivalToken || !trimmed || sending) return;
    setSending(true);
    setConciergeNotice(null);
    try {
      const response = await fetch("/api/public/arrival/messages", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
        body: JSON.stringify({ body: trimmed }),
      });

      if (response.status === 503) {
        setDraft("");
        setConciergeNotice(
          "Waiting concierge is temporarily unavailable, but your message was delivered to staff.",
        );
        const refreshResp = await fetch("/api/public/arrival/messages", {
          method: "GET",
          headers: { "X-Arrival-Token": arrivalToken },
        });
        if (refreshResp.ok) {
          const refreshed = (await refreshResp.json()) as ArrivalMessage[];
          mergeMessages(refreshed);
        }
        return;
      }

      if (!response.ok) {
        setConciergeNotice("Could not send your message. Please try again.");
        return;
      }

      const data = (await response.json()) as PostArrivalMessageResponse;
      const toMerge: ArrivalMessage[] = [data.customer_message];
      if (data.concierge_reply) {
        toMerge.push(data.concierge_reply);
      }
      mergeMessages(toMerge);
      setDraft("");
    } catch {
      setConciergeNotice("Network error while sending your message.");
    } finally {
      setSending(false);
    }
  };

  if (!arrivalToken) {
    return (
      <main className="min-h-svh bg-muted/30 flex items-center justify-center p-4">
        <Card className="w-full max-w-md shadow-sm">
          <CardHeader className="text-center space-y-2">
            <div className="mx-auto w-11 h-11 rounded-full bg-amber-500/10 text-amber-600 flex items-center justify-center">
              <AlertCircle className="w-6 h-6" />
            </div>
            <CardTitle className="text-xl">Invalid or missing arrival link</CardTitle>
          </CardHeader>
          <CardContent className="text-center text-sm text-muted-foreground space-y-2">
            <p>
              Please open the arrival check-in link from your appointment reminder message to check
              in and chat with the team.
            </p>
          </CardContent>
        </Card>
      </main>
    );
  }

  if (loading) {
    return (
      <main className="min-h-svh bg-muted/30 flex items-center justify-center p-4">
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
          <div className="h-4 w-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
          <span>Loading your arrival details...</span>
        </div>
      </main>
    );
  }

  if (error || !session) {
    return (
      <main className="min-h-svh bg-muted/30 flex items-center justify-center p-4">
        <Card className="w-full max-w-md shadow-sm">
          <CardHeader className="text-center space-y-2">
            <div className="mx-auto w-11 h-11 rounded-full bg-destructive/10 text-destructive flex items-center justify-center">
              <AlertCircle className="w-6 h-6" />
            </div>
            <CardTitle className="text-xl">Arrival link unavailable</CardTitle>
          </CardHeader>
          <CardContent className="text-center text-sm text-muted-foreground space-y-4">
            <p>{error || "This arrival session is no longer active."}</p>
          </CardContent>
        </Card>
      </main>
    );
  }

  const bookingTimeLabel = new Date(session.booking_start_time).toLocaleString([], {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

  return (
    <main className="min-h-svh bg-muted/30 py-6 px-4 flex justify-center">
      <audio ref={remoteAudioRef} autoPlay playsInline className="hidden" />
      <div className="w-full max-w-lg flex flex-col gap-4">
        {/* Appointment Summary & Check-in Card */}
        <Card className="shadow-sm overflow-hidden">
          <div
            className={`h-1.5 ${
              session.state === "acknowledged"
                ? "bg-emerald-500"
                : session.state === "arrived"
                  ? "bg-amber-500"
                  : "bg-primary"
            }`}
          />
          <CardHeader className="pb-3">
            <div className="flex items-start justify-between gap-2">
              <div>
                <p className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
                  {session.business_name}
                </p>
                <CardTitle className="text-xl mt-0.5">{session.service_name}</CardTitle>
              </div>
              {session.state === "acknowledged" ? (
                <Badge className="bg-emerald-600 text-white gap-1">
                  <UserCheck className="w-3 h-3" /> Staff Ready
                </Badge>
              ) : session.state === "arrived" ? (
                <Badge className="bg-amber-500 text-white gap-1">
                  <CheckCircle2 className="w-3 h-3" /> Checked In
                </Badge>
              ) : (
                <Badge variant="outline">Awaiting Check-In</Badge>
              )}
            </div>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5 text-sm rounded-lg border bg-muted/20 p-3">
              <div className="flex items-center gap-2">
                <CalendarClock className="w-4 h-4 text-muted-foreground shrink-0" />
                <span>{bookingTimeLabel}</span>
              </div>
              <div className="flex items-center gap-2">
                <Sparkles className="w-4 h-4 text-muted-foreground shrink-0" />
                <span>With {session.provider_name}</span>
              </div>
              {session.location_name && (
                <div className="flex items-center gap-2 sm:col-span-2">
                  <MapPin className="w-4 h-4 text-muted-foreground shrink-0" />
                  <span>{session.location_name}</span>
                </div>
              )}
            </div>

            {session.state === "invited" && (
              <Button
                type="button"
                size="lg"
                onClick={() => void handleCheckIn()}
                disabled={checkingIn}
                className="w-full font-semibold gap-2"
              >
                <CheckCircle2 className="w-4 h-4" />
                {checkingIn ? "Notifying team..." : "I'm Here — Notify Staff"}
              </Button>
            )}

            {session.state === "arrived" && (
              <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-900 dark:text-amber-200 flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 shrink-0 text-amber-600" />
                <span>
                  You&apos;re checked in! Our team has been notified and will be with you shortly.
                </span>
              </div>
            )}

            {session.state === "acknowledged" && (
              <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 p-3 text-sm text-emerald-900 dark:text-emerald-200 flex items-center gap-2">
                <UserCheck className="w-4 h-4 shrink-0 text-emerald-600" />
                <span>Your specialist has acknowledged your arrival.</span>
              </div>
            )}

            {/* Anonymized Audio Call Bar */}
            <div className="rounded-lg border bg-muted/20 p-3 flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 text-xs">
                <Phone className="w-4 h-4 text-primary shrink-0" />
                <div>
                  <p className="font-semibold text-foreground">
                    {callState === "ringing"
                      ? "Incoming call from reception"
                      : callState === "calling"
                        ? "Calling reception..."
                        : callState === "connecting"
                          ? "Connecting audio..."
                          : callState === "connected"
                            ? "Connected to reception (audio only)"
                            : "Private Audio Call"}
                  </p>
                  <p className="text-[11px] text-muted-foreground">
                    Browser audio call — your phone number stays private.
                  </p>
                </div>
              </div>

              <div className="flex items-center gap-1.5">
                {callState === "ringing" ? (
                  <>
                    <Button
                      type="button"
                      size="sm"
                      onClick={() => void handleAnswerCall()}
                      className="h-8 bg-emerald-600 hover:bg-emerald-700 text-white gap-1 text-xs"
                    >
                      <PhoneIncoming className="w-3.5 h-3.5" /> Answer
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="destructive"
                      onClick={() => void handleHangupCall()}
                      className="h-8 gap-1 text-xs"
                    >
                      <PhoneOff className="w-3.5 h-3.5" /> Decline
                    </Button>
                  </>
                ) : callState === "calling" ||
                  callState === "connecting" ||
                  callState === "connected" ? (
                  <>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      onClick={handleToggleMute}
                      className="h-8 gap-1 text-xs"
                    >
                      {callMuted ? <MicOff className="w-3.5 h-3.5" /> : <Mic className="w-3.5 h-3.5" />}
                      {callMuted ? "Unmute" : "Mute"}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="destructive"
                      onClick={() => void handleHangupCall()}
                      className="h-8 gap-1 text-xs"
                    >
                      <PhoneOff className="w-3.5 h-3.5" /> Hang Up
                    </Button>
                  </>
                ) : (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => void handleStartCall()}
                    className="h-8 gap-1 text-xs"
                  >
                    <Phone className="w-3.5 h-3.5" /> Call Staff
                  </Button>
                )}
              </div>
              {callNotice && (
                <p className="w-full text-[11px] text-destructive mt-1">{callNotice}</p>
              )}
            </div>
          </CardContent>
        </Card>

        {/* Live Arrival Chat & Waiting Concierge */}
        <Card className="shadow-sm flex flex-col">
          <CardHeader className="pb-2 border-b flex flex-row items-center justify-between">
            <div className="flex items-center gap-2">
              <MessageSquare className="w-4 h-4 text-primary" />
              <CardTitle className="text-base">Arrival Chat</CardTitle>
            </div>
            {session.concierge_enabled && session.state !== "acknowledged" ? (
              <Badge variant="outline" className="text-[11px] gap-1">
                <Bot className="w-3 h-3 text-primary" /> Waiting Concierge Active
              </Badge>
            ) : (
              <Badge variant="outline" className="text-[11px] gap-1">
                <UserCheck className="w-3 h-3 text-emerald-600" /> Direct to Staff
              </Badge>
            )}
          </CardHeader>
          <CardContent className="p-4 flex flex-col gap-3">
            <div className="max-h-80 min-h-40 overflow-y-auto space-y-2.5 pr-1">
              {messages.length === 0 ? (
                <p className="text-xs text-muted-foreground text-center py-8">
                  Need parking directions, running a few minutes late, or have a quick question?
                  Send a message below.
                </p>
              ) : (
                messages.map((msg) => {
                  const isCustomer = msg.sender_type === "customer";
                  const label =
                    msg.sender_type === "customer"
                      ? "You"
                      : msg.sender_type === "staff"
                        ? "Staff"
                        : msg.sender_type === "concierge"
                          ? "Waiting Concierge"
                          : "Update";
                  return (
                    <div
                      key={msg.id}
                      className={`flex flex-col ${isCustomer ? "items-end" : "items-start"}`}
                    >
                      <span className="text-[10px] text-muted-foreground mb-0.5 px-1">
                        {label} ·{" "}
                        {new Date(msg.created_at).toLocaleTimeString([], {
                          hour: "2-digit",
                          minute: "2-digit",
                        })}
                      </span>
                      <div
                        className={`max-w-[85%] rounded-2xl px-3.5 py-2 text-sm whitespace-pre-wrap ${
                          isCustomer
                            ? "bg-primary text-primary-foreground rounded-br-sm"
                            : msg.sender_type === "staff"
                              ? "bg-emerald-600 text-white rounded-bl-sm"
                              : "bg-muted text-foreground border rounded-bl-sm"
                        }`}
                      >
                        {msg.body}
                      </div>
                    </div>
                  );
                })
              )}
              <div ref={chatEndRef} />
            </div>

            {conciergeNotice && (
              <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200 flex items-center gap-2">
                <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                <span>{conciergeNotice}</span>
              </div>
            )}

            <form onSubmit={(e) => void handleSendMessage(e)} className="flex items-center gap-2 pt-1">
              <input
                type="text"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                maxLength={2000}
                placeholder="Send a message while you wait..."
                disabled={sending}
                className="flex-1 h-10 rounded-xl border bg-background px-3 text-sm focus:outline-none focus:ring-2 focus:ring-primary/40"
              />
              <Button
                type="submit"
                size="sm"
                disabled={sending || !draft.trim()}
                className="h-10 px-3.5 gap-1.5"
              >
                <Send className="w-3.5 h-3.5" />
                <span>{sending ? "Sending" : "Send"}</span>
              </Button>
            </form>
          </CardContent>
        </Card>
      </div>
    </main>
  );
}
