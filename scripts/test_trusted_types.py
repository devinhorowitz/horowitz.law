#!/usr/bin/env python3
"""Hermetic tests for check_site's Trusted Types default-policy guard (scripts/check_site.py item 1b).
No network.

WHY THIS EXISTS. The site CSP enforces require-trusted-types-for 'script'. /ga-alert-coverage/
shipped with `trustedTypes.createPolicy('default', {createHTML: s => s})` so its innerHTML writes
would run, and a pass-through default policy is the one every raw string reaching an HTML or script
sink on the page goes through: it switched the protection off for the whole page, and nothing
failed. The page now builds its DOM node by node. check_site rejects a 'default' policy in any
public script, whether or not the CSP carries a `trusted-types` allow-list.

Run directly: `python scripts/test_trusted_types.py`.
"""
import contextlib
import io
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import check_site  # noqa: E402

FAILS = []
PASS_THROUGH = "if(window.trustedTypes&&trustedTypes.createPolicy){try{trustedTypes.createPolicy('default',{createHTML:s=>s})}catch(err){}}\n"


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + str(detail)) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def has(errors, *needles):
    return any(all(n in e for n in needles) for e in errors)


@contextlib.contextmanager
def web(files=None, copy_public=False):
    """check_site pointed at a throwaway web root: a copy of public/, or just `files`."""
    d = tempfile.mkdtemp(prefix="tt-default-")
    root = os.path.join(d, "public")
    if copy_public:
        shutil.copytree(os.path.join(REPO, "public"), root)
    for rel, text in (files or {}).items():
        os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
        with open(os.path.join(root, rel), "w", encoding="utf-8") as f:
            f.write(text)
    prev = check_site.WEB
    check_site.WEB = root
    try:
        yield root
    finally:
        check_site.WEB = prev
        shutil.rmtree(d, ignore_errors=True)


def run():
    errors = []
    check_site.check_tt_default_policy(errors)
    return errors


def test_committed_tree():
    print("the committed tree creates no 'default' Trusted Types policy")
    errors = run()
    check("no errors on the committed tree", not errors, errors[:3])
    cov = open(os.path.join(REPO, "public", "ga-alert-coverage", "coverage.js"), encoding="utf-8").read()
    check("the coverage page creates no policy at all", "createPolicy" not in cov)


def test_default_policy_forms():
    print("check_tt_default_policy: every spelling of a 'default' policy fails, named ones pass")
    with web({
        "single.js": PASS_THROUGH,
        "double.js": 'window.trustedTypes.createPolicy("default", {createHTML: s => s});\n',
        "tick.js": "trustedTypes.createPolicy(`default`, {createScriptURL: u => u});\n",
        "spaced.js": "trustedTypes.createPolicy ( 'default' , {});\n",
        "deep/dir/mod.mjs": "export const p = trustedTypes.createPolicy('default', {});\n",
        "named.js": 'trustedTypes.createPolicy("horowitz-sw", {createScriptURL: u => u});\n',
        "lookalike.js": "trustedTypes.createPolicy('default-html', {}); // 'default' in a comment\n",
        "inline.html": "<!doctype html><p>x</p><script>trustedTypes.createPolicy('default',{createHTML:s=>s})</script>\n",
        "typed.html": '<script type="module">trustedTypes.createPolicy("default",{})</script>\n',
        "spaced.html": "<script>trustedTypes.createPolicy('default',{})</script >\n",
        "upper.html": "<SCRIPT>trustedTypes.createPolicy('default',{})</SCRIPT\n>\n",
        "prose.html": "<p>Never call <code>createPolicy('default', ...)</code> on this site.</p>\n",
    }):
        errors = run()
        for name in ("single.js", "double.js", "tick.js", "spaced.js", "deep/dir/mod.mjs"):
            check("a 'default' policy in %s fails" % name, has(errors, name, "named 'default'"), errors)
        check("an inline <script> creating one fails", has(errors, "inline.html", "named 'default'"), errors)
        check("a typed inline <script> creating one fails", has(errors, "typed.html", "named 'default'"), errors)
        check("a closing tag with whitespace (</script >) still fails", has(errors, "spaced.html", "named 'default'"), errors)
        check("an uppercase closing tag split across lines still fails", has(errors, "upper.html", "named 'default'"), errors)
        check("a named policy passes", not has(errors, "named.js"), errors)
        check("a policy merely named like default passes", not has(errors, "lookalike.js"), errors)
        check("prose outside a <script> passes", not has(errors, "prose.html"), errors)
        check("exactly the nine offenders are reported", len(errors) == 9, errors)


def test_runs_without_allow_list():
    print("check_site: the guard runs with the real CSP, which has no trusted-types allow-list")
    with web(copy_public=True) as root:
        headers = open(os.path.join(root, "_headers"), encoding="utf-8").read()
        check("the real CSP enforces Trusted Types but has no allow-list",
              "require-trusted-types-for 'script'" in headers
              and "trusted-types " not in headers.replace("require-trusted-types-for", ""))
        path = os.path.join(root, "ga-alert-coverage", "coverage.js")
        with open(path, encoding="utf-8") as f:
            cov = f.read()
        with open(path, "w", encoding="utf-8") as f:
            f.write(PASS_THROUGH + cov)
        csp_errors = []
        check_site.check_csp(csp_errors)
        check("the allow-list check alone would not catch it", not csp_errors, csp_errors)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = check_site.main([])
        check("check_site main() fails on the old coverage.js pass-through",
              rc == 1 and "ga-alert-coverage/coverage.js creates a Trusted Types policy named 'default'"
              in out.getvalue(), out.getvalue()[-600:])


def main():
    test_committed_tree()
    test_default_policy_forms()
    test_runs_without_allow_list()
    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
