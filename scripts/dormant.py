#!/usr/bin/env python3
"""dormant.py -- the dormant-mode switch (siteconfig.DORMANT), read in one place.

The site runs on Anthropic credit. When that stops (it ran out on 2026-10-01), every job that calls
Claude fails on every run, posts to its tracking issue on every run, and starts spending again the
moment a balance reappears. siteconfig.DORMANT is the one switch that pauses all of them:

  * the WORKFLOWS check it first, in a small gate job (.github/workflows/dormant-gate.yml runs
    `python3 scripts/dormant.py --gate`), and skip the whole work job while it is set. The whole job,
    not just the script: the steps after a script that exited early would still stamp scanned_at,
    post "Recovered" or commit run state, and claim a freshness that is not there.
  * the CODE refuses as a backstop. update.anthropic_json and batch.submit, the two places a paid
    request leaves this repo, call refuse_paid_call() before any network I/O, so a workflow that
    was never wired to the gate still cannot spend.
  * the SITE says so. render.py prints "paused since <date>" on the pages, /health.txt and the MCP
    feed, from the same value.

A deliberate paid run while dormant is a per-dispatch choice: the run_while_dormant input on a
workflow dispatch, which the gate turns into RUN_WHILE_DORMANT=1 in that job's env. Never a setting
kept anywhere.

Leaf module: the standard library and siteconfig only, so batch.py (itself a leaf) and the gate job,
which checks out only this file and siteconfig.py and runs it with the runner's system python3, can
both load it.

  python3 scripts/dormant.py           print the state
  python3 scripts/dormant.py --gate    the gate job: write active / run_while_dormant / since to
                                       $GITHUB_OUTPUT and a step-summary line when skipping. The
                                       dispatch input arrives as RUN_WHILE_DORMANT_INPUT=true|false.
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import siteconfig  # noqa: E402  (sys.path shim must run first)

OVERRIDE_ENV = "RUN_WHILE_DORMANT"
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class DormantError(RuntimeError):
    """A paid Anthropic call refused because siteconfig.DORMANT is set. Raised before any network
    request. update.DormantError subclasses both this and update.ConfigError, so the run stops the
    way it stops for a bad key or an empty balance: fast, non-zero, and named."""


def since():
    """The dormant date ("YYYY-MM-DD"), or "" while running. Read at call time, never cached, so a
    test (or a one-off script) can set siteconfig.DORMANT and see the effect."""
    return siteconfig.check_dormant(siteconfig.DORMANT)


def overridden(env=None):
    """True when this process was started as a deliberate dormant-mode run (RUN_WHILE_DORMANT=1)."""
    env = os.environ if env is None else env
    return (env.get(OVERRIDE_ENV) or "").strip() == "1"


def label(iso=None):
    """'2026-10-01' -> 'Oct 1, 2026', the form the site prints. "" while running."""
    iso = since() if iso is None else iso
    if not iso:
        return ""
    d = datetime.date.fromisoformat(iso)
    return "%s %d, %d" % (_MONTHS[d.month - 1], d.day, d.year)


def refusal_message(what):
    return ("dormant: siteconfig.DORMANT is %r, so this paid Anthropic call (%s) was refused before "
            "any network request. For a deliberate one-off run, dispatch the workflow with "
            "run_while_dormant ticked (locally: %s=1); to resume for good, set DORMANT = \"\" "
            "(docs/MAINTENANCE.md, Dormant mode)." % (since(), what, OVERRIDE_ENV))


def refuse_paid_call(what, exc=DormantError, env=None):
    """Raise `exc` when the site is dormant and this run is not a deliberate override. Makes no
    network call either way; returns None when the call may proceed."""
    if since() and not overridden(env):
        raise exc(refusal_message(what))


def gate(dispatch_input):
    """The gate job's decision, as {active, run_while_dormant, since}.

    active             "true" when the caller's work job may run: not dormant, or dormant with the
                       run_while_dormant dispatch input ticked.
    run_while_dormant  "1" only for a ticked override while dormant; the caller copies it into the
                       work job's env as RUN_WHILE_DORMANT, which is what lets the code backstop
                       above stand aside for that one run.
    since              the dormant date, or "" while running."""
    d = since()
    ticked = str(dispatch_input or "").strip().lower() == "true"
    if not d:
        return {"active": "true", "run_while_dormant": "", "since": ""}
    if ticked:
        return {"active": "true", "run_while_dormant": "1", "since": d}
    return {"active": "false", "run_while_dormant": "", "since": d}


def _append(path_env, text, env):
    path = env.get(path_env)
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)


def main(argv, env=None):
    env = os.environ if env is None else env
    try:
        d = since()
    except ValueError as e:
        # A typo in the switch must not read as either state: fail the gate, which fails the run,
        # which the run watchdog files.
        print("::error::%s" % e)
        return 1
    if "--gate" not in argv:
        print("dormant since %s" % d if d else "running (siteconfig.DORMANT is empty)")
        return 0
    out = gate(env.get("RUN_WHILE_DORMANT_INPUT", ""))
    _append("GITHUB_OUTPUT", "".join("%s=%s\n" % kv for kv in out.items()), env)
    if out["active"] == "false":
        msg = ("Skipped: the site is dormant since %s (scripts/siteconfig.py DORMANT), so this "
               "workflow's paid work did not run. Dispatch it with run_while_dormant ticked for a "
               "deliberate one-off run." % d)
        print("::notice title=Dormant::" + msg)
        _append("GITHUB_STEP_SUMMARY", "### Dormant\n\n%s\n" % msg, env)
    elif out["run_while_dormant"]:
        msg = ("Dormant since %s, but this run was dispatched with run_while_dormant: the work job "
               "runs with RUN_WHILE_DORMANT=1 and may spend Anthropic credit." % d)
        print("::warning title=Dormant override::" + msg)
        _append("GITHUB_STEP_SUMMARY", "### Dormant override\n\n%s\n" % msg, env)
    else:
        print("running: siteconfig.DORMANT is empty")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
