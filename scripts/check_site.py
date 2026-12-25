#!/usr/bin/env python3
"""Site-invariant checks for horowitz.law. Pure standard library; run by CI on
every push and locally any time:

  python scripts/check_site.py          # verify; exit nonzero on any failure
  python scripts/check_site.py --fix    # rewrite hashed asset copies + references, sync sw.js, verify
  python scripts/check_site.py --links  # network: external links on the hand pages (run by hand)

What it guards, and why each exists:

  1. CSP hash <-> inline script. Every page carries one identical inline
     pre-paint <script>, allow-listed in _headers by its sha256. An edit to the
     script without the matching hash bump silently blocks it in browsers (theme
     flash returns, the .js marker never lands). This check recomputes the hash
     from each page and requires _headers to carry exactly that hash, plus the
     hash of every inline <script type="speculationrules"> block (Chrome ignores
     'inline-speculation-rules' once script-src lists any hash), and no other.
     If the CSP carries a `trusted-types` allow-list, every policy name the
     site's scripts create must be on it.

  1b. No Trusted Types policy named 'default'. The CSP enforces
     require-trusted-types-for 'script', and the browser passes every raw string
     that reaches an HTML, script or script-URL sink on the page through the
     default policy, so a pass-through one (createHTML: s => s) switches the
     protection off for that whole page. /ga-alert-coverage/ shipped exactly
     that. Build DOM with createElement and text instead, or, where a sink is
     unavoidable, use a narrow named policy that vouches for one exact value
     (app.js's `horowitz-sw`). Every public .js/.mjs file and every inline
     <script> block on an HTML page is scanned.

  2. Hashed asset filenames. base.css / app.js / opinions.js / subscribe.js and
     the four home-page portraits (devin-dark / devin-light, .avif and .webp) are
     edited at public/<name> but served from byte-identical copies at
     public/a/<stem>.<hash>.<ext> (hash = first 10 hex of sha256 of the source),
     which _headers caches immutable for a year. Correctness rests on the
     filename changing whenever the content does, so the check is deterministic:
     every href, src or srcset reference on every page under public/ must name
     /a/<stem>.<current hash>.<ext>; each copy must exist and equal its source
     byte for byte; no other file may sit in public/a/ (a stale copy); and no ?v=
     reference to these assets may remain anywhere (Pages ignores the query
     string, which is what let a deploy race pin an old file for a year).
     `--fix` rewrites the copies and the references, as render does. No human
     memory in the loop.

  2a. No ?v= query on a same-origin URL anywhere in public/ HTML (outside
     public/ga-alert-coverage/, a separate page with its own scheme). Pages
     ignores the query string, so a token busts nothing: on a long-cached file
     it can pin old bytes at the edge, and on a revalidated one it is noise. A
     file that needs versioning joins the hashed assets instead.

  2b. The service worker lives at /service-worker.js (a URL never cached
     immutable). app.js registers exactly that string through its `horowitz-sw`
     Trusted Types policy, which vouches for nothing else, and public/sw.js stays
     a byte-identical copy for registrations made before the move (`--fix` syncs it).

  2c. _headers: exactly one rule, /a/*, sets an immutable Cache-Control; no two
     rules that match the same path set the same header (Pages emits both values
     when rules overlap, so an extension rule such as /*.webp or /*.js would
     double Cache-Control on the hashed copies); and a rule may give a worker URL
     only a no-cache policy.

  3. No stray filenames in scripts/. A hand upload once landed a duplicate with
     a space in its name; py_compile happily compiles such a file, so the smoke
     test alone cannot see the class. Any whitespace-named file here fails.

  4. opinions.xml, sitemap.xml, and changes.xml are well-formed XML.

  4b. The two PWA manifests (manifest.json for the personal site, manifest.webmanifest
     for Georgia Appellate Watch -- intentionally separate installable apps) are valid
     JSON and every icon they reference exists on disk, so a renamed icon fails here
     rather than silently breaking install in production.

  4c. Lists that must agree across files: each render-committing workflow's add-paths against
     render.OUTPUT_PATHS, wrangler.toml [vars] against siteconfig, and .python-version against
     ruff.toml's target-version.

  5. External link rot (--links only, off by default; run by hand -- links.yml does the
     scheduled crawl). The hand-authored pages link out to the firm, the bar, the
     courts, the schools, and LinkedIn, and those URLs drift as institutions
     reorganize. With --links the external links on index.html and resume.html are
     fetched; any returning 404 or 410 is rot (exit 3, details in
     scripts/link_rot.md), a host only unreachable is transient (exit 4), and a
     bot-block or other status is treated as alive. Scoped to those two pages, so
     the generated permalinks and their CourtListener links are never hit and the
     API budget is untouched.

Checks are independent: all of them run and every failure is reported before the
nonzero exit, so one push surfaces the full list.
"""
import base64
import hashlib
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import safeio  # crash-safe atomic writes for --fix

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(REPO, "public")   # deployed web root; served files live here, scripts/ stays at REPO

PAGES = ["index.html", "resume.html", "colophon.html", "opinions.html",
         "archive.html", "subscribe.html", "404.html", "follow.html",
         "changes.html", "stats.html", "digests.html", "legislation.html"]
