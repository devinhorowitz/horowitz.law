#!/usr/bin/env python3
"""Golden-set regression guard for the Georgia Appellate Watch funnel.

A small curated set of opinions with known expected verdicts, used to catch a prompt or
model change that quietly starts dropping cases the funnel used to keep (or starts keeping
controls it used to drop). It does not chase recall or measure how much the funnel misses;
it only guards against silent regression on a fixed set.

Four modes:
  build      fetch and cache each case's opinion text once (the only CourtListener spend).
             Re-run only when adding cases; entries that already have text are left alone.
  check      re-run the real screen and triage tiers against the cached text and compare to
             each case's expected verdict. Makes no CourtListener calls, so it is cheap to run
             on every prompt change or on spare model budget. Exits nonzero on any regression.
  summarize  re-run the real Opus summarizer on each cached keeper and assert the produced
             practice areas still cover the case's expected areas. Catches a summarizer change
             that drops a material aspect. Makes no CourtListener calls but spends model budget
             (Opus), so run it on a summarizer change rather than daily. Exits nonzero on any
             dropped area.
  recall     run the Tier 1.5 pretriage screen alone on each cached case and report whether it
             would drop a known keeper before the Sonnet triage saw it. Gates enabling pretriage;
             no CourtListener calls. Exits nonzero if any expected keeper is dropped.

It reuses the funnel's own tiers and fetch path (imported from update.py), so it tests the
actual pipeline rather than a copy. It cards nothing and never writes opinions.json.

  python scripts/golden_check.py build       # needs COURTLISTENER_TOKEN
  python scripts/golden_check.py check       # needs ANTHROPIC_API_KEY
  python scripts/golden_check.py summarize   # needs ANTHROPIC_API_KEY
  python scripts/golden_check.py recall      # needs ANTHROPIC_API_KEY (pretriage enabled)
  python scripts/golden_check.py check --memo      # model-watch: remember the verdict (see below)

Exit codes: 0 clean, 1 a regression (or nothing verified), 2 bad usage, 3 a ConfigError (bad key,
no credit, retired model), 4 INCONCLUSIVE: some model call ended in an API or transport error, a
refusal, a max_tokens truncation or unparseable output instead of an answer, or the run crashed. A
4 is a broken run, not a verdict. model-watch.yml reads only 1 as a regression; every other
nonzero code is an infrastructure failure.

THE MEMO (--memo, check and summarize only). Model-watch used to re-run the whole golden set on
the same candidate every day: same models, same prompts, same cases, so the same ~30 Opus calls
bought the same answer, and the same red run, daily. With --memo a verdict is recorded in
model_watch_state.json under a key that fingerprints everything the verdict depends on: the
mode, every request body the mode sends (model id, system prompt, user template, max_tokens and
the effort, built by update.py's own request builders) and the golden set's contents. If that
key already has a verdict, it is reported and returned with ZERO model calls. Change any input --
a new candidate, a prompt edit, a golden-set edit, an effort level -- and the key changes, so the
set runs again exactly once. Only a run whose every model call returned a clean answer, judged
against the labels, is remembered (pass or regression). A ConfigError, a crash, or any attempt that
ended in an API/transport error, refusal, truncation or unparseable output judged nothing: exit 3
or 4, and nothing is stored, so the next run tries again.

The memo is committed to main by the workflow with the default GITHUB_TOKEN. A push made with that
token starts no workflow (GitHub's anti-recursion rule), so the memo commit triggers no CI run.

MAINTENANCE USES THE SAME MEMO, WITH A CANARY. maintain.py ran check() on the production pins every
day for the same answer. It now calls run_memoized with its own file (maintain_state.json) and
canary_days (siteconfig.GOLDEN_CANARY_DAYS), which narrows what may be reused: only a PASS, and
only while it is younger than canary_days. A remembered regression is judged again on the next run,
and a pass is re-earned by a real run once it ages out, because the key cannot see drift behind an
unchanged model id (see canary_due). Model-watch passes no canary and keeps the rule above.
"""
import datetime
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update  # the real tiers (screen, triage) and fetch path (opinion_text_full), so the guard tests production
import safeio  # crash-safe atomic writes (golden_set.json is committed; never truncate-write it)

