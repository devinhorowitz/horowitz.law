#!/usr/bin/env python3
"""Dead-man's-switch for an unattended deployment (scripts/heartbeat.py).

Every alert in this repo is a GitHub issue opened by a workflow's failure step -- which only
fires if that workflow actually RUNS. The failure modes with no signal are the ones where runs
stop happening or silently no-op: a CourtListener feed-shape change (zero discovery, green check),
a retired model that stalls the funnel, a stuck upstream status-page outage the preflight skips
on, an expired key, or the 60-day scheduled-workflow auto-disable. This job is the out-of-band
check for those: it reads the committed freshness markers and exits nonzero when the funnel looks
stalled, so heartbeat.yml opens an issue. (It cannot catch a total 60-day auto-disable, which
takes this cron down too -- an external monitor via HEARTBEAT_PING_URL is the belt for that; see
heartbeat.yml.)

Two independent signals, thresholds overridable by env:
  * FUNNEL not running  -- public/status.json `scanned_at` older than HEARTBEAT_SCAN_HOURS (default
    48h; the funnel runs every 4h, so 48h is 12 missed slots). This is the strong signal: the funnel
    is failing every run, disabled, or its key/model broke. Exit 3.
  * CONTENT stale        -- the funnel is running, but the newest card's `first_seen` in
    opinions.json is older than HEARTBEAT_CONTENT_DAYS (default 30). A softer signal: a real quiet
    stretch is possible, but it is also how feed-shape drift looks (discovery silently returns
    nothing). Exit 4.
Fresh on both -> exit 0. A missing/unparseable status.json is treated as funnel-stale (exit 3). An
opinions.json that can't be read as a list, or has entries but no parseable dates, is treated as
content-stale (exit 4): the freshness net must not silently pass when the data it reads is malformed.

Prints a one-paragraph diagnosis and writes it to scripts/heartbeat_alert.md for the issue body.

A THIRD signal runs SEPARATELY, under --skill-manifest (exit 5 = stale or empty, 0 = fresh or not in
use, 6 = skipped while dormant): the age of skill-authorities.json, the join key alert-out reads to
decide which adverse treatments matter. It is deliberately not folded into check() above. That
manifest is generated from a skill tree at /mnt/skills/user, which no workflow has, so it cannot
regenerate in CI -- it is committed by hand and goes stale on its own. Its being stale says nothing
about whether the funnel is alive, and folding it in would both mislabel the issue ("possible
stall") and suppress the healthy-run ping to the external monitor, making a rotting manifest look
like GitHub's crons had died. Separate signal, separate exit code, separate issue.

DORMANT MODE (siteconfig.DORMANT set; see scripts/dormant.py). The funnel is paused on purpose, so
a stale scan is the expected state, not a stall: check() prints the pause and exits 6 instead of 3
or 4, and heartbeat.yml then posts no stall alert and no stall comment (not even "Recovered", which
would be just as false). The skill-manifest check is skipped the same way, also with exit 6: only the
funnel reads the manifest, and the funnel is paused, so a stale one costs nothing until the site
resumes, and a daily "manifest is stale" comment would be noise about a file nothing is using. It
runs in full again the moment DORMANT is cleared, so regenerate the manifest before resuming.

A FOURTH signal runs under --keepalive (exit 7 = stale, missing or unreadable; 0 = fresh), in both
modes: the age of .github/keepalive.txt, the daily marker commit that keeps GitHub from disabling
every scheduled workflow after 60 days without repository activity. While dormant that commit is the
only activity left, so its death would take every cron down with it, this one included; the check
fires long before day 60 (siteconfig.KEEPALIVE_MAX_AGE_HOURS).
"""
import datetime
import json
import os

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATUS_PATH = os.path.join(REPO, "public", "status.json")
JSON_PATH = os.path.join(REPO, "opinions.json")
ALERT_PATH = os.path.join(REPO, "scripts", "heartbeat_alert.md")

SA_PATH = os.path.join(REPO, "skill-authorities.json")
SA_ALERT_PATH = os.path.join(REPO, "scripts", "skill_manifest_alert.md")

SCAN_HOURS = float(os.environ.get("HEARTBEAT_SCAN_HOURS", "48"))
CONTENT_DAYS = float(os.environ.get("HEARTBEAT_CONTENT_DAYS", "30"))

# Config lives in siteconfig, not in a GitHub Variable; the env var is a one-run override.
import siteconfig   # noqa: E402  (after the constants it feeds, kept beside them on purpose)
import dormant      # noqa: E402  (the DORMANT switch, read at call time)
SA_DAYS = float(os.environ.get("HEARTBEAT_SKILL_MANIFEST_DAYS",
                               siteconfig.SKILL_MANIFEST_MAX_AGE_DAYS))

