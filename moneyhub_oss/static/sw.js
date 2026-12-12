const VERSION = "__VERSION__";
importScripts("/session.js?v=" + VERSION);
const CACHE = "mh-shell-v2-" + VERSION;
const SHELL = ["/", "/tokens.css?v=" + VERSION, "/app.css?v=" + VERSION, "/session.js?v=" + VERSION, "/app.js?v=" + VERSION, "/charts.css?v=" + VERSION, "/charts.js?v=" + VERSION, "/catsearch.js?v=" + VERSION, "/seal.js?v=" + VERSION, "/manifest.webmanifest", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
  "/fonts/Inter-latin-var.woff2"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys().then((ks) => Promise.all(ks.filter((k) => k.startsWith("mh-shell-") && k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith("/api/")) return;
  // App routes live in the hash. Other documents (including /connect) need the network.
  const isNav = req.mode === "navigate";
  if (isNav && url.pathname !== "/" && url.pathname !== "/index.html") return;
  const key = isNav ? "/" : url.pathname + url.search;
  if (!SHELL.includes(key)) return;
  e.respondWith((async () => {
    let res;
    try { res = await fetch(req); }
    catch { return (await (await caches.open(CACHE)).match(key)) || Response.error(); }
    if (res.ok && !res.redirected) {
      try { await (await caches.open(CACHE)).put(key, res.clone()); } catch { /* full cache */ }
    }
    return res;
  })());
});

self.addEventListener("push", (e) => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = {}; }
  const url = typeof d.url === "string" && d.url.startsWith("#/") ? d.url : "#/dashboard";
  e.waitUntil(self.registration.showNotification(d.title || "Plainbook", {
    body: d.body || "", tag: d.tag || "moneyhub", icon: "/icon-192.png", badge: "/icon-192.png", data: { url },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const hash = e.notification.data && typeof e.notification.data.url === "string" && e.notification.data.url.startsWith("#/") ? e.notification.data.url : "#/dashboard";
  const target = new URL("/" + hash, self.location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((wins) => {
    const w = wins.find((c) => new URL(c.url).origin === self.location.origin);
    if (w) { w.postMessage({ type: "open", url: hash }); return w.focus(); }
    return self.clients.openWindow(target);
  }));
});

self.addEventListener("pushsubscriptionchange", (e) => {
  e.waitUntil((async () => {
    const r = await fetch("/api/push", { credentials: "same-origin" });
    if (!r.ok) return;
    const st = await r.json();
    if (!st.public_key) return;
    const key = Uint8Array.from(atob(st.public_key.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - st.public_key.length % 4) % 4)), (c) => c.charCodeAt(0));
    const sub = await self.registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    if (e.oldSubscription) await self.mhSessionFetch("/api/push/unsubscribe", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ endpoint: e.oldSubscription.endpoint }) });
    await self.mhSessionFetch("/api/push/subscribe", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ subscription: sub.toJSON(), device: "renewed" }) });
  })().catch(() => {}));
});