GOLDEN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden_set.json")
SNIPPET_CHARS = 1500  # screen reads an opening excerpt; mirror its own [:1500] slice
# Remembered model-watch verdicts (see THE MEMO above). Committed to main by model-watch.yml's
# "Record the golden verdicts on main" step, so it persists across the daily runs.
MEMO_STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model_watch_state.json")
MEMO_CAP = 40         # verdicts kept; one per (candidate, prompts, set) combination ever judged
MEMO_MODES = ("check", "summarize")
# Exit code of a run that reached no verdict: an attempt ended in an API or transport error, a
# refusal, a max_tokens truncation or unparseable output (all raised by update.anthropic_json),
# or the run crashed. Not a regression, never remembered; model-watch files it as a broken run.
INCONCLUSIVE = 4

# The outcome of the last check()/summarize_check() in this process, for the memo:
# {"ok": n, "failures": ["name: detail", ...], "uncached": [...], "errors": ["name: detail", ...]}.
LAST = {}


def _load():
    return json.load(open(GOLDEN_PATH, encoding="utf-8"))


def _save(cases):
    # Atomic: build mode commits this file straight to main, so a truncating write
    # killed mid-flight (timeout, runner eviction) would commit a corrupt set.
    safeio.atomic_write_text(GOLDEN_PATH, json.dumps(cases, ensure_ascii=False, indent=2) + "\n")


def build():
    """Fill in cached opinion text for any entry missing it. One-time CourtListener cost,
    bounded by the size of the set; entries that already have text are untouched."""
    cases = _load()
    filled = 0
    for c in cases:
        if c.get("text"):
            continue
        cid = c["cluster_id"]
        try:
            text = update.opinion_text_full({"cluster_id": cid})
        except Exception as e:
            print("  ! fetch failed for %s (%s): %s" % (cid, c.get("name", "")[:40], e))
            continue
        if not text:
            print("  ! no text for %s (%s); leaving empty" % (cid, c.get("name", "")[:40]))
            continue
        c["text"] = text[:update.MAXCHARS]   # store exactly what triage would read
        filled += 1
        print("  + cached %d chars for %s (%s)" % (len(c["text"]), cid, c.get("name", "")[:40]))
    _save(cases)
    print("build: cached %d case(s); %d total in the set" % (filled, len(cases)))


def _kept(c):
    """Run the real screen, pretriage, and triage tiers on a cached case. Returns (kept, detail),
    where kept mirrors the funnel's own pass conditions: passes the excerpt screen, passes the
    full-read pretriage, and is relevant and not low-significance at triage."""
    name = c.get("name", "")
    docket = c.get("docket", "") or ""
    text = c.get("text") or ""
    # A case whose court skips the screen in production must skip it here too, or the gate
    # would judge a funnel we do not run. Entries with no "court" run the screen, as before.
    if (c.get("court") or "") not in update.SCREEN_EXEMPT_COURTS:
        s = update.screen(name, docket, text[:SNIPPET_CHARS])
        if not s.get("pass"):
            return False, "screen dropped: %s" % (s.get("reason") or "not a fit")
    if update.PRETRIAGE_MODEL:
        p = update.pretriage(name, docket, text)
        if not p.get("pass"):
            return False, "pretriage dropped: %s" % (p.get("reason") or "not a fit")
    t = update.triage(name, docket, text)
    if not t.get("relevant"):
        return False, "triage dropped: %s" % (t.get("reason") or "not relevant")
    if (t.get("significance") or "").lower() == "low":
        return False, "triage dropped: low significance"
    return True, "kept"


