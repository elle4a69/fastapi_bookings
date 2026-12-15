/**
 * Typed wrapper around the Android WebView JavaScript bridge
 * (`window.UserBridge` / `window.EmployeeBridge`).
 *
 * Every function is a safe no-op in standard desktop/mobile browsers when no
 * native Android bridge is injected.
 */

export interface AndroidNativeBridge {
  enterCallAudioMode?: (speaker?: boolean) => void;
  exitCallAudioMode?: () => void;
  refreshVoiceTrigger?: (voiceGuardUntilIso?: string | null) => void;
  openDeviceReadiness?: () => void;
  triggerTestAlarm?: () => void;
  onWebLogout?: () => void;
}

declare global {
  interface Window {
    UserBridge?: AndroidNativeBridge;
    EmployeeBridge?: AndroidNativeBridge;
  }
}

function getNativeBridge(): AndroidNativeBridge | null {
  if (typeof window === "undefined") {
    return null;
  }
  const bridge = window.UserBridge ?? window.EmployeeBridge ?? null;
  if (!bridge || typeof bridge !== "object") {
    return null;
  }
  return bridge;
}

/**
 * Returns true when running inside the Android companion WebView with
 * `window.UserBridge` or `window.EmployeeBridge` injected.
 */
export function isAndroidApp(): boolean {
  return getNativeBridge() !== null;
}

/**
 * Switch Android AudioManager into communication / voice-call mode before
 * establishing a WebRTC arrival call.
 */
export function enterCallAudioMode(speaker?: boolean): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.enterCallAudioMode !== "function") {
    return;
  }
  if (typeof speaker === "boolean") {
    try {
      bridge.enterCallAudioMode(speaker);
      return;
    } catch {
      // Handle 0-arg @JavascriptInterface overload on older APK builds
    }
  }
  try {
    bridge.enterCallAudioMode(speaker ?? true);
  } catch {
    bridge.enterCallAudioMode();
  }
}

/**
 * Restore Android AudioManager to normal mode after a WebRTC call ends,
 * fails, or unmounts.
 */
export function exitCallAudioMode(): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.exitCallAudioMode !== "function") {
    return;
  }
  bridge.exitCallAudioMode();
}

/**
 * Notify the Android companion app that Voice Guard or voice-trigger state
 * changed (e.g. after sending Slot 3 Room Details).
 */
export function refreshVoiceTrigger(voiceGuardUntilIso?: string | null): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.refreshVoiceTrigger !== "function") {
    return;
  }
  if (typeof voiceGuardUntilIso === "string" && voiceGuardUntilIso.trim().length > 0) {
    try {
      bridge.refreshVoiceTrigger(voiceGuardUntilIso.trim());
      return;
    } catch {
      // Handle 0-arg @JavascriptInterface overload on older APK builds
    }
  }
  bridge.refreshVoiceTrigger();
}

/**
 * Open the native Android device-readiness / battery-optimization checklist screen.
 */
export function openDeviceReadiness(): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.openDeviceReadiness !== "function") {
    return;
  }
  bridge.openDeviceReadiness();
}

/**
 * Trigger a native Android hardware test alarm via the companion app.
 */
export function triggerTestAlarm(): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.triggerTestAlarm !== "function") {
    return;
  }
  bridge.triggerTestAlarm();
}

/**
 * Notify the native Android shell when the web admin session logs out or expires
 * so the native ForegroundService can tear down its SSE session cleanly.
 */
export function onWebLogout(): void {
  const bridge = getNativeBridge();
  if (!bridge || typeof bridge.onWebLogout !== "function") {
    return;
  }
  bridge.onWebLogout();
}
