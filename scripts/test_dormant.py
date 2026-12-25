#!/usr/bin/env python3
"""Hermetic test for dormant mode (scripts/siteconfig.py DORMANT; scripts/dormant.py), no network.

Dormant mode is one switch with four consumers, and each can fail silently in the direction that
costs money or misleads a reader, so each is pinned here:

  1. THE GATE. Every workflow job that can call Claude -- it references the ANTHROPIC_API_KEY
     secret, or runs a script whose import closure reaches update.py or batch.py -- must sit behind
     .github/workflows/dormant-gate.yml: `needs: gate` and `needs.gate.outputs.active == 'true'` in
     its `if`, so the WHOLE job is skipped (a script that merely exited early would leave the later
     steps free to stamp scanned_at, post "Recovered" or commit run state). A new workflow, or a new
     job in an old one, that calls Claude without the gate fails here rather than spending the day
     credit returns. model-watch is the one deliberate exception, gated step by step, because its
     Models API check is free and is the first thing a resume needs. The keepalive must NOT be gated.
  2. THE BACKSTOP. update.anthropic_json and batch.submit refuse while dormant, with a ConfigError-
     class error and no network request, unless RUN_WHILE_DORMANT=1.
  3. THE SWITCH ITSELF. DORMANT must be "" or a real ISO date; anything else fails at import.
  4. THE SITE. Rendering with DORMANT set writes the paused notices, /health.txt, the RSS sentence,
     the home-page line and the MCP feed flag; setting it back to "" removes every one of them and
     restores the live wording byte for byte. Rendered in a temporary copy of the repo, never in
     this checkout. (The MCP server's side -- health "paused" -- is in scripts/test_mcp.mjs.)

Run directly: `python scripts/test_dormant.py`.
"""
import ast
import glob
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WORKFLOWS = os.path.join(REPO, ".github", "workflows")
sys.path.insert(0, HERE)
import siteconfig  # noqa: E402
import dormant     # noqa: E402
import update      # noqa: E402
import batch       # noqa: E402
import mcp_feed    # noqa: E402

FAILS = []
COMMITTED_DORMANT = siteconfig.DORMANT
GATE_USES = "./.github/workflows/dormant-gate.yml"
ACTIVE = "needs.gate.outputs.active == 'true'"

# Scripts whose import closure reaches update.py or batch.py but which make no paid call, each with
# the reason. Anything else that reaches them is treated as able to call Claude. Adding a script
# here is a claim someone has to be able to defend.
FREE_IMPORTERS = {
    "courts": "uses update.cl_get (CourtListener) only",
    "feed_check": "uses update.feed_get (the free CourtListener feeds) only",
    "review_apply": "uses update's paths and state constants only",
    "smell_check": "uses update's reason lints and paths only",
    "model_watch": "the free Models API listing; its paid half (golden_check) is gated step by step",
}
# Gated although they never call Claude: while dormant there is nothing new to send, so a digest could
# only mislead and the drop-reason report could only repeat itself.
GATED_WITHOUT_CLAUDE = {"digest.yml", "smell.yml"}
# The one workflow gated step by step instead of job by job (see its DORMANT MODE note).
STEP_GATED = {"model-watch.yml": "watch"}


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


# ------------------------------------------------------------------ helpers

def _imports(path):
    """Every scripts/ module a file imports, anywhere in it (a lazy import inside a function counts:
    legislation.py reaches update.py that way)."""
    tree = ast.parse(open(path, encoding="utf-8").read())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    local = {os.path.basename(p)[:-3] for p in glob.glob(os.path.join(HERE, "*.py"))}
    return names & local


def claude_scripts():
    """Scripts that can call Claude: their import closure reaches update or batch, minus the
    justified FREE_IMPORTERS. update and batch themselves count."""
    graph = {os.path.basename(p)[:-3]: _imports(p) for p in glob.glob(os.path.join(HERE, "*.py"))
             if not os.path.basename(p).startswith(("test_", "stress_"))}

    def reaches(mod, seen):
        if mod in ("update", "batch"):
            return True
        for m in graph.get(mod, ()):
            if m not in seen:
                seen.add(m)
                if reaches(m, seen):
                    return True
        return False
    return {m for m in graph if reaches(m, {m})} - set(FREE_IMPORTERS)