def check():
    """Re-run screen+triage on each cached case and compare to its expected verdict. No
    CourtListener calls. Exits nonzero if any case regresses, so a run shows red."""
    cases = _load()
    regressions, uncached, ok = [], [], 0
    LAST.clear()   # a crash below must not leave an earlier run's outcome behind for the memo
    for c in cases:
        if not c.get("text"):
            uncached.append(c.get("name", "?"))
            continue
        kept, detail = _kept(c)
        expect = bool(c.get("expect_relevant", True))
        if kept == expect:
            ok += 1
            print("  ok   %-55s %s" % (c.get("name", "")[:55], detail))
        else:
            regressions.append((c.get("name", "?"), expect, kept, detail))
            print("  FAIL %-55s expected %s, got %s (%s)"
                  % (c.get("name", "")[:55], "keep" if expect else "drop",
                     "keep" if kept else "drop", detail))
    print("\ngolden check: %d ok, %d regression(s), %d uncached" % (ok, len(regressions), len(uncached)))
    LAST.update(ok=ok, errors=[], uncached=list(uncached),
                failures=["%s: expected %s, got %s (%s)" % (nm, "keep" if exp else "drop",
                                                           "keep" if got else "drop", det)
                          for nm, exp, got, det in regressions])
    if uncached:
        print("uncached (run `build` first): %s" % ", ".join(uncached))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("### Golden-set check\n\n- %d ok, %d regression(s), %d uncached\n"
                        % (ok, len(regressions), len(uncached)))
                for nm, exp, got, det in regressions:
                    f.write("- FAIL %s: expected %s, got %s (%s)\n"
                            % (nm, "keep" if exp else "drop", "keep" if got else "drop", det))
        except Exception as e:
            print("  . summary write skipped: %s" % e)

    # Fail closed: a run that verified nothing (every case uncached, or ok == 0) must not
    # exit 0 -- exit 0 is the "safe to bump the model" signal in model-watch.yml, and
    # greenlighting a change having screened zero cases is worse than a false red.
    return 1 if (regressions or uncached or ok == 0) else 0


def _produced_areas(v):
    """The practice areas a summarize result covers: the primary holding's areas plus any
    additional holdings' areas, each filtered to the valid taxonomy, exactly as the funnel
    records them. A union, so a card that reorganizes coverage across holdings still counts
    every area it covers."""
    areas = set(a for a in (v.get("areas") or []) if a in update.VALID_AREAS)
    for h in (v.get("additional_holdings") or []):
        if isinstance(h, dict):
            areas |= set(a for a in (h.get("areas") or []) if a in update.VALID_AREAS)
    return areas


def _summarize_attempts(name, docket, text, expect, tries):
    """Run the real Opus summarizer on one cached opinion up to `tries` times, accumulating the
    union of produced areas across attempts. The summarizer runs at temperature 1 (the model
    rejects a lower value), so a single run's area set is noisy; a genuine regression is a
    persistent miss, not a one-roll drop. Returns as soon as the union covers expect. A transient
    error makes that attempt contribute nothing and the loop proceeds; a persistent error leaves
    the union short and is reported. A ConfigError (bad key, no credit, retired model) is neither:
    it says nothing about the model and fails every case alike, so it propagates and main() exits
    3 instead of reporting each case as a dropped area. Returns (covered, union, used, last_addl,
    last_error, errored), errored the number of attempts that ended in an error (an API or transport
    failure, a refusal, a max_tokens truncation, unparseable output) rather than a model answer:
    any such attempt makes the whole run INCONCLUSIVE (summarize_check returns 4), never a verdict."""
    union, last_addl, last_error, used, errored = set(), 0, "", 0, 0
    # 'used' is the attempt count, consumed in the return below, not in the loop body.
    for used in range(1, tries + 1):  # noqa: B007
        try:
            v = update.summarize("", name, docket, "", text, "", cl_status="")
            union |= _produced_areas(v)
            last_addl, last_error = len(v.get("additional_holdings") or []), ""
        except update.ConfigError:
            raise
        except Exception as e:
            last_error = str(e)[:120]
            errored += 1
        if expect <= union:
            break
    return (expect <= union), union, used, last_addl, last_error, errored


def _tries():
    """Attempts per case in summarize mode: OPINIONS_GOLDEN_RETRIES (default 3) retries + 1."""
    return max(1, int(os.environ.get("OPINIONS_GOLDEN_RETRIES", "3")) + 1)


