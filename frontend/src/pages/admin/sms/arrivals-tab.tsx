import { useState, useEffect, useRef, useCallback, type ChangeEvent, type FormEvent } from "react";
import { useSearchParams } from "react-router-dom";
import {
  AlertCircle,
  Bell,
  BellOff,
  BellRing,
  Bot,
  CheckCircle2,
  Clock,
  DoorOpen,
  Image as ImageIcon,
  ImagePlus,
  MessageSquare,
  Mic,
  MicOff,
  Pencil,
  Phone,
  PhoneIncoming,
  PhoneOff,
  RefreshCw,
  Save,
  Send,
  ShieldAlert,
  Trash2,
  UserCheck,
  X,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";
import { apiClient, authenticatedAdminFetch, getAuthenticatedAdminHeaders } from "@/lib/api";
import {
  arrivalBadgeClassName,
  getArrivalStatusBadges,
} from "@/lib/arrival-status-badges";
import {
  enterCallAudioMode,
  exitCallAudioMode,
  refreshVoiceTrigger,
} from "@/lib/android-bridge";
import { connectHeaderSse, type ArrivalCallState } from "@/lib/arrival-webrtc";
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
  state: "invited" | "arrived" | "acknowledged" | "expired" | "closed";
  confirmed_arrived?: boolean;
  arrived_at: string | null;
  acknowledged_at: string | null;
  created_at: string;
  expires_at: string;
  booking_time: string;
  room_details_sent_at?: string | null;
  booking_end_alarm_at?: string | null;
  booking_end_alarm_active?: boolean;
  booking_end_alarm_acked_at?: string | null;
  followup_alert_active?: boolean;
  followup_reason?: string | null;
  voice_guard_until?: string | null;
  closed_at?: string | null;
  deferred_loud_alert_at?: string | null;
}

export interface ArrivalChatMessage {
  id: number;
  sender_type: "customer" | "staff" | "concierge" | "system";
  body: string;
  media_rel_path?: string | null;
  media_url?: string | null;
  created_at: string;
}

export interface ArrivalQuickReplyItem {
  slot: number;
  label: string;
  message: string;
  has_image: boolean;
  image_url: string | null;
  is_room_details: boolean;
}

export interface ArrivalCallSessionItem {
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
  created_at: string;
  answered_at: string | null;
  ended_at: string | null;
  updated_at: string;
}

export interface ArrivalDetailItem extends ArrivalSessionItem {
  concierge_enabled: boolean;
  last_customer_activity_at: string | null;
  service_name: string | null;
  provider_name: string | null;
  location_name: string | null;
  client_name: string | null;
  quick_replies: ArrivalQuickReplyItem[];
  webrtc_ice_servers: RTCIceServer[];
  webrtc_force_relay: boolean;
  active_call: ArrivalCallSessionItem | null;
  messages: ArrivalChatMessage[];
}

