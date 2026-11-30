// jafo /live service worker — push alerts + installable app. No offline caching:
// this is a live feed, stale data would be worse than none.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = { title: "JAFO", body: e.data && e.data.text() }; }
  e.waitUntil(self.registration.showNotification(d.title || "JAFO Live", {
    body: d.body || "",
    tag: d.tag,
    renotify: false,
    icon: "/static/jafo-icon-512.png",
    badge: "/static/jafo-heli-192.png",
    data: { url: d.url || "/live" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/live";
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) {
      if (w.url.includes("/live")) { await w.focus(); w.navigate(url); return; }
    }
    await self.clients.openWindow(url);
  })());
});

// Installed-app offline fallback. Only page navigations are touched, and only when
// the network fails: everything else goes straight to the network as before.
const OFFLINE_HTML = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>JAFO Live · offline</title><body style="font:16px system-ui,sans-serif;background:#eef2f8;color:#14202e;display:grid;place-items:center;min-height:90vh;margin:0;padding:16px;text-align:center">
<div><img src="/static/pwa-192.png" width="96" height="96" alt=""><h1 style="font-size:22px">You're offline</h1>
<p>JAFO Live is a live feed, so it needs a connection.</p><button onclick="location.reload()" style="font:600 16px system-ui;padding:10px 20px;border-radius:999px;border:0;background:#1f6fe0;color:#fff">Try again</button></div>`;
self.addEventListener("fetch", (e) => {
  if (e.request.mode !== "navigate") return;
  e.respondWith(fetch(e.request).catch(() =>
    new Response(OFFLINE_HTML, { headers: { "Content-Type": "text/html; charset=utf-8" } })));
});
