// Hermetic behavior tests for the service worker (public/service-worker.js).
//
// The worker decides, per request, whether a visitor sees the network or a cached copy, and a
// mistake there is invisible in CI and permanent for the visitor: a cache-first rule on the wrong
// URL pins a stale file until the next CACHE bump, and a cached 404 is served forever. The
// strategy changed with the move to content-hashed filenames (/a/<stem>.<hash>.<ext>): the old
// worker trusted any ?v= query as immutable, but Pages ignores the query, which is how a deploy
// race once pinned an old app.js for a year. So the strategy is pinned here as behavior, not text.
//
// The worker runs in a node:vm sandbox with a fake `self`, an in-memory CacheStorage, and a
// recording `fetch`, so nothing reaches the network. Node's own URL and Response are used, so the
// clone/status semantics are the real ones.
//
// Run: node --test scripts/test_service_worker.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const REPO = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const SRC = fs.readFileSync(path.join(REPO, "public", "service-worker.js"), "utf8");
const ORIGIN = "https://horowitz.law";

const keyOf = (req) => (typeof req === "string" ? new URL(req, ORIGIN).href : req.url);
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise((r) => setImmediate(r)); };

function makeWorker() {
  const listeners = {};
  const store = new Map();                       // cache name -> Map(url -> Response)
  const net = [];                                // every URL the worker sent to the network
  let respond = (req) => new Response("net:" + keyOf(req), { status: 200 });
  const open = async (name) => {
    if (!store.has(name)) store.set(name, new Map());
    const m = store.get(name);
    return {
      match: async (req) => m.get(keyOf(req))?.clone(),
      put: async (req, res) => { m.set(keyOf(req), res); },
      addAll: async (urls) => { for (const u of urls) m.set(keyOf(u), new Response("shell:" + u)); },
    };
  };
  const caches = {
    open,
    match: async (req) => {
      for (const m of store.values()) { const r = m.get(keyOf(req)); if (r) return r.clone(); }
      return undefined;
    },
    keys: async () => [...store.keys()],
    delete: async (k) => store.delete(k),
  };
  const self = {
    addEventListener: (type, fn) => { listeners[type] = fn; },
    location: { origin: ORIGIN },
    skipWaiting: async () => {},
    clients: { claim: async () => {} },
  };
  const ctx = {
    self, caches, URL, Response, Promise,
    fetch: async (req) => { net.push(keyOf(req)); return respond(req); },
  };
  vm.createContext(ctx);
  vm.runInContext(SRC, ctx, { filename: "service-worker.js" });
  return {
    ctx, store, net, listeners, open,
    setNetwork(fn) { respond = fn; },
    async lifecycle(type) {
      let p = null;
      listeners[type]({ waitUntil: (x) => { p = x; } });
      await p;
    },
    // Dispatch a fetch; resolve to the Response, or null when the worker does not intercept.
    async get(pathOrUrl, { mode = "no-cors", destination = "script", method = "GET" } = {}) {
      const req = { url: new URL(pathOrUrl, ORIGIN).href, method, mode, destination };
      let responded = null;
      listeners.fetch({ request: req, respondWith: (p) => { responded = p; } });
      if (!responded) return null;
      const res = await responded;
      await settle();                            // let the fire-and-forget cache.put land
      return res;
    },
  };
}

test("sw.js is a byte-identical copy of service-worker.js", () => {
  const legacy = fs.readFileSync(path.join(REPO, "public", "sw.js"), "utf8");
  assert.equal(legacy, SRC);
});

test("the cache name was bumped for the hashed-filename strategy", () => {
  const w = makeWorker();
  assert.equal(w.ctx.CACHE, "gaw-v5");
});

test("install precaches the page shell; activate drops every older cache", async () => {
  const w = makeWorker();
  w.store.set("gaw-v4", new Map([[ORIGIN + "/app.js?v=old", new Response("old")]]));
  await w.lifecycle("install");
  assert.ok(w.store.get("gaw-v5").has(ORIGIN + "/opinions"));
  await w.lifecycle("activate");
  assert.deepEqual([...w.store.keys()], ["gaw-v5"]);
});

