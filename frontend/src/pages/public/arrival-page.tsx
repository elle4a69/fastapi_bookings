import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { useLocation, useParams } from "react-router-dom";
import {
  AlertCircle,
  Bot,
  Calendar,
  CalendarClock,
  CheckCircle2,
  ExternalLink,
  Lock,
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
  X,
  XCircle,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { connectHeaderSse, type ArrivalCallState } from "@/lib/arrival-webrtc";

interface ArrivalMessage {
  id: number;
  sender_type: "customer" | "staff" | "concierge" | "system";
  body: string;
  media_rel_path?: string | null;
  media_url?: string | null;
  created_at: string;
}

interface ArrivalCallSession {
  id: number;
  arrival_session_id: number;
  caller: "staff" | "customer";
  status: "ringing" | "connected" | "ended" | "declined" | "missed";
  offer_sdp: string | null;
  answer_sdp: string | null;
  client_candidates: RTCIceCandidateInit[];
  provider_candidates: RTCIceCandidateInit[];
  sms_wake_sent: boolean;
  ice_servers: RTCIceServer[];
  force_relay: boolean;
}

interface PublicArrivalSession {
  business_name: string;
  service_name: string;
  provider_name: string;
  location_name: string | null;
  booking_start_time: string;
  booking_end_time?: string | null;
  state: "invited" | "arrived" | "acknowledged" | "expired" | "closed";
  arrived_at: string | null;
  acknowledged_at: string | null;
  concierge_enabled: boolean;
  arrival_address: string;
  arrival_parking_instructions: string;
  arrival_google_maps_url: string;
  arrival_welcome_message: string;
  parking_image_url: string | null;
  window_open: boolean;
  window_opens_at: string | null;
  window_closes_at: string | null;
  window_reason: string | null;
  can_check_in: boolean;
  can_chat: boolean;
  can_call: boolean;
  can_reschedule: boolean;
  can_cancel: boolean;
  already_rescheduled: boolean;
  voice_call_enabled: boolean;
  arrival_chat_enabled: boolean;
  require_checkin_for_chat_and_call: boolean;
  webrtc_ice_servers: RTCIceServer[];
  webrtc_force_relay: boolean;
  active_call: ArrivalCallSession | null;
  messages: ArrivalMessage[];
}

interface PostArrivalMessageResponse {
  customer_message: ArrivalMessage;
  concierge_reply: ArrivalMessage | null;
  concierge_status: "replied" | "disabled" | "acknowledged" | "scheduled";
}

interface SlotItem {
  start: string;
  end: string;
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
  const location = useLocation();
  const isCallWakeMode = location.pathname.startsWith("/call");

  const [arrivalToken] = useState<string | null>(() => extractTokenFromLocation(pathToken));
  const [session, setSession] = useState<PublicArrivalSession | null>(null);
  const [messages, setMessages] = useState<ArrivalMessage[]>([]);
  const [loading, setLoading] = useState<boolean>(() => Boolean(arrivalToken));
  const [error, setError] = useState<string | null>(null);
  const [checkingIn, setCheckingIn] = useState(false);
  const [checkInError, setCheckInError] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [chatNotice, setChatNotice] = useState<string | null>(null);

  // Stateful WebRTC Call state
  const [callState, setCallState] = useState<ArrivalCallState>("idle");
  const [activeCallId, setActiveCallId] = useState<number | null>(null);
  const [callMuted, setCallMuted] = useState(false);
  const [callNotice, setCallNotice] = useState<string | null>(null);

  // Zero-login Reschedule & Cancel modal state
  const [showRescheduleModal, setShowRescheduleModal] = useState(false);
  const [rescheduleDate, setRescheduleDate] = useState<string>(() =>
    new Date().toISOString().slice(0, 10),
  );
  const [availableSlots, setAvailableSlots] = useState<SlotItem[]>([]);
  const [loadingSlots, setLoadingSlots] = useState(false);
  const [selectedSlotStart, setSelectedSlotStart] = useState<string | null>(null);
  const [rescheduling, setRescheduling] = useState(false);
  const [rescheduleError, setRescheduleError] = useState<string | null>(null);

  const [showCancelModal, setShowCancelModal] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [cancelledSuccess, setCancelledSuccess] = useState(false);

  const lastMessageIdRef = useRef<number>(0);
  const chatEndRef = useRef<HTMLDivElement | null>(null);
  const activeCallIdRef = useRef<number | null>(null);
  const peerRef = useRef<RTCPeerConnection | null>(null);
  const localStreamRef = useRef<MediaStream | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);
  const appliedCandidatesCountRef = useRef<number>(0);
  const autoAnswerAttemptedRef = useRef<boolean>(false);

  useEffect(() => {
    activeCallIdRef.current = activeCallId;
  }, [activeCallId]);

  const cleanupWebRtc = useCallback((nextState: ArrivalCallState = "idle") => {
    if (peerRef.current) {
      try {
        peerRef.current.onicecandidate = null;
        peerRef.current.ontrack = null;
        peerRef.current.onconnectionstatechange = null;
        peerRef.current.close();
      } catch {
        // Ignore teardown errors
      }
      peerRef.current = null;
    }
    if (localStreamRef.current) {
      for (const track of localStreamRef.current.getTracks()) {
        track.stop();
      }
      localStreamRef.current = null;
    }
    if (remoteAudioRef.current) {
      remoteAudioRef.current.srcObject = null;
    }
    appliedCandidatesCountRef.current = 0;
    setCallMuted(false);
    setCallState(nextState);
    if (nextState === "idle" || nextState === "ended") {
      setActiveCallId(null);
      activeCallIdRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      cleanupWebRtc("idle");
    };
  }, [cleanupWebRtc]);

  // Immediately strip any capability token from the visible URL path or fragment.
  useEffect(() => {
    if (typeof window === "undefined") return;
    const cleanPath = isCallWakeMode ? "/call" : "/arrive";
    if (window.location.pathname !== cleanPath || window.location.hash) {
      window.history.replaceState(null, "", cleanPath);
    }
  }, [isCallWakeMode]);

  const createPeerConnection = useCallback(
    (iceServers: RTCIceServer[], forceRelay: boolean) => {
      const peer = new RTCPeerConnection({
        iceServers:
          iceServers && iceServers.length > 0
            ? iceServers
            : [{ urls: "stun:stun.l.google.com:19302" }],
        iceTransportPolicy: forceRelay ? "relay" : "all",
      });
      peer.onicecandidate = (event) => {
        const cid = activeCallIdRef.current;
        if (!event.candidate || !cid || !arrivalToken) return;
        void fetch(`/api/public/arrival/call/${cid}/candidate`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Arrival-Token": arrivalToken,
          },
          body: JSON.stringify({ candidate: event.candidate.toJSON() }),
        }).catch(() => {});
      };
      peer.ontrack = (event) => {
        const [stream] = event.streams;
        if (stream && remoteAudioRef.current) {
          remoteAudioRef.current.srcObject = stream;
        }
      };
      peer.onconnectionstatechange = () => {
        if (peer.connectionState === "connected") {
          setCallState("connected");
          setCallNotice(null);
        } else if (peer.connectionState === "connecting") {
          setCallState("connecting");
        } else if (
          peer.connectionState === "failed" ||
          peer.connectionState === "disconnected" ||
          peer.connectionState === "closed"
        ) {
          cleanupWebRtc("ended");
        }
      };
      return peer;
    },
    [arrivalToken, cleanupWebRtc],
  );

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

  const answerIncomingCall = useCallback(
    async (incoming: ArrivalCallSession, fallbackIce: RTCIceServer[], fallbackRelay: boolean) => {
      if (!arrivalToken || !incoming.offer_sdp) return;
      setActiveCallId(incoming.id);
      activeCallIdRef.current = incoming.id;
      setCallState("connecting");
      setCallNotice(null);
      try {
        if (!navigator.mediaDevices?.getUserMedia) {
          throw new Error("Microphone access is not available in this browser.");
        }
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
        localStreamRef.current = stream;
        const peer = createPeerConnection(
          incoming.ice_servers?.length ? incoming.ice_servers : fallbackIce,
          incoming.force_relay ?? fallbackRelay,
        );
        peerRef.current = peer;
        for (const track of stream.getTracks()) {
          peer.addTrack(track, stream);
        }
        const offerDesc = JSON.parse(incoming.offer_sdp) as RTCSessionDescriptionInit;
        await peer.setRemoteDescription(new RTCSessionDescription(offerDesc));
        for (const cand of incoming.provider_candidates || []) {
          await peer.addIceCandidate(new RTCIceCandidate(cand));
        }
        appliedCandidatesCountRef.current = (incoming.provider_candidates || []).length;

        const answer = await peer.createAnswer();
        await peer.setLocalDescription(answer);
        const resp = await fetch(`/api/public/arrival/call/${incoming.id}/answer`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Arrival-Token": arrivalToken,
          },
          body: JSON.stringify({ answer_sdp: JSON.stringify(answer) }),
        });
        if (!resp.ok) {
          throw new Error("Could not answer call.");
        }
      } catch (err) {
        cleanupWebRtc("error");
        setCallNotice(err instanceof Error ? err.message : "Could not answer audio call.");
      }
    },
    [arrivalToken, cleanupWebRtc, createPeerConnection],
  );

  const syncCallFromSession = useCallback(
    async (data: PublicArrivalSession) => {
      const activeCall = data.active_call;
      if (!activeCall) {
        if (callState !== "idle") {
          cleanupWebRtc("idle");
        }
        return;
      }

      if (activeCall.status === "ringing" && activeCall.caller === "staff") {
        setActiveCallId(activeCall.id);
        activeCallIdRef.current = activeCall.id;
        setCallState("ringing");
        if (isCallWakeMode && !autoAnswerAttemptedRef.current) {
          autoAnswerAttemptedRef.current = true;
          await answerIncomingCall(
            activeCall,
            data.webrtc_ice_servers,
            data.webrtc_force_relay,
          );
        }
        return;
      }

      if (
        activeCall.status === "connected" &&
        activeCall.id === activeCallIdRef.current &&
        peerRef.current
      ) {
        if (activeCall.answer_sdp && !peerRef.current.remoteDescription) {
          try {
            const desc = JSON.parse(activeCall.answer_sdp) as RTCSessionDescriptionInit;
            await peerRef.current.setRemoteDescription(new RTCSessionDescription(desc));
            setCallState("connecting");
          } catch {
            // Ignore duplicate remote description
          }
        }
        const candidates = activeCall.provider_candidates || [];
        for (let i = appliedCandidatesCountRef.current; i < candidates.length; i += 1) {
          try {
            await peerRef.current.addIceCandidate(new RTCIceCandidate(candidates[i]));
          } catch {
            // Ignore stale candidate
          }
        }
        appliedCandidatesCountRef.current = candidates.length;
      }
    },
    [answerIncomingCall, callState, cleanupWebRtc, isCallWakeMode],
  );

  const loadSession = useCallback(
    async (silent = false) => {
      if (!arrivalToken) {
        setLoading(false);
        return;
      }
      if (!silent) {
        setLoading(true);
      }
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
        await syncCallFromSession(data);
      } catch {
        if (!silent) {
          setError("Network error while loading your arrival session.");
        }
      } finally {
        if (!silent) {
          setLoading(false);
        }
      }
    },
    [arrivalToken, syncCallFromSession],
  );

  useEffect(() => {
    if (!arrivalToken) return;
    void loadSession(false);
  }, [arrivalToken, loadSession]);

  // Header-authenticated SSE stream (X-Arrival-Token header only, never query params).
  useEffect(() => {
    if (!arrivalToken || !session || session.state === "expired" || session.state === "closed") {
      return;
    }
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
          void loadSession(true);
          return;
        }
        if (eventType === "arrival_acknowledged" || eventType === "arrival_closed") {
          void loadSession(true);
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
                media_rel_path: payload.media_rel_path,
                media_url: payload.media_url,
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
        if (eventType === "call_candidate") {
          const payload = data as {
            sender_role?: string;
            candidate?: RTCIceCandidateInit;
          } | null;
          if (
            payload?.sender_role === "staff" &&
            payload.candidate &&
            peerRef.current &&
            peerRef.current.remoteDescription
          ) {
            void peerRef.current
              .addIceCandidate(new RTCIceCandidate(payload.candidate))
              .catch(() => {});
          }
          return;
        }
        if (eventType === "call_updated") {
          const payload = data as { status?: string } | null;
          if (payload?.status && ["ended", "declined", "missed"].includes(payload.status)) {
            cleanupWebRtc("ended");
          }
          void loadSession(true);
        }
      },
    });
    return () => {
      controller.abort();
    };
  }, [arrivalToken, session?.state, mergeMessages, loadSession, cleanupWebRtc]);

  // Low-frequency fallback sync for messages
  useEffect(() => {
    if (!arrivalToken || !session || session.state === "expired" || session.state === "closed") {
      return;
    }
    const poll = async () => {
      try {
        const afterId = lastMessageIdRef.current;
        const url =
          afterId > 0
            ? `/api/public/arrival/messages?after_id=${afterId}`
            : "/api/public/arrival/messages";
        const response = await fetch(url, {
          method: "GET",
          headers: { "X-Arrival-Token": arrivalToken },
        });
        if (!response.ok) return;
        const incoming = (await response.json()) as ArrivalMessage[];
        mergeMessages(incoming);
      } catch {
        // Retry on next interval
      }
    };
    const timer = window.setInterval(() => {
      void poll();
    }, 15000);
    return () => window.clearInterval(timer);
  }, [arrivalToken, session, mergeMessages]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length]);

  const handleStartCall = async () => {
    if (!arrivalToken || !session) return;
    cleanupWebRtc("idle");
    setCallNotice(null);
    setCallState("calling");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Microphone access is not available in this browser.");
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      localStreamRef.current = stream;
      const peer = createPeerConnection(session.webrtc_ice_servers, session.webrtc_force_relay);
      peerRef.current = peer;
      for (const track of stream.getTracks()) {
        peer.addTrack(track, stream);
      }
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);

      const resp = await fetch("/api/public/arrival/call/offer", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
        body: JSON.stringify({ offer_sdp: JSON.stringify(offer) }),
      });
      if (!resp.ok) {
        const body = (await resp.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(body?.detail || "Could not start audio call.");
      }
      const created = (await resp.json()) as ArrivalCallSession;
      setActiveCallId(created.id);
      activeCallIdRef.current = created.id;
    } catch (err) {
      cleanupWebRtc("error");
      setCallNotice(err instanceof Error ? err.message : "Could not start audio call.");
    }
  };

  const handleAnswerCall = async () => {
    if (!session?.active_call) return;
    await answerIncomingCall(
      session.active_call,
      session.webrtc_ice_servers,
      session.webrtc_force_relay,
    );
  };

  const handleHangupCall = async () => {
    const cid = activeCallIdRef.current;
    const isDecline = callState === "ringing";
    cleanupWebRtc("idle");
    if (arrivalToken && cid) {
      try {
        await fetch(`/api/public/arrival/call/${cid}/${isDecline ? "decline" : "end"}`, {
          method: "POST",
          headers: { "X-Arrival-Token": arrivalToken },
        });
      } catch {
        // Best effort
      }
    }
  };

  const handleToggleMute = () => {
    const nextMuted = !callMuted;
    setCallMuted(nextMuted);
    if (localStreamRef.current) {
      for (const track of localStreamRef.current.getAudioTracks()) {
        track.enabled = !nextMuted;
      }
    }
  };

  const handleCheckIn = async () => {
    if (!arrivalToken || checkingIn) return;
    setCheckingIn(true);
    setCheckInError(null);
    try {
      const response = await fetch("/api/public/arrival/arrive", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
      });
      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { detail?: string } | null;
        setCheckInError(
          body?.detail || "Unable to confirm your arrival right now. Please try again.",
        );
        return;
      }
      await loadSession(true);
    } catch {
      setCheckInError("Network error while confirming your arrival.");
    } finally {
      setCheckingIn(false);
    }
  };

  const handleSendMessage = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!arrivalToken || !trimmed || sending) return;
    setSending(true);
    setChatNotice(null);
    try {
      const response = await fetch("/api/public/arrival/messages", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
        body: JSON.stringify({ body: trimmed }),
      });

      if (!response.ok) {
        const body = (await response.json().catch(() => null)) as { detail?: string } | null;
        setChatNotice(body?.detail || "Could not send your message. Please try again.");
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
      setChatNotice("Network error while sending your message.");
    } finally {
      setSending(false);
    }
  };

  const fetchSlotsForDate = useCallback(
    async (dateStr: string) => {
      if (!arrivalToken) return;
      setLoadingSlots(true);
      setRescheduleError(null);
      setSelectedSlotStart(null);
      try {
        const resp = await fetch(
          `/api/public/arrival/slots?date=${encodeURIComponent(dateStr)}`,
          {
            method: "GET",
            headers: { "X-Arrival-Token": arrivalToken },
          },
        );
        if (!resp.ok) {
          throw new Error("Could not load available times for this date.");
        }
        const data = (await resp.json()) as { slots: SlotItem[] };
        setAvailableSlots(data.slots || []);
      } catch (err) {
        setRescheduleError(
          err instanceof Error ? err.message : "Unable to load available times.",
        );
        setAvailableSlots([]);
      } finally {
        setLoadingSlots(false);
      }
    },
    [arrivalToken],
  );

  useEffect(() => {
    if (showRescheduleModal) {
      void fetchSlotsForDate(rescheduleDate);
    }
  }, [showRescheduleModal, rescheduleDate, fetchSlotsForDate]);

  const handleConfirmReschedule = async () => {
    if (!arrivalToken || !selectedSlotStart || rescheduling) return;
    setRescheduling(true);
    setRescheduleError(null);
    try {
      const resp = await fetch("/api/public/arrival/reschedule", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Arrival-Token": arrivalToken,
        },
        body: JSON.stringify({ new_start: selectedSlotStart }),
      });
      if (!resp.ok) {
        const body = (await resp.json().catch(() => null)) as { detail?: string } | null;
        throw new Error(body?.detail || "Unable to reschedule this appointment.");
      }
      setShowRescheduleModal(false);
      await loadSession(false);
    } catch (err) {
      setRescheduleError(err instanceof Error ? err.message : "Reschedule failed.");
    } finally {
      setRescheduling(false);
    }
  };

  const handleConfirmCancel = async () => {
    if (!arrivalToken || cancelling) return;
    setCancelling(true);
    try {
      const resp = await fetch("/api/public/arrival/cancel", {
        method: "POST",
        headers: { "X-Arrival-Token": arrivalToken },
      });
      if (!resp.ok) {
        const body = (await resp.json().catch(() => null)) as { detail?: string } | null;
        setError(body?.detail || "Unable to cancel this appointment.");
        setShowCancelModal(false);
        return;
      }
      setShowCancelModal(false);
      setCancelledSuccess(true);
      setSession(null);
    } catch {
      setError("Network error while cancelling your appointment.");
      setShowCancelModal(false);
    } finally {
      setCancelling(false);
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
              in and chat.
            </p>
          </CardContent>
        </Card>
      </main>
    );
  }

  if (cancelledSuccess) {
    return (
      <main className="min-h-svh bg-muted/30 flex items-center justify-center p-4">
        <Card className="w-full max-w-md shadow-sm">
          <CardHeader className="text-center space-y-2">
            <div className="mx-auto w-11 h-11 rounded-full bg-emerald-500/10 text-emerald-600 flex items-center justify-center">
              <CheckCircle2 className="w-6 h-6" />
            </div>
            <CardTitle className="text-xl">Appointment Cancelled</CardTitle>
          </CardHeader>
          <CardContent className="text-center text-sm text-muted-foreground">
            <p>Your appointment has been cancelled and this arrival link has been closed.</p>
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

  const windowOpensLabel = session.window_opens_at
    ? new Date(session.window_opens_at).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      })
    : null;

  return (
    <main className="min-h-svh bg-muted/30 py-6 px-4 flex justify-center">
      <audio ref={remoteAudioRef} autoPlay playsInline className="hidden" />
      <div className="w-full max-w-lg flex flex-col gap-4">
        {/* Appointment Summary, Venue Instructions & Check-in Card */}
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
                  <UserCheck className="w-3 h-3" /> Ready Soon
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
              {(session.arrival_address || session.location_name) && (
                <div className="flex items-start justify-between gap-2 sm:col-span-2 pt-1 border-t">
                  <div className="flex items-start gap-2">
                    <MapPin className="w-4 h-4 text-muted-foreground shrink-0 mt-0.5" />
                    <span>{session.arrival_address || session.location_name}</span>
                  </div>
                  {session.arrival_google_maps_url && (
                    <a
                      href={session.arrival_google_maps_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-xs font-medium text-primary hover:underline shrink-0"
                    >
                      Maps <ExternalLink className="w-3 h-3" />
                    </a>
                  )}
                </div>
              )}
            </div>

            {/* Welcome Message, Parking Instructions & Parking Photo */}
            {session.arrival_welcome_message && (
              <div className="rounded-lg border bg-primary/5 border-primary/20 p-3 text-sm text-foreground">
                {session.arrival_welcome_message}
              </div>
            )}

            {(session.arrival_parking_instructions || session.parking_image_url) && (
              <div className="rounded-lg border bg-card p-3 space-y-2.5 text-sm">
                <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Parking &amp; Arrival Instructions
                </p>
                {session.arrival_parking_instructions && (
                  <p className="text-sm whitespace-pre-wrap text-foreground">
                    {session.arrival_parking_instructions}
                  </p>
                )}
                {session.parking_image_url && (
                  <img
                    src={session.parking_image_url}
                    alt="Parking and entrance guide"
                    className="w-full max-h-56 object-cover rounded-lg border"
                  />
                )}
              </div>
            )}

            {/* Check-in Button with Window Gating */}
            {session.state === "invited" && (
              <div className="space-y-2">
                <Button
                  type="button"
                  size="lg"
                  onClick={() => void handleCheckIn()}
                  disabled={checkingIn || !session.can_check_in}
                  className="w-full font-semibold gap-2"
                >
                  <CheckCircle2 className="w-4 h-4" />
                  {checkingIn
                    ? "Notifying..."
                    : !session.window_open && session.window_reason === "too_early"
                      ? `Check-In Opens at ${windowOpensLabel || "Appointment Window"}`
                      : !session.window_open && session.window_reason === "too_late"
                        ? "Check-In Window Closed"
                        : "I'm Here — Check In"}
                </Button>
                {checkInError && (
                  <p className="text-xs text-destructive text-center">{checkInError}</p>
                )}
              </div>
            )}

            {session.state === "arrived" && (
              <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-900 dark:text-amber-200 flex items-center gap-2">
                <CheckCircle2 className="w-4 h-4 shrink-0 text-amber-600" />
                <span>
                  You&apos;re checked in! Keep this window open — instructions will appear right
                  here shortly.
                </span>
              </div>
            )}

            {session.state === "acknowledged" && (
              <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 p-3 text-sm text-emerald-900 dark:text-emerald-200 flex items-center gap-2">
                <UserCheck className="w-4 h-4 shrink-0 text-emerald-600" />
                <span>Your arrival has been acknowledged.</span>
              </div>
            )}

            {/* Zero-Login Manage Booking (Reschedule / Cancel) */}
            {session.state === "invited" && (
              <div className="flex flex-wrap items-center justify-between gap-2 pt-1 border-t">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!session.can_reschedule}
                  onClick={() => setShowRescheduleModal(true)}
                  className="flex-1 h-9 text-xs gap-1.5"
                >
                  <Calendar className="w-3.5 h-3.5" />
                  {session.already_rescheduled ? "Already Rescheduled" : "Reschedule"}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!session.can_cancel}
                  onClick={() => setShowCancelModal(true)}
                  className="flex-1 h-9 text-xs gap-1.5 text-destructive hover:text-destructive"
                >
                  <XCircle className="w-3.5 h-3.5" /> Cancel Booking
                </Button>
              </div>
            )}

            {/* Anonymized Audio Call Bar */}
            {session.voice_call_enabled && (
              <div className="rounded-lg border bg-muted/20 p-3 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-xs">
                  <Phone className="w-4 h-4 text-primary shrink-0" />
                  <div>
                    <p className="font-semibold text-foreground">
                      {callState === "ringing"
                        ? "Incoming Private Call"
                        : callState === "calling"
                          ? "Calling..."
                          : callState === "connecting"
                            ? "Connecting audio..."
                            : callState === "connected"
                              ? "Connected (audio only)"
                              : "Private Audio Call"}
                    </p>
                    <p className="text-[11px] text-muted-foreground">
                      {!session.can_call && session.state === "invited"
                        ? "Check in above to unlock private calling."
                        : "Browser audio call — your phone number stays private."}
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
                        {callMuted ? (
                          <MicOff className="w-3.5 h-3.5" />
                        ) : (
                          <Mic className="w-3.5 h-3.5" />
                        )}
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
                      disabled={!session.can_call}
                      onClick={() => void handleStartCall()}
                      className="h-8 gap-1 text-xs"
                    >
                      {!session.can_call ? (
                        <Lock className="w-3.5 h-3.5" />
                      ) : (
                        <Phone className="w-3.5 h-3.5" />
                      )}
                      Call
                    </Button>
                  )}
                </div>
                {callNotice && (
                  <p className="w-full text-[11px] text-destructive mt-1">{callNotice}</p>
                )}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Live Arrival Chat */}
        {session.arrival_chat_enabled && (
          <Card className="shadow-sm flex flex-col">
            <CardHeader className="pb-2 border-b flex flex-row items-center justify-between">
              <div className="flex items-center gap-2">
                <MessageSquare className="w-4 h-4 text-primary" />
                <CardTitle className="text-base">Arrival Chat</CardTitle>
              </div>
              {session.concierge_enabled && session.state !== "acknowledged" ? (
                <Badge variant="outline" className="text-[11px] gap-1">
                  <Bot className="w-3 h-3 text-primary" /> Live
                </Badge>
              ) : (
                <Badge variant="outline" className="text-[11px] gap-1">
                  <UserCheck className="w-3 h-3 text-emerald-600" /> Connected
                </Badge>
              )}
            </CardHeader>
            <CardContent className="p-4 flex flex-col gap-3">
              {!session.can_chat && session.require_checkin_for_chat_and_call ? (
                <div className="rounded-lg border border-dashed bg-muted/20 p-6 text-center space-y-1.5">
                  <Lock className="w-5 h-5 text-muted-foreground mx-auto" />
                  <p className="text-sm font-medium text-foreground">Chat unlocks after check-in</p>
                  <p className="text-xs text-muted-foreground">
                    Tap &ldquo;I&apos;m Here — Check In&rdquo; above once you arrive to start
                    messaging.
                  </p>
                </div>
              ) : (
                <>
                  <div className="max-h-80 min-h-40 overflow-y-auto space-y-2.5 pr-1">
                    {messages.length === 0 ? (
                      <p className="text-xs text-muted-foreground text-center py-8">
                        Need parking directions, running a few minutes late, or have a quick
                        question? Send a message below.
                      </p>
                    ) : (
                      messages.map((msg) => {
                        const isCustomer = msg.sender_type === "customer";
                        const label =
                          msg.sender_type === "customer"
                            ? "You"
                            : msg.sender_type === "staff"
                              ? session.provider_name
                              : msg.sender_type === "concierge"
                                ? session.provider_name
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
                              className={`max-w-[85%] rounded-2xl px-3.5 py-2 text-sm whitespace-pre-wrap space-y-1.5 ${
                                isCustomer
                                  ? "bg-primary text-primary-foreground rounded-br-sm"
                                  : msg.sender_type === "staff"
                                    ? "bg-emerald-600 text-white rounded-bl-sm"
                                    : "bg-muted text-foreground border rounded-bl-sm"
                              }`}
                            >
                              <div>{msg.body}</div>
                              {msg.media_url && (
                                <img
                                  src={msg.media_url}
                                  alt="Photo"
                                  className="rounded-lg max-h-52 object-cover border border-white/20"
                                />
                              )}
                            </div>
                          </div>
                        );
                      })
                    )}
                    <div ref={chatEndRef} />
                  </div>

                  {chatNotice && (
                    <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200 flex items-center gap-2">
                      <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                      <span>{chatNotice}</span>
                    </div>
                  )}

                  <form
                    onSubmit={(e) => void handleSendMessage(e)}
                    className="flex items-center gap-2 pt-1"
                  >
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
                </>
              )}
            </CardContent>
          </Card>
        )}
      </div>

      {/* Zero-Login Reschedule Modal */}
      {showRescheduleModal && (
        <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
          <Card className="w-full max-w-md shadow-lg">
            <CardHeader className="pb-2 flex flex-row items-center justify-between">
              <CardTitle className="text-base">Reschedule Appointment</CardTitle>
              <Button
                type="button"
                size="xs"
                variant="ghost"
                onClick={() => setShowRescheduleModal(false)}
                className="h-7 w-7 p-0"
              >
                <X className="w-4 h-4" />
              </Button>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="space-y-1">
                <label className="text-xs font-medium text-muted-foreground">Choose a Date</label>
                <input
                  type="date"
                  value={rescheduleDate}
                  min={new Date().toISOString().slice(0, 10)}
                  onChange={(e) => setRescheduleDate(e.target.value)}
                  className="w-full h-9 rounded-lg border bg-background px-3 text-sm"
                />
              </div>

              <div className="space-y-1.5">
                <label className="text-xs font-medium text-muted-foreground">
                  Available Times
                </label>
                {loadingSlots ? (
                  <p className="text-xs text-muted-foreground py-4 text-center">
                    Loading available times...
                  </p>
                ) : availableSlots.length === 0 ? (
                  <p className="text-xs text-muted-foreground py-4 text-center">
                    No available slots on this date. Please pick another day.
                  </p>
                ) : (
                  <div className="grid grid-cols-3 gap-1.5 max-h-48 overflow-y-auto">
                    {availableSlots.map((slot) => {
                      const label = new Date(slot.start).toLocaleTimeString([], {
                        hour: "2-digit",
                        minute: "2-digit",
                      });
                      const isPicked = selectedSlotStart === slot.start;
                      return (
                        <Button
                          key={slot.start}
                          type="button"
                          size="xs"
                          variant={isPicked ? "default" : "outline"}
                          onClick={() => setSelectedSlotStart(slot.start)}
                          className="h-8 text-xs"
                        >
                          {label}
                        </Button>
                      );
                    })}
                  </div>
                )}
              </div>

              {rescheduleError && <p className="text-xs text-destructive">{rescheduleError}</p>}

              <div className="flex justify-end gap-2 pt-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setShowRescheduleModal(false)}
                >
                  Cancel
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={!selectedSlotStart || rescheduling}
                  onClick={() => void handleConfirmReschedule()}
                >
                  {rescheduling ? "Updating..." : "Confirm New Time"}
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Zero-Login Cancel Confirmation Modal */}
      {showCancelModal && (
        <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
          <Card className="w-full max-w-sm shadow-lg">
            <CardHeader className="pb-2">
              <CardTitle className="text-base">Cancel Appointment?</CardTitle>
            </CardHeader>
            <CardContent className="space-y-4 text-sm text-muted-foreground">
              <p>
                Are you sure you want to cancel your appointment for{" "}
                <strong className="text-foreground">{bookingTimeLabel}</strong>? This action
                cannot be undone.
              </p>
              <div className="flex justify-end gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setShowCancelModal(false)}
                >
                  Keep Booking
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={cancelling}
                  onClick={() => void handleConfirmCancel()}
                >
                  {cancelling ? "Cancelling..." : "Yes, Cancel"}
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}
    </main>
  );
}
