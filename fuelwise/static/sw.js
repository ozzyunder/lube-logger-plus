// Fuelwise Navigator service worker: makes the app installable and lets the
// shell open with a weak signal. API calls and map tiles are never cached here
// (tiles are cached by the browser; plans must be fresh).
const SHELL = 'fuelwise-nav-v1';
const ASSETS = ['nav', 'icon.svg', 'manifest.webmanifest',
  'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css', 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== SHELL).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.pathname.includes('/api/')) return;
  const shell = url.origin === location.origin ? ASSETS.some(a => url.pathname.endsWith('/' + a)) : ASSETS.includes(url.href);
  if (!shell) return;
  // network first, cached copy when offline
  e.respondWith(fetch(e.request).then(r => {
    const copy = r.clone(); caches.open(SHELL).then(c => c.put(e.request, copy)); return r;
  }).catch(() => caches.match(e.request)));
});