test("a hashed /a/ asset is cache-first: the second load never touches the network", async () => {
  const w = makeWorker();
  const a = "/a/app.0123456789.js";
  assert.equal(await (await w.get(a)).text(), "net:" + ORIGIN + a);
  assert.equal(await (await w.get(a)).text(), "net:" + ORIGIN + a);
  assert.deepEqual(w.net, [ORIGIN + a]);
});

test("a hashed portrait under /a/ is cache-first too: the branch keys on the path, not the type", async () => {
  const w = makeWorker();
  for (const a of ["/a/devin-dark.0123456789.webp", "/a/devin-light.0123456789.avif"]) {
    await w.get(a, { destination: "image" });
    assert.equal(await (await w.get(a, { destination: "image" })).text(), "net:" + ORIGIN + a);
  }
  assert.equal(w.net.length, 2, "each copy fetched once, then served from cache");
});

test("an unhashed image (an icon, og-card.jpg, a portrait's source) stays network-first", async () => {
  const w = makeWorker();
  await w.get("/icon-192.png", { destination: "image" });
  await w.get("/icon-192.png", { destination: "image" });
  assert.equal(w.net.length, 2);
});

test("a hashed asset that 404s (a deploy race) is never cached", async () => {
  const w = makeWorker();
  const a = "/a/base.0123456789.css";
  w.setNetwork(() => new Response("missing", { status: 404 }));
  assert.equal((await w.get(a, { destination: "style" })).status, 404);
  w.setNetwork(() => new Response("ok", { status: 200 }));
  assert.equal((await w.get(a, { destination: "style" })).status, 200);
  assert.equal(w.net.length, 2, "the 404 must not have been served from cache");
});

test("a navigation under /a/ stays network-first, never pinned from cache", async () => {
  const w = makeWorker();
  await w.get("/a/app.0123456789.js", { mode: "navigate", destination: "document" });
  await w.get("/a/app.0123456789.js", { mode: "navigate", destination: "document" });
  assert.equal(w.net.length, 2);
});

test("a ?v= query no longer earns cache-first (Pages ignores the query)", async () => {
  const w = makeWorker();
  await w.get("/app.js?v=0ebbbffd0c");
  await w.get("/app.js?v=0ebbbffd0c");
  assert.equal(w.net.length, 2, "an unhashed source must be fetched fresh each time");
});

test("fonts are stale-while-revalidate: served from cache, refreshed in the background", async () => {
  const w = makeWorker();
  const f = "/fonts/jetbrains-mono-400.subset.woff2";
  w.setNetwork(() => new Response("v1"));
  assert.equal(await (await w.get(f, { destination: "font" })).text(), "v1");
  w.setNetwork(() => new Response("v2"));
  assert.equal(await (await w.get(f, { destination: "font" })).text(), "v1", "stale copy first");
  assert.equal(w.net.length, 2, "but the network was asked again");
  assert.equal(await (await w.get(f, { destination: "font" })).text(), "v2", "and the cache refreshed");
});

test("pages are network-first, with the cached copy and then /opinions as the offline fallback", async () => {
  const w = makeWorker();
  await w.lifecycle("install");
  await w.get("/o/123", { mode: "navigate", destination: "document" });
  w.setNetwork(() => Promise.reject(new TypeError("offline")));
  assert.equal(await (await w.get("/o/123", { mode: "navigate", destination: "document" })).text(),
               "net:" + ORIGIN + "/o/123");
  assert.equal(await (await w.get("/o/never-seen", { mode: "navigate", destination: "document" })).text(),
               "shell:/opinions");
});

test("the API, the feeds, other origins and non-GETs are never intercepted", async () => {
  const w = makeWorker();
  assert.equal(await w.get("/api/subscribe"), null);
  assert.equal(await w.get("/opinions.xml"), null);
  assert.equal(await w.get("https://challenges.cloudflare.com/turnstile/v0/api.js"), null);
  assert.equal(await w.get("/a/app.0123456789.js", { method: "POST" }), null);
  assert.equal(w.net.length, 0);
});
