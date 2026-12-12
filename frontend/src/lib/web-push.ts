import { apiClient } from "@/lib/api";

export interface WebPushSubscribeResponse {
  id: number;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface WebPushTestResponse {
  attempted: number;
  sent: number;
  deactivated: number;
  failed: number;
}

export function isWebPushSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    "serviceWorker" in navigator &&
    "PushManager" in window &&
    "Notification" in window
  );
}

export function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = "=".repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, "+").replace(/_/g, "/");
  const rawData = window.atob(base64);
  const buffer = new ArrayBuffer(rawData.length);
  const outputArray = new Uint8Array(buffer);
  for (let i = 0; i < rawData.length; i += 1) {
    outputArray[i] = rawData.charCodeAt(i);
  }
  return outputArray;
}

export async function getExistingPushSubscription(): Promise<PushSubscription | null> {
  if (!isWebPushSupported()) return null;
  const registration = await navigator.serviceWorker.ready;
  return registration.pushManager.getSubscription();
}

export async function subscribeToWebPush(): Promise<WebPushSubscribeResponse> {
  if (!isWebPushSupported()) {
    throw new Error("Web Push notifications are not supported in this browser.");
  }

  const permission =
    Notification.permission === "granted"
      ? "granted"
      : await Notification.requestPermission();
  if (permission !== "granted") {
    throw new Error("Browser notification permission was denied.");
  }

  const { public_key: publicKey } = await apiClient.get<{ public_key: string }>(
    "/api/admin/push/vapid-public-key",
  );
  if (!publicKey) {
    throw new Error("Server VAPID public key is unavailable.");
  }

  const registration = await navigator.serviceWorker.ready;
  let subscription = await registration.pushManager.getSubscription();
  if (!subscription) {
    subscription = await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(publicKey),
    });
  }

  const serialized = subscription.toJSON();
  const p256dh = serialized.keys?.p256dh;
  const auth = serialized.keys?.auth;
  if (!serialized.endpoint || !p256dh || !auth) {
    throw new Error("Browser push subscription is missing encryption keys.");
  }

  return apiClient.post<WebPushSubscribeResponse>("/api/admin/push/subscribe", {
    endpoint: serialized.endpoint,
    keys: { p256dh, auth },
    user_agent: navigator.userAgent.slice(0, 255),
  });
}

export async function unsubscribeFromWebPush(): Promise<boolean> {
  if (!isWebPushSupported()) return false;
  const subscription = await getExistingPushSubscription();
  if (!subscription) return false;

  const endpoint = subscription.endpoint;
  try {
    await apiClient.delete<{ revoked: boolean }>("/api/admin/push/subscribe", {
      data: { endpoint },
    });
  } finally {
    await subscription.unsubscribe();
  }
  return true;
}

export async function sendTestWebPush(): Promise<WebPushTestResponse> {
  return apiClient.post<WebPushTestResponse>("/api/admin/push/test");
}