def summarize_check():
    """Re-run the real Opus summarizer on each cached keeper and assert the produced areas
    still cover its expect_areas. Catches a summarizer prompt or model change that drops a
    material aspect, an area the card used to carry. Coverage, not exact match: extra areas
    are fine, a dropped expected area is the regression. Spends model budget (Opus) but makes
    no CourtListener calls. Each case gets up to OPINIONS_GOLDEN_RETRIES retries (default 3, four
    attempts) because the summarizer runs at temperature 1 and varies run to run; only a persistent
    miss, an expected area produced in none of the attempts, is a regression. Exits nonzero on such
    a miss. Entries with no expect_areas,
    and controls (expect_relevant false), are skipped, since a non-keeper is not summarized."""
    cases = _load()
    tries = _tries()
    regressions, uncached, errors, skipped, ok = [], [], [], 0, 0
    LAST.clear()
    for c in cases:
        expect = set(c.get("expect_areas") or [])
        if not bool(c.get("expect_relevant", True)) or not expect:
            skipped += 1
            continue
        if not c.get("text"):
            uncached.append(c.get("name", "?"))
            continue
        name = c.get("name", "")
        docket = c.get("docket", "") or ""
        passed, union, used, addl, err, n_err = _summarize_attempts(name, docket, c["text"], expect, tries)
        tag = "%d tr%s" % (used, "y" if used == 1 else "ies")
        if n_err:
            errors.append("%s: %d of %d attempt(s) errored; last: %s" % (name, n_err, used, err))
            print("  ERR  %-55s %d of %d attempt(s) errored, not a model answer: %s"
                  % (name[:55], n_err, used, err))
        if passed:
            ok += 1
            print("  ok   %-55s areas %s (holdings %d, %s)"
                  % (name[:55], ",".join(sorted(union)) or "(none)", 1 + addl, tag))
        else:
            detail = ("missing %s after %s (produced %s)"
                      % (",".join(sorted(expect - union)), tag, ",".join(sorted(union)) or "(none)"))
            if err:
                detail += "; last error: %s" % err
            regressions.append((name, detail))
            print("  FAIL %-55s %s" % (name[:55], detail))
    print("\ngolden summarize: %d ok, %d regression(s), %d uncached, %d skipped, %d errored"
          % (ok, len(regressions), len(uncached), skipped, len(errors)))
    LAST.update(ok=ok, uncached=list(uncached), errors=list(errors),
                failures=["%s: %s" % (nm, det) for nm, det in regressions])
    if uncached:
        print("uncached (run `build` first): %s" % ", ".join(uncached))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("### Golden-set summarize\n\n- %d ok, %d regression(s), %d uncached, %d skipped\n"
                        % (ok, len(regressions), len(uncached), skipped))
                for nm, det in regressions:
                    f.write("- FAIL %s: %s\n" % (nm, det))
                for e in errors:
                    f.write("- ERROR (inconclusive) %s\n" % e)
        except Exception as e:
            print("  . summary write skipped: %s" % e)
    # An attempt that errored judged nothing about the model, so the run as a whole is not a
    # verdict either way: INCONCLUSIVE (4), which model-watch treats as a broken run and never
    # remembers -- not a regression (1), which it would remember and report as the model's fault.
    if errors:
        print("golden summarize: INCONCLUSIVE -- %d case(s) had an attempt end in an error, not a "
              "model answer; no verdict" % len(errors))
        return INCONCLUSIVE
    # Fail closed: a run that verified nothing (every case uncached, or ok == 0) must not
    # exit 0 -- exit 0 is the "safe to bump the model" signal in model-watch.yml, and
    # greenlighting a change having screened zero cases is worse than a false red.
    return 1 if (regressions or uncached or ok == 0) else 0