SCRIPT_RUN = re.compile(r"\bpython3?\s+(?:-\S+\s+)*(?:scripts/)?([a-z_]+)\.py\b")


def _job_text(job):
    return yaml.safe_dump(job.get("steps") or [], sort_keys=False) + yaml.safe_dump(job.get("env") or {})


def _step_text(step):
    return yaml.safe_dump(step, sort_keys=False)


def workflows():
    for path in sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml"))):
        yield os.path.basename(path), yaml.safe_load(open(path, encoding="utf-8"))


def _on(doc):
    return doc.get("on", doc.get(True)) or {}


def _needs(job):
    n = job.get("needs") or []
    return [n] if isinstance(n, str) else list(n)


# ------------------------------------------------------------------ 1. the gate in the workflows

def test_gate_workflow():
    print("the reusable gate")
    doc = yaml.safe_load(open(os.path.join(WORKFLOWS, "dormant-gate.yml"), encoding="utf-8"))
    call = _on(doc).get("workflow_call") or {}
    inp = (call.get("inputs") or {}).get("run_while_dormant") or {}
    check("dormant-gate.yml is a workflow_call with a boolean run_while_dormant input",
          inp.get("type") == "boolean" and inp.get("default") is False, str(inp))
    outs = call.get("outputs") or {}
    check("it outputs active, run_while_dormant and since",
          {"active", "run_while_dormant", "since"} <= set(outs), str(sorted(outs)))
    job = (doc.get("jobs") or {}).get("gate") or {}
    text = _job_text(job)
    check("it reads the switch with the runner's python3 (no setup-python, no install)",
          "python3 scripts/dormant.py --gate" in text and "setup-python" not in text
          and "pip install" not in text)
    check("it sparse-checks-out exactly siteconfig.py and dormant.py",
          "scripts/siteconfig.py" in text and "scripts/dormant.py" in text and "sparse-checkout" in text)
    check("it runs harden-runner on block", "harden-runner" in text and "egress-policy: block" in text)


def test_every_claude_job_is_gated():
    print("every job that can call Claude is gated")
    paid = claude_scripts()
    check("the Claude-capable script set was derived (update, batch, the funnel, the watches)",
          {"update", "batch", "maintain", "legislation", "golden_check",
           "queue_cases", "backfill", "treatment", "diagnose", "dep_review"} <= paid, str(sorted(paid)))
    found, offenders = [], []
    for wf, doc in workflows():
        if wf == "dormant-gate.yml":
            continue
        jobs = doc.get("jobs") or {}
        for jname, job in jobs.items():
            if job.get("uses"):
                continue
            text = _job_text(job)
            runs = set(SCRIPT_RUN.findall(text))
            calls = "secrets.ANTHROPIC_API_KEY" in text or bool(runs & paid)
            if not calls and wf not in GATED_WITHOUT_CLAUDE:
                continue
            found.append("%s/%s" % (wf, jname))
            gate = jobs.get("gate") or {}
            if gate.get("uses") != GATE_USES or "gate" not in _needs(job):
                offenders.append("%s/%s: no gate job wired (needs: gate -> %s)" % (wf, jname, GATE_USES))
                continue
            if STEP_GATED.get(wf) == jname:
                continue        # checked step by step below
            if ACTIVE not in str(job.get("if") or ""):
                offenders.append("%s/%s: `if` lacks %s" % (wf, jname, ACTIVE))
            if calls and "needs.gate.outputs.run_while_dormant" not in yaml.safe_dump(job.get("env") or {}):
                offenders.append("%s/%s: job env lacks RUN_WHILE_DORMANT from the gate" % (wf, jname))
    expected = {"opinions.yml/update", "maintain.yml/maintain", "smell.yml/smell",
                "legislation.yml/legislation", "queue.yml/queue", "golden-check.yml/golden",
                "backfill.yml/backfill", "treatment.yml/treatment", "diagnose.yml/diagnose",
                "dep-review.yml/review", "model-watch.yml/watch", "digest.yml/digest"}
    check("the scan found every known paid job (and digest and smell)", expected <= set(found),
          "missing: %s" % sorted(expected - set(found)))
    check("every one of them is gated, whole job, with RUN_WHILE_DORMANT wired", not offenders,
          " | ".join(offenders))


