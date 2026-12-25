#!/usr/bin/env python3
"""Hermetic unit test for the dependency-bump reviewer (scripts/dep_review.py), no network.

Stubs dep_review._call_model and batch.run. Pins the safety-critical behavior: it reviews ONLY major
bumps (minor/patch and unparseable titles are skipped), it grounds the prompt in the repo's usage
note plus the changelog, and -- the load-bearing property -- any failure, non-major, or empty
verdict leaves NO comment file so the workflow posts nothing.

Run directly: `python scripts/test_dep_review.py`.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batch  # noqa: E402  -- stubbed to pin the batch-transport wiring
import dep_review  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def test_workflow_author_filter():
    """`gh ... --json author` reports Dependabot as 'app/dependabot'. The workflow compared against
    'dependabot[bot]', the REST API's form, so it found no PR to review until 2026-12-25."""
    wf = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           ".github", "workflows", "dep-review.yml"), encoding="utf-8").read()
    check("the workflow matches Dependabot's login as gh reports it",
          '.author.login=="app/dependabot"' in wf and '.author.login=="dependabot[bot]"' not in wf)


class Stub:
    """Stand-in for dep_review._call_model: returns a fixed verdict (or raises), and records calls."""
    def __init__(self, ret):
        self.ret = ret
        self.calls = []

    def __call__(self, body, *a, **k):
        self.calls.append(body)
        if isinstance(self.ret, Exception):
            raise self.ret
        return self.ret


def run_main(title, body, ret, tmp):
    """Drive dep_review.main() with a stubbed model call and env, returning (rc, comment-or-None)."""
    prev = {k: os.environ.get(k) for k in ("DEP_PR_TITLE", "DEP_PR_BODY", "DEP_REVIEW_OUT")}
    real = dep_review._call_model
    os.environ["DEP_PR_TITLE"] = title
    os.environ["DEP_PR_BODY"] = body
    os.environ["DEP_REVIEW_OUT"] = tmp
    if os.path.exists(tmp):
        os.remove(tmp)
    dep_review._call_model = Stub(ret)
    try:
        rc = dep_review.main()
    finally:
        dep_review._call_model = real
        for k, v in prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    comment = None
    if os.path.exists(tmp):
        with open(tmp, encoding="utf-8") as f:
            comment = f.read()
        os.remove(tmp)
    return rc, comment


