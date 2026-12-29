// Keeps the app itself available offline. Cards and audio are cached by app.js.
// The server puts the script and the styles inside "/", so the page is always one version.
const SHELL = "shell-2";
const FILES = ["/", "/manifest.webmanifest", "/icon-180.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(SHELL).then((c) => c.addAll(FILES.map((f) => new Request(f, { cache: "reload" })))).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key.startsWith("shell-") && key !== SHELL) await caches.delete(key);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin || !FILES.includes(url.pathname)) return;
  if (url.pathname === "/" && event.request.mode !== "navigate") return;  // app.js fetching its next version
  event.respondWith((async () => {
    const cache = await caches.open(SHELL);
    try {
      const res = await fetch(event.request, { signal: AbortSignal.timeout(4000) });
      if (res.ok) await cache.put(url.pathname, res.clone());
      return res;
    } catch {
      return (await cache.match(url.pathname)) || Response.error();
    }
  })());
});