# The hashed assets: the stylesheet, the page scripts, and the home page's portraits (binary; the
# copies are byte-for-byte). render.py derives the same set from the web root (every .css, .js,
# .avif and .webp there bar the service worker); scripts/test_hashed_assets.py asserts they agree.
ASSETS = ["base.css", "app.js", "opinions.js", "subscribe.js",
          "devin-dark.avif", "devin-dark.webp", "devin-light.avif", "devin-light.webp"]
ASSET_DIR = "a"   # served copies live at public/a/<stem>.<hash>.<ext>
# Directories under public/ that belong to separate pages with their own asset scheme, exempt from
# the no-?v= rule (item 2a): /ga-alert-coverage/ loads its own coverage.js?v=...
FOREIGN_DIRS = ("ga-alert-coverage/",)
HASH_LEN = 10   # hex chars of sha256 in the hashed filename; plenty against collision here
# The service worker's canonical file, and the legacy copy kept byte-identical so a browser whose
# registration still points at /sw.js keeps updating to the current worker (docs/MAINTENANCE.md).
SW = "service-worker.js"
SW_LEGACY = "sw.js"
IMMUTABLE_CC = "public, max-age=31536000, immutable"

# Closing tags: browsers end a script at "</script" followed by whitespace, "/" or ">", so the
# patterns accept "</script >" and the like, not only the literal "</script>".
_INLINE_RE = re.compile(r"<script>(.*?)</script\b[^>]*>", re.S | re.I)
# Inline speculation rules. Chrome ignores the 'inline-speculation-rules' keyword once
# script-src lists any hash (as it ignores 'unsafe-inline'), so each block needs its own
# hash in the CSP too -- without it the browser refuses the rules and logs a CSP error.
_SPEC_RE = re.compile(r"""<script\b[^>]*\btype\s*=\s*["']?speculationrules["']?[^>]*>(.*?)</script\b[^>]*>""",
                      re.S | re.I)
# Trusted Types policies the site's own scripts create. If the CSP ever gains a `trusted-types`
# allow-list, every one of them must be on it, or createPolicy throws and (for horowitz-sw) the
# service worker silently never registers again.
_TT_POLICY_RE = re.compile(r"""createPolicy\s*\(\s*["'`]([^"'`]+)["'`]""")
# Any <script> element's body (inline JS, whatever its attributes), for the default-policy scan.
_SCRIPT_BODY_RE = re.compile(r"<script\b[^>]*>(.*?)</script\b[^>]*>", re.S | re.I)
_CSP_HASH_RE = re.compile(r"'sha256-([A-Za-z0-9+/=]+)'")


def _all_pages():
    """The hand-maintained pages plus every generated permalink, so the CSP guard
    covers the /o/ pages too. (The hashed-asset guard scans every page under public/.)"""
    import glob as _g
    return PAGES + sorted(_g.glob(os.path.join(WEB, "o", "*.html")))


def _read(path):
    return open(os.path.join(WEB, path), encoding="utf-8").read()


def asset_hash(name):
    data = open(os.path.join(WEB, name), "rb").read()
    return hashlib.sha256(data).hexdigest()[:HASH_LEN]


def hashed_name(name, digest=None):
    """'app.js' -> 'app.<hash>.js', the served filename of an asset under /a/."""
    stem, ext = os.path.splitext(name)
    return "%s.%s%s" % (stem, asset_hash(name) if digest is None else digest, ext)


def inline_hash(doc):
    blocks = _INLINE_RE.findall(doc)
    if len(blocks) != 1:
        return None, len(blocks)
    digest = hashlib.sha256(blocks[0].encode("utf-8")).digest()
    return "sha256-" + base64.b64encode(digest).decode(), 1


def check_csp(errors):
    headers = _read("_headers")
    csp_line = next((ln for ln in headers.splitlines()
                     if ln.strip().startswith("Content-Security-Policy:")), "")
    declared = set(_CSP_HASH_RE.findall(csp_line))
    page_hashes = set()
    for p in _all_pages():
        h, n = inline_hash(_read(p))
        if h is None:
            errors.append("%s: expected exactly one inline <script> block, found %d" % (p, n))
            continue
        page_hashes.add(h.split("sha256-", 1)[1])
    if len(page_hashes) > 1:
        errors.append("inline pre-paint script differs across pages; it must be byte-identical "
                      "(hashes: %s)" % ", ".join(sorted(page_hashes)))
        return
    if not page_hashes:
        return
    actual = page_hashes.pop()
    if actual not in declared:
        errors.append("_headers CSP does not allow-list the pages' inline script. "
                      "Set the script-src hash to 'sha256-%s' in the same commit "
                      "as the script change." % actual)
    spec = set()
    for p in _all_pages():
        for block in _SPEC_RE.findall(_read(p)):
            spec.add(base64.b64encode(hashlib.sha256(block.encode("utf-8")).digest()).decode())
    for h in sorted(spec - declared):
        errors.append("_headers CSP does not allow-list an inline speculation-rules block. "
                      "Add 'sha256-%s' to script-src in the same commit as the block change "
                      "('inline-speculation-rules' alone is ignored once script-src has a hash)." % h)
    tt = re.search(r"(?:^|;)\s*trusted-types\s+([^;]*)", csp_line.split(":", 1)[-1])
    if tt:
        allowed = set(tt.group(1).split())
        for js in _web_files((".js",)):        # sources only; the a/ copies are identical
            for name in _TT_POLICY_RE.findall(_read(js)):
                if name not in allowed and "*" not in allowed:
                    errors.append("%s creates Trusted Types policy %r, which the _headers CSP "
                                  "trusted-types allow-list omits; createPolicy would throw"
                                  % (js, name))
    stale = declared - {actual} - spec
    if stale:
        errors.append("_headers CSP carries stale script hash(es) no page uses: %s. "
                      "Remove them so the allow-list stays exactly as wide as the pages' "
                      "inline scripts." % ", ".join("sha256-" + s for s in sorted(stale)))