export function SmsArrivalsTab() {
  const [searchParams] = useSearchParams();
  const [arrivals, setArrivals] = useState<ArrivalSessionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [acknowledgedIds, setAcknowledgedIds] = useState<number[]>([]);
  const [selectedArrivalId, setSelectedArrivalId] = useState<number | null>(null);
  const [selectedDetail, setSelectedDetail] = useState<ArrivalDetailItem | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [replyDraft, setReplyDraft] = useState("");
  const [sendingReply, setSendingReply] = useState(false);
  const [uploadingMms, setUploadingMms] = useState(false);
  const [editingQuickReplies, setEditingQuickReplies] = useState(false);
  const [quickReplyDrafts, setQuickReplyDrafts] = useState<
    Array<{ slot: number; label: string; message: string; has_image: boolean }>
  >([]);
  const [savingQuickReplies, setSavingQuickReplies] = useState(false);
  const [quickReplyImageBusySlot, setQuickReplyImageBusySlot] = useState<number | null>(null);
  const mmsFileInputRef = useRef<HTMLInputElement | null>(null);
  const [closingSession, setClosingSession] = useState(false);
  const [ackingEndWarning, setAckingEndWarning] = useState(false);
  const [pushSupported] = useState<boolean>(() => isWebPushSupported());
  const [pushSubscribed, setPushSubscribed] = useState(false);
  const [pushBusy, setPushBusy] = useState(false);

  // Stateful WebRTC Call state (backed by SmsArrivalCallSession)
  const [callState, setCallState] = useState<ArrivalCallState>("idle");
  const [callArrivalId, setCallArrivalId] = useState<number | null>(null);
  const [activeCallId, setActiveCallId] = useState<number | null>(null);
  const [callMuted, setCallMuted] = useState(false);

  const selectedArrivalIdRef = useRef<number | null>(null);
  const callArrivalIdRef = useRef<number | null>(null);
  const activeCallIdRef = useRef<number | null>(null);
  const peerRef = useRef<RTCPeerConnection | null>(null);
  const localStreamRef = useRef<MediaStream | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);
  const appliedCandidatesCountRef = useRef<number>(0);
  const lastVoiceGuardUntilRef = useRef<string | null | undefined>(undefined);
  const inCallAudioModeRef = useRef<boolean>(false);

  useEffect(() => {
    const rawSession = searchParams.get("session");
    if (!rawSession) return;
    const parsed = Number.parseInt(rawSession, 10);
    if (Number.isInteger(parsed) && parsed > 0 && parsed !== selectedArrivalIdRef.current) {
      setSelectedArrivalId(parsed);
    }
  }, [searchParams]);

  useEffect(() => {
    selectedArrivalIdRef.current = selectedArrivalId;
  }, [selectedArrivalId]);

  useEffect(() => {
    callArrivalIdRef.current = callArrivalId;
  }, [callArrivalId]);

  useEffect(() => {
    activeCallIdRef.current = activeCallId;
  }, [activeCallId]);

  useEffect(() => {
    if (!pushSupported) return;
    void getExistingPushSubscription()
      .then((sub) => setPushSubscribed(Boolean(sub)))
      .catch(() => setPushSubscribed(false));
  }, [pushSupported]);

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
    if (inCallAudioModeRef.current) {
      inCallAudioModeRef.current = false;
      exitCallAudioMode();
    }
    appliedCandidatesCountRef.current = 0;
    setCallMuted(false);
    setCallState(nextState);
    if (nextState === "idle" || nextState === "ended") {
      setActiveCallId(null);
      activeCallIdRef.current = null;
      if (nextState === "idle") {
        setCallArrivalId(null);
        callArrivalIdRef.current = null;
      }
    }
  }, []);

  useEffect(() => {
    return () => {
      cleanupWebRtc("idle");
    };
  }, [cleanupWebRtc]);

  const createPeerConnection = useCallback(
    (arrivalId: number, iceServers: RTCIceServer[], forceRelay: boolean) => {
      const peer = new RTCPeerConnection({
        iceServers:
          iceServers && iceServers.length > 0
            ? iceServers
            : [{ urls: "stun:stun.l.google.com:19302" }],
        iceTransportPolicy: forceRelay ? "relay" : "all",
      });
      peer.onicecandidate = (event) => {
        const cid = activeCallIdRef.current;
        if (!event.candidate || !cid) return;
        void apiClient
          .post(`/api/admin/sms/arrivals/${arrivalId}/call/${cid}/candidate`, {
            candidate: event.candidate.toJSON(),
          })
          .catch(() => {
            // Ignore late ICE candidates after teardown
          });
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
          if (!inCallAudioModeRef.current) {
            inCallAudioModeRef.current = true;
            enterCallAudioMode();
          }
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
    [cleanupWebRtc],
  );

  const loadArrivals = useCallback(async () => {
    setLoading(true);
    try {
      const res = await apiClient.get<ArrivalSessionItem[]>("/api/admin/sms/arrivals");
      if (!Array.isArray(res)) {
        throw new Error("Unexpected response format from arrivals endpoint");
      }
      setError(null);
      setArrivals(res);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to load customer arrivals";
      setError(message);
      setArrivals([]);
    } finally {
      setLoading(false);
    }
  }, []);

  const syncCallSessionState = useCallback(
    async (detail: ArrivalDetailItem) => {
      const activeCall = detail.active_call;
      if (!activeCall) {
        if (callArrivalIdRef.current === detail.id && callState !== "idle") {
          cleanupWebRtc("idle");
        }
        return;
      }

      if (activeCall.status === "ringing" && activeCall.caller === "customer") {
        if (activeCallIdRef.current !== activeCall.id) {
          setCallArrivalId(detail.id);
          callArrivalIdRef.current = detail.id;
          setActiveCallId(activeCall.id);
          activeCallIdRef.current = activeCall.id;
          setCallState("ringing");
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
        const candidates = activeCall.client_candidates || [];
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
    [callState, cleanupWebRtc],
  );

  const loadArrivalDetail = useCallback(
    async (arrivalId: number, silent = false) => {
      if (!silent) {
        setDetailLoading(true);
      }
      try {
        const detail = await apiClient.get<ArrivalDetailItem>(
          `/api/admin/sms/arrivals/${arrivalId}`,
        );
        setSelectedDetail(detail);
        setDetailError(null);
        const nextGuard = detail.voice_guard_until ?? null;
        if (
          lastVoiceGuardUntilRef.current !== undefined &&
          lastVoiceGuardUntilRef.current !== nextGuard
        ) {
          refreshVoiceTrigger(nextGuard);
        }
        lastVoiceGuardUntilRef.current = nextGuard;
        await syncCallSessionState(detail);
      } catch (err) {
        const message = err instanceof Error ? err.message : "Failed to load arrival details";
        setDetailError(message);
      } finally {
        if (!silent) {
          setDetailLoading(false);
        }
      }
    },
    [syncCallSessionState],
  );

  useEffect(() => {
    void loadArrivals();
    const timer = setInterval(() => {
      void loadArrivals();
    }, 30000);
    return () => clearInterval(timer);
  }, [loadArrivals]);

  // Header-authenticated SSE stream (global audio alarm is handled by GlobalOperationalAlarm).
  useEffect(() => {
    const controller = new AbortController();
    const headers = getAuthenticatedAdminHeaders("");
    headers.set("Accept", "text/event-stream");

    void connectHeaderSse({
      url: "/api/admin/sms/arrivals/events",
      headers,
      signal: controller.signal,
      onEvent: (eventType, data) => {
        if (
          eventType === "arrival_activated" ||
          eventType === "arrival_checked_in" ||
          eventType === "arrival_repeat" ||
          eventType === "customer_arrival_deferred" ||
          eventType === "booking_end_warning"
        ) {
          void loadArrivals();
          if (selectedArrivalIdRef.current !== null) {
            void loadArrivalDetail(selectedArrivalIdRef.current, true);
          }
          return;
        }
        if (
          eventType === "arrival_acknowledged" ||
          eventType === "arrival_closed" ||
          eventType === "booking_end_warning_acked" ||
          eventType === "arrival_message"
        ) {
          void loadArrivals();
          const payload = data as { arrival_session_id?: number } | null;
          if (
            selectedArrivalIdRef.current !== null &&
            (!payload?.arrival_session_id ||
              payload.arrival_session_id === selectedArrivalIdRef.current)
          ) {
            void loadArrivalDetail(selectedArrivalIdRef.current, true);
          }
          return;
        }
        if (
          eventType === "incoming_call" ||
          eventType === "call_updated" ||
          eventType === "call_candidate"
        ) {
          const payload = data as {
            arrival_session_id?: number;
            status?: string;
            caller?: string;
            candidate?: RTCIceCandidateInit;
            sender_role?: string;
          } | null;
          if (eventType === "incoming_call" && payload?.arrival_session_id) {
            setSelectedArrivalId(payload.arrival_session_id);
            void loadArrivalDetail(payload.arrival_session_id, true);
            toast.info("Incoming Anonymous Audio Call", {
              description: `Guest on Arrival #${payload.arrival_session_id} is calling.`,
            });
            return;
          }
          if (
            eventType === "call_candidate" &&
            payload?.sender_role === "customer" &&
            payload.candidate &&
            peerRef.current &&
            peerRef.current.remoteDescription
          ) {
            void peerRef.current
              .addIceCandidate(new RTCIceCandidate(payload.candidate))
              .catch(() => {});
            return;
          }
          if (
            eventType === "call_updated" &&
            payload?.status &&
            ["ended", "declined", "missed"].includes(payload.status)
          ) {
            cleanupWebRtc("ended");
          }
          if (selectedArrivalIdRef.current !== null) {
            void loadArrivalDetail(selectedArrivalIdRef.current, true);
          }
        }
      },
    });

    return () => {
      controller.abort();
    };
  }, [loadArrivals, loadArrivalDetail, cleanupWebRtc]);

  useEffect(() => {
    if (selectedArrivalId === null) {
      setSelectedDetail(null);
      setDetailError(null);
      return;
    }
    void loadArrivalDetail(selectedArrivalId, false);
    const timer = setInterval(() => {
      void loadArrivalDetail(selectedArrivalId, true);
    }, 10000);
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

  const handleStartAudioCall = async (detail: ArrivalDetailItem) => {
    cleanupWebRtc("idle");
    setCallArrivalId(detail.id);
    callArrivalIdRef.current = detail.id;
    setCallState("calling");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Microphone access is not available in this browser.");
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      localStreamRef.current = stream;
      inCallAudioModeRef.current = true;
      enterCallAudioMode();
      const peer = createPeerConnection(
        detail.id,
        detail.webrtc_ice_servers,
        detail.webrtc_force_relay,
      );
      peerRef.current = peer;
      for (const track of stream.getTracks()) {
        peer.addTrack(track, stream);
      }
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);

      const created = await apiClient.post<ArrivalCallSessionItem>(
        `/api/admin/sms/arrivals/${detail.id}/call/offer`,
        { offer_sdp: JSON.stringify(offer) },
      );
      setActiveCallId(created.id);
      activeCallIdRef.current = created.id;
      toast.info(
        created.sms_wake_sent
          ? "Calling guest (wake-up /c/ SMS sent)..."
          : "Calling guest via anonymized audio...",
      );
    } catch (err) {
      cleanupWebRtc("error");
      toast.error(err instanceof Error ? err.message : "Unable to start audio call");
    }
  };

  const handleAnswerAudioCall = async (detail: ArrivalDetailItem) => {
    const incoming = detail.active_call;
    if (!incoming || !incoming.offer_sdp) {
      toast.error("No active incoming call offer to answer.");
      return;
    }
    setCallArrivalId(detail.id);
    callArrivalIdRef.current = detail.id;
    setActiveCallId(incoming.id);
    activeCallIdRef.current = incoming.id;
    setCallState("connecting");
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Microphone access is not available in this browser.");
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      localStreamRef.current = stream;
      inCallAudioModeRef.current = true;
      enterCallAudioMode();
      const peer = createPeerConnection(
        detail.id,
        incoming.ice_servers?.length ? incoming.ice_servers : detail.webrtc_ice_servers,
        incoming.force_relay ?? detail.webrtc_force_relay,
      );
      peerRef.current = peer;
      for (const track of stream.getTracks()) {
        peer.addTrack(track, stream);
      }
      const offerDesc = JSON.parse(incoming.offer_sdp) as RTCSessionDescriptionInit;
      await peer.setRemoteDescription(new RTCSessionDescription(offerDesc));
      for (const cand of incoming.client_candidates || []) {
        await peer.addIceCandidate(new RTCIceCandidate(cand));
      }
      appliedCandidatesCountRef.current = (incoming.client_candidates || []).length;

      const answer = await peer.createAnswer();
      await peer.setLocalDescription(answer);
      await apiClient.post(`/api/admin/sms/arrivals/${detail.id}/call/${incoming.id}/answer`, {
        answer_sdp: JSON.stringify(answer),
      });
    } catch (err) {
      cleanupWebRtc("error");
      toast.error(err instanceof Error ? err.message : "Unable to answer audio call");
    }
  };

  const handleHangupAudioCall = async () => {
    const arrivalId = callArrivalIdRef.current ?? selectedArrivalIdRef.current;
    const callId = activeCallIdRef.current;
    const isDecline = callState === "ringing";
    cleanupWebRtc("idle");
    if (arrivalId && callId) {
      try {
        await apiClient.post(
          `/api/admin/sms/arrivals/${arrivalId}/call/${callId}/${isDecline ? "decline" : "end"}`,
        );
      } catch {
        // Best-effort remote end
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
      toast.success("Arrival acknowledged! 2-minute follow-up timer started.");
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to acknowledge arrival");
    }
  };

  const handleAckEndWarning = async (arrivalId: number) => {
    if (ackingEndWarning) return;
    setAckingEndWarning(true);
    try {
      await apiClient.post(`/api/admin/sms/arrivals/${arrivalId}/ack-end-warning`);
      toast.success("Booking end warning acknowledged.");
      void loadArrivals();
      if (selectedArrivalId === arrivalId) {
        void loadArrivalDetail(arrivalId, true);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to acknowledge end warning");
    } finally {
      setAckingEndWarning(false);
    }
  };

  const handleCloseSession = async (arrivalId: number) => {
    if (closingSession) return;
    setClosingSession(true);
    try {
      await apiClient.post(`/api/admin/sms/arrivals/${arrivalId}/close`);
      toast.success("Arrival session closed and link revoked.");
      void loadArrivals();
      if (selectedArrivalId === arrivalId) {
        void loadArrivalDetail(arrivalId, true);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to close arrival session");
    } finally {
      setClosingSession(false);
    }
  };

  const sendStaffMessagePayload = async (payload: {
    body?: string;
    quick_reply_slot?: number;
    is_room_details?: boolean;
  }) => {
    if (selectedArrivalId === null || sendingReply) return;
    setSendingReply(true);
    try {
      const res = await apiClient.post<{
        message: ArrivalChatMessage;
        concierge_enabled: boolean;
        sms_dispatched: boolean;
        room_details_triggered: boolean;
        voice_guard_until: string | null;
        booking_end_alarm_at: string | null;
      }>(`/api/admin/sms/arrivals/${selectedArrivalId}/messages`, payload);
      setSelectedDetail((prev) =>
        prev
          ? {
              ...prev,
              concierge_enabled: res.concierge_enabled,
              voice_guard_until: res.voice_guard_until ?? prev.voice_guard_until,
              booking_end_alarm_at: res.booking_end_alarm_at ?? prev.booking_end_alarm_at,
              messages: [...prev.messages, res.message],
            }
          : prev,
      );
      if (payload.body) {
        setReplyDraft("");
      }
      if (res.room_details_triggered || res.voice_guard_until) {
        lastVoiceGuardUntilRef.current = res.voice_guard_until ?? null;
        refreshVoiceTrigger(res.voice_guard_until);
      }
      if (res.room_details_triggered) {
        toast.success("Room details sent! Voice guard & booking-end warning armed.");
      } else {
        toast.success("Reply sent via arrival chat & SMS.");
      }
      void loadArrivals();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to send arrival reply");
    } finally {
      setSendingReply(false);
    }
  };

  const handleSendStaffReply = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = replyDraft.trim();
    if (!trimmed) return;
    await sendStaffMessagePayload({ body: trimmed });
  };

  // Ad-hoc photo MMS upload in manual arrival composer
  const handleSendArrivalMms = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file || selectedArrivalId === null || uploadingMms || sendingReply) return;
    if (file.size > 5 * 1024 * 1024) {
      toast.error("Photo must be 5 MB or smaller.");
      return;
    }
    setUploadingMms(true);
    try {
      const formData = new FormData();
      formData.append("body", replyDraft.trim());
      formData.append("image", file);
      formData.append("is_room_details", "false");

      const response = await authenticatedAdminFetch(
        `/api/admin/sms/arrivals/${selectedArrivalId}/messages/mms`,
        {
          method: "POST",
          body: formData,
        },
      );
      if (!response.ok) {
        let detail = `Failed to send photo (${response.status})`;
        try {
          const errData = await response.json();
          if (errData?.detail) detail = String(errData.detail);
        } catch {
          // Keep status message
        }
        throw new Error(detail);
      }
      setReplyDraft("");
      toast.success("Photo sent via arrival chat & MMS.");
      await loadArrivalDetail(selectedArrivalId, true);
      void loadArrivals();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to send arrival photo");
    } finally {
      setUploadingMms(false);
    }
  };

  // Open inline quick-reply editor populated from current detail
  const handleStartEditQuickReplies = () => {
    if (!selectedDetail) return;
    setQuickReplyDrafts(
      selectedDetail.quick_replies.map((qr) => ({
        slot: qr.slot,
        label: qr.label,
        message: qr.message,
        has_image: qr.has_image,
      })),
    );
    setEditingQuickReplies(true);
  };

  const handleSaveQuickReplies = async () => {
    if (savingQuickReplies || quickReplyDrafts.length === 0) return;
    for (const item of quickReplyDrafts) {
      if (!item.label.trim() || !item.message.trim()) {
        toast.error(`Slot ${item.slot + 1} requires both a label and message.`);
        return;
      }
    }
    setSavingQuickReplies(true);
    try {
      await apiClient.put("/api/admin/operational-settings", {
        arrival_quick_replies: quickReplyDrafts.map((item) => ({
          slot: item.slot,
          label: item.label.trim().slice(0, 20),
          message: item.message.trim().slice(0, 2000),
        })),
      });
      toast.success("Quick replies saved.");
      setEditingQuickReplies(false);
      if (selectedArrivalId !== null) {
        await loadArrivalDetail(selectedArrivalId, true);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save quick replies");
    } finally {
      setSavingQuickReplies(false);
    }
  };

  const handleUploadQuickReplyPhoto = async (
    slot: number,
    event: ChangeEvent<HTMLInputElement>,
  ) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file || quickReplyImageBusySlot !== null) return;
    if (file.size > 5 * 1024 * 1024) {
      toast.error("Quick-reply photo must be 5 MB or smaller.");
      return;
    }
    setQuickReplyImageBusySlot(slot);
    try {
      const formData = new FormData();
      formData.append("file", file);
      const res = await authenticatedAdminFetch(
        `/api/admin/operational-settings/quick-replies/${slot}/image`,
        { method: "POST", body: formData },
      );
      if (!res.ok) {
        let detail = `Failed to upload photo (${res.status})`;
        try {
          const data = await res.json();
          if (data?.detail) detail = String(data.detail);
        } catch {
          // Keep status message
        }
        throw new Error(detail);
      }
      setQuickReplyDrafts((prev) =>
        prev.map((item) => (item.slot === slot ? { ...item, has_image: true } : item)),
      );
      toast.success(`Slot ${slot + 1} photo attached.`);
      if (selectedArrivalId !== null) {
        void loadArrivalDetail(selectedArrivalId, true);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to upload quick-reply photo");
    } finally {
      setQuickReplyImageBusySlot(null);
    }
  };

  const handleDeleteQuickReplyPhoto = async (slot: number) => {
    if (quickReplyImageBusySlot !== null) return;
    setQuickReplyImageBusySlot(slot);
    try {
      await apiClient.delete(`/api/admin/operational-settings/quick-replies/${slot}/image`);
      setQuickReplyDrafts((prev) =>
        prev.map((item) => (item.slot === slot ? { ...item, has_image: false } : item)),
      );
      toast.success(`Slot ${slot + 1} photo removed.`);
      if (selectedArrivalId !== null) {
        void loadArrivalDetail(selectedArrivalId, true);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to remove quick-reply photo");
    } finally {
      setQuickReplyImageBusySlot(null);
    }
  };

  const getElapsedMinutes = (arrivedAt: string | null) => {
    if (!arrivedAt) return 0;
    const diff = Date.now() - new Date(arrivedAt).getTime();
    return Math.max(0, Math.floor(diff / 60000));
  };

  const waitingArrivals = arrivals.filter(
    (a) =>
      a.state !== "closed" &&
      a.state !== "expired" &&
      a.arrived_at &&
      !a.acknowledged_at &&
      !acknowledgedIds.includes(a.id),
  );
  const invitedArrivals = arrivals.filter(
    (a) => !a.arrived_at && !a.acknowledged_at && a.state === "invited",
  );
  const completedArrivals = arrivals.filter(
    (a) => a.acknowledged_at || acknowledgedIds.includes(a.id) || a.state === "closed",
  );

  return (
    <div className="space-y-4 text-xs">
      <audio ref={remoteAudioRef} autoPlay playsInline className="hidden" />
      {/* Header controls & stats bar (global alarm audio is managed by GlobalOperationalAlarm) */}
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
              Real-time &ldquo;I&apos;m here&rdquo; notifications, 6-slot Quick Replies, room-details
              timers, and private audio calls.
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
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
        <div
          className={
            selectedArrivalId !== null ? "lg:col-span-7 space-y-4" : "lg:col-span-12 space-y-4"
          }
        >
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
                <p className="text-sm font-semibold text-foreground">
                  No customers currently waiting
                </p>
                <p className="text-xs text-muted-foreground max-w-sm mx-auto">
                  When a client taps &ldquo;I&apos;m Here&rdquo; on their arrival link, they will
                  appear here with live arrival chat and Quick Replies.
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
                          <div className="flex flex-wrap items-center gap-1.5">
                            <CardTitle className="text-sm font-bold text-foreground">
                              Booking #{arr.booking_id}
                            </CardTitle>
                            {getArrivalStatusBadges(arr).map((b) => (
                              <Badge
                                key={b.key}
                                variant="outline"
                                className={`text-[10px] ${arrivalBadgeClassName(b.tone)} ${
                                  b.pulse ? "animate-pulse" : ""
                                }`}
                              >
                                {b.label}
                              </Badge>
                            ))}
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
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-xs text-foreground">
                          Booking #{arr.booking_id}
                        </span>
                        {getArrivalStatusBadges(arr).map((b) => (
                          <Badge
                            key={b.key}
                            variant="outline"
                            className={`text-[10px] ${arrivalBadgeClassName(b.tone)}`}
                          >
                            {b.label}
                          </Badge>
                        ))}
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

          {/* Acknowledged / In-Room / Closed Arrivals History */}
          {completedArrivals.length > 0 && (
            <div className="space-y-2 pt-4 border-t">
              <span className="font-bold text-xs uppercase tracking-wider text-muted-foreground">
                Acknowledged &amp; Closed Arrivals ({completedArrivals.length})
              </span>

              <div className="rounded-xl border bg-card divide-y overflow-hidden">
                {completedArrivals.map((arr) => (
                  <div
                    key={arr.id}
                    className="p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2 hover:bg-muted/30 transition-colors"
                  >
                    <div className="space-y-0.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-semibold text-xs text-foreground">
                          Booking #{arr.booking_id}
                        </span>
                        {getArrivalStatusBadges(arr).map((b) => (
                          <Badge
                            key={b.key}
                            variant="outline"
                            className={`text-[10px] ${arrivalBadgeClassName(b.tone)}`}
                          >
                            {b.label}
                          </Badge>
                        ))}
                        {arr.room_details_sent_at && arr.state !== "closed" && (
                          <Badge className="text-[10px] bg-blue-600 text-white">In Room</Badge>
                        )}
                        {arr.booking_end_alarm_active && !arr.booking_end_alarm_acked_at && (
                          <Badge className="text-[10px] bg-red-600 text-white animate-pulse">
                            Ending Soon
                          </Badge>
                        )}
                      </div>
                      <p className="text-[11px] text-muted-foreground">
                        Session #{arr.id} · Arrived{" "}
                        {arr.arrived_at
                          ? new Date(arr.arrived_at).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                            })
                          : "-"}
                      </p>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {arr.booking_end_alarm_active && !arr.booking_end_alarm_acked_at && (
                        <Button
                          type="button"
                          size="xs"
                          variant="destructive"
                          disabled={ackingEndWarning}
                          onClick={() => void handleAckEndWarning(arr.id)}
                          className="h-7 text-xs gap-1"
                        >
                          <ShieldAlert className="w-3 h-3" /> Ack End Warning
                        </Button>
                      )}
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
                <CardTitle className="text-sm font-bold flex flex-wrap items-center gap-1.5">
                  <span>{selectedDetail?.client_name || `Arrival #${selectedArrivalId}`}</span>
                  {selectedDetail &&
                    getArrivalStatusBadges(selectedDetail).map((b) => (
                      <Badge
                        key={b.key}
                        variant="outline"
                        className={`text-[10px] ${arrivalBadgeClassName(b.tone)}`}
                      >
                        {b.label}
                      </Badge>
                    ))}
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
                  {/* Status & Lifecycle Action Bar */}
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                    <div className="flex flex-wrap items-center gap-1.5">
                      {selectedDetail.concierge_enabled ? (
                        <Badge variant="outline" className="gap-1 text-[10px]">
                          <Bot className="w-3 h-3 text-primary" /> AI Concierge Active
                        </Badge>
                      ) : (
                        <Badge
                          variant="outline"
                          className="gap-1 text-[10px] text-emerald-700 border-emerald-300 bg-emerald-50"
                        >
                          <UserCheck className="w-3 h-3" /> Staff Replied
                        </Badge>
                      )}
                      {selectedDetail.room_details_sent_at && (
                        <Badge className="gap-1 text-[10px] bg-blue-600 text-white">
                          <DoorOpen className="w-3 h-3" /> Room Details Sent
                        </Badge>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-1.5">
                      {selectedDetail.arrived_at &&
                        !selectedDetail.acknowledged_at &&
                        selectedDetail.state !== "closed" && (
                          <Button
                            type="button"
                            size="xs"
                            onClick={() => void handleAcknowledge(selectedDetail.id)}
                            className="h-7 bg-amber-600 hover:bg-amber-700 text-white text-[11px] gap-1"
                          >
                            <CheckCircle2 className="w-3 h-3" /> Acknowledge
                          </Button>
                        )}
                      {selectedDetail.booking_end_alarm_active &&
                        !selectedDetail.booking_end_alarm_acked_at && (
                          <Button
                            type="button"
                            size="xs"
                            variant="destructive"
                            disabled={ackingEndWarning}
                            onClick={() => void handleAckEndWarning(selectedDetail.id)}
                            className="h-7 text-[11px] gap-1"
                          >
                            <ShieldAlert className="w-3 h-3" /> Ack End Warning
                          </Button>
                        )}
                      {selectedDetail.state !== "closed" && (
                        <Button
                          type="button"
                          size="xs"
                          variant="outline"
                          disabled={closingSession}
                          onClick={() => void handleCloseSession(selectedDetail.id)}
                          className="h-7 text-[11px] gap-1"
                        >
                          <XCircle className="w-3 h-3" /> Close Session
                        </Button>
                      )}
                    </div>
                  </div>

                  {/* Stateful WebRTC Audio Call Controls */}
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
                            onClick={() => void handleAnswerAudioCall(selectedDetail)}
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
                            {callMuted ? (
                              <MicOff className="w-3 h-3" />
                            ) : (
                              <Mic className="w-3 h-3" />
                            )}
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
                          disabled={selectedDetail.state === "closed"}
                          onClick={() => void handleStartAudioCall(selectedDetail)}
                          className="h-7 gap-1"
                        >
                          <Phone className="w-3 h-3" /> Call Guest
                        </Button>
                      )}
                    </div>
                  </div>

                  {/* 6-Slot Quick Replies (Slot 3 triggers Room Details + Voice Guard + End Warning) */}
                  {selectedDetail.quick_replies &&
                    selectedDetail.quick_replies.length > 0 &&
                    selectedDetail.state !== "closed" && (
                      <div className="space-y-1.5">
                        <div className="flex items-center justify-between gap-2">
                          <span className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                            Quick Replies (SMS + Chat)
                          </span>
                          {!editingQuickReplies ? (
                            <Button
                              type="button"
                              size="xs"
                              variant="ghost"
                              onClick={handleStartEditQuickReplies}
                              className="h-6 px-2 text-[10px] gap-1 text-muted-foreground hover:text-foreground"
                            >
                              <Pencil className="w-3 h-3" /> Edit Quick Replies
                            </Button>
                          ) : (
                            <div className="flex items-center gap-1">
                              <Button
                                type="button"
                                size="xs"
                                variant="ghost"
                                disabled={savingQuickReplies}
                                onClick={() => setEditingQuickReplies(false)}
                                className="h-6 px-2 text-[10px]"
                              >
                                Cancel
                              </Button>
                              <Button
                                type="button"
                                size="xs"
                                disabled={savingQuickReplies}
                                onClick={() => void handleSaveQuickReplies()}
                                className="h-6 px-2 text-[10px] gap-1"
                              >
                                <Save className="w-3 h-3" />
                                {savingQuickReplies ? "Saving..." : "Save"}
                              </Button>
                            </div>
                          )}
                        </div>

                        {editingQuickReplies ? (
                          <div className="space-y-2 rounded-lg border bg-muted/20 p-2 max-h-64 overflow-y-auto">
                            {quickReplyDrafts.map((draft, idx) => (
                              <div
                                key={draft.slot}
                                className="rounded-md border bg-card p-2 space-y-1.5"
                              >
                                <div className="flex items-center justify-between gap-2">
                                  <span className="text-[10px] font-semibold text-muted-foreground">
                                    Slot {draft.slot + 1}
                                    {draft.slot === 2 ? " (Room Details)" : ""}
                                  </span>
                                  <div className="flex items-center gap-1">
                                    <label className="inline-flex cursor-pointer items-center gap-1 rounded border border-border bg-muted/40 px-1.5 py-0.5 text-[10px] hover:bg-muted">
                                      <ImagePlus className="w-3 h-3" />
                                      <span>{draft.has_image ? "Replace Photo" : "Add Photo"}</span>
                                      <input
                                        type="file"
                                        accept="image/jpeg,image/png,image/webp"
                                        disabled={quickReplyImageBusySlot !== null}
                                        onChange={(e) =>
                                          void handleUploadQuickReplyPhoto(draft.slot, e)
                                        }
                                        className="hidden"
                                      />
                                    </label>
                                    {draft.has_image && (
                                      <button
                                        type="button"
                                        disabled={quickReplyImageBusySlot !== null}
                                        onClick={() =>
                                          void handleDeleteQuickReplyPhoto(draft.slot)
                                        }
                                        title="Remove photo"
                                        aria-label={`Remove slot ${draft.slot + 1} photo`}
                                        className="inline-flex items-center rounded border border-red-300 bg-red-50 px-1.5 py-0.5 text-[10px] text-red-700 hover:bg-red-100 cursor-pointer"
                                      >
                                        <Trash2 className="w-3 h-3" />
                                      </button>
                                    )}
                                  </div>
                                </div>
                                <input
                                  type="text"
                                  maxLength={20}
                                  value={draft.label}
                                  onChange={(e) =>
                                    setQuickReplyDrafts((prev) =>
                                      prev.map((item, i) =>
                                        i === idx ? { ...item, label: e.target.value } : item,
                                      ),
                                    )
                                  }
                                  placeholder="Short button label (max 20 chars)"
                                  className="h-7 w-full rounded border border-input bg-background px-2 text-xs font-medium"
                                />
                                <textarea
                                  rows={2}
                                  maxLength={2000}
                                  value={draft.message}
                                  onChange={(e) =>
                                    setQuickReplyDrafts((prev) =>
                                      prev.map((item, i) =>
                                        i === idx ? { ...item, message: e.target.value } : item,
                                      ),
                                    )
                                  }
                                  placeholder="Quick reply message text..."
                                  className="w-full rounded border border-input bg-background p-1.5 text-xs resize-none"
                                />
                              </div>
                            ))}
                          </div>
                        ) : (
                          <div className="grid grid-cols-2 sm:grid-cols-3 gap-1.5">
                            {selectedDetail.quick_replies.map((qr) => (
                              <Button
                                key={qr.slot}
                                type="button"
                                size="xs"
                                variant={qr.is_room_details ? "default" : "outline"}
                                disabled={sendingReply}
                                onClick={() =>
                                  void sendStaffMessagePayload({
                                    quick_reply_slot: qr.slot,
                                    is_room_details: qr.is_room_details,
                                  })
                                }
                                title={qr.message}
                                className="h-7 text-[11px] justify-start gap-1 truncate px-2"
                              >
                                {qr.is_room_details && <DoorOpen className="w-3 h-3 shrink-0" />}
                                <span className="truncate">{qr.label}</span>
                                {qr.has_image && (
                                  <ImageIcon className="w-3 h-3 shrink-0 opacity-80 ml-auto" />
                                )}
                              </Button>
                            ))}
                          </div>
                        )}
                      </div>
                    )}

                  {/* Live Arrival Chat Messages */}
                  <div className="max-h-72 min-h-40 overflow-y-auto rounded-lg border bg-muted/20 p-3 space-y-2.5">
                    {selectedDetail.messages.length === 0 ? (
                      <p className="text-center text-muted-foreground py-8 text-[11px]">
                        No arrival chat messages yet. Sending a reply below or tapping a Quick Reply
                        will message the guest via arrival chat and SMS.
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
                              className={`max-w-[85%] rounded-xl px-3 py-2 text-xs whitespace-pre-wrap space-y-1.5 ${
                                msg.sender_type === "staff"
                                  ? "bg-primary text-primary-foreground"
                                  : msg.sender_type === "concierge"
                                    ? "bg-blue-600 text-white"
                                    : "bg-card border text-foreground"
                              }`}
                            >
                              <div>{msg.body}</div>
                              {msg.media_url && (
                                <img
                                  src={msg.media_url}
                                  alt="Attachment"
                                  className="rounded-lg max-h-40 object-cover border border-white/20"
                                />
                              )}
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>

                  {/* Staff Reply Composer + Ad-Hoc MMS Photo Upload */}
                  <form onSubmit={(e) => void handleSendStaffReply(e)} className="flex gap-2">
                    <input
                      ref={mmsFileInputRef}
                      type="file"
                      accept="image/jpeg,image/png,image/webp"
                      onChange={(e) => void handleSendArrivalMms(e)}
                      className="hidden"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={sendingReply || uploadingMms || selectedDetail.state === "closed"}
                      onClick={() => mmsFileInputRef.current?.click()}
                      title="Attach photo (JPEG, PNG, WebP up to 5 MB)"
                      aria-label="Attach photo"
                      className="h-9 px-2.5 shrink-0"
                    >
                      <ImagePlus className="w-4 h-4" />
                    </Button>
                    <input
                      type="text"
                      value={replyDraft}
                      onChange={(e) => setReplyDraft(e.target.value)}
                      maxLength={2000}
                      placeholder={
                        selectedDetail.state === "closed"
                          ? "Session is closed"
                          : "Reply to arriving guest..."
                      }
                      disabled={sendingReply || uploadingMms || selectedDetail.state === "closed"}
                      className="flex-1 h-9 rounded-lg border bg-background px-3 text-xs focus:outline-none focus:ring-2 focus:ring-primary/40"
                    />
                    <Button
                      type="submit"
                      size="sm"
                      disabled={
                        sendingReply ||
                        uploadingMms ||
                        !replyDraft.trim() ||
                        selectedDetail.state === "closed"
                      }
                      className="h-9 px-3 gap-1.5 text-xs"
                    >
                      <Send className="w-3.5 h-3.5" />
                      <span>{uploadingMms ? "Uploading" : sendingReply ? "Sending" : "Reply"}</span>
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
