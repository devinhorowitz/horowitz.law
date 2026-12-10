/* Service worker for horowitz.law — the installable layer of the Watch.
   Strategy, in one breath: pages are network-first so the feed is always
   fresh when you have signal, with the cached copy as the courthouse-basement
   fallback; the content-hashed assets under /a/ (base.<hash>.css, app.<hash>.js,
   ...) are cache-first because new content gets a new filename, so a cached copy
   is never stale; the subset fonts keep their names across a re-subset, so they
   are stale-while-revalidate (served fast from cache, refreshed in the
   background) and a re-subset reaches returning visitors without a cache bump;
   the feeds and the subscribe API are never intercepted. Bump CACHE when the
   strategy changes.

   Served from /service-worker.js, a URL no _headers rule caches immutable. The
   identical copy at /sw.js exists only for browsers whose registration predates
   the move (scripts/check_site.py keeps the two byte-identical); docs/MAINTENANCE.md
   says when it can go. */

var CACHE = "gaw-v5";
// The pages precached at install for offline reading. Assets are not listed: their
// hashed names change with every edit, and the cache-first branch below stores each
// one the first time a page under this worker loads it.
var SHELL = ["/", "/opinions", "/archive", "/changes", "/stats", "/digests",
             "/subscribe", "/colophon", "/resume"];

self.addEventListener("install", function (e) {
  e.waitUntil(
    caches.open(CACHE).then(function (c) { return c.addAll(SHELL); })
          .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (e) {
  e.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE; })
                             .map(function (k) { return caches.delete(k); }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener("fetch", function (e) {
  var req = e.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;            // Turnstile etc. pass through
  if (url.pathname.startsWith("/api/")) return;                // never cache the API
  if (url.pathname.endsWith(".xml")) return;                   // feeds stay live

  // Immutable by construction: the content-hashed copies under /a/. Their filename
  // changes when the content does, so a cached hit is always current -> cache-first.
  // Navigations are excluded: a page opened under /a/ must stay network-first, or it
  // would be pinned (CSP header included) until the next CACHE bump.
  if (url.pathname.startsWith("/a/") && req.mode !== "navigate" && req.destination !== "document") {
    e.respondWith(
      caches.match(req).then(function (hit) {
        return hit || fetch(req).then(function (res) {
          if (res.ok) {                                  // never cache a 404/5xx: a deploy-race
            var copy = res.clone();                      // miss would otherwise be served forever
            caches.open(CACHE).then(function (c) { c.put(req, copy); });
          }
          return res;
        });
      })
    );
    return;
  }

  // Subset fonts keep their filenames, so a plain cache-first would pin the old
  // subset forever. Stale-while-revalidate: answer from cache for speed, but always
  // refetch in the background and update the cache, so a re-subset (same filename,
  // new glyphs) is picked up on the next load without a CACHE bump.
  if (url.pathname.startsWith("/fonts/")) {
    e.respondWith(
      caches.open(CACHE).then(function (c) {
        return c.match(req).then(function (hit) {
          var net = fetch(req).then(function (res) {
            if (res.ok) c.put(req, res.clone());         // refresh cache; skip 404/5xx
            return res;
          }).catch(function () { return hit; });         // offline: fall back to the cached copy
          return hit || net;                             // serve stale now, or wait on the network
        });
      })
    );
    return;
  }

  // Everything else (pages, permalinks, icons): fresh first, cache fallback,
  // and the Watch itself as the last-resort offline landing.
  e.respondWith(
    fetch(req).then(function (res) {
      if (res.ok) {                                      // only cache a good response
        var copy = res.clone();
        caches.open(CACHE).then(function (c) { c.put(req, copy); });
      }
      return res;
    }).catch(function () {
      return caches.match(req).then(function (hit) {
        return hit || caches.match("/opinions");
      });
    })
  );
});