def test_dispatch_override():
    print("dispatchable gated workflows offer run_while_dormant")
    bad = []
    for wf, doc in workflows():
        gate = (doc.get("jobs") or {}).get("gate") or {}
        if gate.get("uses") != GATE_USES:
            continue
        on = _on(doc)
        if "workflow_dispatch" not in on:
            continue
        inputs = ((on.get("workflow_dispatch") or {}).get("inputs") or {})
        rwd = inputs.get("run_while_dormant") or {}
        if rwd.get("type") != "boolean" or rwd.get("default") is not False:
            bad.append("%s: no boolean run_while_dormant input defaulting to false" % wf)
        if "inputs.run_while_dormant == true" not in str((gate.get("with") or {}).get("run_while_dormant")):
            bad.append("%s: the gate is not passed the input" % wf)
    check("each has a boolean run_while_dormant input, passed to the gate", not bad, " | ".join(bad))


def test_keepalive_is_not_gated():
    print("the keepalive")
    doc = yaml.safe_load(open(os.path.join(WORKFLOWS, "maintain.yml"), encoding="utf-8"))
    jobs = doc.get("jobs") or {}
    ka = jobs.get("keepalive") or {}
    text = _job_text(ka)
    check("maintain.yml has its own keepalive job", bool(ka))
    check("the keepalive job needs nothing and has no condition",
          not ka.get("needs") and not ka.get("if"), str((ka.get("needs"), ka.get("if"))))
    check("it still writes .github/keepalive.txt and pushes with push_main.sh",
          ".github/keepalive.txt" in text and "push_main.sh" in text and "[skip ci]" in text)
    check("and it is no longer inside the gated maintenance job",
          ".github/keepalive.txt" not in _job_text(jobs.get("maintain") or {}))
    hits = [wf for wf, d in workflows() for j in (d.get("jobs") or {}).values()
            if "keepalive.txt" in _job_text(j) and "date -u" in _job_text(j)]
    check("exactly one job writes the marker", hits == ["maintain.yml"], str(hits))


def test_model_watch_steps():
    print("model-watch: free check runs, paid half gated")
    doc = yaml.safe_load(open(os.path.join(WORKFLOWS, "model-watch.yml"), encoding="utf-8"))
    steps = {(s.get("id") or s.get("name")): s for s in (doc["jobs"]["watch"].get("steps") or [])}
    w = steps.get("watch") or {}
    check("the Models API check cannot fail the run while dormant",
          "needs.gate.outputs.active != 'true'" in str(w.get("continue-on-error")), str(w.get("continue-on-error")))
    check("and rewrites pins (--apply) only when active",
          "needs.gate.outputs.active == 'true' && '--apply'" in str((w.get("env") or {}).get("APPLY"))
          and "$APPLY" in (w.get("run") or ""))
    paid = claude_scripts()
    ungated = []
    for key, st in steps.items():
        if key == "watch":
            continue
        txt = _step_text(st)
        risky = ("secrets.ANTHROPIC_API_KEY" in txt or set(SCRIPT_RUN.findall(txt)) & paid
                 or "create-pull-request" in txt or "--report-issue" in txt or "push_main.sh" in txt
                 or key in ("regression", "Note when no PAT is configured"))
        if risky and ACTIVE not in str(st.get("if") or ""):
            ungated.append(str(key))
    check("every paid, verdict-posting or committing step carries the gate", not ungated, str(ungated))
    for key in ("eval", "pr", "regression", "issue", "record"):
        check("step %s is gated" % key, ACTIVE in str((steps.get(key) or {}).get("if") or ""))


# ------------------------------------------------------------------ 2. the backstop

class _NoNetwork(Exception):
    pass


def _forbid_network(*_a, **_k):
    raise _NoNetwork("a network call was attempted")


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_ok(*_a, **_k):
    body = {"content": [{"type": "text", "text": '{"ok": true}'}], "stop_reason": "end_turn", "usage": {}}
    return _FakeResponse(json.dumps(body).encode("utf-8"))