def check_tt_default_policy(errors):
    """Item 1b above: no site script may create the Trusted Types policy named 'default'. Unlike
    the allow-list check in check_csp this runs whatever the CSP says, because the CSP has no
    `trusted-types` directive to stop it and the browser would accept the policy silently."""
    sources = [(js, _read(js)) for js in _web_files((".js", ".mjs"))]
    sources += [(page, "\n".join(_SCRIPT_BODY_RE.findall(_read(page))))
                for page in _web_files((".html",))]
    for name, text in sources:
        if "default" in _TT_POLICY_RE.findall(text):
            errors.append("%s creates a Trusted Types policy named 'default', which every raw "
                          "string reaching an HTML or script sink on the page passes through, so "
                          "it disables the CSP's require-trusted-types-for 'script' there. Build "
                          "the DOM with createElement/textContent instead, or use a narrow named "
                          "policy" % name)


def _web_files(exts=None):
    """Every file under public/ (ending in one of `exts`, if given), relative to it with forward
    slashes, sorted. Skips public/a/: the copies mirror the sources, which are scanned instead."""
    out = []
    skip = os.path.join(WEB, ASSET_DIR)
    for root, dirs, files in os.walk(WEB):
        dirs[:] = [d for d in dirs if os.path.join(root, d) != skip]
        out += [os.path.relpath(os.path.join(root, f), WEB).replace(os.sep, "/")
                for f in files if exts is None or f.endswith(exts)]
    return sorted(out)


# Where a page names a URL: an href or src value is one URL (group 1); a srcset value (group 2;
# imagesrcset on a preload matches too) is a list of candidates, each a URL with optional
# descriptors ("1x", "640w"), split by _SRCSET_CANDIDATE_RE.
_URL_ATTR_RE = re.compile(r'(?:href|src)="([^"]*)"|srcset="([^"]*)"')
# One srcset candidate per match, as the HTML parser reads it: skip whitespace and commas, take the
# run of non-whitespace as the URL (trailing commas end the candidate and are not part of the URL),
# then skip the descriptors up to the next comma outside parentheses. Group 1 is the URL.
_SRCSET_CANDIDATE_RE = re.compile(r"""
    [\s,]*
    (\S*?)
    (?: ,+ (?=\s|\Z)
      | (?=\s|\Z) (?: [^,(] | \( [^)]* \)? )*
    )""", re.X)


def _attr_url_spans(doc):
    """(start, end) of every URL in an href, src or srcset attribute of `doc`."""
    for m in _URL_ATTR_RE.finditer(doc):
        if m.group(1) is not None:
            yield m.span(1)
            continue
        base = m.start(2)
        for c in _SRCSET_CANDIDATE_RE.finditer(m.group(2)):
            if c.group(1):
                yield base + c.start(1), base + c.end(1)


def _ref_re(name):
    """A whole URL (use with fullmatch) naming asset `name` in any form: bare (/app.js), ?v=-tokened
    (/app.js?v=...), or hashed under /a/ with any hash (/a/app.<hex>.js). Group 1 is the hash of
    the hashed form; group 2 the ?v= suffix of the tokened form."""
    stem, ext = os.path.splitext(name)
    return re.compile(r'/(?:a/%s\.([0-9a-f]+)%s|%s(\?v=.*)?)'
                      % (re.escape(stem), re.escape(ext), re.escape(name)), re.S)


def _asset_ref_spans(doc, refs):
    """(start, end, asset, match) for every href, src or srcset URL in `doc` that names an asset,
    given `refs` = {asset: _ref_re(asset)}."""
    for start, end in _attr_url_spans(doc):
        for a, rx in refs.items():
            m = rx.fullmatch(doc, start, end)
            if m:
                yield start, end, a, m
                break


