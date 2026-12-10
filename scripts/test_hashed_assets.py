#!/usr/bin/env python3
"""Hermetic tests for the content-hashed asset filenames, the no-?v= rule, the service-worker move,
and the _headers rule set (scripts/check_site.py items 2, 2a, 2b and 2c; scripts/render.py "Hashed
asset copies"). No network.

WHY THIS EXISTS. The stylesheet and scripts used to be served at /app.js?v=<hash>, immutable for a
year. Cloudflare Pages ignores the query string, so during a deploy an edge still holding the old
deployment answered /app.js?v=<new> with the OLD file, and the immutable header pinned that pairing
for a year (seen on the Boston edge; PR #380 cut a fresh token to escape it). The same /*.js rule
pinned /sw.js, so a worker change never reached visitors. Now each asset is served from a
byte-identical copy at /a/<stem>.<sha256[:10]>.<ext>; a name the old deployment lacks is a 404,
which Pages serves no-store, so the race costs one uncached miss instead of a year. Only /a/* is
immutable, and the worker lives at /service-worker.js.

The home page's portraits followed (December 2026). They were /devin-dark.webp?v=<hash> and friends
under a 30-day /*.webp rule, which had the same exposure: a deploy does not evict an edge entry, and
Pages ignores the query, so a tokened image could stay pinned to old bytes for a month. They are now
hashed copies under /a/ too (binary, so the copy must be byte-for-byte), referenced from src and
srcset; the image extension rules are gone (/*.webp would double Cache-Control on the /a/ copies);
and no ?v= query may remain in any page, so a token cannot creep back.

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
            if fn in (check_site.check_headers, check_site.check_query_tokens):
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


PORTRAITS = ["devin-dark.avif", "devin-dark.webp", "devin-light.avif", "devin-light.webp"]


def test_committed_tree():
    print("the committed tree satisfies every hashed-asset, no-?v=, worker and _headers rule")
    errors = run_checks(check_site.check_assets, check_site.check_query_tokens,
                        check_site.check_service_worker, check_site.check_headers)
    check("no errors on the committed tree", not errors, errors[:3])
    web = os.path.join(REPO, "public")
    adir = os.path.join(web, "a")
    want = sorted(current(a, web) for a in check_site.ASSETS)
    check("public/a holds exactly one current copy per asset", sorted(os.listdir(adir)) == want,
          sorted(os.listdir(adir)))
    pages = glob.glob(os.path.join(web, "**", "*.html"), recursive=True)
    leftover = [p for p in pages
                if any("/%s?v=" % a in open(p, encoding="utf-8").read() for a in check_site.ASSETS)]
    check("no page carries a ?v= reference to a hashed asset", not leftover, leftover[:3])
    tok_errors = []
    check_site.check_query_tokens(tok_errors)
    check("no page outside ga-alert-coverage/ carries a same-origin ?v= token", not tok_errors, tok_errors[:3])
    # The rule skips other sites' URLs, whatever wraps them: brackets and HTML entities must not
    # glue junk onto the URL and make an off-site link read as same-origin.
    for line in ('<a href="https://www.youtube.com/watch?v=abc">v</a>',
                 '[https://www.youtube.com/watch?v=abc]',
                 '&quot;https://www.youtube.com/watch?v=abc&quot;'):
        m = check_site._QUERY_TOKEN_RE.search(line)
        h = m and check_site._URL_HOST_RE.match(m.group(1))
        check("an off-site watch?v= link is seen as off-site: %s" % line,
              bool(h) and h.group(1).lower() == "www.youtube.com", m and m.group(1))
    check("render and check_site agree on the asset set and hash length",
          set(render._ASSETS) == set(check_site.ASSETS) and render.HASH_LEN == check_site.HASH_LEN,
          (render._ASSETS, check_site.ASSETS))
    check("the four portraits are hashed assets in both",
          set(PORTRAITS) <= set(check_site.ASSETS) and set(PORTRAITS) <= set(render._ASSETS))
    check("public/a is a render output, so every render-committing workflow stages it",
          "public/a" in render.OUTPUT_PATHS)

    index = open(os.path.join(web, "index.html"), encoding="utf-8").read()
    dark_avif, dark_webp = current("devin-dark.avif", web), current("devin-dark.webp", web)
    light_avif, light_webp = current("devin-light.avif", web), current("devin-light.webp", web)
    check("index.html loads each portrait from its hashed copy, in srcset and in src",
          'srcset="/a/%s"' % dark_avif in index and 'src="/a/%s"' % dark_webp in index
          and 'srcset="/a/%s"' % light_avif in index and 'src="/a/%s"' % light_webp in index)
    check("index.html's favicons are bare, like every other page's",
          'href="/favicon.svg"' in index and 'href="/favicon-32.png"' in index)
    check("the JSON-LD image keeps its stable absolute URL, whose source is still served",
          '"image": "https://horowitz.law/devin-dark.webp"' in index
          and os.path.isfile(os.path.join(web, "devin-dark.webp")))

    rules = check_site.parse_headers(open(os.path.join(web, "_headers"), encoding="utf-8").read())
    image_rules = [pat for pat, _h in rules
                   if pat.endswith((".webp", ".avif", ".jpg", ".jpeg", ".png", ".svg", ".gif"))]
    check("_headers carries no image extension rule (untokenized images revalidate)",
          not image_rules, image_rules)
    check("_headers still has exactly the one immutable rule, on /a/*",
          [pat for pat, h in rules if any("immutable" in v for n, v in h if n == "cache-control")]
          == ["/a/*"])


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


# ---------------------------------------------------------------- check_site: the portraits


def test_image_copies():
    print("check_site: the portraits are hashed like the scripts, and copied byte for byte")
    with TempWeb() as t:
        dark = current("devin-dark.webp", t.web)
        light = current("devin-light.avif", t.web)

        os.remove(t.path("a/" + light))
        errors = run_checks(check_site.check_assets)
        check("a missing image copy fails", has(errors, "a/" + light, "is missing"), errors)

        src = t.read("devin-dark.webp", "rb")
        t.write("a/" + dark, src[:-1] + bytes([src[-1] ^ 1]))
        errors = run_checks(check_site.check_assets)
        check("an image copy one bit off its source fails", has(errors, "a/" + dark, "differs"), errors)

        # A binary edit full of the bytes a text-mode copy would mangle (CR, LF, NUL, high bytes).
        t.write("devin-dark.webp", src + b"\r\n\x00\xff\r\x1a\n")
        new = current("devin-dark.webp", t.web)
        errors = run_checks(check_site.check_assets)
        check("editing an image makes its old name stale and its new copy missing",
              has(errors, "a/" + new, "is missing") and has(errors, "a/" + dark, "not the current copy")
              and has(errors, "index.html", "/a/" + dark, "stale"), errors)
        run_checks(check_site.check_assets, fix=True)
        check("--fix leaves nothing to report", not run_checks(check_site.check_assets))
        check("--fix copied the binary source byte for byte",
              t.read("a/" + new, "rb") == src + b"\r\n\x00\xff\r\x1a\n"
              and t.read("a/" + light, "rb") == t.read("devin-light.avif", "rb"))
        check("--fix removed the old image copy", not os.path.exists(t.path("a/" + dark)))
        check("--fix pointed index.html's img src at the new copy",
              'src="/a/%s"' % new in t.read("index.html") and dark not in t.read("index.html"))


def test_srcset_references():
    print("check_site: srcset references, with and without descriptors")
    with TempWeb() as t:
        web = t.web
        dark_avif, light_avif = current("devin-dark.avif", web), current("devin-light.avif", web)
        index = t.read("index.html")

        t.write("index.html", index.replace('srcset="/a/%s"' % dark_avif,
                                            'srcset="/devin-dark.avif?v=1d2ca75028"'))
        errors = run_checks(check_site.check_assets)
        check("a ?v= token in a single-URL srcset fails",
              has(errors, "index.html", "/devin-dark.avif?v=1d2ca75028", "?v= reference",
                  "/a/" + dark_avif), errors)

        t.write("index.html", index.replace('srcset="/a/%s"' % light_avif, 'srcset="/devin-light.avif"'))
        errors = run_checks(check_site.check_assets)
        check("a bare srcset URL fails", has(errors, "index.html", "/devin-light.avif", "referenced directly"),
              errors)

        t.write("index.html", index.replace('srcset="/a/%s"' % light_avif,
                                            'srcset="/a/devin-light.0123456789.avif"'))
        errors = run_checks(check_site.check_assets)
        check("a stale hashed srcset URL fails",
              has(errors, "index.html", "/a/devin-light.0123456789.avif", "stale"), errors)

        multi = ('srcset="/devin-dark.avif?v=old 1x, /a/devin-light.0123456789.avif 2x"\n'
                 'srcset="/a/%s 1x,/devin-light.avif?v=9 2x"\n'
                 'srcset="/devin-dark.avif,x 1x"\n' % dark_avif)
        t.write("index.html", index.replace("</body>", "<!--\n%s-->\n</body>" % multi))
        errors = run_checks(check_site.check_assets)
        check("each candidate of a srcset with descriptors is checked",
              has(errors, "/devin-dark.avif?v=old", "?v= reference")
              and has(errors, "/a/devin-light.0123456789.avif", "stale")
              and has(errors, "/devin-light.avif?v=9", "?v= reference"), errors)
        check("a candidate URL that merely starts like an asset (/devin-dark.avif,x) is not one",
              not has(errors, "/devin-dark.avif,x"), errors)
        run_checks(check_site.check_assets, fix=True)
        fixed = t.read("index.html")
        check("--fix rewrites each URL and keeps the descriptors and separators exactly",
              'srcset="/a/%s 1x, /a/%s 2x"' % (dark_avif, light_avif) in fixed
              and 'srcset="/a/%s 1x,/a/%s 2x"' % (dark_avif, light_avif) in fixed
              and 'srcset="/devin-dark.avif,x 1x"' in fixed, fixed[-600:])
        check("and the result passes", not run_checks(check_site.check_assets))


def test_query_token_rule():
    print("check_site: no ?v= query on a same-origin URL in any page (item 2a)")
    with TempWeb() as t:
        check("the committed pages pass", not run_checks(check_site.check_query_tokens))
        index = t.read("index.html")
        line = index[:index.index('href="/favicon.svg"')].count("\n") + 1
        t.write("index.html", index.replace('href="/favicon.svg"', 'href="/favicon.svg?v=2026-06-05"'))
        errors = run_checks(check_site.check_query_tokens)
        check("a favicon token creeping back fails, by file and line, with the reason",
              has(errors, "index.html:%d:" % line, "/favicon.svg?v=2026-06-05", "carries a ?v= query",
                  "Pages ignores the query string"), errors)

        t.write("index.html", index)
        resume = t.read("resume.html")
        extra = ('<img src="/og-card.jpg?v=3">\n'
                 '<meta property="og:image" content="https://horowitz.law/og-card.jpg?v=2">\n'
                 '<link rel="preload" href="//www.horowitz.law/icon-192.png?v=4">\n'
                 '<img src="icon-512.png?v=5">\n'
                 '<style>.x{background:url(/apple-touch-icon.png?v=6)}</style>\n'
                 '<a href="https://www.youtube.com/watch?v=dQw4w9WgXcQ">argument video</a>\n'
                 '<a href="//youtu.be/x?v=7">short link</a>\n')
        t.write("resume.html", resume.replace("</body>", extra + "</body>"))
        errors = run_checks(check_site.check_query_tokens)
        for token in ("/og-card.jpg?v=3", "https://horowitz.law/og-card.jpg?v=2",
                      "//www.horowitz.law/icon-192.png?v=4", "icon-512.png?v=5",
                      "/apple-touch-icon.png?v=6"):
            check("a same-origin token fails: %s" % token, has(errors, "resume.html:", token), errors)
        check("another site's ?v= (a linked video) is not ours to version",
              not has(errors, "youtube") and not has(errors, "youtu.be"), errors)
        check("exactly the five same-origin tokens are reported", len(errors) == 5, errors)

        t.write("resume.html", resume)
        t.write("ga-alert-coverage/index.html",
                t.read("ga-alert-coverage/index.html") + '<img src="/x.png?v=1">\n')
        check("ga-alert-coverage/ (a separate page with its own coverage.js?v=) is exempt",
              "?v=" in t.read("ga-alert-coverage/index.html")
              and not run_checks(check_site.check_query_tokens))

        dark_webp = current("devin-dark.webp", t.web)
        t.write("index.html", index.replace('src="/a/%s"' % dark_webp, 'src="/devin-dark.webp?v=1"'))
        check("a ?v= on a hashed asset is left to check_assets, which names the exact fix",
              not run_checks(check_site.check_query_tokens)
              and has(run_checks(check_site.check_assets), "/devin-dark.webp?v=1", "/a/" + dark_webp))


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
/status.json
  Cache-Control: no-cache
"""
PATHS = ["/", "/opinions", "/app.js", "/base.css", "/service-worker.js", "/sw.js",
         "/a/app.0123456789.js", "/a/base.0123456789.css", "/fonts/x.woff2", "/icon-192.png",
         "/status.json", "/devin-dark.webp", "/a/devin-dark.0123456789.webp",
         "/a/devin-light.0123456789.avif", "/og-card.jpg"]
