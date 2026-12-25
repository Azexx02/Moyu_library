// Minimal installable PWA Service Worker.
// Intentionally does NOT cache private library API, image, or document responses.

self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", () => {
  // Pass through all network requests directly to keep private data strictly fresh.
});
