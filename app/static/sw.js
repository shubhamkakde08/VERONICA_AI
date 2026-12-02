/* VERONICA service worker v2: makes the web app installable (Add to Home screen). Always network - live ERP data is never cached.
   v2: dashboards, downloads and API calls are NOT routed through the worker. Large dashboard pages (10+ MB) passing
   through respondWith() made the worker hang at ~100% CPU / 2 GB and froze the Sales Order MIS (slicers, tabs, navigation). */
const BYPASS = /^\/(dash|api|vendor|static|download|downloads|files|output|export)(\/|$)/i;
self.addEventListener("install", e => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  if (e.request.mode !== "navigate") return;                       // scripts, images, fetch() calls: browser handles them directly
  const u = new URL(e.request.url);
  if (u.origin !== self.location.origin || BYPASS.test(u.pathname) || u.searchParams.has("go") || u.searchParams.has("k")) return;
  e.respondWith(fetch(e.request).catch(() => new Response(
    "<meta name=viewport content='width=device-width'><body style='background:#02060d;color:#a9e3ff;font:16px sans-serif;display:grid;place-items:center;height:100vh'>VERONICA is offline - check the network and try again.</body>",
    { headers: { "Content-Type": "text/html" } })));
});