KEEPALIVE_PATH = os.path.join(REPO, ".github", "keepalive.txt")
KEEPALIVE_ALERT_PATH = os.path.join(REPO, "scripts", "keepalive_alert.md")
KEEPALIVE_HOURS = float(siteconfig.KEEPALIVE_MAX_AGE_HOURS)

# Exit codes beyond the stall pair (3, 4) and the skill manifest (5).
DORMANT_CODE = 6     # paused on purpose: no stall or manifest verdict, no alert, no "Recovered"
KEEPALIVE_CODE = 7   # the keepalive marker is stale, missing or unreadable


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _parse(ts):
    """Parse an ISO stamp (YYYY-MM-DDTHH:MM:SSZ or a bare YYYY-MM-DD date) to aware UTC, or None.

    Tolerant of a trailing 'Z' and of sub-second/offset tails: we normalize by dropping a trailing
    'Z' and try the datetime form on the first 19 chars, then fall back to the bare-date form on the
    first 10. Keying the slice width to the format (not to whether the string contains a 'T') is what
    lets a bare 'YYYY-MM-DD' value -- which is what first_seen actually is -- parse at all.
    """
    if not ts or not isinstance(ts, str):
        return None
    s = ts.rstrip("Z") if ts.endswith("Z") else ts
    for fmt, width in (("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.datetime.strptime(s[:width], fmt).replace(
                tzinfo=datetime.timezone.utc)
        except ValueError:
            continue
    return None


def _write_alert(body, path=None):
    try:
        with open(path or ALERT_PATH, "w", encoding="utf-8") as f:
            f.write(body + "\n")
    except OSError:
        pass


def check():
    paused = dormant.since()
    if paused:
        print("Heartbeat: dormant since %s (scripts/siteconfig.py DORMANT). The funnel is paused on "
              "purpose, so a stale scan is expected and the stall check is off: no stall alert, no "
              "stall comment. The keepalive check (--keepalive) still runs." % paused)
        return DORMANT_CODE
    now = _now()
    # --- funnel liveness: when did a scan last complete? ---
    scanned = None
    if os.path.exists(STATUS_PATH):
        try:
            scanned = _parse(json.load(open(STATUS_PATH, encoding="utf-8")).get("scanned_at"))
        except (OSError, ValueError, TypeError):
            scanned = None
    if scanned is None:
        body = ("Heartbeat: `public/status.json` is missing or has no readable `scanned_at`, so the "
                "funnel's last-run time can't be confirmed. The scan-status step may be failing, or "
                "the funnel is not running. Check the **Georgia Appellate Watch update** workflow.")
        print(body)
        _write_alert(body)
        return 3
    scan_age_h = (now - scanned).total_seconds() / 3600.0
    if scan_age_h > SCAN_HOURS:
        body = ("Heartbeat: the funnel has not completed a scan in **%.0f hours** (last `scanned_at` "
                "%s; threshold %.0fh). It runs every 4 hours, so this means runs are failing, the "
                "workflow was auto-disabled after 60 idle days, or a key/model broke. Check the "
                "**Georgia Appellate Watch update** workflow and its recent runs." % (scan_age_h, scanned.date(), SCAN_HOURS))
        print(body)
        _write_alert(body)
        return 3

    # --- content freshness: funnel is running, but is it still finding new cards? ---
    # A read/parse error, a non-list payload, or entries present with ZERO parseable date stamps is
    # itself an alert: the file this freshness check relies on is broken or its date format drifted --
    # exactly the silent-drift state this net exists to catch. Do NOT fall through to "OK" (the old
    # bug: a None `newest` skipped the check and returned 0, disabling the net precisely when the data
    # was malformed). Only a genuinely EMPTY list is benign (a fresh deploy with no cards yet).
    try:
        loaded = json.load(open(JSON_PATH, encoding="utf-8"))
        entries = loaded if isinstance(loaded, list) else None
    except (OSError, ValueError, TypeError):
        entries = None
    if entries is None:
        body = ("Heartbeat: the funnel is running (last scan %.0fh ago) but `opinions.json` could not "
                "be read as a list of cards, so content freshness can't be confirmed -- the file may "
                "be corrupt, truncated, or reshaped. Check the funnel's most recent commit." % scan_age_h)
        print(body)
        _write_alert(body)
        return 4
    stamps = [s for s in (_parse(e.get("first_seen") or e.get("date")) for e in entries) if s]
    if entries and not stamps:
        body = ("Heartbeat: the funnel is running (last scan %.0fh ago) and `opinions.json` has %d "
                "entries, but NONE carries a parseable date, so content freshness can't be confirmed "
                "-- the `first_seen`/`date` format may have drifted. Spot-check the file."
                % (scan_age_h, len(entries)))
        print(body)
        _write_alert(body)
        return 4
    newest = max(stamps) if stamps else None
    if newest is not None:
        content_age_d = (now - newest).total_seconds() / 86400.0
        if content_age_d > CONTENT_DAYS:
            body = ("Heartbeat: the funnel is running (last scan %.0fh ago) but **no new card in %.0f "
                    "days** (newest `first_seen` %s; threshold %.0fd). A quiet appellate stretch is "
                    "possible, but this is also how a CourtListener feed-shape change looks -- silent "
                    "zero discovery. Spot-check that new opinions are actually being found."
                    % (scan_age_h, content_age_d, newest.date(), CONTENT_DAYS))
            print(body)
            _write_alert(body)
            return 4

    print("Heartbeat OK: last scan %.0fh ago; newest card %s."
          % (scan_age_h, newest.date() if newest else "n/a"))
    return 0


def skill_manifest_check():
    """Age of skill-authorities.json. 5 = stale (or present but undatable or empty), 0 = fresh,
    not in use, or the check is switched off.

    Absent is NOT an alert: update.py treats a missing manifest as "the skill-authority watch is
    not in use," and this must agree with it, or a deployment that never adopted the watch gets a
    permanent issue about a file it does not want.

    Present but carrying no readable generated_at IS an alert, on the same reasoning as the
    malformed-opinions.json branch above: a freshness net that cannot read its own timestamp must
    not report fresh.

    Present and dated but EMPTY (skill_count 0, or nothing in by_authority) IS an alert too. That
    is a manifest generated where no skill tree was mounted: its generated_at is fresh, so the age
    test alone would pass it -- and auto-close the issue -- while alert-out watches nothing.

    While DORMANT is set the check is skipped with DORMANT_CODE (6), which heartbeat.yml answers with
    nothing at all: not the stale-manifest comment, and not the "Recovered" a 0 would post, since
    the manifest has not been regenerated. Only the funnel reads it, and the funnel is paused. The
    kill switch (threshold 0) still wins, because retiring the check is not about the credit."""
    if not SA_DAYS:
        print("Skill manifest: age check disabled (siteconfig.SKILL_MANIFEST_MAX_AGE_DAYS = 0).")
        return 0
    paused = dormant.since()
    if paused:
        print("Skill manifest: age check skipped while dormant since %s (scripts/siteconfig.py "
              "DORMANT)%s. Only the funnel reads skill-authorities.json (alert-out's join key), and "
              "the funnel is paused, so the manifest's age costs nothing until the site resumes: no "
              "alert and no comment. The check runs in full again once DORMANT is cleared; "
              "regenerate the manifest before then." % (paused, _manifest_age_note()))
        return DORMANT_CODE
    if not os.path.exists(SA_PATH):
        print("Skill manifest: skill-authorities.json is absent; the skill-authority watch is not "
              "in use. Nothing to check.")
        return 0
    try:
        man = json.load(open(SA_PATH, encoding="utf-8"))
        gen = _parse(man.get("generated_at")) if isinstance(man, dict) else None
    except (OSError, ValueError, TypeError):
        man, gen = None, None
    if gen is None:
        body = ("Skill manifest: `skill-authorities.json` is present but has no readable "
                "`generated_at`, so its age can't be confirmed -- it may be corrupt, truncated, or "
                "written by an older generator. Regenerate it with `python "
                "scripts/skill_authorities.py` on a machine with the skill tree mounted, and commit "
                "the result.")
        print(body)
        _write_alert(body, SA_ALERT_PATH)
        return 5
    count, auths = man.get("skill_count"), man.get("by_authority")
    if not count or not auths:
        body = ("Skill manifest: `skill-authorities.json` is dated %s but empty (`skill_count` %s, "
                "%d entries in `by_authority`, from `%s`), so alert-out's watch list is empty and "
                "no adverse treatment of a skill-relied authority can fire. Nothing errors: "
                "`skill_alert.py` reads an empty index as a quiet watch. It was most likely "
                "generated where the skill tree was not mounted.\n\nRegenerate it from a real "
                "skill tree: run `python scripts/skill_authorities.py --skills <root of the "
                "qpwb-* skills>` (or set `QPWB_SKILLS`) on a machine where that tree is mounted, "
                "confirm it reports a nonzero skill count, and commit the result. Curated edits "
                "are preserved across regeneration."
                % (gen.date(), count, len(auths) if isinstance(auths, dict) else 0,
                   man.get("skills_root") or "(unrecorded)"))
        print(body)
        _write_alert(body, SA_ALERT_PATH)
        return 5
    age_d = (_now() - gen).total_seconds() / 86400.0
    if age_d <= SA_DAYS:
        print("Skill manifest OK: generated %s (%.0f days ago; threshold %.0fd)."
              % (gen.date(), age_d, SA_DAYS))
        return 0
    root = (man or {}).get("skills_root") or "(unrecorded)"
    n = len((man or {}).get("skills") or [])
    body = ("Skill manifest: `skill-authorities.json` was generated **%.0f days ago** (%s; threshold "
            "%.0fd) from `%s`, covering %d skills. It is the join key alert-out uses to decide which "
            "adverse treatments matter, and it cannot regenerate in CI -- no workflow has that skill "
            "tree -- so it only moves when someone regenerates and commits it. Until then every "
            "authority added to or dropped from a skill since that date is invisible to the watch, "
            "and nothing errors: `skill_alert.py` fails open, so a stale manifest looks exactly like "
            "a working one.\n\nRun `python scripts/skill_authorities.py` where the skill tree is "
            "mounted and commit the result. Curated edits are preserved across regeneration. If the "
            "skill tree is no longer maintained, set `SKILL_MANIFEST_MAX_AGE_DAYS = 0` in "
            "`scripts/siteconfig.py` to retire this check deliberately rather than ignoring it."
            % (age_d, gen.date(), SA_DAYS, root, n))
    print(body)
    _write_alert(body, SA_ALERT_PATH)
    return 5


def _manifest_age_note():
    """"; the manifest was generated YYYY-MM-DD (N days ago)" for the dormant skip line, or "" when
    the manifest is absent or its date unreadable. Informational only: it never changes a verdict."""
    try:
        man = json.load(open(SA_PATH, encoding="utf-8"))
        gen = _parse(man.get("generated_at")) if isinstance(man, dict) else None
    except (OSError, ValueError, TypeError):
        gen = None
    if gen is None:
        return ""
    return "; the manifest was generated %s (%.0f days ago)" % (
        gen.date(), (_now() - gen).total_seconds() / 86400.0)


def keepalive_check():
    """Age of .github/keepalive.txt. 7 = stale, missing or undatable; 0 = fresh.

    Missing or unreadable is an alert, on the same reasoning as the malformed-file branches above: a
    freshness net that cannot read its own timestamp must not report fresh. The marker is written by
    the ungated keepalive job in maintain.yml, daily; GitHub starts scheduled runs late and sometimes
    drops one, which is what the margin in siteconfig.KEEPALIVE_MAX_AGE_HOURS absorbs."""
    stamp = None
    try:
        with open(KEEPALIVE_PATH, encoding="utf-8") as f:
            stamp = _parse(f.read().strip())
    except OSError:
        stamp = None
    why = ("It is the daily commit that keeps GitHub from disabling every scheduled workflow after 60 "
           "days without repository activity%s, so if it has stopped, every cron here (this heartbeat "
           "included) goes quiet on day 60 with no alert at all. Check the keepalive job of the "
           "**opinions-maintenance** workflow (maintain.yml) and its recent runs, and dispatch that "
           "workflow by hand to write a fresh marker."
           % ("; while the site is dormant it is the only activity left" if dormant.since() else ""))
    if stamp is None:
        body = ("Keepalive: `.github/keepalive.txt` is missing or has no readable timestamp, so the "
                "keepalive's last run can't be confirmed. " + why)
        print(body)
        _write_alert(body, KEEPALIVE_ALERT_PATH)
        return KEEPALIVE_CODE
    age_h = (_now() - stamp).total_seconds() / 3600.0
    if age_h <= KEEPALIVE_HOURS:
        print("Keepalive OK: marker written %s (%.0fh ago; threshold %.0fh)."
              % (stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), age_h, KEEPALIVE_HOURS))
        return 0
    body = ("Keepalive: `.github/keepalive.txt` was last written **%.0f hours ago** (%s; threshold "
            "%.0fh, siteconfig.KEEPALIVE_MAX_AGE_HOURS). %s"
            % (age_h, stamp.strftime("%Y-%m-%dT%H:%M:%SZ"), KEEPALIVE_HOURS, why))
    print(body)
    _write_alert(body, KEEPALIVE_ALERT_PATH)
    return KEEPALIVE_CODE


if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if "--skill-manifest" in args:
        sys.exit(skill_manifest_check())
    if "--keepalive" in args:
        sys.exit(keepalive_check())
    sys.exit(check())