def check_assets(errors, fix=False):
    """The hashed-copy invariants (item 2 above). With fix: write missing or differing copies,
    delete stale ones, and rewrite every page reference to the current hashed filename. A ?v=
    reference outside an href, src or srcset attribute cannot be rewritten mechanically; it is only
    reported."""
    adir = os.path.join(WEB, ASSET_DIR)
    want = {}                                    # asset -> (hashed filename, source bytes)
    for a in ASSETS:
        src = os.path.join(WEB, a)
        if not os.path.isfile(src):
            errors.append("%s: missing, but check_site.ASSETS lists it" % a)
            continue
        data = open(src, "rb").read()
        want[a] = (hashed_name(a, hashlib.sha256(data).hexdigest()[:HASH_LEN]), data)

    # 1. Each copy exists and is byte-identical to its source.
    for a, (fn, data) in sorted(want.items()):
        path = os.path.join(adir, fn)
        cur = open(path, "rb").read() if os.path.isfile(path) else None
        if cur == data:
            continue
        if fix:
            os.makedirs(adir, exist_ok=True)
            safeio.atomic_write_bytes(path, data)
            print("wrote %s/%s from %s" % (ASSET_DIR, fn, a))
        elif cur is None:
            errors.append("%s/%s is missing: it is the served copy of %s "
                          "(run scripts/check_site.py --fix)" % (ASSET_DIR, fn, a))
        else:
            errors.append("%s/%s differs from its source %s; the copy must be byte-identical "
                          "(run scripts/check_site.py --fix)" % (ASSET_DIR, fn, a))

    # 2. Nothing else in a/: a stale copy is dead weight served forever under a name no page uses.
    keep = {fn for fn, _ in want.values()}
    for fn in (sorted(os.listdir(adir)) if os.path.isdir(adir) else []):
        if fn in keep:
            continue
        path = os.path.join(adir, fn)
        if fix and os.path.isfile(path):
            os.remove(path)
            print("removed stale %s/%s" % (ASSET_DIR, fn))
        else:
            errors.append("%s/%s is not the current copy of any asset in check_site.ASSETS. If it "
                          "is a stale copy, run scripts/check_site.py --fix to delete it. If it is "
                          "a new asset render.py picked up, add it to check_site.ASSETS first: "
                          "--fix would delete the copy the pages now load" % (ASSET_DIR, fn))

    # 3. Every href, src or srcset reference, on every page under public/, names the current copy.
    refs = {a: _ref_re(a) for a in sorted(want)}
    for p in _web_files((".html",)):
        doc = _read(p)
        parts, last = [], 0
        for start, end, a, m in _asset_ref_spans(doc, refs):
            found, url = m.group(0), "/%s/%s" % (ASSET_DIR, want[a][0])
            if found == url:
                continue
            if fix:
                parts += [doc[last:start], url]
                last = end
            elif m.group(2) is not None:
                errors.append("%s: %s is a ?v= reference; it must be the hashed copy %s "
                              "(run scripts/check_site.py --fix)" % (p, found, url))
            elif m.group(1) is None:
                errors.append("%s: %s is referenced directly; it must be the hashed copy %s "
                              "(run scripts/check_site.py --fix)" % (p, found, url))
            else:
                errors.append("%s: %s is stale; the source's content hash makes it %s "
                              "(run scripts/check_site.py --fix)" % (p, found, url))
        if parts:
            safeio.atomic_write_text(os.path.join(WEB, p), "".join(parts) + doc[last:])
            print("stamped current hashed asset URLs into %s" % p)

    # 4. No ?v= reference to these assets anywhere else (a script, a manifest, a feed, a page
    #    outside an href, src or srcset attribute). Pages ignores the query string, which is
    #    exactly how a deploy race pinned an old file for a year. A page's attribute references
    #    were reported precisely above, so they are cut out (newlines kept, so line numbers hold).
    leftover = re.compile(r"/(?:%s)\?v=" % "|".join(re.escape(a) for a in ASSETS))
    for p in _web_files((".html", ".js", ".css", ".json", ".webmanifest", ".xml", ".txt")):
        text = _read(p)
        if not leftover.search(text):
            continue
        if p.endswith(".html"):
            for start, end, _a, _m in reversed(list(_asset_ref_spans(text, refs))):
                text = text[:start] + "\n" * text.count("\n", start, end) + text[end:]
        for n, ln in enumerate(text.splitlines(), 1):
            if leftover.search(ln):
                errors.append("%s:%d: a ?v= reference to a hashed asset remains; reference "
                              "/%s/<stem>.<hash>.<ext> instead" % (p, n, ASSET_DIR))


# A ?v= query (item 2a): group 1 is the URL it is attached to, group 2 the token. The URL is the run
# of characters before it that cannot end a URL in HTML, CSS or a srcset (whitespace, quotes,
# angle brackets, parentheses, "=" and ","), so an attribute name or a CSS url( is never swallowed.
# Square brackets and the "&" and ";" of an HTML entity also stop it, so "[https://...]" or
# "&quot;https://..." still yields the bare URL and an off-site host is recognized as off-site.
_QUERY_TOKEN_RE = re.compile(r"""([^\s"'<>()=,\[\]&;]*)\?v=([^\s"'<>()&,]*)""")
# The host of an absolute or protocol-relative URL.
_URL_HOST_RE = re.compile(r"(?i)(?:[a-z][a-z0-9+.-]*:)?//([^/?#]*)")


