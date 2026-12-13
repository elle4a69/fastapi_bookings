/**
 * Anonymized audio-only WebRTC manager and header-authenticated SSE client
 * for Arrival v2 staff/customer real-time communication.
 *
 * Security invariants:
 * - Never sends tokens in URL paths or query strings; SSE streams use fetch()
 *   with explicit headers (X-Token/X-Tenant or X-Arrival-Token).
 * - Audio-only media constraints ({ audio: true, video: false }).
 */

export type ArrivalCallRole = "staff" | "customer";
export type ArrivalSignalType = "offer" | "answer" | "ice_candidate" | "hangup" | "reject";
export type ArrivalCallState =
  | "idle"
  | "calling"
  | "ringing"
  | "connecting"
  | "connected"
  | "ended"
  | "error";

export interface ArrivalCallSignalEvent {
  id?: number;
  arrival_session_id: number;
  call_id: string;
  sender_role: ArrivalCallRole;
  signal_type: ArrivalSignalType;
  payload: string;
  created_at?: string;
}

export interface HeaderSseOptions {
  url: string;
  headers: HeadersInit;
  onEvent: (eventType: string, data: unknown) => void;
  onError?: (error: unknown) => void;
  signal: AbortSignal;
}

/**
 * Connect to a Server-Sent Events endpoint using fetch() so authentication
 * stays strictly in request headers (never in query parameters).
 */