def _env(override):
    prev = os.environ.get("RUN_WHILE_DORMANT")
    if override is None:
        os.environ.pop("RUN_WHILE_DORMANT", None)
    else:
        os.environ["RUN_WHILE_DORMANT"] = override

    def restore():
        if prev is None:
            os.environ.pop("RUN_WHILE_DORMANT", None)
        else:
            os.environ["RUN_WHILE_DORMANT"] = prev
    return restore


def test_backstop():
    print("the code backstop")
    saved_urlopen, saved_send = urllib.request.urlopen, batch._send
    restore_env = _env(None)
    body = {"model": "claude-test", "max_tokens": 10, "messages": [{"role": "user", "content": "x"}]}
    try:
        siteconfig.DORMANT = "2026-10-01"
        urllib.request.urlopen = _forbid_network
        batch._send = _forbid_network
        try:
            update.anthropic_json(dict(body), label="t")
            got = None
        except Exception as e:      # noqa: BLE001 -- the type is the assertion
            got = e
        check("anthropic_json refuses while dormant", isinstance(got, update.DormantError), repr(got))
        check("with a ConfigError, so every caller stops the run on it",
              isinstance(got, update.ConfigError) and isinstance(got, dormant.DormantError))
        check("and no network call was attempted", not isinstance(got, _NoNetwork))
        check("the refusal names the switch and the override",
              "siteconfig.DORMANT" in str(got) and "RUN_WHILE_DORMANT" in str(got) and "2026-10-01" in str(got))

        reqs = [batch.request("a1", "claude-test", "sys", [{"role": "user", "content": "x"}], 10)]
        try:
            batch.submit(reqs, label="t")
            got = None
        except Exception as e:      # noqa: BLE001
            got = e
        check("batch.submit refuses while dormant, as update.DormantError when update is loaded",
              isinstance(got, update.DormantError), repr(got))
        upd = sys.modules.pop("update")
        try:
            try:
                batch.submit(reqs, label="t")
                got = None
            except Exception as e:  # noqa: BLE001
                got = e
        finally:
            sys.modules["update"] = upd
        check("and as dormant.DormantError when it is not (batch.py stays a leaf)",
              isinstance(got, dormant.DormantError) and not isinstance(got, _NoNetwork), repr(got))

        # Reading or stopping a batch that was already paid for is not refused.
        calls = []
        batch._send = lambda method, url, body=None, label="": calls.append((method, url)) or '{"id": "b"}'
        batch.status("b1")
        check("batch.status (free) is not refused while dormant", len(calls) == 1)

        # The deliberate override lets the call through.
        _env("1")
        urllib.request.urlopen = _fake_ok
        check("RUN_WHILE_DORMANT=1 lets anthropic_json through",
              update.anthropic_json(dict(body), label="t") == {"ok": True})
        batch._send = lambda method, url, body=None, label="": '{"id": "msgbatch_1"}'
        check("RUN_WHILE_DORMANT=1 lets batch.submit through", batch.submit(reqs, label="t") == "msgbatch_1")
        _env("true")
        urllib.request.urlopen = _forbid_network
        try:
            update.anthropic_json(dict(body), label="t")
            got = None
        except Exception as e:      # noqa: BLE001
            got = e
        check("only the exact value 1 is an override", isinstance(got, update.DormantError), repr(got))

        # Running: no refusal.
        _env(None)
        siteconfig.DORMANT = ""
        urllib.request.urlopen = _fake_ok
        check("running (DORMANT = \"\"): anthropic_json proceeds",
              update.anthropic_json(dict(body), label="t") == {"ok": True})
    finally:
        siteconfig.DORMANT = COMMITTED_DORMANT
        urllib.request.urlopen, batch._send = saved_urlopen, saved_send
        restore_env()


# ------------------------------------------------------------------ 3. the switch