def check_query_tokens(errors):
    """Item 2a: no ?v= query on a same-origin URL in any page under public/ outside FOREIGN_DIRS.
    Another site's URL is skipped (a linked video's watch?v= is not ours to version), and so is a
    ?v= on a hashed asset, which check_assets already reports with the exact fix."""
    import siteconfig
    host = re.sub(r"(?i)^[a-z]+://", "", siteconfig.SITE_URL).split("/")[0].lower()
    own = {host, "www." + host}
    for p in _web_files((".html",)):
        if p.startswith(FOREIGN_DIRS):
            continue
        for n, ln in enumerate(_read(p).splitlines(), 1):
            for m in _QUERY_TOKEN_RE.finditer(ln):
                url = m.group(1)
                h = _URL_HOST_RE.match(url)
                if h and h.group(1).rsplit("@", 1)[-1].split(":")[0].lower() not in own:
                    continue
                if any(url.endswith("/" + a) for a in ASSETS):
                    continue
                errors.append("%s:%d: %s carries a ?v= query. Pages ignores the query string, so "
                              "the token versions nothing and on a long-cached file can pin old "
                              "bytes at the edge. Use the bare URL, or, if the file needs "
                              "versioning, add it to the hashed assets under /%s/ "
                              "(docs/MAINTENANCE.md, Asset versioning)" % (p, n, m.group(0), ASSET_DIR))


def check_service_worker(errors, fix=False):
    """Item 2b above. The worker moved from /sw.js to /service-worker.js because the old URL matched
    the retired /*.js immutable rule, so an edge kept serving visitors the old worker for a year and
    no deploy could reach it. app.js registers the new URL through the `horowitz-sw` Trusted Types
    policy (the CSP enforces require-trusted-types-for 'script', and register() is a script-URL
    sink), and the policy must vouch for exactly that string. sw.js stays byte-identical so a
    browser whose registration predates the move still updates to the current worker."""
    def raw(name):
        path = os.path.join(WEB, name)
        return open(path, "rb").read() if os.path.isfile(path) else None

    canon = raw(SW)
    if canon is None:
        errors.append("%s: missing; it is the service worker app.js registers" % SW)
        return
    if raw(SW_LEGACY) != canon:
        if fix:
            safeio.atomic_write_bytes(os.path.join(WEB, SW_LEGACY), canon)
            print("synced %s from %s" % (SW_LEGACY, SW))
        else:
            errors.append("%s must be a byte-identical copy of %s (registrations made before the "
                          "move still update from it); run scripts/check_site.py --fix"
                          % (SW_LEGACY, SW))
    app = _read("app.js")
    want = "/" + SW
    if "horowitz-sw" not in _TT_POLICY_RE.findall(app):
        errors.append("app.js creates no `horowitz-sw` Trusted Types policy; under the CSP's "
                      "require-trusted-types-for 'script' the worker would never register")
    allowed = re.findall(r"""url\s*===\s*["']([^"']*)["']""", app)
    if allowed != [want]:
        errors.append("app.js: the horowitz-sw policy must allow exactly %r and nothing else "
                      "(its comparisons allow %r)" % (want, allowed))
    created = re.findall(r"""createScriptURL\(\s*["']([^"']*)["']\s*\)""", app)
    if created != [want]:
        errors.append("app.js must register %r through the policy (createScriptURL is called "
                      "with %r)" % (want, created))
    stray = sorted(set(re.findall(r"""["'](/[^"'\s]*\.js)["']""", app)) - {want})
    if stray:
        errors.append("app.js names script URL(s) %s besides %s; the worker URL is the only one "
                      "it may name" % (", ".join(stray), want))


# ---- _headers rule set (item 2c) -------------------------------------------------------------
def parse_headers(text):
    """[(pattern, [(header_name_lowercased, value), ...]), ...] from a Pages _headers file. A rule
    is an unindented URL pattern; its headers are the indented `Name: value` lines under it.
    Comments, blank lines and `! Name` detach lines set no value and are skipped."""
    rules = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        if not ln[0].isspace():
            rules.append((s, []))
        elif rules and ":" in s and not s.startswith("!"):
            name, value = s.split(":", 1)
            rules[-1][1].append((name.strip().lower(), value.strip()))
    return rules


def _pattern_re(pattern):
    """Pages path matching: `*` is a splat over any characters, slashes included; `:name` is one
    path segment; everything else is literal."""
    out, i = "", 0
    for m in re.finditer(r"\*|:[A-Za-z]\w*", pattern):
        out += re.escape(pattern[i:m.start()]) + (".*" if m.group(0) == "*" else "[^/]+")
        i = m.end()
    return re.compile(out + re.escape(pattern[i:]) + r"\Z")