def recall():
    """Focused recall test for the Tier 1.5 pretriage screen: run pretriage alone on each cached
    case and report whether it would drop a known keeper before the Sonnet triage ever saw it. A
    pretriage drop of an expect_relevant case is a recall failure. Controls (expect_relevant false)
    may legitimately be dropped -- each control pretriage filters is one pricey Sonnet triage read
    saved, so the control-drop count is reported as the SAVINGS side of the A/B (directional only on
    this curated set; pretriage pays off in production only if it filters >~1/3 of screen-survivors).
    No CourtListener calls. Exits nonzero if any expected keeper is dropped, so this gates enabling
    pretriage in production; a clean run with a high control-drop rate is the signal to enable it."""
    if not update.PRETRIAGE_MODEL:
        print("pretriage is disabled (OPINIONS_PRETRIAGE_MODEL=''); nothing to test")
        return 0
    cases = _load()
    missed, uncached, kept_ok, ctrl_drop, ctrl_pass = [], [], 0, 0, 0
    for c in cases:
        if not c.get("text"):
            uncached.append(c.get("name", "?"))
            continue
        name = c.get("name", "")
        docket = c.get("docket", "") or ""
        p = update.pretriage(name, docket, c["text"])
        passed = bool(p.get("pass"))
        keeper = bool(c.get("expect_relevant", True))
        if keeper and not passed:
            missed.append((name, p.get("reason") or ""))
            print("  MISS %-55s pretriage dropped a keeper: %s" % (name[:55], p.get("reason") or ""))
        elif keeper:
            kept_ok += 1
            print("  ok   %-55s pretriage passed" % (name[:55]))
        elif passed:
            ctrl_pass += 1
            print("  ctrl %-55s pretriage passed (control)" % (name[:55]))
        else:
            ctrl_drop += 1
            print("  ctrl %-55s pretriage dropped (control -- a saved triage read)" % (name[:55]))
    n_keep = kept_ok + len(missed)
    ctrl = ctrl_drop + ctrl_pass
    print("\npretriage recall: %d of %d expected keepers passed, %d missed; %d control(s), %d uncached"
          % (kept_ok, n_keep, len(missed), ctrl, len(uncached)))
    # The savings side of the A/B: how many non-keepers pretriage filters before the pricier Sonnet
    # triage read. On the golden set (curated, keeper-heavy) this is only a directional signal, not a
    # production drop rate -- pretriage pays off only if it filters >~1/3 of real screen-survivors --
    # but a control-drop count near zero means it saves little even in the best case.
    if ctrl:
        print("pretriage filter rate (savings signal): dropped %d of %d controls (%.0f%%) before triage"
              % (ctrl_drop, ctrl, 100.0 * ctrl_drop / ctrl))
    if uncached:
        print("uncached (run `build` first): %s" % ", ".join(uncached))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("### Pretriage recall\n\n- %d of %d expected keepers passed, %d missed\n"
                        % (kept_ok, n_keep, len(missed)))
                if ctrl:
                    f.write("- savings signal: pretriage dropped %d of %d controls (%.0f%%) before the "
                            "Sonnet triage read\n" % (ctrl_drop, ctrl, 100.0 * ctrl_drop / ctrl))
                for nm, why in missed:
                    f.write("- MISS %s: %s\n" % (nm, why))
        except Exception as e:
            print("  . summary write skipped: %s" % e)
    # Fail closed like check()/summarize_check(): if every keeper was uncached (n_keep == 0),
    # the gate verified nothing and must not report success.
    return 1 if (missed or uncached or n_keep == 0) else 0


# ---- The memo --------------------------------------------------------------------------------

def _sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _mode_requests(mode):
    """{role: request body} for every model call `mode` makes, built by update.py's own request
    builders with empty inputs. The bodies carry the model id, system prompt, user template,
    max_tokens and effort, so anything that changes what the model is asked changes the key."""
    if mode == "check":
        reqs = {"screen": update.screen_request("", "", ""), "triage": update.triage_request("", "", "")}
        if update.PRETRIAGE_MODEL:
            reqs["pretriage"] = update.pretriage_request("", "", "")
        return reqs
    if mode == "summarize":
        return {"summarize": update.summarize_request("", "", "", "", "", "", cl_status="")}
    raise ValueError("no memo for mode %r" % mode)


