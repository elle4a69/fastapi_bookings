/**
 * Web Audio operational alarm engine for Arrivals v2, Booking alerts, and Incoming Calls.
 *
 * Ported from assistant-ui/frontend/src/incomingMessageAlarm.ts with full fidelity:
 * - Persistent localStorage preferences (enabled + volume 0..100)
 * - Gesture-based AudioContext unlock
 * - Continuous air-raid arrival siren, timed air-raid siren, deferred arrival chime,
 *   booking alarm, and incoming call / booking-end ringtone
 */

const ENABLED_KEY = "fb-operational-alarm-enabled";
const VOLUME_KEY = "fb-operational-alarm-volume";

export interface IncomingAlarmSettings {
  enabled: boolean;
  volume: number;
}

let audioContext: AudioContext | null = null;
let activeSirens: Array<{ stop: () => void }> = [];
let activeContinuousSiren: { stop: () => void } | null = null;
let activePiezoSqueal: { stop: () => void } | null = null;
let activeBookingEndRingtoneStop: (() => void) | null = null;
let activeBookingEndRingtoneTimer: number | null = null;

export function getIncomingAlarmSettings(): IncomingAlarmSettings {
  if (typeof window === "undefined") {
    return { enabled: true, volume: 65 };
  }
  const savedVolume = Number.parseInt(window.localStorage.getItem(VOLUME_KEY) || "65", 10);
  const rawEnabled = window.localStorage.getItem(ENABLED_KEY);
  return {
    enabled: rawEnabled === null ? true : rawEnabled === "true",
    volume: Number.isFinite(savedVolume) ? Math.min(100, Math.max(0, savedVolume)) : 65,
  };
}

export function setIncomingAlarmEnabled(enabled: boolean): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(ENABLED_KEY, String(enabled));
}

export function setIncomingAlarmVolume(volume: number): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(
    VOLUME_KEY,
    String(Math.min(100, Math.max(0, Math.round(volume)))),
  );
}

function getAudioContext(): AudioContext {
  if (!audioContext) {
    const AudioContextConstructor =
      window.AudioContext ||
      (window as typeof window & { webkitAudioContext?: typeof AudioContext })
        .webkitAudioContext;
    if (!AudioContextConstructor) {
      throw new Error("This browser does not support Web Audio.");
    }
    audioContext = new AudioContextConstructor();
  }
  return audioContext;
}

export async function unlockIncomingAlarmAudio(): Promise<void> {
  if (typeof window === "undefined") return;
  const context = getAudioContext();
  if (context.state === "suspended") {
    await context.resume();
  }
}

export function unlockVoiceRingtoneAudio(): void {
  if (typeof window === "undefined") return;
  try {
    const context = getAudioContext();
    if (context.state === "suspended") {
      void context.resume().catch(() => {});
    }
  } catch {
    // Ignore environments where Web Audio is unavailable.
  }
}

export function startIncomingCallRingtone(): () => void {
  if (typeof window === "undefined") {
    return () => {};
  }
  let stopped = false;
  let activeNodes: Array<{ oscillator: OscillatorNode; gain: GainNode }> = [];

  const stopActiveNodes = () => {
    activeNodes.forEach(({ oscillator, gain }) => {
      try {
        oscillator.stop();
      } catch {
        /* already stopped */
      }
      try {
        oscillator.disconnect();
      } catch {
        /* already disconnected */
      }
      try {
        gain.disconnect();
      } catch {
        /* already disconnected */
      }
    });
    activeNodes = [];
  };

  const playRingBurst = () => {
    if (stopped) return;
    navigator.vibrate?.([250, 150, 250]);
    try {
      const context = getAudioContext();
      void context.resume().catch(() => {});
      stopActiveNodes();

      const now = context.currentTime;
      const bursts = [0, 0.36];
      const nextNodes: Array<{ oscillator: OscillatorNode; gain: GainNode }> = [];

      [440, 480].forEach((frequency) => {
        const oscillator = context.createOscillator();
        const gain = context.createGain();
        oscillator.type = "sine";
        oscillator.frequency.value = frequency;
        gain.gain.setValueAtTime(0.0001, now);

        bursts.forEach((offset) => {
          const start = now + offset;
          const end = start + 0.24;
          gain.gain.setValueAtTime(0.0001, start);
          gain.gain.linearRampToValueAtTime(0.075, start + 0.02);
          gain.gain.setValueAtTime(0.075, end - 0.03);
          gain.gain.linearRampToValueAtTime(0.0001, end);
        });

        oscillator.connect(gain);
        gain.connect(context.destination);
        oscillator.start(now);
        oscillator.stop(now + 0.7);
        nextNodes.push({ oscillator, gain });
      });

      activeNodes = nextNodes;
    } catch {
      // Ignore Web Audio errors when autoplay is blocked before gesture unlock.
    }
  };

  playRingBurst();
  const intervalId = window.setInterval(playRingBurst, 3000);

  return () => {
    if (stopped) return;
    stopped = true;
    window.clearInterval(intervalId);
    stopActiveNodes();
    navigator.vibrate?.(0);
  };
}