def headers_problems(text, paths):
    """Item 2c for _headers `text`, evaluated against the URL `paths`. Returns problem strings.
    check_headers passes _served_paths(), which carries a synthetic hashed name per asset, so a rule
    by extension (/*.webp, /*.css) that would also match the copies under /a/ is caught even where
    no such copy exists yet."""
    a_pat = "/%s/*" % ASSET_DIR
    rules = [(pat, _pattern_re(pat), hdrs) for pat, hdrs in parse_headers(text)]
    problems = []
    a_rules = [hdrs for pat, _rx, hdrs in rules if pat == a_pat]
    if len(a_rules) != 1:
        problems.append("expected exactly one %s rule, found %d" % (a_pat, len(a_rules)))
    else:
        cc = [v for n, v in a_rules[0] if n == "cache-control"]
        if cc != [IMMUTABLE_CC]:
            problems.append("%s must set exactly `Cache-Control: %s` (it sets %r)"
                            % (a_pat, IMMUTABLE_CC, cc))
    for pat, _rx, hdrs in rules:
        if pat != a_pat and any(n == "cache-control" and "immutable" in v.lower() for n, v in hdrs):
            problems.append("%s sets an immutable Cache-Control; only %s may, because only its "
                            "filenames change when their content does" % (pat, a_pat))
    for path in paths:
        seen = {}
        for pat, rx, hdrs in rules:
            if rx.match(path):
                for n, v in hdrs:
                    seen.setdefault(n, []).append((pat, v))
        for n, hits in sorted(seen.items()):
            if len(hits) > 1:
                hint = ""
                if any(h[0] == a_pat for h in hits):
                    hint = ("; only %s may set it on a hashed copy, and an extension rule such as "
                            "/*.webp or /*.js matches the copies under /%s/ too, so drop that rule "
                            "(an unhashed file is safer on Pages' revalidating default)"
                            % (a_pat, ASSET_DIR))
                problems.append("%s matches %d rules (%s) that each set %s; overlapping rules "
                                "duplicate the header%s" % (path, len(hits),
                                                            ", ".join(h[0] for h in hits), n, hint))
        if path in ("/" + SW, "/" + SW_LEGACY):
            for pat, v in seen.get("cache-control", []):
                if "no-cache" not in v.lower():
                    problems.append("%s is the service worker, so a rule may give it only a "
                                    "no-cache Cache-Control, but %s sets %r" % (path, pat, v))
    return problems


def _served_paths():
    """URL paths to evaluate the _headers rules against: every file under public/ (bar the Pages
    config files), both worker URLs, and a synthetic hashed name per asset so the /a/ rule is
    exercised even where no copy exists yet."""
    paths = {"/" + SW, "/" + SW_LEGACY}
    paths.update("/" + p for p in _web_files() if p not in ("_headers", "_redirects", "_routes.json"))
    adir = os.path.join(WEB, ASSET_DIR)
    if os.path.isdir(adir):
        paths.update("/%s/%s" % (ASSET_DIR, f) for f in os.listdir(adir))
    for a in ASSETS:
        paths.add("/%s/%s" % (ASSET_DIR, hashed_name(a, "0" * HASH_LEN)))
    return sorted(paths)


def check_headers(errors):
    for prob in headers_problems(_read("_headers"), _served_paths()):
        errors.append("_headers: " + prob)


def check_scripts_dir(errors):
    for name in os.listdir(os.path.join(REPO, "scripts")):
        if re.search(r"\s", name):
            errors.append("scripts/%s: whitespace in a filename; almost certainly a stray "
                          "duplicate from a hand upload. Delete it." % name)


def check_xml(errors):
    import xml.etree.ElementTree as ET
    for f in ("opinions.xml", "sitemap.xml", "changes.xml", "legislation.xml", "regulations.xml"):
        path = os.path.join(WEB, f)
        if not os.path.exists(path):
            errors.append("%s: missing" % f)
            continue
        try:
            ET.parse(path)
        except ET.ParseError as e:
            errors.append("%s: not well-formed XML (%s)" % (f, e))


def check_manifests(errors):
    """The site ships two intentional PWA manifests -- manifest.json (the personal
    site, id "/") and manifest.webmanifest (Georgia Appellate Watch, id "/opinions")
    -- each installable with its own identity. This guards them against silent rot:
    both must be valid JSON, and every icon they reference must be a real file, so a
    renamed or deleted icon fails here at push time instead of breaking install and
    the home-screen icon in production (where nothing else would catch it)."""
    import json as _json
    for name in ("manifest.json", "manifest.webmanifest"):
        path = os.path.join(WEB, name)
        if not os.path.exists(path):
            errors.append("%s: missing" % name)
            continue
        try:
            data = _json.loads(_read(name))
        except ValueError as e:
            errors.append("%s: not valid JSON (%s)" % (name, e))
            continue
        for icon in data.get("icons", []):
            src = (icon.get("src") or "").split("?", 1)[0]
            if not src.startswith("/"):
                errors.append("%s: icon src %r is not a root-relative path" % (name, src))
                continue
            if not os.path.exists(os.path.join(WEB, src.lstrip("/"))):
                errors.append("%s: icon %s does not exist on disk" % (name, src))


# ---- External link rot (opt-in, --links) --------------------------------
LINK_PAGES = ("index.html", "resume.html")   # hand-authored pages only
_LINK_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) horowitz.law-linkcheck/1.0")
_LINK_SKIP = ("www.w3.org/2000/svg", "schema.org")  # XML / JSON-LD namespaces, not pages


def _external_links():
    seen = set()
    for name in LINK_PAGES:
        for u in re.findall(r'"(https?://[^"\s]+)"', _read(name)):
            if "horowitz.law" in u or any(k in u for k in _LINK_SKIP):
                continue
            seen.add(u)
    return sorted(seen)


def _link_status(url):
    """('dead'|'alive'|'unreachable', detail). 404/410 -> dead. Any other HTTP
    response, including 403/429/5xx bot-blocks, -> alive: the URL resolves, it is
    just guarded or hiccuping, which is not link rot. No response after a retry ->
    unreachable (transient or DNS)."""
    import urllib.request, urllib.error
    for _ in range(2):                        # one retry on a transport failure
        for method in ("HEAD", "GET"):
            req = urllib.request.Request(url, method=method,
                                         headers={"User-Agent": _LINK_UA})
            try:
                with urllib.request.urlopen(req, timeout=12) as r:
                    return ("alive", r.status)
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    return ("dead", e.code)
                if method == "HEAD" and e.code in (403, 405, 501):
                    continue                  # server refuses HEAD; try GET
                return ("alive", e.code)
            except Exception:
                break                         # transport error; fall through to retry
    return ("unreachable", "no response")


