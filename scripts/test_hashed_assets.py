#!/usr/bin/env python3
"""Hermetic tests for the content-hashed asset filenames, the service-worker move, and the
_headers rule set (scripts/check_site.py items 2, 2b and 2c; scripts/render.py "Hashed asset
copies"). No network.

WHY THIS EXISTS. The stylesheet and scripts used to be served at /app.js?v=<hash>, immutable for a
year. Cloudflare Pages ignores the query string, so during a deploy an edge still holding the old
deployment answered /app.js?v=<new> with the OLD file, and the immutable header pinned that pairing
for a year (seen on the Boston edge; PR #380 cut a fresh token to escape it). The same /*.js rule
pinned /sw.js, so a worker change never reached visitors. Now each asset is served from a
byte-identical copy at /a/<stem>.<sha256[:10]>.<ext>; a name the old deployment lacks is a 404,
which Pages serves no-store, so the race costs one uncached miss instead of a year. Only /a/* is
immutable, and the worker lives at /service-worker.js.

Every guard here fails silently in production if it regresses -- a stale copy is served forever, a
leftover ?v= reference reopens the race, an overlapping header rule duplicates Cache-Control, a
worker URL the policy does not vouch for never registers -- so each is pinned.

Run directly: `python scripts/test_hashed_assets.py`.
"""
import contextlib
import glob
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import check_site  # noqa: E402
import render      # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + str(detail)) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def run_checks(*fns, fix=False):
    """Run check_site checks and return their errors. A --fix pass prints one line per file it
    rewrites (130-odd here), so its output is swallowed."""
    errors = []
    with contextlib.redirect_stdout(io.StringIO()):
        for fn in fns:
            if fn is check_site.check_headers:
                fn(errors)
            else:
                fn(errors, fix=fix)
    return errors


def has(errors, *needles):
    return any(all(n in e for n in needles) for e in errors)