export function stopBookingEndRingtone(): void {
  if (activeBookingEndRingtoneTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(activeBookingEndRingtoneTimer);
    activeBookingEndRingtoneTimer = null;
  }
  if (activeBookingEndRingtoneStop) {
    const stop = activeBookingEndRingtoneStop;
    activeBookingEndRingtoneStop = null;
    stop();
  }
}

export function startBookingEndRingtone(durationMs = 30_000): () => void {
  stopBookingEndRingtone();
  if (typeof window === "undefined") {
    return () => {};
  }
  const stopRing = startIncomingCallRingtone();
  let stopped = false;
  const stop = () => {
    if (stopped) return;
    stopped = true;
    if (activeBookingEndRingtoneTimer !== null) {
      window.clearTimeout(activeBookingEndRingtoneTimer);
      activeBookingEndRingtoneTimer = null;
    }
    if (activeBookingEndRingtoneStop === stop) {
      activeBookingEndRingtoneStop = null;
    }
    stopRing();
  };
  activeBookingEndRingtoneStop = stop;
  if (Number.isFinite(durationMs) && durationMs > 0) {
    activeBookingEndRingtoneTimer = window.setTimeout(stop, durationMs);
  }
  return stop;
}

export function stopPiercingPiezoSqueal(): void {
  if (activePiezoSqueal) {
    activePiezoSqueal.stop();
    activePiezoSqueal = null;
  }
}

export function stopIncomingAlarm(): void {
  if (activeContinuousSiren) {
    activeContinuousSiren.stop();
    activeContinuousSiren = null;
  }
  stopPiercingPiezoSqueal();
  activeSirens.forEach((siren) => siren.stop());
  activeSirens = [];
  stopBookingEndRingtone();
}

export function startPiercingPiezoSqueal(volume?: number): void {
  if (typeof window === "undefined") return;
  if (activePiezoSqueal) return;

  if (activeContinuousSiren) {
    activeContinuousSiren.stop();
    activeContinuousSiren = null;
  }
  activeSirens.forEach((siren) => siren.stop());
  activeSirens = [];

  let stopped = false;
  let activeCycle: { oscillators: OscillatorNode[]; master: GainNode } | null = null;

  const stopActiveCycle = () => {
    if (!activeCycle) return;
    activeCycle.oscillators.forEach((oscillator) => {
      try {
        oscillator.stop();
      } catch {
        /* already stopped */
      }
      try {
        oscillator.disconnect();
      } catch {
        /* already disconnected */
      }
    });
    try {
      activeCycle.master.disconnect();
    } catch {
      /* already disconnected */
    }
    activeCycle = null;
  };

  const playPulseCycle = () => {
    if (stopped) return;
    navigator.vibrate?.([350, 100, 350, 100, 350]);
    try {
      const context = getAudioContext();
      if (context.state === "suspended") {
        void context.resume().catch(() => {});
      }
      stopActiveCycle();

      const selectedVolume = volume ?? getIncomingAlarmSettings().volume;
      const level = Math.min(1, Math.max(0, selectedVolume / 100));
      if (level === 0) return;

      const now = context.currentTime;
      const cycleDuration = 1.2;
      const peakGain = Math.max(0.0001, level * 0.28);
      const master = context.createGain();
      master.gain.setValueAtTime(0.0001, now);

      // 3 rapid piercing pulses per 1.2s cycle
      [0, 0.34, 0.68].forEach((offset) => {
        const start = now + offset;
        const end = start + 0.24;
        master.gain.setValueAtTime(0.0001, start);
        master.gain.linearRampToValueAtTime(peakGain, start + 0.015);
        master.gain.setValueAtTime(peakGain, end - 0.02);
        master.gain.linearRampToValueAtTime(0.0001, end);
      });
      master.connect(context.destination);

      const specs: Array<{ type: OscillatorType; baseFreq: number; peakFreq: number }> = [
        { type: "square", baseFreq: 2850, peakFreq: 3550 },
        { type: "sawtooth", baseFreq: 3150, peakFreq: 3750 },
      ];

      const oscillators = specs.map(({ type, baseFreq, peakFreq }) => {
        const oscillator = context.createOscillator();
        oscillator.type = type;
        oscillator.frequency.setValueAtTime(baseFreq, now);
        [0, 0.34, 0.68].forEach((offset) => {
          const start = now + offset;
          oscillator.frequency.setValueAtTime(baseFreq, start);
          oscillator.frequency.exponentialRampToValueAtTime(peakFreq, start + 0.12);
          oscillator.frequency.exponentialRampToValueAtTime(baseFreq, start + 0.24);
        });
        oscillator.connect(master);
        oscillator.start(now);
        oscillator.stop(now + cycleDuration + 0.05);
        return oscillator;
      });

      activeCycle = { oscillators, master };
    } catch {
      // Ignore Web Audio errors when autoplay is blocked before gesture unlock.
    }
  };

  playPulseCycle();
  const intervalId = window.setInterval(playPulseCycle, 1250);

  activePiezoSqueal = {
    stop: () => {
      if (stopped) return;
      stopped = true;
      window.clearInterval(intervalId);
      stopActiveCycle();
      navigator.vibrate?.(0);
    },
  };
}