def test_switch_validation():
    print("the switch")
    check("the committed DORMANT is valid", siteconfig.check_dormant(COMMITTED_DORMANT) == COMMITTED_DORMANT)
    for good in ("", "2026-10-01", "2024-02-29"):
        check("accepts %r" % good, siteconfig.check_dormant(good) == good)
    for bad in ("2026-02-30", "2026-10-1", "10/01/2026", "yes", " 2026-10-01", "2026-10-01T00:00",
                None, True, 0, "2025-02-29"):
        try:
            siteconfig.check_dormant(bad)
            ok = False
        except ValueError:
            ok = True
        check("rejects %r" % (bad,), ok)
    check("label() formats the date the site prints", dormant.label("2026-10-01") == "Oct 1, 2026")

    # The gate's decision table.
    try:
        siteconfig.DORMANT = "2026-10-01"
        check("dormant, not ticked -> skip", dormant.gate("false") == {"active": "false", "run_while_dormant": "", "since": "2026-10-01"})
        check("dormant, schedule (no input) -> skip", dormant.gate("")["active"] == "false")
        check("dormant, ticked -> run with the override", dormant.gate("true") == {"active": "true", "run_while_dormant": "1", "since": "2026-10-01"})
        with tempfile.TemporaryDirectory() as d:
            out, summ = os.path.join(d, "out"), os.path.join(d, "summary")
            rc = dormant.main(["--gate"], env={"GITHUB_OUTPUT": out, "GITHUB_STEP_SUMMARY": summ,
                                               "RUN_WHILE_DORMANT_INPUT": "false"})
            outs = open(out).read()
            check("main --gate writes the outputs", rc == 0 and "active=false\n" in outs
                  and "since=2026-10-01\n" in outs, outs)
            check("and a step-summary line saying why the work was skipped",
                  "dormant since 2026-10-01" in open(summ).read())
        siteconfig.DORMANT = ""
        check("running -> run, no override", dormant.gate("true") == {"active": "true", "run_while_dormant": "", "since": ""})
        siteconfig.DORMANT = "someday"
        with tempfile.TemporaryDirectory() as d:
            rc = dormant.main(["--gate"], env={"GITHUB_OUTPUT": os.path.join(d, "out")})
            check("a malformed DORMANT fails the gate (exit 1), never fails open",
                  rc == 1 and not os.path.exists(os.path.join(d, "out")))
    finally:
        siteconfig.DORMANT = COMMITTED_DORMANT


# ------------------------------------------------------------------ 4. the site

RENDER_INPUTS = ("opinions.json", "legislation.json", "regulations.json", "courtrules.json",
                 "ethics.json", "README.md", "resume.md")
NOTICE_PAGES = ("opinions.html", "legislation.html", "subscribe.html", "follow.html")


def _temp_repo(d):
    shutil.copytree(os.path.join(REPO, "public"), os.path.join(d, "public"))
    os.makedirs(os.path.join(d, "scripts"))
    for p in glob.glob(os.path.join(HERE, "*.py")):
        shutil.copy2(p, os.path.join(d, "scripts"))
    for f in RENDER_INPUTS:
        if os.path.exists(os.path.join(REPO, f)):
            shutil.copy2(os.path.join(REPO, f), d)


def _set_switch(d, value):
    p = os.path.join(d, "scripts", "siteconfig.py")
    s = open(p, encoding="utf-8").read()
    s, n = re.subn(r'(?m)^DORMANT = .*$', 'DORMANT = %s' % json.dumps(value), s, count=1)
    assert n == 1
    open(p, "w", encoding="utf-8").write(s)


def _render(d, value):
    _set_switch(d, value)
    env = dict(os.environ, OPINIONS_RENDER_ASOF="2026-12-09", PYTHONDONTWRITEBYTECODE="1")
    r = subprocess.run([sys.executable, os.path.join(d, "scripts", "render.py")],
                       capture_output=True, text=True, env=env, cwd=d)
    return r.returncode, r.stdout + r.stderr


def _snapshot(d):
    out = {}
    for root, _dirs, files in os.walk(os.path.join(d, "public")):
        for f in files:
            p = os.path.join(root, f)
            out[os.path.relpath(p, d)] = hashlib.sha256(open(p, "rb").read()).hexdigest()
    return out


def _read(d, rel):
    return open(os.path.join(d, rel), encoding="utf-8").read()


