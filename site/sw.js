// Offline support: app shell cache-first, charger data network-first.
const CACHE = "charge-scout-v2";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icon-192.png", "icon-512.png"];
self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  // Data and the page itself: try the network first so updates show up, fall back to cache offline.
  if (url.pathname.endsWith("chargers.json") || e.request.mode === "navigate") {
    // GitHub Pages sends max-age=600; revalidate so a deploy shows up on the next reload.
    e.respondWith(fetch(e.request, {cache: "no-cache"}).then(r => {
      if (r.ok) { const c = r.clone(); caches.open(CACHE).then(ca => ca.put(e.request, c)); }
      return r;
    }).catch(() => caches.match(e.request).then(m => m || caches.match("index.html"))));
    return;
  }
  e.respondWith(caches.match(e.request).then(m => m || fetch(e.request)));
});
