// Only this public shell is available offline. Session and boarding requests go to the server.
const cacheName = 'bus-scanner-shell-v3';
const page = '/bus/scanner/';
const assets = new Set([page, '/bus/logo.png', page + 'jsQR.js', page + 'manifest.webmanifest',
  page + 'icon-192.png', page + 'icon-512.png']);

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(cacheName);
    await cache.addAll([...assets].map(path => new Request(path, {cache: 'reload'})));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter(name => name.startsWith('bus-scanner-shell-') && name !== cacheName)
      .map(name => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== self.location.origin || url.search ||
      !assets.has(url.pathname)) return;

  e.respondWith((async () => {
    try {
      const response = await fetch(e.request);
      if (response.ok && !response.redirected) {
        // A full disk must not block an online scan.
        try {
          const cache = await caches.open(cacheName);
          await cache.put(url.pathname, response.clone());
        } catch {}
      }
      return response;
    } catch (error) {
      const cached = await (await caches.open(cacheName)).match(url.pathname);
      if (cached) return cached;
      throw error;
    }
  })());
});