# The image rules _headers carried until December 2026, verbatim.
OLD_IMAGE_RULES = """
# Images: 30 days (matches current live behavior).
/*.webp
  Cache-Control: public, max-age=2592000
/*.jpg
  Cache-Control: public, max-age=2592000
/*.png
  Cache-Control: public, max-age=2592000
"""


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

    probs = check_site.headers_problems(GOOD + OLD_IMAGE_RULES, PATHS)
    check("the old 30-day /*.webp rule fails as an overlap on the hashed portrait copies",
          has(probs, "/a/devin-dark.0123456789.webp", "/a/*", "/*.webp", "cache-control", "drop that rule"),
          probs)
    check("and only there: the untokenized images it also matched raise no overlap",
          not has(probs, "/devin-dark.webp ") and not has(probs, "/og-card.jpg"), probs)
    probs = check_site.headers_problems(GOOD + "/*.avif\n  Cache-Control: public, max-age=60\n", PATHS)
    check("so would any /*.avif rule", has(probs, "/a/devin-light.0123456789.avif", "/*.avif"), probs)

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

    with TempWeb() as t:
        t.write("_headers", t.read("_headers") + OLD_IMAGE_RULES)
        errors = run_checks(check_site.check_headers)
        check("check_headers on the real tree catches reinstated image rules, on every image asset",
              all(has(errors, "/a/%s." % os.path.splitext(a)[0], "/*.webp")
                  for a in check_site.ASSETS if a.endswith(".webp")), errors)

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