class TempWeb:
    """A throwaway copy of public/ that check_site reads and writes instead of the real one."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="hashed-assets-")
        self.web = os.path.join(self.dir, "public")
        shutil.copytree(os.path.join(REPO, "public"), self.web)
        self.prev = check_site.WEB
        check_site.WEB = self.web
        return self

    def __exit__(self, *exc):
        check_site.WEB = self.prev
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, rel):
        return os.path.join(self.web, rel)

    def read(self, rel, mode="r"):
        with open(self.path(rel), mode, **({} if "b" in mode else {"encoding": "utf-8"})) as f:
            return f.read()

    def write(self, rel, data):
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(self.path(rel), mode, **({} if mode == "wb" else {"encoding": "utf-8"})) as f:
            f.write(data)


def current(name, web):
    with open(os.path.join(web, name), "rb") as f:
        return check_site.hashed_name(name, hashlib.sha256(f.read()).hexdigest()[:check_site.HASH_LEN])


# ---------------------------------------------------------------- the committed tree


def test_committed_tree():
    print("the committed tree satisfies every hashed-asset, worker and _headers rule")
    errors = run_checks(check_site.check_assets, check_site.check_service_worker,
                        check_site.check_headers)
    check("no errors on the committed tree", not errors, errors[:3])
    adir = os.path.join(REPO, "public", "a")
    want = sorted(current(a, os.path.join(REPO, "public")) for a in check_site.ASSETS)
    check("public/a holds exactly one current copy per asset", sorted(os.listdir(adir)) == want,
          sorted(os.listdir(adir)))
    pages = glob.glob(os.path.join(REPO, "public", "**", "*.html"), recursive=True)
    leftover = [p for p in pages
                if any("/%s?v=" % a in open(p, encoding="utf-8").read() for a in check_site.ASSETS)]
    check("no page carries a ?v= reference to a hashed asset", not leftover, leftover[:3])
    check("render and check_site agree on the asset set and hash length",
          set(render._ASSETS) == set(check_site.ASSETS) and render.HASH_LEN == check_site.HASH_LEN,
          (render._ASSETS, check_site.ASSETS))
    check("public/a is a render output, so every render-committing workflow stages it",
          "public/a" in render.OUTPUT_PATHS)


# ---------------------------------------------------------------- check_site: the copies


def test_copy_rules():
    print("check_site: stale, missing and differing copies; stale, bare and ?v= references")
    with TempWeb() as t:
        base = current("base.css", t.web)
        app = current("app.js", t.web)

        t.write("a/app.0000000000.js", "stale\n")
        errors = run_checks(check_site.check_assets)
        check("a stale copy left in a/ fails", has(errors, "a/app.0000000000.js", "not the current copy"),
              errors)

        os.remove(t.path("a/" + base))
        errors = run_checks(check_site.check_assets)
        check("a missing copy fails", has(errors, "a/" + base, "is missing"), errors)

        t.write("a/" + base, t.read("base.css", "rb") + b"/* drift */\n")
        errors = run_checks(check_site.check_assets)
        check("a copy that differs from its source fails", has(errors, "a/" + base, "differs"), errors)

        page = t.read("opinions.html")
        page = page.replace('src="/a/%s"' % app, 'src="/app.js?v=0ebbbffd0c"', 1)
        page = page.replace('href="/a/%s"' % base, 'href="/a/base.1111111111.css"', 1)
        page = page.replace('src="/a/%s"' % current("opinions.js", t.web), 'src="/opinions.js"', 1)
        t.write("opinions.html", page)
        errors = run_checks(check_site.check_assets)
        check("a leftover ?v= page reference fails",
              has(errors, "opinions.html", "/app.js?v=0ebbbffd0c", "?v= reference"), errors)
        check("a stale hashed reference fails",
              has(errors, "opinions.html", "/a/base.1111111111.css", "stale"), errors)
        check("a bare reference to the source fails",
              has(errors, "opinions.html", "/opinions.js", "referenced directly"), errors)

        # follow.html was missing from the page list once; the reference scan covers every page.
        t.write("follow.html", t.read("follow.html").replace('/a/%s"' % app, '/app.js?v=x"'))
        errors = run_checks(check_site.check_assets)
        check("the scan covers every page under public/, follow.html included",
              has(errors, "follow.html", "?v= reference"), errors)

        # --fix repairs every one of those, and the result passes.
        run_checks(check_site.check_assets, fix=True)
        errors = run_checks(check_site.check_assets)
        check("--fix leaves nothing to report", not errors, errors)
        check("--fix removed the stale copy", not os.path.exists(t.path("a/app.0000000000.js")))
        check("--fix rewrote the copy byte-identical",
              t.read("a/" + base, "rb") == t.read("base.css", "rb"))
        fixed = t.read("opinions.html") + t.read("follow.html")
        check("--fix rewrote the ?v=, stale and bare references",
              "/app.js?v=" not in fixed and "/a/base.1111111111.css" not in fixed
              and 'src="/opinions.js"' not in fixed and 'src="/a/%s"' % app in fixed)

        # A ?v= reference outside an href/src attribute (a script building a URL) cannot be
        # rewritten mechanically; it is reported, by file and line, even after --fix.
        t.write("opinions.js", t.read("opinions.js") + "\n// fetch('/app.js?v=1')\n")
        run_checks(check_site.check_assets, fix=True)
        errors = run_checks(check_site.check_assets)
        check("a ?v= reference outside href/src fails, with its file and line",
              has(errors, "opinions.js:", "a ?v= reference to a hashed asset remains"), errors)


def test_source_edit_round_trip():
    print("check_site: editing a source fails until --fix, which moves every page to the new name")
    with TempWeb() as t:
        old = current("app.js", t.web)
        t.write("app.js", t.read("app.js") + "\n// an edit\n")
        new = current("app.js", t.web)
        check("the edit changes the hashed name", old != new)
        errors = run_checks(check_site.check_assets)
        check("the edited source's copy is missing", has(errors, "a/" + new, "is missing"), errors)
        check("the old copy is now stale", has(errors, "a/" + old, "not the current copy"), errors)
        check("the pages' references are now stale", has(errors, "/a/" + old, "stale"), errors)
        run_checks(check_site.check_assets, fix=True)
        check("after --fix it passes", not run_checks(check_site.check_assets))
        check("after --fix the old copy is gone and the new one is in place",
              not os.path.exists(t.path("a/" + old)) and os.path.exists(t.path("a/" + new)))
        stale = [p for p in glob.glob(os.path.join(t.web, "**", "*.html"), recursive=True)
                 if "/a/" + old in open(p, encoding="utf-8").read()]
        check("no page still points at the old name", not stale, stale[:3])


# ---------------------------------------------------------------- check_site: the worker


def test_service_worker_rules():
    print("check_site: the service worker's URL, its legacy copy, and the Trusted Types policy")
    with TempWeb() as t:
        t.write("sw.js", t.read("sw.js") + "// drift\n")
        errors = run_checks(check_site.check_service_worker)
        check("sw.js drifting from service-worker.js fails", has(errors, "sw.js", "byte-identical"),
              errors)
        run_checks(check_site.check_service_worker, fix=True)
        check("--fix syncs sw.js from service-worker.js",
              t.read("sw.js", "rb") == t.read("service-worker.js", "rb")
              and not run_checks(check_site.check_service_worker))

        app = t.read("app.js")
        t.write("app.js", app.replace('if (url === "/service-worker.js") return url;',
                                      'if (url === "/service-worker.js" || url === "/sw.js") return url;'))
        errors = run_checks(check_site.check_service_worker)
        check("a policy that also allows /sw.js fails", has(errors, "allow exactly"), errors)
        check("and the stray script URL literal is named", has(errors, "/sw.js", "besides"), errors)

        t.write("app.js", app.replace('createScriptURL("/service-worker.js")', 'createScriptURL("/sw.js")'))
        errors = run_checks(check_site.check_service_worker)
        check("registering anything but /service-worker.js fails", has(errors, "must register"), errors)

        t.write("app.js", app.replace('"horowitz-sw"', '"other-policy"'))
        errors = run_checks(check_site.check_service_worker)
        check("losing the horowitz-sw policy fails", has(errors, "horowitz-sw"), errors)

        t.write("app.js", app)
        os.remove(t.path("service-worker.js"))
        errors = run_checks(check_site.check_service_worker)
        check("a missing service-worker.js fails", has(errors, "service-worker.js", "missing"), errors)

    sw = open(os.path.join(REPO, "public", "service-worker.js"), encoding="utf-8").read()
    check("the worker's CACHE was bumped for the new strategy", 'var CACHE = "gaw-v5";' in sw)
    check("the worker no longer keys cache-first on a ?v= query", 'searchParams.has("v")' not in sw)


# ---------------------------------------------------------------- check_site: _headers


GOOD = """/*
  X-Frame-Options: DENY
  Content-Security-Policy: default-src 'self'

/a/*
  Cache-Control: public, max-age=31536000, immutable

/fonts/*
  Cache-Control: public, max-age=86400, stale-while-revalidate=604800
/*.png
  Cache-Control: public, max-age=2592000
/status.json
  Cache-Control: no-cache
"""
PATHS = ["/", "/opinions", "/app.js", "/base.css", "/service-worker.js", "/sw.js",
         "/a/app.0123456789.js", "/a/base.0123456789.css", "/fonts/x.woff2", "/icon-192.png",
         "/status.json"]


def test_headers_rules():
    print("check_site: the _headers rule set")
    check("a well-formed rule set passes", not check_site.headers_problems(GOOD, PATHS),
          check_site.headers_problems(GOOD, PATHS))

    probs = check_site.headers_problems(GOOD + "/*.js\n  Cache-Control: public, max-age=31536000, immutable\n",
                                        PATHS)
    check("reinstating the /*.js immutable rule fails as immutable outside /a/*",
          has(probs, "/*.js", "immutable"), probs)
    check("and as an overlap that duplicates Cache-Control on /a/ scripts",
          has(probs, "/a/app.0123456789.js", "/a/*", "/*.js", "cache-control"), probs)
    check("and as a non-no-cache policy on the service worker",
          has(probs, "/service-worker.js", "no-cache") and has(probs, "/sw.js", "no-cache"), probs)

    probs = check_site.headers_problems(GOOD + "/*.css\n  Cache-Control: public, max-age=31536000, immutable\n",
                                        PATHS)
    check("reinstating the /*.css immutable rule fails too", has(probs, "/*.css", "immutable"), probs)

    probs = check_site.headers_problems(GOOD + "/a/*.js\n  Cache-Control: public, max-age=60\n", PATHS)
    check("any second rule matching /a/ that sets Cache-Control is an overlap",
          has(probs, "/a/app.0123456789.js", "/a/*.js", "duplicate"), probs)

    probs = check_site.headers_problems(GOOD + "/*\n  X-Frame-Options: SAMEORIGIN\n", PATHS)
    check("overlap is caught for any header, not only Cache-Control",
          has(probs, "x-frame-options", "duplicate"), probs)

    probs = check_site.headers_problems(GOOD.replace("/a/*\n", "/assets/*\n"), PATHS)
    check("a missing /a/* rule fails", has(probs, "exactly one /a/* rule"), probs)

    probs = check_site.headers_problems(GOOD.replace("max-age=31536000, immutable", "max-age=3600"), PATHS)
    check("/a/* that is not immutable for a year fails", has(probs, "/a/* must set exactly"), probs)

    ok = GOOD + "/service-worker.js\n  Cache-Control: no-cache\n"
    check("an explicit no-cache rule on the worker is allowed", not check_site.headers_problems(ok, PATHS),
          check_site.headers_problems(ok, PATHS))
    bad = GOOD + "/service-worker.js\n  Cache-Control: public, max-age=3600\n"
    check("any other worker Cache-Control fails",
          has(check_site.headers_problems(bad, PATHS), "/service-worker.js", "no-cache"))

    rx = check_site._pattern_re
    check("a splat matches across segments", bool(rx("/a/*").match("/a/x/y.js")))
    check("a splat pattern does not match a sibling prefix", not rx("/a/*").match("/about"))
    check("an extension splat matches any depth, which is why /*.js caught /a/ and /sw.js",
          bool(rx("/*.js").match("/a/app.0123456789.js")) and bool(rx("/*.js").match("/sw.js")))
    check("a placeholder matches one segment only",
          bool(rx("/o/:id").match("/o/123")) and not rx("/o/:id").match("/o/1/2"))
    check("comments and detach lines carry no header",
          check_site.parse_headers("# c\n/x\n  ! X-Frame-Options\n  A: b\n") == [("/x", [("a", "b")])])


# ---------------------------------------------------------------- render


def test_render_stamp():
    print("render: references are rewritten to the current hashed name, and nothing else is")
    app = render.hashed_name("app.js", render._asset_hash("app.js"))
    base = render.hashed_name("base.css", render._asset_hash("base.css"))
    doc = ('<link rel="stylesheet" href="/base.css">'
           '<link rel="stylesheet" href="/a/base.9999999999.css">'
           '<script src="/app.js?v=0ebbbffd0c" defer></script>'
           '<script src="/app.js" defer></script>'
           '<script src="/ga-alert-coverage/coverage.js?v=2feed64f92"></script>'
           '<link rel="manifest" href="/manifest.json">'
           '<img src="/favicon-32.png?v=2026-06-05">'
           '<a href="/app.json">x</a>')
    out = render._stamp_assets(doc)
    check("bare, ?v= and stale hashed references all become the current name",
          out.count('href="/a/%s"' % base) == 2 and out.count('src="/a/%s"' % app) == 2, out)
    check("another page's ?v= script, an image token and a lookalike path are untouched",
          '/ga-alert-coverage/coverage.js?v=2feed64f92"' in out and "/favicon-32.png?v=2026-06-05" in out
          and 'href="/app.json"' in out and 'href="/manifest.json"' in out, out)
    check("stamping is idempotent", render._stamp_assets(out) == out)
    check("the service worker is never hashed",
          "service-worker.js" not in render._ASSETS and "sw.js" not in render._ASSETS)


def _temp_repo(d):
    shutil.copytree(os.path.join(REPO, "public"), os.path.join(d, "public"))
    os.makedirs(os.path.join(d, "scripts"))
    for p in glob.glob(os.path.join(HERE, "*.py")):
        shutil.copy2(p, os.path.join(d, "scripts"))
    for f in ("opinions.json", "legislation.json", "regulations.json", "courtrules.json",
              "ethics.json", "README.md", "resume.md"):
        if os.path.exists(os.path.join(REPO, f)):
            shutil.copy2(os.path.join(REPO, f), d)


def _render(d):
    env = dict(os.environ, OPINIONS_RENDER_ASOF="2026-12-09", PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, os.path.join(d, "scripts", "render.py")],
                       capture_output=True, text=True, env=env, cwd=d)
    return r.returncode, r.stdout + r.stderr


def _snapshot(d):
    out = {}
    for root, _dirs, files in os.walk(os.path.join(d, "public")):
        for f in files:
            p = os.path.join(root, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, d)] = hashlib.sha256(fh.read()).hexdigest()
    return out


def test_render_idempotent_with_copies():
    print("render: writes and prunes the copies, and stays byte-idempotent")
    with tempfile.TemporaryDirectory() as d:
        _temp_repo(d)
        web = os.path.join(d, "public")
        adir = os.path.join(web, "a")
        shutil.rmtree(adir)
        with open(os.path.join(adir + "-stray.txt"), "w") as f:
            f.write("not in a/, must survive")
        rc, log = _render(d)
        check("render recreates a/ from nothing", rc == 0 and os.path.isdir(adir), log[-300:])
        want = sorted(current(a, web) for a in check_site.ASSETS)
        check("with exactly one current copy per asset", sorted(os.listdir(adir)) == want,
              sorted(os.listdir(adir)))
        check("each byte-identical to its source",
              all(open(os.path.join(adir, current(a, web)), "rb").read()
                  == open(os.path.join(web, a), "rb").read() for a in check_site.ASSETS))
        first = _snapshot(d)
        rc, log = _render(d)
        check("a second render is byte-identical (copies included)", rc == 0 and _snapshot(d) == first,
              sorted(k for k in set(first) ^ set(_snapshot(d)))[:5])

        old = current("subscribe.js", web)
        with open(os.path.join(web, "subscribe.js"), "a", encoding="utf-8") as f:
            f.write("\n// an edit\n")
        with open(os.path.join(adir, "app.0000000000.js"), "w") as f:
            f.write("stale")
        new = current("subscribe.js", web)
        rc, log = _render(d)
        check("after a source edit render writes the new copy and prunes the old and stray ones",
              rc == 0 and os.path.exists(os.path.join(adir, new))
              and not os.path.exists(os.path.join(adir, old))
              and not os.path.exists(os.path.join(adir, "app.0000000000.js")), sorted(os.listdir(adir)))
        sub = open(os.path.join(web, "subscribe.html"), encoding="utf-8").read()
        check("and the page now references the new name", ('src="/a/%s"' % new) in sub and old not in sub)
        check("files outside a/ are never pruned", os.path.exists(adir + "-stray.txt"))
        second = _snapshot(d)
        _render(d)
        check("and the next render is byte-identical again", _snapshot(d) == second)

        prev = check_site.WEB
        check_site.WEB = web
        try:
            errors = run_checks(check_site.check_assets, check_site.check_service_worker,
                                check_site.check_headers)
        finally:
            check_site.WEB = prev
        check("check_site accepts what render wrote", not errors, errors[:3])


def main():
    test_committed_tree()
    test_copy_rules()
    test_source_edit_round_trip()
    test_service_worker_rules()
    test_headers_rules()
    test_render_stamp()
    test_render_idempotent_with_copies()
    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
