#!/usr/bin/env python3
"""Hermetic unit test for where the CourtListener REST limits come from (scripts/cl_rate.py), no network.

The limits are per account and they move: the account read 10/100/250 for part of 2026 and the free
tier, 5/50/125, in December. They used to arrive as repository Variables (vars.CL_PER_*) wired into
four workflows, where a value left at an old tier outranked the code without a trace and aimed the
pacer above the real allowance, into 429s. They now live in scripts/siteconfig.py, the value in
review, with the env vars of the same names kept only as a one-run override. This pins all three
halves: cl_rate reads siteconfig, an env var still overrides one run, and no workflow passes a
Variable back in. (The pacer's window arithmetic is stress-tested by scripts/stress_cl_rate.py.)

Run directly: `python scripts/test_cl_rate.py`.
"""
import glob
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
for _k in ("CL_PER_MINUTE", "CL_PER_HOUR", "CL_PER_DAY", "CL_RATE_MARGIN"):
    os.environ.pop(_k, None)       # the committed values, whatever the calling shell exports
import cl_rate     # noqa: E402
import siteconfig  # noqa: E402

FAILS = []
CHECKS = [0]
WORKFLOWS = os.path.join(HERE, "..", ".github", "workflows")


def check(name, cond, detail=""):
    CHECKS[0] += 1
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def fresh(env):
    """cl_rate imported in a clean interpreter with `env` added: (limits, margin)."""
    code = ("import sys; sys.path.insert(0, %r); import cl_rate; "
            "p = cl_rate.Pacer(); print(p.limits['minute'], p.limits['hour'], p.limits['day'], "
            "cl_rate.MARGIN)" % HERE)
    base = {k: v for k, v in os.environ.items()
            if k not in ("CL_PER_MINUTE", "CL_PER_HOUR", "CL_PER_DAY", "CL_RATE_MARGIN")}
    out = subprocess.run([sys.executable, "-c", code], env=dict(base, **env), check=True,
                         capture_output=True, text=True).stdout.split()
    return (int(out[0]), int(out[1]), int(out[2])), float(out[3])


def main():
    print("the limits live in siteconfig:")
    want = (siteconfig.CL_PER_MINUTE, siteconfig.CL_PER_HOUR, siteconfig.CL_PER_DAY)
    check("siteconfig limits are positive whole numbers",
          all(isinstance(v, int) and v > 0 for v in want), repr(want))
    check("siteconfig limits nest: per minute <= per hour <= per day",
          want[0] <= want[1] <= want[2], repr(want))
    check("siteconfig margin is a fraction in (0, 1]",
          isinstance(siteconfig.CL_RATE_MARGIN, (int, float)) and 0 < siteconfig.CL_RATE_MARGIN <= 1,
          repr(siteconfig.CL_RATE_MARGIN))
    check("cl_rate's defaults are siteconfig's limits",
          (cl_rate.DEFAULTS["minute"], cl_rate.DEFAULTS["hour"], cl_rate.DEFAULTS["day"]) == want,
          repr(cl_rate.DEFAULTS))
    p = cl_rate.Pacer()
    check("a pacer with no env override runs at siteconfig's limits",
          (p.limits["minute"], p.limits["hour"], p.limits["day"]) == want, repr(p.limits))
    check("the margin is siteconfig's", cl_rate.MARGIN == siteconfig.CL_RATE_MARGIN,
          "%r vs %r" % (cl_rate.MARGIN, siteconfig.CL_RATE_MARGIN))
    check("the per-process hourly budget is the limit times the margin",
          p.run_budget() == max(1, int(siteconfig.CL_PER_HOUR * siteconfig.CL_RATE_MARGIN)),
          repr(p.run_budget()))

    print("an env var overrides one run:")
    limits, margin = fresh({})
    check("a clean interpreter reads siteconfig", limits == want and margin == siteconfig.CL_RATE_MARGIN,
          "%r %r" % (limits, margin))
    limits, margin = fresh({"CL_PER_MINUTE": "9", "CL_PER_HOUR": "90", "CL_PER_DAY": "900",
                            "CL_RATE_MARGIN": "0.5"})
    check("CL_PER_* and CL_RATE_MARGIN in the environment win for that run",
          limits == (9, 90, 900) and margin == 0.5, "%r %r" % (limits, margin))
    limits, _ = fresh({"CL_PER_DAY": "lots"})
    check("an unparseable override falls back to siteconfig, not to a crash",
          limits == want, repr(limits))
    _, margin = fresh({"CL_RATE_MARGIN": "7"})
    check("an out-of-range margin is clamped to 1.0", margin == 1.0, repr(margin))

    print("no workflow passes the limits from repository Variables:")
    files = sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml")))
    check("workflows were actually found", len(files) >= 10, str(len(files)))
    offenders = []
    for path in files:
        for n, ln in enumerate(open(path, encoding="utf-8"), 1):
            if re.search(r"\bvars\.CL_(PER_|RATE_)", ln):
                offenders.append("%s:%d" % (os.path.basename(path), n))
    check("no workflow reads vars.CL_PER_* or vars.CL_RATE_MARGIN (they live in siteconfig.py)",
          not offenders, ", ".join(offenders))

    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED (%d checks)" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