export function startContinuousArrivalSiren(volume?: number): void {
  if (activeContinuousSiren || typeof window === "undefined") return;
  let stopped = false;
  let activeCycle: { oscillators: OscillatorNode[]; master: GainNode } | null = null;

  const stopActiveCycle = () => {
    if (!activeCycle) return;
    activeCycle.oscillators.forEach((oscillator) => {
      try {
        oscillator.stop();
      } catch {
        /* already stopped */
      }
      try {
        oscillator.disconnect();
      } catch {
        /* already disconnected */
      }
    });
    try {
      activeCycle.master.disconnect();
    } catch {
      /* already disconnected */
    }
    activeCycle = null;
  };

  const playCycle = () => {
    if (stopped) return;
    navigator.vibrate?.([300, 150, 300]);
    try {
      const context = getAudioContext();
      if (context.state === "suspended") {
        void context.resume().catch(() => {});
      }
      stopActiveCycle();

      const selectedVolume = volume ?? getIncomingAlarmSettings().volume;
      const level = Math.min(1, Math.max(0, selectedVolume / 100));
      if (level === 0) return;

      const now = context.currentTime;
      const duration = 2.2;
      const master = context.createGain();
      master.gain.setValueAtTime(0.0001, now);
      master.gain.exponentialRampToValueAtTime(Math.max(0.0001, level * 0.22), now + 0.12);
      master.gain.setValueAtTime(Math.max(0.0001, level * 0.22), now + duration - 0.15);
      master.gain.exponentialRampToValueAtTime(0.0001, now + duration);
      master.connect(context.destination);

      const oscillators = [-9, 9].map((detune) => {
        const oscillator = context.createOscillator();
        oscillator.type = "sawtooth";
        oscillator.detune.value = detune;
        oscillator.frequency.setValueAtTime(410, now);
        oscillator.frequency.exponentialRampToValueAtTime(880, now + 1.1);
        oscillator.frequency.exponentialRampToValueAtTime(410, now + duration);
        oscillator.connect(master);
        oscillator.start(now);
        oscillator.stop(now + duration + 0.05);
        return oscillator;
      });

      activeCycle = { oscillators, master };
    } catch {
      // Ignore Web Audio errors when autoplay is blocked before gesture unlock.
    }
  };

  activeSirens.forEach((siren) => siren.stop());
  activeSirens = [];

  playCycle();
  const intervalId = window.setInterval(playCycle, 2200);

  activeContinuousSiren = {
    stop: () => {
      if (stopped) return;
      stopped = true;
      window.clearInterval(intervalId);
      stopActiveCycle();
      navigator.vibrate?.(0);
    },
  };
}