def main():
    print("dependency-bump review:")
    test_workflow_author_filter()

    # --- classify: major vs minor/patch, prefixes, v-prefix, group updates ---
    c = dep_review.classify("Bump pypdf from 6.14.2 to 7.0.0")
    check("major bump is classified major", c and c["is_major"] and c["dep"] == "pypdf" and c["new"] == "7.0.0")
    check("minor bump is not major", dep_review.classify("Bump pypdf from 6.14.2 to 6.15.0")["is_major"] is False)
    check("patch bump is not major", dep_review.classify("Bump pyyaml from 6.0.2 to 6.0.3")["is_major"] is False)
    check("prefixed title parses", (dep_review.classify("deps: bump pypdf from 6.14.2 to 7.0.0") or {}).get("is_major"))
    ca = dep_review.classify("ci: bump actions/setup-node from 6.0.0 to 7.0.0")
    check("action major (v6->v7) parses with owner/name", ca and ca["is_major"] and ca["dep"] == "actions/setup-node")
    check("v-prefixed versions parse", (dep_review.classify("Bump actions/checkout from v7.0.0 to v8.0.0") or {}).get("is_major"))
    check("multi-major jump (6->8) is major", dep_review.classify("Bump x from 6.1.0 to 8.0.0")["is_major"])
    check("group update is unclassifiable (None)", dep_review.classify("Bump the pip group with 2 updates") is None)

    # --- usage_note: known dep specific, action generic, unknown generic ---
    check("pypdf usage note is specific", "extract_text" in dep_review.usage_note("pypdf"))
    check("action usage note is the generic action one", "GitHub Actions step" in dep_review.usage_note("actions/setup-node"))
    check("unknown dep gets a generic note", "No specific usage note" in dep_review.usage_note("leftpad"))

    # --- build_request: grounded and well-formed ---
    req = dep_review.build_request("pypdf", "6.14.2", "7.0.0", "CHANGELOG: removed extract_text", "USAGE NOTE", model="claude-fable-5")
    check("build_request pins the model", req["model"] == "claude-fable-5")
    user = req["messages"][0]["content"]
    check("request carries the usage note", "USAGE NOTE" in user)
    check("request carries the changelog and versions", "CHANGELOG" in user and "6.14.2" in user and "7.0.0" in user)
    check("system tells it to ignore unused-feature breakage", "disregard breaking changes to features it does not use" in req["system"])

    # --- format_comment ---
    md = dep_review.format_comment({
        "verdict": "caution",
        "summary": "7.0 removes the legacy extract_text kwarg this repo does not pass.",
        "concerns": ["extract_text signature changed"],
        "checks": ["confirm reader.pages still iterates"],
        "confidence": "medium",
    }, "pypdf", "6.14.2", "7.0.0")
    check("comment shows the bump and verdict", "pypdf" in md and "6.14.2 → 7.0.0" in md and "caution" in md)
    check("comment renders concerns and checks", "signature changed" in md and "still iterates" in md)
    check("comment carries the advisory/held caveat", "held for your review" in md)
    check("empty verdict renders no comment", dep_review.format_comment({}, "pypdf", "6.0", "7.0") == "")

    # --- _call_model: batch-transport wiring (stub batch.run) ---
    real_run = batch.run
    cap = {}

    def ok_run(requests, deadline=None, interval=20.0, label="batch"):
        cap["requests"] = requests
        return {label: {"ok": True, "text": '{"verdict": "hold", "summary": "batched"}', "usage": {}, "stop_reason": "end_turn"}}
    body = {"model": "m", "max_tokens": 10, "system": "s", "messages": [{"role": "user", "content": "u"}]}
    batch.run = ok_run
    try:
        out = dep_review._call_model(body, "dep_review")
        check("_call_model parses the batched verdict", out.get("verdict") == "hold")
        check("_call_model submits one request keyed by the label as custom_id",
              len(cap["requests"]) == 1 and cap["requests"][0]["custom_id"] == "dep_review")

        batch.run = lambda *a, **k: {"dep_review": {"ok": False, "type": "errored", "error": "x"}}
        raised = False
        try:
            dep_review._call_model(body, "dep_review")
        except Exception:
            raised = True
        check("_call_model raises on an errored batch line (-> silent skip upstream)", raised)

        def timeout_run(*a, **k):
            raise batch.BatchTimeout("b1", "still running at deadline")
        batch.run = timeout_run
        raised = False
        try:
            dep_review._call_model(body, "dep_review")
        except Exception:
            raised = True
        check("_call_model propagates a batch timeout (-> silent skip upstream)", raised)
    finally:
        batch.run = real_run

    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dep_review_test_tmp.md")

    verdict = {"verdict": "hold", "summary": "extract_text removed.", "concerns": ["core path breaks"],
               "checks": ["migrate to the new reader API"], "confidence": "high"}

    # --- main(): major bump writes a comment ---
    rc, comment = run_main("Bump pypdf from 6.14.2 to 7.0.0", "changelog: extract_text removed", verdict, tmp)
    check("main() exits 0 and writes a comment for a major bump", rc == 0 and comment is not None and "hold" in (comment or ""))

    # --- main(): minor bump -> no review, no file ---
    rc, comment = run_main("Bump pypdf from 6.14.2 to 6.15.0", "changelog", verdict, tmp)
    check("main() skips a minor bump (no file)", rc == 0 and comment is None)

    # --- main(): unparseable/group title -> no file ---
    rc, comment = run_main("Bump the pip group with 2 updates", "changelog", verdict, tmp)
    check("main() skips an unparseable title (no file)", rc == 0 and comment is None)

    # --- main(): API failure -> best-effort, no file ---
    rc, comment = run_main("Bump pypdf from 6.14.2 to 7.0.0", "changelog", RuntimeError("no key"), tmp)
    check("main() swallows an API failure and writes nothing", rc == 0 and comment is None)

    # --- main(): empty verdict -> no file ---
    rc, comment = run_main("Bump pypdf from 6.14.2 to 7.0.0", "changelog", {}, tmp)
    check("main() writes nothing on an empty verdict", rc == 0 and comment is None)

    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
