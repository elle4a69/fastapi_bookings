/* Service worker extension for structural, PII-free Web Push arrival alerts. */

self.addEventListener("push", (event) => {
  let data = {};
  if (event.data) {
    try {
      data = event.data.json();
    } catch {
      data = { title: "Customer Arrival Alert", body: event.data.text() };
    }
  }

  const title = typeof data.title === "string" && data.title ? data.title : "Customer Arrival Alert";
  const body =
    typeof data.body === "string" && data.body
      ? data.body
      : "A customer has arrived at your venue.";
  const tag = typeof data.tag === "string" && data.tag ? data.tag : "arrival-alert";
  const url =
    typeof data.url === "string" && data.url.startsWith("/")
      ? data.url
      : "/admin/sms-assistant?tab=arrivals";

  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      tag,
      renotify: true,
      icon: "/icons/pwa-192x192.png",
      badge: "/icons/pwa-192x192.png",
      data: { url },
    }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const targetUrl =
    (event.notification && event.notification.data && event.notification.data.url) ||
    "/admin/sms-assistant?tab=arrivals";

  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ("focus" in client && client.url.startsWith(self.location.origin)) {
          if ("navigate" in client && !client.url.includes("tab=arrivals")) {
            void client.navigate(targetUrl);
          }
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    }),
  );
});