export async function connectHeaderSse(options: HeaderSseOptions): Promise<void> {
  const { url, headers, onEvent, onError, signal } = options;

  while (!signal.aborted) {
    try {
      const response = await fetch(url, {
        method: "GET",
        headers,
        credentials: "same-origin",
        signal,
        cache: "no-store",
      });

      if (!response.ok || !response.body) {
        if (response.status === 401 || response.status === 403 || response.status === 404) {
          onError?.(new Error(`SSE rejected with status ${response.status}`));
          return;
        }
        throw new Error(`SSE stream failed with status ${response.status}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (!signal.aborted) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let sepIndex = buffer.indexOf("\n\n");
        while (sepIndex !== -1) {
          const rawFrame = buffer.slice(0, sepIndex);
          buffer = buffer.slice(sepIndex + 2);
          sepIndex = buffer.indexOf("\n\n");

          const trimmed = rawFrame.trim();
          if (!trimmed || trimmed.startsWith(":")) {
            continue;
          }

          let eventType = "message";
          const dataLines: string[] = [];
          for (const line of rawFrame.split(/\r?\n/)) {
            if (line.startsWith("event:")) {
              eventType = line.slice(6).trim() || "message";
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trim());
            }
          }

          if (dataLines.length > 0) {
            const rawData = dataLines.join("\n");
            try {
              onEvent(eventType, JSON.parse(rawData));
            } catch {
              onEvent(eventType, rawData);
            }
          }
        }
      }
    } catch (err) {
      if (signal.aborted) return;
      onError?.(err);
    }

    if (!signal.aborted) {
      await new Promise<void>((resolve) => {
        const timer = window.setTimeout(resolve, 3000);
        signal.addEventListener(
          "abort",
          () => {
            window.clearTimeout(timer);
            resolve();
          },
          { once: true },
        );
      });
    }
  }
}

export interface ArrivalWebRtcCallbacks {
  sendSignal: (payload: {
    call_id: string;
    signal_type: ArrivalSignalType;
    payload: string;
  }) => Promise<void>;
  onStateChange: (state: ArrivalCallState, detail?: string) => void;
  onRemoteStream: (stream: MediaStream | null) => void;
}

const DEFAULT_ICE_SERVERS: RTCIceServer[] = [
  { urls: "stun:stun.l.google.com:19302" },
];

export class ArrivalWebRtcManager {
  private peer: RTCPeerConnection | null = null;
  private localStream: MediaStream | null = null;
  private activeCallId: string | null = null;
  private pendingOffer: RTCSessionDescriptionInit | null = null;
  private pendingIceCandidates: RTCIceCandidateInit[] = [];
  private state: ArrivalCallState = "idle";
  private readonly callbacks: ArrivalWebRtcCallbacks;
  private readonly iceServers: RTCIceServer[];

  constructor(callbacks: ArrivalWebRtcCallbacks, iceServers?: RTCIceServer[]) {
    this.callbacks = callbacks;
    this.iceServers = iceServers && iceServers.length > 0 ? iceServers : DEFAULT_ICE_SERVERS;
  }

  getCallId(): string | null {
    return this.activeCallId;
  }

  getState(): ArrivalCallState {
    return this.state;
  }

  private setState(next: ArrivalCallState, detail?: string): void {
    this.state = next;
    this.callbacks.onStateChange(next, detail);
  }

  private createPeerConnection(callId: string): RTCPeerConnection {
    const peer = new RTCPeerConnection({ iceServers: this.iceServers });

    peer.onicecandidate = (event) => {
      if (!event.candidate) return;
      void this.callbacks
        .sendSignal({
          call_id: callId,
          signal_type: "ice_candidate",
          payload: JSON.stringify(event.candidate.toJSON()),
        })
        .catch(() => {
          // Ignore late ICE candidate send failures after teardown.
        });
    };

    peer.ontrack = (event) => {
      const [stream] = event.streams;
      if (stream) {
        this.callbacks.onRemoteStream(stream);
      }
    };

    peer.onconnectionstatechange = () => {
      if (peer.connectionState === "connected") {
        this.setState("connected");
      } else if (peer.connectionState === "connecting") {
        this.setState("connecting");
      } else if (
        peer.connectionState === "failed" ||
        peer.connectionState === "disconnected" ||
        peer.connectionState === "closed"
      ) {
        this.cleanup("ended");
      }
    };

    return peer;
  }

  private async ensureLocalAudio(): Promise<MediaStream> {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("Microphone access is not available in this browser.");
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: true,
      video: false,
    });
    this.localStream = stream;
    return stream;
  }

  async startCall(): Promise<string> {
    this.cleanup("idle");
    const callId =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `call-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    this.activeCallId = callId;
    this.setState("calling");

    try {
      const stream = await this.ensureLocalAudio();
      const peer = this.createPeerConnection(callId);
      this.peer = peer;
      for (const track of stream.getTracks()) {
        peer.addTrack(track, stream);
      }

      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);
      await this.callbacks.sendSignal({
        call_id: callId,
        signal_type: "offer",
        payload: JSON.stringify(offer),
      });
      return callId;
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to start audio call.";
      this.cleanup("error", message);
      throw err;
    }
  }

  async answerCall(): Promise<void> {
    if (!this.activeCallId || !this.pendingOffer) {
      throw new Error("No incoming call to answer.");
    }
    const callId = this.activeCallId;
    const offer = this.pendingOffer;
    this.pendingOffer = null;
    this.setState("connecting");

    try {
      const stream = await this.ensureLocalAudio();
      const peer = this.createPeerConnection(callId);
      this.peer = peer;
      for (const track of stream.getTracks()) {
        peer.addTrack(track, stream);
      }

      await peer.setRemoteDescription(new RTCSessionDescription(offer));
      for (const candidate of this.pendingIceCandidates) {
        await peer.addIceCandidate(new RTCIceCandidate(candidate));
      }
      this.pendingIceCandidates = [];

      const answer = await peer.createAnswer();
      await peer.setLocalDescription(answer);
      await this.callbacks.sendSignal({
        call_id: callId,
        signal_type: "answer",
        payload: JSON.stringify(answer),
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to answer audio call.";
      this.cleanup("error", message);
      throw err;
    }
  }

  async handleSignal(signal: ArrivalCallSignalEvent): Promise<void> {
    if (signal.signal_type === "offer") {
      if (this.peer && this.activeCallId && this.activeCallId !== signal.call_id) {
        // Already in another call; ignore or reject cleanly.
        return;
      }
      try {
        const offer = JSON.parse(signal.payload) as RTCSessionDescriptionInit;
        this.activeCallId = signal.call_id;
        this.pendingOffer = offer;
        this.pendingIceCandidates = [];
        this.setState("ringing");
      } catch {
        this.setState("error", "Received malformed call offer.");
      }
      return;
    }

    if (this.activeCallId !== signal.call_id) {
      return;
    }

    if (signal.signal_type === "answer") {
      if (!this.peer) return;
      try {
        const answer = JSON.parse(signal.payload) as RTCSessionDescriptionInit;
        await this.peer.setRemoteDescription(new RTCSessionDescription(answer));
        for (const candidate of this.pendingIceCandidates) {
          await this.peer.addIceCandidate(new RTCIceCandidate(candidate));
        }
        this.pendingIceCandidates = [];
        this.setState("connecting");
      } catch {
        this.cleanup("error", "Failed to negotiate call answer.");
      }
      return;
    }

    if (signal.signal_type === "ice_candidate") {
      try {
        const candidate = JSON.parse(signal.payload) as RTCIceCandidateInit;
        if (this.peer && this.peer.remoteDescription) {
          await this.peer.addIceCandidate(new RTCIceCandidate(candidate));
        } else {
          this.pendingIceCandidates.push(candidate);
        }
      } catch {
        // Ignore stale ICE candidates.
      }
      return;
    }

    if (signal.signal_type === "hangup" || signal.signal_type === "reject") {
      this.cleanup("ended");
    }
  }

  setMuted(muted: boolean): void {
    if (!this.localStream) return;
    for (const track of this.localStream.getAudioTracks()) {
      track.enabled = !muted;
    }
  }

  async hangup(notifyRemote = true): Promise<void> {
    const callId = this.activeCallId;
    const signalType: ArrivalSignalType = this.state === "ringing" ? "reject" : "hangup";
    this.cleanup("idle");
    if (notifyRemote && callId) {
      try {
        await this.callbacks.sendSignal({
          call_id: callId,
          signal_type: signalType,
          payload: JSON.stringify({ reason: signalType }),
        });
      } catch {
        // Best-effort remote hangup notification.
      }
    }
  }

  cleanup(nextState: ArrivalCallState = "idle", detail?: string): void {
    if (this.peer) {
      try {
        this.peer.onicecandidate = null;
        this.peer.ontrack = null;
        this.peer.onconnectionstatechange = null;
        this.peer.close();
      } catch {
        // Ignore close errors.
      }
      this.peer = null;
    }
    if (this.localStream) {
      for (const track of this.localStream.getTracks()) {
        track.stop();
      }
      this.localStream = null;
    }
    this.activeCallId = null;
    this.pendingOffer = null;
    this.pendingIceCandidates = [];
    this.callbacks.onRemoteStream(null);
    this.setState(nextState, detail);
  }
}