def memo_key(mode):
    """(key, meta) for the verdict `mode` would produce right now. meta names the models and
    efforts in plain words for the report; the key is a hash over everything the verdict depends
    on (the request bodies, the golden set, and the mode's own knobs)."""
    reqs = _mode_requests(mode)
    knobs = {"maxchars": update.MAXCHARS}
    if mode == "check":
        knobs.update(screen_exempt=sorted(update.SCREEN_EXEMPT_COURTS), snippet=SNIPPET_CHARS)
    else:
        knobs.update(tries=_tries())
    payload = {"v": 1, "mode": mode, "requests": reqs, "knobs": knobs, "golden": _sha(_load())}
    meta = {"mode": mode,
            "models": {r: b.get("model", "") for r, b in sorted(reqs.items())},
            "effort": {r: (b.get("output_config") or {}).get("effort", "") for r, b in sorted(reqs.items())}}
    return _sha(payload)[:24], meta


def load_memo(path=None):
    try:
        data = json.load(open(path or MEMO_STATE_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        return {"verdicts": {}}
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), dict):
        return {"verdicts": {}}
    return data


def save_memo(data, path=None, doc=None):
    v = data.get("verdicts") or {}
    if len(v) > MEMO_CAP:   # insertion order is evaluation order; keep the newest
        data["verdicts"] = dict(list(v.items())[-MEMO_CAP:])
    data["_doc"] = doc or ("Golden-set verdicts model-watch has already paid for, keyed by a fingerprint "
                           "of the models, prompts, effort and golden set (scripts/golden_check.py, "
                           "THE MEMO). Written by the model-watch workflow; safe to delete (the next run "
                           "re-evaluates).")
    safeio.atomic_write_text(path or MEMO_STATE_PATH,
                             json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _today():
    """Today's date in UTC: the `evaluated` stamp on a verdict, and the clock canary_due measures
    against. One function, so a test can move the clock."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def canary_due(hit, canary_days, today=None):
    """Why the remembered verdict `hit` must NOT be reused under a canary of `canary_days` days,
    or "" when it may be. Only maintenance passes a canary (maintain.py); model-watch reuses any
    remembered verdict until its key changes.

    Every doubt resolves to a real run. Only a PASS is reused: a remembered regression is judged
    again, so it is never reported as a pass and a fix is seen the next day. A pass is reused only
    while it is younger than canary_days whole days, because the key fingerprints what the check
    SENDS (models, prompts, max_tokens, effort, golden set), not what comes back: a model served
    differently under the same id, or a change in how update.py reads an answer, is the same key.
    A pass with no readable date, or dated after today, is not reused. canary_days <= 0 reuses
    nothing (a real run every time)."""
    if canary_days <= 0:
        return "the canary is 0 days, so every run is a real run"
    if hit.get("verdict") != "pass":
        return "the last real run was a %s, and only a pass is ever reused" % (hit.get("verdict") or "non-verdict")
    try:
        evaluated = datetime.date.fromisoformat(str(hit.get("evaluated") or ""))
    except ValueError:
        return "it has no readable evaluation date (%r)" % hit.get("evaluated")
    age = ((today or _today()) - evaluated).days
    if age < 0:
        return "it is dated %s, after today" % evaluated.isoformat()
    if age >= canary_days:
        return ("it is %d day(s) old, and the canary re-runs the set every %d day(s) to catch drift "
                "behind an unchanged model id" % (age, canary_days))
    return ""


def _run_url():
    srv, repo, run = (os.environ.get(k, "") for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return "%s/%s/actions/runs/%s" % (srv, repo, run) if srv and repo and run else ""


def _emit(key, value):
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (key, value))


def run_memoized(mode, run, path=None, canary_days=None, doc=None):
    """Run `run` (check or summarize_check) unless the memo already holds this exact verdict.
    Returns the exit code either way, and writes key_<mode>=<key> and memo_<mode>=
    hit|miss|inconclusive to $GITHUB_OUTPUT so the workflow can tell a fresh verdict from a
    remembered one and name it.

    path and doc pick the memo file and its _doc line (default: model-watch's MEMO_STATE_PATH).
    canary_days is None for model-watch, which reuses any remembered verdict, pass or regression,
    until the key changes. Maintenance passes a number, and then a remembered verdict is reused
    only when canary_due finds no reason against it: a pass younger than canary_days."""
    key, meta = memo_key(mode)
    _emit("key_" + mode, key)
    data = load_memo(path)
    hit = data["verdicts"].get(key)
    due = ""
    if hit and canary_days is not None:
        why = canary_due(hit, canary_days)
        if why:
            print("golden %s: not reusing the verdict remembered from %s (key %s): %s; running the "
                  "set" % (mode, hit.get("evaluated"), key, why))
            hit = None
        else:
            # str(), as canary_due reads it: a hand-edited date that parses there must not crash here.
            due = "; the canary runs the set for real from %s" % (
                datetime.date.fromisoformat(str(hit["evaluated"])) + datetime.timedelta(days=canary_days)).isoformat()
    if hit:
        print("golden %s: REMEMBERED verdict %s from %s for %s (key %s); no model calls made%s."
              % (mode, hit.get("verdict"), hit.get("evaluated"), meta["models"], key, due))
        for f in hit.get("failures") or []:
            print("  FAIL (remembered) %s" % f)
        _emit("memo_" + mode, "hit")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            try:
                with open(summary, "a", encoding="utf-8") as fh:
                    fh.write("### Golden-set %s (remembered)\n\n- %s, evaluated %s; nothing changed "
                             "since, so no model calls were made%s\n"
                             % (mode, hit.get("verdict"), hit.get("evaluated"), due))
            except OSError as e:
                print("  . summary write skipped: %s" % e)
        return 1 if hit.get("verdict") == "regression" else 0
    LAST.clear()
    rc = run()   # a non-ConfigError exception in check mode escapes here: main() returns 4, nothing stored
    if LAST.get("errors") or "ok" not in LAST:
        # Only a clean set of model answers, judged against the labels, is a verdict. An errored
        # attempt (API/transport error, refusal, truncation, unparseable output) is not one, even
        # if other cases regressed, so nothing is stored and the run is INCONCLUSIVE.
        print("golden %s: inconclusive run; no verdict is remembered (key %s)" % (mode, key))
        _emit("memo_" + mode, "inconclusive")
        return INCONCLUSIVE
    if rc in (0, 1):
        data["verdicts"].pop(key, None)
        data["verdicts"][key] = dict(meta, verdict="pass" if rc == 0 else "regression",
                                     ok=LAST.get("ok", 0), failures=list(LAST.get("failures") or []),
                                     uncached=list(LAST.get("uncached") or []),
                                     evaluated=_today().isoformat(), run=_run_url(),
                                     reported="")
        save_memo(data, path, doc)
        _emit("memo_" + mode, "miss")
    return rc


def main():
    args = sys.argv[1:]
    memo = "--memo" in args
    args = [a for a in args if a != "--memo"]
    mode = args[0] if args else "check"
    if memo and mode not in MEMO_MODES:
        print("usage: --memo applies to %s only" % " and ".join(MEMO_MODES))
        return 2
    try:
        if mode == "build":
            build()
            return 0
        if mode == "check":
            return run_memoized("check", check) if memo else check()
        if mode == "summarize":
            return run_memoized("summarize", summarize_check) if memo else summarize_check()
        if mode == "recall":
            return recall()
    except update.ConfigError as e:
        # Exit 1 means "regressed" to model-watch.yml. An auth, credit, or retired-model failure
        # verified nothing about the model, so it gets its own code and fails that run as broken.
        print("golden_check: configuration error (API key, credit balance, or model id), "
              "not a regression: %s" % e)
        return 3
    except Exception as e:  # noqa: BLE001 -- any crash is a broken run, never a verdict
        # An uncaught exception used to exit 1 through the interpreter, which model-watch reads as
        # a regression (and would now remember as one). A crash judged nothing. In check mode this
        # is also how an API/transport error, refusal, truncation or unparseable answer from a tier
        # arrives (update.anthropic_json raises it), so it is the same INCONCLUSIVE code.
        print("golden_check: the run was inconclusive (an error, not a model answer), which is not "
              "a verdict: %s: %s" % (type(e).__name__, e))
        return INCONCLUSIVE
    print("usage: golden_check.py [build|check|summarize|recall] [--memo]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