def check_links():
    """Verify external links on the hand-authored pages still resolve. Returns 0
    (all resolve), 3 (a link is dead, 404/410), or 4 (only unreachable, no
    confirmed rot). Writes scripts/link_rot.md on a dead link. Scoped to index.html and
    resume.html, so the generated permalinks and their CourtListener links are never touched."""
    urls = _external_links()
    dead, unreachable, ok = [], [], 0
    for u in urls:
        state, detail = _link_status(u)
        if state == "dead":
            dead.append((u, detail)); print("  ! dead (%s): %s" % (detail, u))
        elif state == "unreachable":
            unreachable.append(u);    print("  ? unreachable: %s" % u)
        else:
            ok += 1;                  print("  ok (%s): %s" % (detail, u))
    print("check_site --links: %d ok, %d unreachable, %d dead, of %d checked"
          % (ok, len(unreachable), len(dead), len(urls)))
    if dead:
        with open(os.path.join(REPO, "scripts", "link_rot.md"), "w", encoding="utf-8") as f:
            f.write("Dead external link(s) found on the hand-authored pages:\n\n")
            for u, d in dead:
                f.write("- `%s` returned %s\n" % (u, d))
            f.write("\nLinked from index.html or resume.html. Update or remove them.\n")
        return 3
    return 4 if unreachable else 0


# Every workflow that runs render.py and commits the result through a hard-coded add-paths list.
# render-sync stages ONLY render outputs, so its list must EQUAL render.OUTPUT_PATHS; the others
# stage their own data files too, so their lists must be a SUPERSET of OUTPUT_PATHS. A list that
# omits a render output ships a PR whose committed pages disagree with a fresh render -- main then
# fails CI's idempotency diff until a render-sync heals it, which is exactly how queue.yml's
# hand-picked list broke main on 2026-07-25 (six recovered cards changed stats.html and
# public/areas, neither of which the queue PR carried). opinions.yml is not listed: its publish
# step derives the set from render.OUTPUT_PATHS via scripts/publish.py, so it cannot drift.
RENDER_COMMIT_WORKFLOWS = [("render-sync.yml", True),   # (filename, must_be_exact)
                           ("queue.yml", False),
                           ("backfill.yml", False),
                           ("treatment.yml", False),
                           ("legislation.yml", False)]


def _addpaths_block(text):
    """The entries of the first `add-paths: |` block scalar in a workflow file. Line-based:
    collect the deeper-indented lines under it until a dedent ends the block -- more robust
    than a regex against YAML indentation."""
    listed, in_block, base_indent = [], False, None
    for ln in text.splitlines():
        if not in_block:
            if re.match(r"\s*add-paths:\s*\|\s*$", ln):
                in_block, base_indent = True, len(ln) - len(ln.lstrip())
            continue
        if not ln.strip():
            continue
        if (len(ln) - len(ln.lstrip())) <= base_indent:
            break
        s = ln.strip()
        if not s.startswith("#"):
            listed.append(s)
    return listed


def check_render_outputs(errors):
    """Each render-committing workflow's add-paths must cover the set render owns
    (render.OUTPUT_PATHS) -- exactly for render-sync, at least for the workflows that also
    stage their own data files. See RENDER_COMMIT_WORKFLOWS for the roster and the rationale."""
    import render  # OUTPUT_PATHS: the authoritative render-owned set
    owned = set(render.OUTPUT_PATHS)
    for fname, exact in RENDER_COMMIT_WORKFLOWS:
        wf = os.path.join(REPO, ".github", "workflows", fname)
        try:
            text = open(wf, encoding="utf-8").read()
        except OSError as e:
            errors.append("%s unreadable, cannot check add-paths (%s)" % (fname, e))
            continue
        listed = _addpaths_block(text)
        if not listed:
            errors.append("%s: could not read the add-paths block" % fname)
            continue
        missing = sorted(owned - set(listed))
        if missing:
            errors.append("%s add-paths is MISSING render output(s) (drift risk): %s"
                          % (fname, ", ".join(missing)))
        if exact:
            extra = sorted(set(listed) - owned)
            if extra:
                errors.append("%s add-paths lists path(s) render does not own: %s"
                              % (fname, ", ".join(extra)))