export async function playAirRaidSiren(volume?: number, durationMs = 6500): Promise<void> {
  if (activeContinuousSiren || typeof window === "undefined") return;
  stopIncomingAlarm();
  const context = getAudioContext();
  if (context.state === "suspended") await context.resume();

  const selectedVolume = volume ?? getIncomingAlarmSettings().volume;
  const level = Math.min(1, Math.max(0, selectedVolume / 100));
  if (level === 0) return;

  const now = context.currentTime;
  const duration = Math.max(1, durationMs / 1000);
  const master = context.createGain();
  master.gain.setValueAtTime(0.0001, now);
  master.gain.exponentialRampToValueAtTime(Math.max(0.0001, level * 0.22), now + 0.12);
  master.gain.setValueAtTime(Math.max(0.0001, level * 0.22), now + duration - 0.25);
  master.gain.exponentialRampToValueAtTime(0.0001, now + duration);
  master.connect(context.destination);

  const oscillators = [-9, 9].map((detune) => {
    const oscillator = context.createOscillator();
    oscillator.type = "sawtooth";
    oscillator.detune.value = detune;
    for (let offset = 0; offset < duration; offset += 2.2) {
      const start = now + offset;
      const peak = Math.min(now + duration, start + 1.1);
      const end = Math.min(now + duration, start + 2.2);
      oscillator.frequency.setValueAtTime(410, start);
      oscillator.frequency.exponentialRampToValueAtTime(880, peak);
      oscillator.frequency.exponentialRampToValueAtTime(410, end);
    }
    oscillator.connect(master);
    oscillator.start(now);
    oscillator.stop(now + duration + 0.05);
    return oscillator;
  });

  const siren = {
    stop: () => {
      oscillators.forEach((oscillator) => {
        try {
          oscillator.stop();
        } catch {
          /* already stopped */
        }
        oscillator.disconnect();
      });
      master.disconnect();
    },
  };
  activeSirens = [siren];
  window.setTimeout(() => {
    if (activeSirens.includes(siren)) activeSirens = [];
  }, durationMs + 200);
}

export async function playDeferredArrivalChime(volume?: number): Promise<void> {
  if (typeof window === "undefined") return;
  if (typeof navigator !== "undefined") {
    navigator.vibrate?.([200, 100, 200]);
  }
  const context = getAudioContext();
  if (context.state === "suspended") await context.resume();

  const selectedVolume = volume ?? getIncomingAlarmSettings().volume;
  const level = Math.min(1, Math.max(0, selectedVolume / 100));
  if (level === 0) return;

  const now = context.currentTime;
  const peakGain = Math.max(0.0001, level * 0.16);
  const notes: Array<{ frequency: number; startOffset: number; duration: number }> = [
    { frequency: 587.33, startOffset: 0, duration: 0.3 },
    { frequency: 880, startOffset: 0.28, duration: 0.42 },
  ];

  notes.forEach(({ frequency, startOffset, duration }) => {
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    const start = now + startOffset;
    const end = start + duration;
    oscillator.type = "sine";
    oscillator.frequency.setValueAtTime(frequency, start);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.linearRampToValueAtTime(peakGain, start + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, end);
    oscillator.connect(gain);
    gain.connect(context.destination);
    oscillator.start(start);
    oscillator.stop(end + 0.02);
  });
}

export async function playBookingAlarm(durationMs = 6000): Promise<void> {
  if (typeof window === "undefined") return;
  stopIncomingAlarm();
  const context = getAudioContext();
  if (context.state === "suspended") await context.resume();

  const selectedVolume = getIncomingAlarmSettings().volume;
  const level = Math.min(1, Math.max(0, selectedVolume / 100));
  if (level === 0) return;

  const now = context.currentTime;
  const duration = Math.max(1, durationMs / 1000);
  const master = context.createGain();
  master.gain.setValueAtTime(0.0001, now);
  master.gain.linearRampToValueAtTime(Math.max(0.0001, level * 0.32), now + 0.03);
  master.connect(context.destination);

  const oscillators = [880, 1175].map((frequency, index) => {
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    oscillator.type = "square";
    oscillator.frequency.value = frequency;
    gain.gain.setValueAtTime(0.0001, now);
    for (let offset = index * 0.16; offset < duration; offset += 1.25) {
      const start = now + offset;
      const end = Math.min(now + duration, start + 0.28);
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.linearRampToValueAtTime(0.7, start + 0.015);
      gain.gain.setValueAtTime(0.7, Math.max(start + 0.015, end - 0.025));
      gain.gain.linearRampToValueAtTime(0.0001, end);
    }
    oscillator.connect(gain);
    gain.connect(master);
    oscillator.start(now);
    oscillator.stop(now + duration + 0.05);
    return { oscillator, gain };
  });

  const alarm = {
    stop: () => {
      oscillators.forEach(({ oscillator, gain }) => {
        try {
          oscillator.stop();
        } catch {
          /* already stopped */
        }
        oscillator.disconnect();
        gain.disconnect();
      });
      master.disconnect();
    },
  };
  activeSirens = [alarm];
  window.setTimeout(() => {
    if (activeSirens.includes(alarm)) activeSirens = [];
  }, durationMs + 200);
}
