/* Spy – service worker: deixa o app instalável e abre mesmo sem internet. */
const CACHE = "spy-v3";
const BASICO = ["/", "/manifest.webmanifest", "/icones/icone-192.png", "/icones/icone-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(BASICO)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  // páginas: tenta a rede primeiro (sempre a versão nova); sem internet, usa a cópia
  if (req.mode === "navigate") {
    const app = url.pathname === "/";   // termos e privacidade não substituem a cópia do app
    e.respondWith(fetch(req).then((r) => { if (app && r.ok) { const c = r.clone(); caches.open(CACHE).then((k) => k.put("/", c)); } return r; })
      .catch(() => caches.match(app ? "/" : req).then((r) => r || caches.match("/"))));
    return;
  }
  // ícones e manifesto: cópia primeiro
  if (BASICO.includes(url.pathname) || url.pathname.startsWith("/icones/")) {
    e.respondWith(caches.match(req).then((r) => r || fetch(req)));
  }
  // dados da API: sempre da rede (nada de dado velho)
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const link = (e.notification.data && e.notification.data.link) || "/";
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((cs) => {
    if (link.startsWith("https://wa.me/")) return self.clients.openWindow(link);
    for (const c of cs) if ("focus" in c) return c.focus();
    return self.clients.openWindow(link);
  }));
});