# wrangler.toml [vars] key -> the siteconfig attribute it must equal. These values are read at
# TWO runtimes that cannot import each other: the Cloudflare Functions (JS, at request time, from
# wrangler.toml) and the Python pipeline (digest.py, via siteconfig). Neither can be generated from
# the other, so the duplication is structural -- but drift is silent and expensive:
# functions/api/subscribe/confirm.js WRITES a confirmed subscriber into RESEND_SEGMENT_ID and opts
# them into RESEND_TOPIC_ID, while digest.py SENDS to those same ids. If the two copies disagree,
# subscribers confirm successfully, see the success page, and never receive an email -- with no
# error raised anywhere. Assert instead of remembering, the same discipline as the render-output
# and .python-version checks above.
WRANGLER_MIRRORED = {
    "DIGEST_FROM": "DIGEST_FROM",
    "RESEND_LEGISLATION_SEGMENT_ID": "RESEND_LEGISLATION_SEGMENT_ID",
    "RESEND_LEGISLATION_TOPIC_ID": "RESEND_LEGISLATION_TOPIC_ID",
    "RESEND_SEGMENT_ID": "RESEND_SEGMENT_ID",
    "RESEND_TOPIC_ID": "RESEND_TOPIC_ID",
    "SITE_URL": "SITE_URL",
}
# Vars that legitimately live only in wrangler.toml (no Python twin). Empty today; an entry here is
# a deliberate statement that the Python side does not need the value.
WRANGLER_LOCAL_ONLY = set()


def check_wrangler_vars(errors):
    """Every plaintext var in wrangler.toml's [vars] must either match its siteconfig twin or be
    declared wrangler-only. A new var with neither is an error, so a fifth shared value cannot be
    added without deciding which it is. Secrets are never in [vars] (they live in the Pages
    dashboard), so nothing here reads a credential."""
    import tomllib  # stdlib since 3.11; the pipeline requires newer
    import siteconfig
    path = os.path.join(REPO, "wrangler.toml")
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        errors.append("wrangler.toml unreadable or not valid TOML (%s)" % e)
        return
    variables = data.get("vars")
    if variables is None:
        errors.append("wrangler.toml has no [vars] table; the Functions read their config from it")
        return
    for key, wrangler_value in sorted(variables.items()):
        if key in WRANGLER_LOCAL_ONLY:
            continue
        attr = WRANGLER_MIRRORED.get(key)
        if attr is None:
            errors.append("wrangler.toml [vars] has %s, which check_site does not know about. "
                          "Add it to WRANGLER_MIRRORED (with the siteconfig attribute it must "
                          "equal) or to WRANGLER_LOCAL_ONLY." % key)
            continue
        expected = getattr(siteconfig, attr, None)
        if expected is None:
            errors.append("siteconfig has no %s, but wrangler.toml [vars] mirrors it as %s"
                          % (attr, key))
        elif wrangler_value != expected:
            errors.append("wrangler.toml [vars] %s is %r but siteconfig.%s is %r; the Functions "
                          "and the digest would disagree at runtime"
                          % (key, wrangler_value, attr, expected))
    for key, attr in sorted(WRANGLER_MIRRORED.items()):
        if key not in variables:
            errors.append("wrangler.toml [vars] is missing %s; the Functions read it at request "
                          "time (siteconfig.%s holds the Python-side copy)" % (key, attr))


def check_python_version(errors):
    """.python-version is the one place the interpreter version is stated, and ruff.toml's
    target-version must agree with it. The workflows read the file via setup-python's
    python-version-file rather than carrying a literal, so these two are the only statements
    left -- and a stale ruff target silently lints against the wrong language version,
    accepting or rejecting syntax the runtime does not. Same discipline as
    check_render_outputs: two places that must agree, asserted rather than remembered."""
    vpath = os.path.join(REPO, ".python-version")
    try:
        version = open(vpath, encoding="utf-8").read().strip()
    except OSError as e:
        errors.append(".python-version unreadable; the workflows resolve their interpreter "
                      "from it (%s)" % e)
        return
    if not re.fullmatch(r"\d+\.\d+", version):
        errors.append(".python-version should hold a bare MAJOR.MINOR (e.g. 3.14), not %r" % version)
        return
    try:
        ruff = open(os.path.join(REPO, "ruff.toml"), encoding="utf-8").read()
    except OSError as e:
        errors.append("ruff.toml unreadable, cannot check target-version (%s)" % e)
        return
    m = re.search(r'^target-version\s*=\s*"py(\d+)"', ruff, re.M)
    if not m:
        errors.append("ruff.toml has no target-version to check against .python-version")
        return
    want = "py" + version.replace(".", "")
    if m.group(1) != want[2:]:
        errors.append("ruff.toml target-version is py%s but .python-version says %s (expected %s)"
                      % (m.group(1), version, want))


def main(argv):
    if "--links" in argv:
        return check_links()
    fix = "--fix" in argv
    errors = []
    if fix:
        check_assets(errors, fix=True)
        check_service_worker(errors, fix=True)
        errors = []  # the fix pass rewrote copies and references; verify everything fresh below
    check_scripts_dir(errors)
    check_csp(errors)
    check_tt_default_policy(errors)
    check_assets(errors, fix=False)
    check_query_tokens(errors)
    check_service_worker(errors, fix=False)
    check_headers(errors)
    check_xml(errors)
    check_manifests(errors)
    check_render_outputs(errors)
    check_python_version(errors)
    check_wrangler_vars(errors)
    if errors:
        print("check_site: %d problem(s)" % len(errors))
        for e in errors:
            print("  ! " + e)
        return 1
    print("check_site: CSP hash, Trusted Types policies, hashed assets, no ?v= tokens, service worker, "
          "_headers, scripts/ names, XML, manifests, and render-output lists all check out")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
