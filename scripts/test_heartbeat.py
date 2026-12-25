#!/usr/bin/env python3
"""Hermetic unit test for the funnel dead-man's-switch (scripts/heartbeat.py), no network.

heartbeat.check() is the only alert path that fires when the funnel STOPS running (every other
alert needs a workflow to run and fail). So its exit codes are load-bearing: 3 = funnel stalled
(status.json stale/missing -> open issue), 4 = content stale (no new cards -> open issue), 0 =
healthy (close issues + ping the external monitor). A regression that made a stall parse as
healthy would silently swallow the one signal we have. This drives every branch against synthetic
status.json/opinions.json files in a temp dir, with a pinned "now", so it needs no clock or disk
state of its own.

skill_manifest_check() is covered the same way (5 = stale, 0 = fresh/absent/off, 6 = skipped while
dormant). Its branches are easy to get backwards in the direction that hurts: an ABSENT manifest
must read as 0, because a deployment that never adopted the skill-authority watch must not get a
permanent issue about a file it does not want -- while a manifest that is present but UNDATABLE must
read as 5, because a freshness net that cannot read its own timestamp must never report fresh. So
must one that is freshly dated but EMPTY (zero skills or an empty by_authority): that is what the
generator wrote when run with no skill tree mounted, and passing it would auto-close the issue on a
dead watch.

Run directly: `python scripts/test_heartbeat.py`.
"""
import contextlib
import datetime
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import heartbeat  # noqa: E402
import siteconfig  # noqa: E402

# Hermetic against the committed dormant switch: the stall branches below are the LIVE behaviour,
# so they run as if the site were running whatever scripts/siteconfig.py's DORMANT says today. The
# dormant branch is driven explicitly at the end, and in scripts/test_dormant.py.
siteconfig.DORMANT = ""

FAILS = []
CHECKS = [0]
NOW = datetime.datetime(2026, 7, 11, 12, 0, 0, tzinfo=datetime.timezone.utc)


def check(name, cond, detail=""):
    CHECKS[0] += 1
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


def run(status, cards, scan_hours=48.0, content_days=30.0):
    """Point heartbeat's module paths at synthetic files with a pinned clock, restoring after.

    status: dict written as public/status.json, or None to omit the file entirely.
    cards:  list written as opinions.json.
    Returns the exit code from check().
    """
    saved = (heartbeat.STATUS_PATH, heartbeat.JSON_PATH, heartbeat.ALERT_PATH,
             heartbeat._now, heartbeat.SCAN_HOURS, heartbeat.CONTENT_DAYS)
    with tempfile.TemporaryDirectory() as d:
        sp = os.path.join(d, "status.json")
        jp = os.path.join(d, "opinions.json")
        if status is not None:
            with open(sp, "w") as f:
                json.dump(status, f)
        with open(jp, "w") as f:
            json.dump(cards, f)
        heartbeat.STATUS_PATH = sp
        heartbeat.JSON_PATH = jp
        heartbeat.ALERT_PATH = os.path.join(d, "alert.md")
        heartbeat._now = lambda: NOW
        heartbeat.SCAN_HOURS = scan_hours
        heartbeat.CONTENT_DAYS = content_days
        try:
            return heartbeat.check()
        finally:
            (heartbeat.STATUS_PATH, heartbeat.JSON_PATH, heartbeat.ALERT_PATH,
             heartbeat._now, heartbeat.SCAN_HOURS, heartbeat.CONTENT_DAYS) = saved