def test_site_round_trip():
    print("the site: paused while dormant, live again when the switch is cleared")
    with tempfile.TemporaryDirectory() as d:
        _temp_repo(d)
        rc, log = _render(d, "")
        check("renders while running", rc == 0, log[-400:])
        live = _snapshot(d)
        live_index = _read(d, "public/index.html")
        check("running: the home page claims activity", "Updated as the courts hand decisions down." in live_index)
        check("running: no page carries a paused notice",
              not any("dormant-notice" in _read(d, "public/" + p) for p in NOTICE_PAGES + ("index.html",)))
        check("running: /health.txt is plain ok", _read(d, "public/health.txt") == "ok\n")
        # The feed as THIS running render left it: the baseline for `generated` below. Not the
        # committed public/api/feed.json, which lags the source on a source-only change (route 1 in
        # AGENTS.md) and would fail this test for content the switch never touched.
        live_feed = json.loads(_read(d, "public/api/feed.json"))
        check("running: the MCP feed has no dormant flag", "dormant" not in live_feed)

        rc, log = _render(d, "2026-10-01")
        check("renders while dormant", rc == 0, log[-400:])
        for p in NOTICE_PAGES:
            doc = _read(d, "public/" + p)
            check("dormant: %s carries the paused notice with the date" % p,
                  'class="dormant-notice"' in doc and 'data-dormant-since="2026-10-01"' in doc
                  and "Paused since Oct 1, 2026." in doc and "not being added" in doc
                  and "digests are paused" in doc)
        idx = _read(d, "public/index.html")
        check("dormant: the home page no longer claims activity",
              "hand decisions down" not in idx and "Paused since Oct 1, 2026" in idx)
        check("dormant: /subscribe keeps its form", '<form class="sub-form" id="subForm"' in _read(d, "public/subscribe.html"))
        check("dormant: /health.txt says paused, with the date",
              _read(d, "public/health.txt").startswith("paused since 2026-10-01"))
        feed = json.loads(_read(d, "public/api/feed.json"))
        check("dormant: the MCP feed carries the flag", feed.get("dormant") == {"since": "2026-10-01"})
        check("dormant: and the flag did not move `generated` (it is not content)",
              feed.get("generated") == live_feed.get("generated"),
              "%r vs %r" % (feed.get("generated"), live_feed.get("generated")))
        check("dormant: the RSS description says so",
              "Paused since Oct 1, 2026: decisions after that date are not covered." in _read(d, "public/opinions.xml"))
        changed = {k for k, v in _snapshot(d).items() if live.get(k) != v}
        expect = {"public/" + p for p in NOTICE_PAGES + ("index.html", "health.txt", "opinions.xml", "api/feed.json")}
        check("dormant changes exactly the paused surfaces", changed == expect,
              "unexpected: %s; untouched: %s" % (sorted(changed - expect), sorted(expect - changed)))

        rc, log = _render(d, "")
        check("renders after the switch is cleared", rc == 0, log[-400:])
        back = _snapshot(d)
        diff = sorted(k for k in set(live) | set(back) if live.get(k) != back.get(k))
        check("clearing the switch restores every page byte for byte", not diff, str(diff[:5]))

        # A malformed switch fails the render at import rather than reading as either state.
        rc, log = _render(d, "soon")
        check("a malformed DORMANT fails render loudly", rc != 0 and "DORMANT" in log, log[-300:])


def test_mcp_feed_flag():
    print("the MCP feed flag (the server side is scripts/test_mcp.mjs)")
    card = {"cluster_id": 1, "name": "A v. B", "court": "gactapp", "date": "2026-09-01",
            "first_seen": "2026-09-02", "areas": ["auto"]}
    live = mcp_feed.build([card], generated="2026-09-02T00:00:00Z")
    paused = mcp_feed.build([card], generated="2026-12-09T00:00:00Z", dormant="2026-10-01")
    check("no flag while running", "dormant" not in live)
    check("the flag while dormant", paused.get("dormant") == {"since": "2026-10-01"})
    settled = mcp_feed.settle_generated(paused, live)
    check("flipping the switch alone keeps the content's `generated`",
          settled["generated"] == "2026-09-02T00:00:00Z")


def main():
    test_gate_workflow()
    test_every_claude_job_is_gated()
    test_dispatch_override()
    test_keepalive_is_not_gated()
    test_model_watch_steps()
    test_backstop()
    test_switch_validation()
    test_mcp_feed_flag()
    test_site_round_trip()
    if FAILS:
        print("\nFAILED: %d check(s): %s" % (len(FAILS), "; ".join(FAILS)))
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