# srcset values whose URLs render and check_site must read alike: one URL, descriptors with and
# without a space after the comma, a URL that contains a comma, parenthesized descriptors, line
# breaks, and trailing commas.
SRCSETS = ["/devin-dark.avif?v=1d2ca75028", "/devin-dark.avif 1x, /devin-light.avif 2x",
           "/devin-dark.avif 1x,/devin-light.avif?v=9 2x", "/devin-dark.avif,x 1x",
           "/devin-dark.avif, /devin-light.avif", " /devin-dark.avif  ,  /devin-light.avif 640w ",
           "/devin-dark.avif 1x (a, b), /devin-light.avif 2x", "", ",",
           "\n  /devin-dark.avif 1x,\n  /devin-light.avif 2x\n", "/devin-dark.avif,,"]


def test_render_stamp_srcset():
    print("render: src and srcset references to the portraits are rewritten, descriptors kept")
    cur = {a: "/a/" + render.hashed_name(a, render._asset_hash(a)) for a in PORTRAITS}
    dark_avif, dark_webp = cur["devin-dark.avif"], cur["devin-dark.webp"]
    light_avif, light_webp = cur["devin-light.avif"], cur["devin-light.webp"]
    doc = ('<source srcset="/devin-dark.avif?v=1d2ca75028" type="image/avif">\n'
           '<img src="/devin-dark.webp?v=713262b3ad" alt="">\n'
           '<source srcset="/devin-dark.avif 1x, /a/devin-light.0000000000.avif 2x">\n'
           '<source srcset="/devin-dark.avif 1x,/devin-light.avif?v=9 2x">\n'
           '<link rel="preload" as="image" imagesrcset="/devin-light.webp 1x">\n'
           '<img src="/devin-light.webp">\n'
           '"image": "https://horowitz.law/devin-dark.webp",\n'
           '<meta property="og:image" content="/devin-dark.webp">\n'
           '<source srcset="/devin-dark.avif,x 1x">\n'
           '<img src="/devin-dark.webpx"><img data-x="/devin-dark.avif">\n')
    out = render._stamp_assets(doc)
    want = ('<source srcset="%s" type="image/avif">\n'
            '<img src="%s" alt="">\n'
            '<source srcset="%s 1x, %s 2x">\n'
            '<source srcset="%s 1x,%s 2x">\n'
            '<link rel="preload" as="image" imagesrcset="%s 1x">\n'
            '<img src="%s">\n'
            '"image": "https://horowitz.law/devin-dark.webp",\n'
            '<meta property="og:image" content="/devin-dark.webp">\n'
            '<source srcset="/devin-dark.avif,x 1x">\n'
            '<img src="/devin-dark.webpx"><img data-x="/devin-dark.avif">\n'
            % (dark_avif, dark_webp, dark_avif, light_avif, dark_avif, light_avif, light_webp,
               light_webp))
    check("single-URL and descriptor srcsets, src and imagesrcset all move to the hashed copies; "
          "the JSON-LD URL, a content= value, a comma-joined URL and lookalikes are untouched",
          out == want, out)
    check("stamping a srcset is idempotent", render._stamp_assets(out) == out)
    for v in SRCSETS:
        d = 'srcset="%s"' % v
        check("render and check_site split srcset %r into the same URLs" % v,
              list(render._attr_url_spans(d)) == list(check_site._attr_url_spans(d)),
              (list(render._attr_url_spans(d)), list(check_site._attr_url_spans(d))))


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

        # A portrait swap: a binary edit, so the copy must survive CR, LF and NUL byte for byte.
        old = current("devin-light.webp", web)
        with open(os.path.join(web, "devin-light.webp"), "ab") as f:
            f.write(b"\r\n\x00\xff\r")
        new = current("devin-light.webp", web)
        rc, log = _render(d)
        index = open(os.path.join(web, "index.html"), encoding="utf-8").read()
        check("after an image edit render writes the new copy byte for byte and prunes the old one",
              rc == 0 and open(os.path.join(adir, new), "rb").read()
              == open(os.path.join(web, "devin-light.webp"), "rb").read()
              and not os.path.exists(os.path.join(adir, old)), sorted(os.listdir(adir)))
        check("and index.html's img src now names it", 'src="/a/%s"' % new in index and old not in index)
        third = _snapshot(d)
        _render(d)
        check("and the next render is byte-identical again", _snapshot(d) == third)

        prev = check_site.WEB
        check_site.WEB = web
        try:
            errors = run_checks(check_site.check_assets, check_site.check_query_tokens,
                                check_site.check_service_worker, check_site.check_headers)
        finally:
            check_site.WEB = prev
        check("check_site accepts what render wrote", not errors, errors[:3])


def main():
    test_committed_tree()
    test_copy_rules()
    test_source_edit_round_trip()
    test_image_copies()
    test_srcset_references()
    test_query_token_rule()
    test_service_worker_rules()
    test_headers_rules()
    test_render_stamp()
    test_render_stamp_srcset()
    test_render_idempotent_with_copies()
    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