def stamp(days_ago, with_time=True):
    t = NOW - datetime.timedelta(days=days_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if with_time else t.strftime("%Y-%m-%d")


def run_manifest(manifest, days=90.0, write=True, alert=None):
    """Point heartbeat's manifest path at a synthetic file with a pinned clock, restoring after.

    manifest: the object written as skill-authorities.json; pass write=False to omit the file.
    alert: a list to append the written alert text to ("" if none was written).
    Returns the exit code from skill_manifest_check()."""
    saved = (heartbeat.SA_PATH, heartbeat.SA_ALERT_PATH, heartbeat._now, heartbeat.SA_DAYS)
    with tempfile.TemporaryDirectory() as d:
        mp = os.path.join(d, "skill-authorities.json")
        if write:
            with open(mp, "w") as f:
                if isinstance(manifest, str):
                    f.write(manifest)      # deliberately-corrupt payload
                else:
                    json.dump(manifest, f)
        heartbeat.SA_PATH = mp
        heartbeat.SA_ALERT_PATH = os.path.join(d, "sm.md")
        heartbeat._now = lambda: NOW
        heartbeat.SA_DAYS = days
        try:
            return heartbeat.skill_manifest_check()
        finally:
            if alert is not None:
                ap = heartbeat.SA_ALERT_PATH
                alert.append(open(ap, encoding="utf-8").read() if os.path.exists(ap) else "")
            (heartbeat.SA_PATH, heartbeat.SA_ALERT_PATH,
             heartbeat._now, heartbeat.SA_DAYS) = saved


def run_keepalive(content, hours=96.0, write=True, alert=None):
    """Point heartbeat's keepalive path at a synthetic marker with a pinned clock, restoring after.
    content: the text written as .github/keepalive.txt; write=False omits the file."""
    saved = (heartbeat.KEEPALIVE_PATH, heartbeat.KEEPALIVE_ALERT_PATH, heartbeat._now,
             heartbeat.KEEPALIVE_HOURS)
    with tempfile.TemporaryDirectory() as d:
        kp = os.path.join(d, "keepalive.txt")
        if write:
            with open(kp, "w") as f:
                f.write(content)
        heartbeat.KEEPALIVE_PATH = kp
        heartbeat.KEEPALIVE_ALERT_PATH = os.path.join(d, "alert.md")
        heartbeat._now = lambda: NOW
        heartbeat.KEEPALIVE_HOURS = hours
        try:
            return heartbeat.keepalive_check()
        finally:
            if alert is not None:
                ap = heartbeat.KEEPALIVE_ALERT_PATH
                alert.append(open(ap, encoding="utf-8").read() if os.path.exists(ap) else "")
            (heartbeat.KEEPALIVE_PATH, heartbeat.KEEPALIVE_ALERT_PATH, heartbeat._now,
             heartbeat.KEEPALIVE_HOURS) = saved


def main():
    print("heartbeat exit codes:")

    # Healthy: fresh scan and a recent card -> exit 0.
    code = run({"scanned_at": stamp(0.1)}, [{"first_seen": stamp(2, with_time=False)}])
    check("healthy funnel + fresh content -> 0", code == 0)

    # Funnel stalled: scanned_at older than the 48h threshold -> exit 3.
    code = run({"scanned_at": stamp(3)}, [{"first_seen": stamp(1, with_time=False)}])
    check("stale scanned_at -> 3", code == 3, "got %r" % code)

    # Missing status.json entirely (scan-status step never ran) -> treated as funnel-stale, exit 3.
    code = run(None, [{"first_seen": stamp(1, with_time=False)}])
    check("missing status.json -> 3", code == 3, "got %r" % code)

    # status.json present but scanned_at unparseable -> funnel-stale, exit 3.
    code = run({"scanned_at": "not-a-date"}, [{"first_seen": stamp(1, with_time=False)}])
    check("unparseable scanned_at -> 3", code == 3, "got %r" % code)

    # Funnel running but newest card older than the 30d content threshold -> exit 4.
    code = run({"scanned_at": stamp(0.1)}, [{"first_seen": stamp(45, with_time=False)}])
    check("fresh scan but stale content -> 4", code == 4, "got %r" % code)

    # Funnel-stall (3) must win over content-stall (4) when both are true: the scan check runs first.
    code = run({"scanned_at": stamp(5)}, [{"first_seen": stamp(45, with_time=False)}])
    check("both stale -> 3 (funnel signal wins)", code == 3, "got %r" % code)

    # An empty opinions.json with a fresh scan is healthy (no cards yet != stalled) -> exit 0.
    code = run({"scanned_at": stamp(0.1)}, [])
    check("fresh scan + empty opinions.json -> 0", code == 0, "got %r" % code)

    # opinions.json that isn't a list of cards (corrupt / reshaped) must NOT pass silently: the
    # freshness net reads this file, so a malformed payload is content-stale, not OK -> exit 4.
    code = run({"scanned_at": stamp(0.1)}, {"reshaped": "not a list"})
    check("fresh scan + non-list opinions.json -> 4", code == 4, "got %r" % code)

    # Entries present but NONE carries a parseable date (e.g. the date format drifted) -> exit 4,
    # not a silent OK (the bug: a None `newest` skipped the check and returned 0).
    code = run({"scanned_at": stamp(0.1)}, [{"first_seen": "07/18/2026"}, {"date": "n/a"}])
    check("entries with no parseable date -> 4", code == 4, "got %r" % code)

    # A bare-date scanned_at (no time component) must still parse -- this is the slice-width bug
    # the first cut had: keying the slice to "T in ts" left the date form unreachable.
    code = run({"scanned_at": stamp(0.1, with_time=False)}, [{"first_seen": stamp(2, with_time=False)}])
    check("bare-date scanned_at parses -> 0", code == 0, "got %r" % code)

    # The threshold is honored from env-equivalent overrides (params here): tighten content to 1d.
    code = run({"scanned_at": stamp(0.1)}, [{"first_seen": stamp(2, with_time=False)}], content_days=1.0)
    check("content threshold override tightens to 4", code == 4, "got %r" % code)

    # --- the skill-authority manifest's age (a separate signal, separate exit code) ---
    def gen(days_ago):
        return (NOW - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def populated(days_ago, **over):
        """The shape skill_authorities.py writes from a real tree: skills, and an index over them."""
        m = {"generated_at": gen(days_ago), "skills_root": "/mnt/skills/user", "skill_count": 2,
             "skills": {"qpwb-core": {}, "qpwb-premises": {}},
             "by_authority": {"O.C.G.A. § 51-3-1": ["qpwb-premises"],
                              "Robinson v. Kroger Co.": ["qpwb-core", "qpwb-premises"]}}
        m.update(over)
        return m

    code = run_manifest(populated(10))
    check("manifest generated 10d ago (threshold 90) -> 0", code == 0, "got %r" % code)

    code = run_manifest(populated(120))
    check("manifest generated 120d ago (threshold 90) -> 5", code == 5, "got %r" % code)

    # Exactly at the threshold is fresh; one day past it is not. Pins the boundary so a later
    # rewrite can't quietly flip the comparison and move the alert by a day in either direction.
    check("manifest exactly at the threshold -> 0", run_manifest(populated(90)) == 0)
    check("manifest one day past the threshold -> 5", run_manifest(populated(91)) == 5)

    # Freshly dated but EMPTY -> 5. This is the shape the generator wrote, exit 0, when run with
    # its default root absent: a fresh generated_at over zero skills. By age alone it passed, and
    # the 0 auto-closed the issue while alert-out's watch list went to nothing.
    empty = populated(0, skill_count=0, skills={}, by_authority={},
                      curated={"qpwb-bankruptcy": {"code_context": "11 U.S.C."}})
    out = []
    code = run_manifest(empty, alert=out)
    check("manifest fresh but zero skills, empty index -> 5", code == 5, "got %r" % code)
    check("empty-manifest alert says how to regenerate from a real tree",
          "empty" in out[0] and "--skills" in out[0] and "QPWB_SKILLS" in out[0]
          and "scripts/skill_authorities.py" in out[0], out[0])
    # Either half alone is enough: the watch reads by_authority, and a zero count means the
    # generator saw no tree whatever the index claims.
    check("manifest with skills but an empty by_authority -> 5",
          run_manifest(populated(0, by_authority={})) == 5)
    check("manifest with by_authority missing -> 5",
          run_manifest({k: v for k, v in populated(0).items() if k != "by_authority"}) == 5)
    check("manifest with skill_count 0 but an index -> 5",
          run_manifest(populated(0, skill_count=0)) == 5)
    # Empty AND stale still alerts, and with the empty diagnosis: regenerating on schedule does
    # not help if it is regenerated from the same missing tree.
    out = []
    code = run_manifest(populated(200, skill_count=0, by_authority={}), alert=out)
    check("empty and stale manifest -> 5 with the empty diagnosis",
          code == 5 and "empty" in out[0], "got %r / %r" % (code, out[0][:80]))

    # Absent -> 0. update.py treats a missing manifest as "the watch is not in use"; this must
    # agree, or a deployment that never adopted it gets a permanent issue about a file it does
    # not want.
    code = run_manifest(None, write=False)
    check("manifest absent (watch not in use) -> 0", code == 0, "got %r" % code)

    # Present but undatable -> 5, never a silent 0: same reasoning as the malformed-opinions.json
    # branch. A net that cannot read its own timestamp must not report fresh.
    check("manifest present, no generated_at -> 5", run_manifest({"skills": []}) == 5)
    check("manifest present, unparseable date -> 5", run_manifest({"generated_at": "last June"}) == 5)
    check("manifest present, corrupt JSON -> 5", run_manifest("{not json") == 5)
    check("manifest present, JSON but not an object -> 5", run_manifest([1, 2, 3]) == 5)

    # The kill switch is deliberate, and must beat every alerting branch above -- including a
    # corrupt file -- or "retire this check" would not actually retire it.
    check("threshold 0 disables the check (stale manifest)",
          run_manifest({"generated_at": gen(9999)}, days=0.0) == 0)
    check("threshold 0 disables the check (corrupt manifest)",
          run_manifest("{not json", days=0.0) == 0)
    check("threshold 0 disables the check (empty manifest)",
          run_manifest(empty, days=0.0) == 0)

    print("dormant mode:")
    # Dormant: a stale scan is the expected state, so no stall verdict at all (6), and it must win
    # over every stall branch -- a missing status.json included -- or the stall issue keeps filling.
    siteconfig.DORMANT = "2026-10-01"
    try:
        check("dormant + stale scan -> 6, not a stall",
              run({"scanned_at": stamp(70)}, [{"first_seen": stamp(70, with_time=False)}]) == 6)
        check("dormant + missing status.json -> 6",
              run(None, [{"first_seen": stamp(1, with_time=False)}]) == 6)
        check("dormant + healthy funnel -> 6, never 0 (0 posts 'Recovered')",
              run({"scanned_at": stamp(0.1)}, [{"first_seen": stamp(2, with_time=False)}]) == 6)
        # The skill manifest is read only by the funnel, which is paused, so its age check is
        # skipped with the same 6: no stale-manifest comment every day about a file nothing reads.
        # It must beat every alerting branch, and it must never be 0, which would post
        # "Recovered" and close the issue on a manifest nobody regenerated.
        stale = {"generated_at": gen(400), "skill_count": 3, "by_authority": {"x": ["s"]}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_manifest(stale)
        check("dormant + stale manifest -> 6, not a stale-manifest alert", code == 6, "got %r" % code)
        check("the dormant skip says it is skipped, why, and the manifest's age",
              "skipped while dormant since 2026-10-01" in out.getvalue()
              and "funnel is paused" in out.getvalue() and "400 days ago" in out.getvalue(),
              out.getvalue()[:200])
        check("dormant + fresh manifest -> 6, never 0 (0 posts 'Recovered')",
              run_manifest(populated(10)) == 6)
        check("dormant + empty manifest -> 6", run_manifest(empty) == 6)
        check("dormant + corrupt manifest -> 6", run_manifest("{not json") == 6)
        check("dormant + absent manifest -> 6", run_manifest(None, write=False) == 6)
        # Retiring the check is not about the credit, so the kill switch still wins.
        check("threshold 0 still disables the check while dormant (0, not 6)",
              run_manifest(stale, days=0.0) == 0)
        alert = []
        check("dormant: a stale keepalive still alerts (7)",
              run_keepalive(stamp(5), alert=alert) == 7)
        check("the dormant keepalive alert says it is the only activity left",
              "only activity left" in alert[0], alert[0][:120])
    finally:
        siteconfig.DORMANT = ""
    # And it is fully back the moment the switch is cleared: the same stale manifest alerts again.
    check("running again: the same stale manifest -> 5", run_manifest(stale) == 5)

    print("keepalive marker:")
    check("fresh keepalive -> 0", run_keepalive(stamp(1)) == 0)
    check("keepalive inside the margin (95h) -> 0", run_keepalive(stamp(95 / 24.0)) == 0)
    alert = []
    check("keepalive past the threshold (97h) -> 7", run_keepalive(stamp(97 / 24.0), alert=alert) == 7)
    check("the stale-keepalive alert names the threshold and the 60-day rule",
          "96" in alert[0] and "60" in alert[0], alert[0][:120])
    check("missing keepalive -> 7 (a net that cannot read its stamp must not report fresh)",
          run_keepalive("", write=False) == 7)
    check("unparseable keepalive -> 7", run_keepalive("yesterday-ish") == 7)
    check("the real marker's format parses (date -u +%Y-%m-%dT%H:%M:%SZ)",
          run_keepalive(NOW.strftime("%Y-%m-%dT%H:%M:%SZ") + "\n") == 0)

    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED (%d checks)" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
