#!/usr/bin/env python3
"""Georgia Legislative Watch: newly enacted state law, filtered for a civil practice.

The appellate watch reads decisions; this reads *statutes*. It watches the Georgia
General Assembly for bills that became law -- signed by the Governor, or allowed to
become law without signature -- and vetoes, and drafts a plain-language card for the
ones that touch a personal-injury / insurance-defense / civil-litigation practice
(tort reform, damages, civil procedure, evidence, insurance, premises, motor-carrier).
It reuses the appellate funnel's shape: a cheap relevance screen drops the bulk
(appropriations, licensing boards, local acts), and only survivors reach the writer.

Why a separate source. There is no clean, free, machine-readable "enacted Georgia
statutes" API from the state; legis.ga.gov sits behind the same class of WAF that
blocks the Court of Appeals docket. LegiScan (legiscan.com) normalizes all 50 states'
and Congress's legislation into one JSON API with a *normalized status enum*, which is
the unlock: it maps Georgia's "signed" and "became law without signature" onto a single
`status == 4` (Passed/enacted), so we do not have to parse the constitutional timing of
each bill ourselves. A free API key (the LEGISCAN_API_KEY secret) enables it.

  LegiScan status enum (bill.status):
    1 Introduced   2 Engrossed   3 Enrolled   4 Passed/enacted   5 Vetoed   6 Failed/dead
  We card 4 (became law) and 5 (vetoed -- a vetoed tort bill is news to this audience too),
  and skip everything below. `status_date` is the enactment/veto date. A per-bill
  `change_hash` lets us re-fetch details only when a bill actually moved, so a run that
  finds nothing new costs a single master-list call.

Design mirrors update.py: standard library only, network and model calls are injectable
seams (`fetch=` and `ai=`) so the whole funnel is unit-testable with no network and no key,
and everything FAILS OPEN -- no key, a LegiScan outage, or a model error yields an empty
run and a logged notice, never a crash and never a false card. Unlike the appellate auto
lane, legislation is low-volume and high-consequence, so v1 has NO auto-publish: every
relevant bill is written for a human to confirm via the review PR (see docs/LEGISLATION.md).

Congress (FRCP-adjacent statutes, the FMCSA authorizing/preemption statutes like the FAAAA)
is the same funnel with `state="US"`; it is left off by default because federal *rules*
(FRCP/FRE, via the Rules Enabling Act) and *agency regulations* (FMCSA rulemaking in the
Federal Register) are different sources, tracked separately -- see docs/LEGISLATION.md.

Run locally (dry, no writes; needs LEGISCAN_API_KEY + ANTHROPIC_API_KEY to hit live data):
    LEGISCAN_API_KEY=... ANTHROPIC_API_KEY=... python scripts/legislation.py
Add --json to print the drafted cards as JSON.

Environment:
  LEGISCAN_API_KEY        required to reach live data; absent = fail-open no-op
  ANTHROPIC_API_KEY       required for the relevance screen and the writer
  LEGISLATION_STATES      comma list of LegiScan jurisdictions to watch (default "GA"; the workflow
                          sets "GA,US"). "US" is the federal overlay, screened strictly. The legacy
                          single-state alias LEGISLATION_STATE is still accepted.
  LEGISLATION_SCREEN_MODEL relevance screen model (default claude-haiku-4-5)
  LEGISLATION_MODEL       card writer model (default claude-opus-5)
  LEGISLATION_MAX         cap on CARDS drafted per run (default 40)
  LEGISLATION_SCREEN_MAX  cap on bills SCREENED per run (default 60); bounds a cold-start, the
                          remainder rolls into the next run. Progress streams to stdout as it goes.
  LEGISCAN_MIN_INTERVAL   min seconds between real LegiScan calls (default 1.0; 0 disables). Courtesy
                          pacing per LegiScan's "play nice" guidance; applies only to live calls.
  LEGISLATION_BATCH       batch the Opus card-write pass via the 50%-priced Message Batches API
                          (default on; screening stays synchronous). Set 0 for the synchronous
                          rollback. LEGISLATION_BATCH_SEC bounds the in-run wait (default 1800),
                          further capped by the workflow step's budget (siteconfig.WATCH_STEP_MIN).
                          A batch still running at its deadline is CARRIED in watch_batches.json
                          and collected by the next run (scripts/watchbatch.py).
  LEGISLATION_RECALL      re-read each screen drop with a stronger model (default on; 0 disables)
  LEGISLATION_RECALL_MODEL recall audit model (default = LEGISLATION_MODEL)
  LEGISCAN_SESSIONLIST_MIN, LEGISCAN_MASTERLIST_MIN  min seconds between polls of each LegiScan list
                          (defaults 86400 and 3600; see POLL_MIN)
  LEGISLATION_DEBUG       if 1, log each step
"""
import os
import re
import sys
import json
import time
import datetime
import urllib.request
import urllib.parse

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import siteconfig  # shared practice-area taxonomy  # noqa: E402
import watchbatch  # run budget + carried batches  # noqa: E402

JSON_PATH  = os.path.join(REPO, "legislation.json")
STATE_PATH = os.path.join(REPO, "legislation_state.json")
LOG_PATH   = os.path.join(REPO, "legislation_log.jsonl")
DROPS_PATH = os.path.join(REPO, "legislation_rejections.jsonl")

KEY_LEGISCAN = os.environ.get("LEGISCAN_API_KEY", "")
DEFAULT_STATE = "GA"


# The LegiScan jurisdictions to watch, in order. "GA" is the Georgia General Assembly; "US" is the
# U.S. Congress, whose relevant surface for this practice is narrow -- the FAAAA motor-carrier
# preemption statute (49 U.S.C. 14501), statutes authorizing/amending the FMCSA, and the federal
# jurisdiction/procedure statutes that reach a state civil practice -- not FMCSA *regulations*
# (Federal Register) or the FRCP (uscourts.gov), which are separate sources. LEGISLATION_STATE is
# accepted as the legacy single-state alias. Cards from all states share one legislation.json,
# keyed on the globally-unique LegiScan bill_id.
def _states():
    raw = os.environ.get("LEGISLATION_STATES") or os.environ.get("LEGISLATION_STATE") or DEFAULT_STATE
    seen, out = set(), []
    for s in raw.split(","):
        s = s.strip().upper()
        if s and s not in seen:
            seen.add(s); out.append(s)
    return out or [DEFAULT_STATE]


LEGISLATION_STATES = _states()
SCREEN_MODEL = os.environ.get("LEGISLATION_SCREEN_MODEL", "claude-haiku-4-5")
WRITE_MODEL  = os.environ.get("LEGISLATION_MODEL", "claude-opus-5")
MAX_RUN      = int(os.environ.get("LEGISLATION_MAX", "40"))     # cap on CARDS drafted per run
# Cap on bills SCREENED per run. The cold-start problem: with an empty change_hash state every
# enacted/vetoed bill in the whole biennium (plus US Congress) is "new", so an unbounded first run
# screens hundreds serially. Bounding screens keeps every run short; the unscreened remainder is
# left un-seen and simply rolls into the next weekly run, draining the backlog over a few Sundays.
SCREEN_MAX   = int(os.environ.get("LEGISLATION_SCREEN_MAX", "60"))
DEBUG        = os.environ.get("LEGISLATION_DEBUG", "") == "1"

# The RECALL check over screen drops. The screen is one cheap Haiku roll per bill and its verdict
# used to be final AND permanent: a dropped bill was written to `seen` with its change_hash, and
# legislation.py never re-screens a bill whose hash has not moved -- which an enacted bill's never
# does. So one bad roll removed a law from the feed forever, silently, with the reason going only
# to _dbg.
#
# That happened. HB945 (2026, Title 7 -- account holds for suspected exploitation of eligible
# adults, AND cease-and-desist against unregistered litigation financiers plus registrant
# disclosures) was carded by the 2026-09-13 run and DROPPED by the 2026-09-17 run: same bill, same
# change_hash 1ea86c7e5c71103ba59778b541e8bb45, opposite verdicts. The second verdict is the one
# that would have stood, and it contradicts the Georgia screen's own instruction -- "Be PERMISSIVE
# ... DROP only what is clearly unrelated" -- for a bill whose caption says "litigation finance".
# It surfaced only because a stale branch forced two passes over the same bill; nothing in the
# watch would have noticed.
#
# The opinions funnel answers the same problem with its smell test over logged drops. This is that,
# scoped to a weekly watch of <= SCREEN_MAX bills: every drop is recorded with the exact brief the
# screen read, a stronger model re-reads the drop against the screen's own bar, and a suspect drop
# is ESCALATED to the writer in the same run rather than deferred -- the writer is the final editor
# and can still decline, which is how a suspect terminates instead of cycling.
RECALL         = os.environ.get("LEGISLATION_RECALL", "on").strip().lower() in ("1", "true", "yes", "on")
RECALL_MODEL   = os.environ.get("LEGISLATION_RECALL_MODEL", WRITE_MODEL)
# A FAILED audit settles nothing: the drop stays un-seen and is re-screened next run. After this many
# failed audits of the same drop (bill_id + change_hash, counted off the drop log) it goes to the
# writer instead, so a drop the auditor can never read still terminates rather than cycling.
RECALL_MAX_FAILS = 3

# Batch the (Opus) card-WRITE pass through the 50%-priced Message Batches API, mirroring the opinion
# funnel's OPINIONS_BATCH. Screening stays synchronous (Haiku, cheap, and its fail-open keep should be
# instant); only the write -- one Opus call per screened-relevant bill -- is batched, which is where
# the cost sits on a busy session or a cold start. LEGISLATION_BATCH=0 is the instant synchronous
# rollback. BATCH_SEC bounds the in-run wait before an unfinished batch defers to the next run.
LEGISLATION_BATCH = os.environ.get("LEGISLATION_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
BATCH_SEC = int(os.environ.get("LEGISLATION_BATCH_SEC", "1800"))

# LegiScan's page-7 "API Operations" timing table: the MINIMUM resolution at which each operation's
# data can change. Polling faster than this returns unchanged, cached data that STILL spends a query
# (LegiScan flags it as a "cache hit"). We persist the last-poll time per operation and skip a
# re-poll inside its window -- caching the small session list so a skipped getSessionList still
# works -- so the watch is provably compliant no matter how often it is triggered. getBill needs no
# guard: it is already gated by change_hash, so an unchanged bill is never re-fetched. Seconds.
POLL_MIN = {
    "session": int(os.environ.get("LEGISCAN_SESSIONLIST_MIN", str(24 * 3600))),  # getSessionList: daily
    "master":  int(os.environ.get("LEGISCAN_MASTERLIST_MIN", str(3600))),        # getMasterList: hourly
}

API_BASE   = "https://api.legiscan.com/"
UA         = "horowitz.law Georgia Legislative Watch (contact: via horowitz.law)"
TIMEOUT    = 45
MAX_BYTES  = 25 * 1024 * 1024   # cap any single LegiScan read; bounds memory vs a hostile response
# Courtesy pacing: keep at least this many seconds between real LegiScan calls, per LegiScan's
# "play nice, respect the free public service" guidance. Our volume is already tiny (a couple of
# calls per run, change_hash-gated), so this is politeness insurance, not a throughput lever. It
# applies only to the default network seam (_http_get); an injected test `fetch` is never paced.
# Set LEGISCAN_MIN_INTERVAL=0 to disable.
MIN_INTERVAL = float(os.environ.get("LEGISCAN_MIN_INTERVAL", "1.0"))
_last_call = [0.0]   # monotonic timestamp of the last real request, in a 1-cell list for closure write

# LegiScan normalized bill.status -> our normalized posture. We card only these two;
# everything else (introduced, engrossed, enrolled-but-not-yet-enacted, failed) is skipped.
STATUS_ENACTED = 4
STATUS_VETOED  = 5
STATUS_LABEL   = {STATUS_ENACTED: "enacted", STATUS_VETOED: "vetoed"}

AREA_CODES_STR = ", ".join(siteconfig.AREA_CODES)


def _dbg(msg):
    if DEBUG:
        print("  . " + msg)


# --------------------------------------------------------------------------- #
# Network seam: LegiScan RPC.                                                  #
# --------------------------------------------------------------------------- #
def _pace():
    """Block until at least MIN_INTERVAL seconds have elapsed since the last real request. The
    first call never waits; disabled when MIN_INTERVAL <= 0."""
    if MIN_INTERVAL <= 0:
        return
    wait = MIN_INTERVAL - (time.monotonic() - _last_call[0])
    if 0 < wait <= MIN_INTERVAL:   # bound the wait so a clock jump cannot stall the run
        time.sleep(wait)
    _last_call[0] = time.monotonic()


def _http_get(url):
    """Default fetch seam: GET a URL, return decoded text. Byte-capped, and paced to at least
    MIN_INTERVAL seconds between calls (LegiScan courtesy). Tests inject their own callable of the
    same shape, so no test ever hits the network -- or the pacer."""
    _pace()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read(MAX_BYTES + 1)[:MAX_BYTES].decode("utf-8", "replace")


class LegiScanError(RuntimeError):
    """A LegiScan response that was reached but not usable (status != OK, or a
    payload we cannot parse). Distinct from a transport error so the caller can
    tell 'the service said no' from 'the service was unreachable'."""


def api(op, key, fetch=None, **params):
    """One LegiScan RPC call. Returns the parsed JSON envelope (a dict with
    'status':'OK' and the op-specific payload). Raises LegiScanError on a non-OK
    envelope. The key is passed as the `key` query parameter, per LegiScan."""
    fetch = fetch or _http_get
    q = {"key": key, "op": op}
    q.update({k: v for k, v in params.items() if v is not None})
    url = API_BASE + "?" + urllib.parse.urlencode(q)
    raw = fetch(url)
    try:
        data = json.loads(raw)
    except Exception as e:
        raise LegiScanError("%s: unparseable response (%s)" % (op, e))
    if not isinstance(data, dict) or (data.get("status") or "").upper() != "OK":
        # LegiScan returns {"status":"ERROR","alert":{"message": "..."}} on a bad key,
        # an exhausted quota, or a bad parameter. Surface its own message.
        msg = ""
        alert = data.get("alert") if isinstance(data, dict) else None
        if isinstance(alert, dict):
            msg = alert.get("message") or ""
        raise LegiScanError("%s: LegiScan status=%r %s" % (op, (data or {}).get("status"), msg))
    return data


# --------------------------------------------------------------------------- #
# Session resolution and enacted-bill discovery.                              #
# --------------------------------------------------------------------------- #
def sessions_to_watch(session_list, today=None):
    """Pick the LegiScan sessions worth scanning from a getSessionList payload.

    Georgia's General Assembly runs a two-year term (a regular session that spans
    an odd year and the even year after it), plus occasional special sessions. A bill
    enacted in year one carries into year two, so we watch every session whose activity
    window reaches the last two calendar years -- that covers the live biennium and any
    just-closed session whose late-signed bills we might still be seeing for the first
    time. Ordered newest first. Robust to missing year fields (such a session is kept,
    not silently dropped)."""
    today = today or datetime.date.today()
    floor = today.year - 1
    out = []
    for s in (session_list or []):
        if not isinstance(s, dict) or not s.get("session_id"):
            continue
        year_end = s.get("year_end") or s.get("year_start") or 0
        try:
            keep = int(year_end) >= floor
        except (TypeError, ValueError):
            keep = True  # unparseable year: keep it rather than miss a session
        if keep:
            out.append(s)
    out.sort(key=lambda s: (s.get("year_end") or 0, s.get("session_id") or 0), reverse=True)
    return out


def masterlist_bills(payload):
    """Flatten a getMasterList payload into a list of per-bill summary dicts.

    LegiScan returns {'masterlist': {'session': {...}, '0'|'1'|...: {bill}, ...}}, where
    the 'session' entry (and any non-bill metadata) must be skipped. Each bill summary
    carries bill_id, number, change_hash, url, status, status_date, last_action[_date],
    title, description."""
    ml = (payload or {}).get("masterlist")
    if not isinstance(ml, dict):
        return []
    out = []
    for k, v in ml.items():
        if k == "session" or not isinstance(v, dict) or not v.get("bill_id"):
            continue
        out.append(v)
    return out


# Resolution number-prefixes to skip BEFORE screening, per jurisdiction. A legislature adopts
# ceremonial and procedural resolutions (commendations, condolences, memorials, chamber rules) by
# the hundreds or thousands and marks them "passed", so without this they swamp the screen budget
# and the substantive bills are never reached -- exactly what the first live run showed (60 screened,
# all commendations, 0 cards). The prefix meaning is JURISDICTION-SPECIFIC: in Georgia "HR"/"SR" are
# House/Senate Resolutions, but in the U.S. Congress "HR" is a House BILL and "S" a Senate bill, so
# only true resolution prefixes are listed per state. (Georgia constitutional amendments are also
# "HR" and are skipped with the rest; they are ratified at the ballot, not enacted as statutes.)
_RESOLUTION_PREFIX = {
    "GA": ("HR", "SR"),
    # Congress simple/concurrent resolutions never become law. Both the THOMAS/GPO style
    # (HRES/SRES/HCONRES/SCONRES) and the shorter HCR/SCR style are listed so the pre-screen
    # filter catches them whichever way LegiScan normalizes the number. Joint resolutions
    # (HJRES/SJRES) are deliberately NOT listed -- those can be enacted.
    "US": ("HRES", "SRES", "HCONRES", "SCONRES", "HCR", "SCR"),
}


def is_resolution(number, state):
    """True if a bill number is a (skippable) resolution in this jurisdiction. Keys off the
    leading alpha prefix of the number; unknown states never skip (fail-open to screening)."""
    m = re.match(r"[A-Za-z]+", str(number or "").replace(".", "").replace(" ", ""))
    return bool(m) and m.group(0).upper() in _RESOLUTION_PREFIX.get(state, ())


def enacted_candidates(bills, seen, state=None):
    """From master-list summaries, the bills that (a) are enacted or vetoed, (b) are not ceremonial
    resolutions for `state` (when given), and (c) have moved since we last carded them -- a new
    bill_id, or a changed change_hash on a known one. `seen` maps str(bill_id) -> last change_hash.

    change_hash is the whole point of the master list: a run where nothing enacted
    changed returns [] after a single call, so the schedule is nearly free."""
    out = []
    for b in bills:
        try:
            status = int(b.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        if status not in (STATUS_ENACTED, STATUS_VETOED):
            continue
        if state and is_resolution(b.get("number") or b.get("bill_number"), state):
            continue
        bid = str(b.get("bill_id"))
        # Membership test (not truthiness) and a normalized change_hash, so a bill LegiScan returns
        # with an empty/absent change_hash is still deduped once seen instead of re-screened forever
        # (seen stores "" for a missing hash; "" is falsy, which the old `seen.get(bid) and ...` missed).
        if bid in seen and seen[bid] == (b.get("change_hash") or ""):
            continue
        out.append(b)
    return out


def bill_detail(bill_id, key, fetch=None):
    """getBill -> the full bill object (title, description, status, status_date,
    progress[], history[], texts[], url, state_link, ...). Returns {} on any error,
    so a single unreachable bill drops out of the run instead of failing it."""
    try:
        data = api("getBill", key, fetch=fetch, id=bill_id)
    except Exception as e:   # fail-open: any error (LegiScan, transport, parse) drops this bill
        _dbg("getBill %s failed: %s" % (bill_id, e))
        return {}
    bill = data.get("bill")
    return bill if isinstance(bill, dict) else {}


# --------------------------------------------------------------------------- #
# The funnel: relevance screen (cheap) then the card writer (expensive).       #
# --------------------------------------------------------------------------- #
# The screen framing differs by jurisdiction. Georgia is the curated core: be PERMISSIVE, because
# a state civil-litigation bill is common. Congress is a federal OVERLAY: be STRICT, because the
# base rate of relevance is tiny -- almost all enacted federal law (appropriations, the NDAA,
# foreign affairs, agency reauthorizations, tax administration, post-office namings) is irrelevant
# to a state personal-injury / insurance-defense practice, and only a narrow set actually reaches
# it. Getting this bar right is what keeps the federal overlay from flooding the feed with noise.
def _label(state):
    return {"GA": "Georgia", "US": "federal (U.S. Congress)"}.get(state, state)


def _screen_system(state):
    if state == "US":
        return (
            "You are a strict triage filter for a Georgia civil-litigation and insurance-defense "
            "law practice. You are shown a FEDERAL bill (U.S. Congress) that has become law or been "
            "vetoed. Almost all federal law is IRRELEVANT to a state civil tort/insurance practice; "
            "your default is DROP. Keep ONLY a bill that directly changes the ground such a practice "
            "litigates on: motor-carrier / trucking law and FAAAA preemption (49 U.S.C. 14501), the "
            "FMCSA's statutory mandate, federal diversity/removal or class-action jurisdiction (CAFA, "
            "28 U.S.C. 1332/1441/1332(d)), the Rules Enabling Act or a statute directly amending the "
            "Federal Rules of Civil Procedure or Evidence, federal caps or standards on tort damages, "
            "or a federal insurance statute that preempts or overrides state coverage law. DROP "
            "everything else: appropriations, the NDAA, foreign affairs, immigration, criminal law, "
            "healthcare/benefits administration, agency reauthorizations unrelated to civil "
            "litigation, tax, and namings/commendations. Reply with ONLY a JSON object: "
            "{\"relevant\": true|false, \"areas\": [codes], \"reason\": \"<=15 words\"}. Valid area "
            "codes: " + AREA_CODES_STR + "."
        )
    return (
        "You are a triage filter for a Georgia civil-litigation and insurance-defense law "
        "practice. You are shown a Georgia bill that has become law (or been vetoed). Decide "
        "whether it plausibly affects that practice: tort/negligence liability, damages "
        "(including caps and apportionment), civil procedure, evidence, insurance (coverage, "
        "bad faith), premises liability, negligent security, expert testimony, motor-carrier / "
        "trucking, wrongful death, or the courts and litigation generally. Be PERMISSIVE: if it "
        "plausibly touches civil litigation or you are unsure, keep it. DROP only what is clearly "
        "unrelated: appropriations and the budget, criminal-only law, licensing boards, local and "
        "special acts, elections, education, tax administration, procurement, naming/commendation. "
        "Reply with ONLY a JSON object: {\"relevant\": true|false, \"areas\": [codes], "
        "\"reason\": \"<=15 words\"}. Valid area codes: " + AREA_CODES_STR + "."
    )


def _recall_system(state):
    """The recall auditor's brief: judge the DROP, against the screen's own bar.

    Deliberately not "is this bill relevant" -- that would just re-run the screen with a bigger
    model and inherit the same coin-flip. The question is narrower and checkable: does the stated
    reason clear the bar the screen was given? For Georgia that bar is explicit and one-sided --
    "Be PERMISSIVE ... DROP only what is clearly unrelated" -- so the burden sits on the drop, and
    a reason that merely fails to establish relevance is not enough to keep the bill out.

    Calibrated on the HB945 miss: "banking and finance regulation, not civil litigation" is a
    defensible sentence about the bill's title and an indefensible ground for dropping a bill whose
    caption also says "litigation finance". That is the shape this must catch."""
    bar = ("DROP only what is CLEARLY unrelated to civil litigation; be permissive, and keep "
           "anything that plausibly touches it or that leaves you unsure")
    if state == "US":
        bar = ("DROP unless the bill DIRECTLY changes the ground a state civil tort/insurance "
               "practice litigates on; the default for federal law is drop")
    return (
        "You audit a triage DECISION, not a bill. A cheap first-pass filter read a bill brief for a "
        "Georgia civil-litigation and insurance-defense practice and DROPPED the bill, giving a short "
        "reason. You are shown the same brief and that reason. The filter's instruction was: " + bar + ". "
        "Decide only this: does the reason hold up against that instruction, on this brief? "
        "Answer SUSPECT if the brief itself shows something the reason overlooks or contradicts -- a "
        "title, description or last action naming litigation, courts, civil procedure, evidence, "
        "damages, insurance, tort or negligence liability, premises, motor carriers, wrongful death, "
        "or a practice the feed covers -- or if the reason characterises the bill more narrowly than "
        "the brief supports. Answer OK when the brief genuinely shows a clearly unrelated subject "
        "(appropriations, criminal-only law, licensing boards, local or special acts, elections, "
        "education, tax administration, procurement, naming or commendation). "
        "A bill often does several things at once; one covered provision is enough to make a drop "
        "suspect even if the caption leads with something else. Do NOT answer SUSPECT merely because "
        "the brief is thin or you would like more detail -- judge what is there. "
        "Reply with ONLY a JSON object: {\"suspect\": true|false, \"note\": \"<=20 words naming the "
        "span in the brief that makes it suspect, or why the drop stands\"}."
    )


def _is_config_error(e):
    """True for update.ConfigError (bad key, no credit, retired model) without importing update.py
    here: only the default `ai` seam raises one, and it has imported update by then."""
    upd = sys.modules.get("update")
    return upd is not None and isinstance(e, upd.ConfigError)


def recall_drop(drop, ai, model=None):
    """Audit ONE screen drop. Returns (suspect, note): suspect is True or False on a real verdict,
    or None when the audit FAILED (a model or parse error, or no boolean verdict), with the error as
    the note.

    A failed audit is not a verdict. It used to come back (False, ""), which run() could not tell
    from a clean audit, so the drop was logged "ok" and locked in `seen` on no audit at all -- the
    dropped-and-locked-out outcome this pass exists to prevent. run() now leaves it un-seen to be
    re-screened next run. It still does not ESCALATE a failure, and that is deliberate: a broken
    auditor must not manufacture escalations that each cost a writer call.

    update.ConfigError is re-raised rather than returned: it is not about this drop and would fail
    identically for every one left, so the caller stops auditing."""
    model = model or RECALL_MODEL
    try:
        v = ai(_with_effort("leg_recall", {
            "model": model, "max_tokens": siteconfig.LEG_RECALL_MAX_TOKENS,
            "system": _recall_system(drop.get("state") or DEFAULT_STATE),
            "messages": [{"role": "user", "content":
                          "BRIEF:\n%s\n\nTHE FILTER'S REASON FOR DROPPING IT:\n%s"
                          % (drop.get("brief") or "", drop.get("reason") or "(none given)")}]}),
               "leg-recall")
        suspect = v.get("suspect")
        if not isinstance(suspect, bool):
            raise ValueError("no boolean verdict: %r" % (v,))
    except Exception as e:
        if _is_config_error(e):
            raise
        _dbg("recall failed for %s, left un-seen: %s" % (drop.get("number"), e))
        return None, ("%s: %s" % (type(e).__name__, e))[:160]
    return suspect, str(v.get("note") or "")[:160]


def _recall_failures():
    """(bill_id, change_hash) -> how many earlier audits of that drop FAILED, read off the drop log,
    which already records every drop with its verdict -- so the retry counter needs no state of its
    own. Best-effort: an unreadable log counts nothing, which only means more retries."""
    counts = {}
    try:
        with open(DROPS_PATH, encoding="utf-8") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("recall") == "error":
                    k = (str(r.get("bill_id")), r.get("change_hash") or "")
                    counts[k] = counts.get(k, 0) + 1
    except OSError:
        pass
    return counts


def log_drops(records, cap=4000):
    """Append this run's screen drops, verdict included, to the drop log.

    APPEND-ONLY on purpose. The opinions rejection log is rewritten wholesale so a later pass can
    annotate a record in place, and on 2026-09-12 that put a whole-file snapshot on a review branch
    which the 4-hourly funnel then conflicted with (#336, fixed in #339). The audit here runs in the
    SAME run as the drop, so each record is written once already carrying its verdict and nothing
    ever rewrites it. Bounded like append_log; best-effort, since losing a log line must never fail
    a run that has already done its work."""
    if not records:
        return 0
    import safeio
    try:
        lines = []
        try:
            with open(DROPS_PATH, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except FileNotFoundError:
            pass
        for r in records:
            lines.append(json.dumps(r, ensure_ascii=False))
        safeio.atomic_write_text(DROPS_PATH, "\n".join(lines[-cap:]) + "\n")
        return len(records)
    except Exception as e:
        _dbg("drop log append failed: %s" % e)
        return 0


def _write_system(state):
    origin = ("a federal bill (U.S. Congress) that has become law (or been vetoed)" if state == "US"
              else "a Georgia bill that has become law (or been vetoed)")
    fed = (" For a federal law, say plainly how it reaches a GEORGIA civil practice (for example, "
           "by preempting or overriding state law, or by changing federal jurisdiction or the "
           "federal rules)." if state == "US" else "")
    return (
        "You write for a Georgia civil-litigation and insurance-defense audience of practicing "
        "lawyers. Given " + origin + ", write a tight, neutral, plain-English card describing what "
        "the law actually changes and why a civil litigator should care." + fed + " No hype, no "
        "editorializing, no legislative history recap. State what the prior rule was and what it "
        "now is where you can tell.\n\n"
        "WHAT YOU ARE SHOWN: a TITLE and a third-party DESCRIPTION of the bill. You are NOT shown "
        "the bill text. So never characterize what the bill, the act or the statute does or does "
        "not contain -- no \'the bill text does not identify\', no \'the act is silent on\'. A "
        "detail you were not given is a detail you OMIT, not one you report as missing. Saying the "
        "statute is silent on a point it in fact addresses is worse than saying nothing, because it "
        "reads as candor and leaves the reader MORE confident in an error. If you must note a gap, "
        "pin it on what you were given (\'the provided description does not say\'), never on the "
        "law.\n\n"
        "Ground every statement in the provided title and description -- do not invent code "
        "sections, effective dates, dollar figures, or COUNTS AND QUANTITIES that are not present. "
        "Captions are abbreviated and are frequently singular where the act is plural (\'provide "
        "additional judge\' for an act that adds two), so never take a number from the title "
        "alone. Reply with ONLY a "
        "JSON object: {\"keep\": true|false, \"areas\": [codes], \"synopsis\": \"2-4 sentences\", "
        "\"impact\": \"one sentence, <=30 words\", \"effective_date\": \"YYYY-MM-DD or empty if not "
        "stated\"}. Set keep=false if the title and description show the bill does not affect a Georgia "
        "civil practice. Valid area codes: " + AREA_CODES_STR + "."
    )


# A card that reports what the STATUTE fails to say is making a claim about a document the writer
# never saw: _bill_brief shows a title and LegiScan's description, never the bill text. That is the
# same failure the opinion screen had -- asserting something about an unread source -- and it is the
# more dangerous shape, because a gap reported as a gap reads as candour and leaves the reader MORE
# confident. HB625 said the bill "does not identify the appointing authority... the length of the
# initial term"; the Act names both (the Governor; terms expiring 2026-12-31), and it added two
# judgeships rather than the one the singular caption implied.
#
# Calibrated on the live cards, which split cleanly and gave the discriminator: pinning the gap on
# what the writer WAS given ("the provided title and description do not specify", "the text
# supplied does not identify") is honest and stays; pinning it on the bill ("the bill text does not
# specify") is the defect. So the subject the silence hangs on is what decides it, not the silence.
_SILENCE_RE = re.compile(
    r"\b(?:does\s+not|doesn\'?t|do\s+not|don\'?t|fails?\s+to|never)\s+(?:\w+\s+){0,2}?"
    r"(?:identify|identifies|specify|specifies|state|states|say|says|indicate|indicates|"
    r"mention|mentions|disclose|discloses|define|defines|spell\s+out|set\s+out|make\s+clear)\b"
    r"|\b(?:is|are|was|were)\s+silent\b"
    r"|\bnot\s+(?:identified|specified|stated|spelled\s+out)\b", re.I)
_SOURCE_RE = re.compile(r"\b(?:bill|act|statute|legislation|enrolled)\b", re.I)
_PROVIDED_RE = re.compile(r"\b(?:provided|supplied|given|description|title|summary|available)\b", re.I)


def unsourced_silence_claim(text, window=70):
    """Phrases in `text` that report the BILL as silent on something.

    Returns a list of the offending silence phrases; empty when the card either makes no silence
    claim or pins it on the material the writer actually read. Only the nearest clause before the
    phrase is inspected, so an earlier mention of "the Act" elsewhere in the sentence cannot drag an
    honest attribution into a flag."""
    out = []
    text = text or ""
    for m in _SILENCE_RE.finditer(text):
        pre = text[max(0, m.start() - window):m.start()]
        pre = pre.rsplit(";", 1)[-1].rsplit(". ", 1)[-1]
        if _SOURCE_RE.search(pre) and not _PROVIDED_RE.search(pre):
            out.append(m.group(0))
    return out


def _bill_brief(bill, state=DEFAULT_STATE):
    """The compact text block both model tiers read: identity + title + description.
    We deliberately do NOT fetch full bill text for v1 -- LegiScan bill descriptions are
    substantive summaries, and skipping the per-document getBillText call keeps a run to
    two model calls per surviving bill and one LegiScan call per enacted bill."""
    parts = [
        "Jurisdiction: %s" % _label(state),
        "Bill: %s (%s)" % (bill.get("number") or bill.get("bill_number") or "?", state),
        "Status: %s" % STATUS_LABEL.get(int(bill.get("status") or 0), str(bill.get("status"))),
        "Status date: %s" % (bill.get("status_date") or ""),
        "Title: %s" % (bill.get("title") or ""),
        "Description: %s" % (bill.get("description") or ""),
    ]
    la = bill.get("last_action")
    if la:
        parts.append("Last action: %s (%s)" % (la, bill.get("last_action_date") or ""))
    return "\n".join(p for p in parts if p)


def screen_bill(bill, ai, state=DEFAULT_STATE, model=None):
    """Cheap relevance gate, jurisdiction-aware (strict for the federal overlay). Returns
    (keep: bool, areas: list, reason: str). Fail-open on a model/parse error: keep the bill
    (route it to the writer, which reads more and can still decline) rather than silently
    dropping a real law."""
    model = model or SCREEN_MODEL
    try:
        v = ai(_with_effort("leg_screen", {"model": model, "max_tokens": siteconfig.SCREEN_MAX_TOKENS,
                                           "system": _screen_system(state),
                                           "messages": [{"role": "user", "content": _bill_brief(bill, state)}]}),
               "leg-screen")
    except Exception as e:
        _dbg("screen failed, keeping: %s" % e)
        return True, [], "screen-error-kept"
    keep = v.get("relevant") is True
    areas = [a for a in (v.get("areas") or []) if a in siteconfig.AREA_CODES]
    return keep, areas, str(v.get("reason") or "")[:120]


# Sentinel distinguishing a TRANSIENT writer failure (a model/parse error -- retry next run,
# do not record the bill as seen) from a DEFINITIVE decline (the model read the bill and said it
# does not belong -- record it seen so we never pay to re-screen it unless it changes). A bare
# None conflates the two; that difference is what keeps a flaky run from burying a real law AND
# keeps a settled non-match from being re-screened every week.
WRITER_ERROR = object()


def _write_body(bill, state=DEFAULT_STATE, model=None):
    """The Messages body for one card write. Shared by the synchronous write_card() and the batch
    path (batch.from_body), so both build byte-identical requests."""
    return _with_effort("leg_write", {"model": model or WRITE_MODEL, "max_tokens": 900,
                                      "system": _write_system(state),
                                      "messages": [{"role": "user", "content": _bill_brief(bill, state)}]})


def _write_verdict(v):
    """Parse a writer response dict into a verdict: the dict on a keep, None on a DEFINITIVE decline
    (read it and said no, or an empty synopsis). Shared by the sync and batch paths."""
    if v.get("keep") is not True:
        return None
    if not str(v.get("synopsis") or "").strip():
        return None
    return v


def write_card(bill, ai, state=DEFAULT_STATE, model=None):
    """The card writer, jurisdiction-aware. Returns a verdict dict on a keep, None on a DEFINITIVE
    decline, or the WRITER_ERROR sentinel on a transient model/parse error. Never a partial card."""
    try:
        v = ai(_write_body(bill, state, model), "leg-write")
    except Exception as e:
        _dbg("write failed: %s" % e)
        return WRITER_ERROR
    return _write_verdict(v)


def build_card(bill, verdict, state=DEFAULT_STATE, today=None):
    """Assemble a legislation card from a bill detail object and the writer verdict.
    Keyed on LegiScan bill_id (unique, stable, the permalink slug). Areas fall back to
    the screen's areas via the verdict; an empty area list is allowed (it still files
    under 'all')."""
    today = (today or datetime.date.today()).isoformat()
    status = int(bill.get("status") or 0)
    areas = [a for a in (verdict.get("areas") or []) if a in siteconfig.AREA_CODES]
    eff = str(verdict.get("effective_date") or "").strip()
    if not (len(eff) == 10 and eff[4] == "-" and eff[7] == "-"):
        eff = ""
    return {
        "bill_id": int(bill.get("bill_id")),
        "state": state,
        "number": bill.get("number") or bill.get("bill_number") or "",
        "title": (bill.get("title") or "").strip(),
        "status": STATUS_LABEL.get(status, str(status)),
        "status_date": (bill.get("status_date") or "").strip(),
        "effective_date": eff,
        "areas": areas,
        "synopsis": str(verdict.get("synopsis") or "").strip(),
        "impact": str(verdict.get("impact") or "").strip(),
        "url": (bill.get("url") or "").strip(),
        "state_link": (bill.get("state_link") or "").strip(),
        "change_hash": bill.get("change_hash") or "",
        "first_seen": today,
    }


# --------------------------------------------------------------------------- #
# Orchestration.                                                              #
# --------------------------------------------------------------------------- #
def _fresh(polls, opkey, min_seconds, now):
    """True if opkey was polled more recently than its LegiScan min-resolution window, so a re-poll
    would only spend a cached query. `polls` maps opkey -> ISO datetime string. Missing/unparseable
    timestamps are stale (poll)."""
    ts = (polls or {}).get(opkey)
    if not ts:
        return False
    try:
        last = datetime.datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return False
    return 0 <= (now - last).total_seconds() < min_seconds


def discover(key, state=DEFAULT_STATE, fetch=None, today=None, seen=None, pollstate=None, now=None):
    """Reach LegiScan for one jurisdiction and return the enacted/vetoed bills that have moved
    since we last saw them, as (summary, session) pairs, newest sessions first. `seen` (str
    bill_id -> change_hash) defaults to legislation_state.json.

    `pollstate` (a mutable dict with "polls" and "sessioncache", read AND updated in place)
    enforces LegiScan's page-7 timing guidelines: getSessionList is skipped inside its 24h window
    (the cached session list is reused) and getMasterList inside its 1h window (that session yields
    no candidates this run), so a re-run never spends a cache-hit query. `now` is the reference
    time (datetime). Fail-open: returns [] on any LegiScan error and logs it."""
    seen = _load_seen() if seen is None else seen
    now = now or datetime.datetime.now()
    ps = pollstate if pollstate is not None else {}
    polls = ps.setdefault("polls", {})
    scache = ps.setdefault("sessioncache", {})

    skey = "session:%s" % state
    if _fresh(polls, skey, POLL_MIN["session"], now) and scache.get(state) is not None:
        all_sessions = scache[state]
        _dbg("%s: getSessionList skipped (polled < %ds ago); reusing %d cached session(s)"
             % (state, POLL_MIN["session"], len(all_sessions)))
    else:
        try:
            sess_payload = api("getSessionList", key, fetch=fetch, state=state)
        except Exception as e:
            # Surface unconditionally (not just under DEBUG): a swallowed error here previously read
            # as a benign "0 moved", hiding a real outage or a bad key. Fail-open, but loudly.
            print("LEGISLATION[%s]: getSessionList FAILED (%s); treating as 0 this run." % (state, e), flush=True)
            return []
        all_sessions = sess_payload.get("sessions") or []
        polls[skey] = now.isoformat()
        scache[state] = all_sessions
        if not all_sessions:
            # A SUCCESSFUL getSessionList that lists zero sessions for a configured jurisdiction is a
            # config/shape anomaly, not a quiet week: every valid LegiScan state has sessions. The
            # likely cause is a renamed/invalid state code or a changed response shape -- which would
            # otherwise read as a silent "0 moved" green run indefinitely. Surface it loudly, matching
            # the getSessionList-FAILED path above.
            print("LEGISLATION[%s]: getSessionList returned OK but listed ZERO sessions -- a valid "
                  "jurisdiction always has sessions, so verify the state code %r and the response "
                  "shape (a silent zero here otherwise hides a broken filter)." % (state, state), flush=True)
    sessions = sessions_to_watch(all_sessions, today=today)
    _dbg("%s: getSessionList -> %d session(s); %d in watch window: %s"
         % (state, len(all_sessions), len(sessions),
            [(s.get("session_id"), s.get("session_name") or s.get("year_start")) for s in sessions]))
    cands = []
    for s in sessions:
        mkey = "master:%s" % s.get("session_id")
        if _fresh(polls, mkey, POLL_MIN["master"], now):
            _dbg("%s session %s: getMasterList skipped (polled < %ds ago; nothing can have changed)"
                 % (state, s.get("session_id"), POLL_MIN["master"]))
            continue
        try:
            ml = api("getMasterList", key, fetch=fetch, id=s.get("session_id"))
        except Exception as e:
            print("LEGISLATION[%s]: getMasterList %s FAILED (%s); skipping that session."
                  % (state, s.get("session_id"), e), flush=True)
            continue
        polls[mkey] = now.isoformat()
        bills = masterlist_bills(ml)
        cand = enacted_candidates(bills, seen, state=state)
        if DEBUG:
            import collections
            dist = collections.Counter(int(b.get("status") or 0) for b in bills)
            n_res = sum(1 for b in bills if is_resolution(b.get("number") or b.get("bill_number"), state))
            _dbg("%s session %s: %d bills, status counts %s, %d resolutions skipped, %d candidate(s)"
                 % (state, s.get("session_id"), len(bills), dict(dist), n_res, len(cand)))
        for b in cand:
            cands.append((b, s))
    return cands


def _with_effort(role, body):
    """`body` with `role`'s effort (siteconfig.MODEL_EFFORT) attached by update.with_effort, the
    one gate every Anthropic request goes through (no effort for Haiku 4.5 or an unconfirmed model).
    Imported lazily, like _default_ai, so importing this module stays cheap."""
    import update
    return update.with_effort(role, body)


def _default_ai(body, label="call"):
    """Default model seam: delegate to update.anthropic_json (same JSON contract).
    Imported lazily so this module imports cleanly with no ANTHROPIC_API_KEY. (The request
    builders import update too, through _with_effort, to attach the role's effort.)"""
    import update
    return update.anthropic_json(body, label)


# The detail fields build_card reads, kept on a carried item so the next run can card a carried
# result without re-fetching the bill (the full getBill payload is far larger and not needed).
_CARRY_DETAIL_KEYS = ("bill_id", "number", "bill_number", "title", "status", "status_date", "url",
                      "state_link", "change_hash")


def _carry_cid(bid, ch):
    """The batch custom_id for one card write: the bill AND the version written, so a carried result
    can only ever be matched back to that exact bill at that exact change_hash. (It used to be the
    bare bill_id, which says nothing about which version a result describes.) Restricted to the
    Batch API's ^[a-zA-Z0-9_-]{1,64}$."""
    b = re.sub(r"[^A-Za-z0-9]", "", str(bid))[:20] or "x"
    h = re.sub(r"[^A-Za-z0-9]", "", str(ch or ""))[:40] or "nohash"
    return "%s-%s" % (b, h)


def _batch_verdict(res):
    """One batch result line -> the write_card verdict space: the dict on a keep, None on a definitive
    decline, WRITER_ERROR for an errored/expired/canceled line or an unparseable body (retry)."""
    if not res or not res.get("ok"):
        return WRITER_ERROR
    import update
    try:
        v = update.parse_json(res["text"])
    except Exception:
        return WRITER_ERROR
    if not isinstance(v, dict):
        return WRITER_ERROR
    return _write_verdict(v)


def _draft_cards(pending, deadline=None, book=None, seen=None):
    """Write the cards for the screened-relevant bills in `pending` as ONE 50%-priced Message Batches
    job (LEGISLATION_BATCH), mirroring the funnel's _draft_pending. `pending` is a list of dicts each
    with `bid` (str), `ch`, `detail` (the bill object), `state` and `areas`. Returns {bid: verdict|
    None|WRITER_ERROR}, the SAME verdict space the synchronous write_card produces, so run()'s
    downstream (seen / card) logic is identical either way. Recovery mirrors the sync per-bill error:

      * a batch still running at the deadline -> every bill WRITER_ERROR (un-seen), and the batch is
        CARRIED in `book` with each custom_id's bill, version, card fields and prior seen hash, so
        the next run collects the paid results instead of screening and paying for them again;
      * a transport failure before submit -> every bill WRITER_ERROR (retry next run);
      * a per-request batch error or an unparseable body -> that one bill WRITER_ERROR (retries);
      * a success parses through _write_verdict to a keep-verdict or a definitive decline (None).
    """
    import batch
    book = book if book is not None else watchbatch.CarryBook("legislation")
    seen = seen or {}
    reqs, items, cids = [], {}, {}
    for p in pending:
        cid = _carry_cid(p["bid"], p.get("ch"))
        cids[p["bid"]] = cid
        detail = p.get("detail") or {}
        items[cid] = {"bid": p["bid"], "ch": p.get("ch") or "", "state": p["state"],
                      "areas": p.get("areas") or [], "prev": seen.get(p["bid"]),
                      "detail": {k: detail[k] for k in _CARRY_DETAIL_KEYS if k in detail}}
        reqs.append(batch.from_body(cid, _write_body(detail, p["state"])))
    results = book.run(reqs, items, deadline, "legislation-write")
    if results is None:
        print("  ! legislation write batch deferred; %d draft(s) roll to next run" % len(pending),
              flush=True)
        return {p["bid"]: WRITER_ERROR for p in pending}
    return {p["bid"]: _batch_verdict(results.get(cids[p["bid"]])) for p in pending}


def _carried_writes(book, seen):
    """Collect the write batches earlier runs carried. Returns (carried, inflight, tally, ready):

      * carried  -- {bid: [{"item", "verdict", "rec", "cid"}, ...]} for each result that could be
                    applied: a parsed verdict (a card or a definitive decline) for a bill whose seen
                    hash is still the one recorded when the batch was submitted. A bill can have
                    more than one (two runs each carried a different version); run() applies at
                    most the one whose change_hash is the bill's CURRENT hash and discards the rest;
      * inflight -- {bid: ch} for the bills in a batch that is still running, left alone this run;
      * tally    -- {batch id: [applied, re-queued, kept]}; re-queued already counts the results
                    that cannot be used (errored, expired, unparseable, or settled since);
      * ready    -- the collected batches, reported once the run knows what was applied.

    A carried result is only ever applied to the bill AND version its custom_id names, and only once
    discovery has shown that version is the bill's current one; anything else goes back through the
    normal pass, so a carry never stands in for different work."""
    ready, inflight_items = book.collect("legislation-write")
    inflight = {str(it.get("bid")): it.get("ch") or "" for it in inflight_items.values()}
    carried, tally = {}, {}
    for rec in ready:
        tally[rec["id"]] = [0, 0, 0]
        for cid, item in rec["items"].items():
            bid, ch = str(item.get("bid")), item.get("ch") or ""
            verdict = _batch_verdict(rec["results"].get(cid))
            if (verdict is WRITER_ERROR or cid != _carry_cid(bid, ch)
                    or seen.get(bid) != item.get("prev") or not item.get("detail")):
                tally[rec["id"]][1] += 1
                continue
            carried.setdefault(bid, []).append({"item": dict(item, bid=bid, ch=ch), "verdict": verdict,
                                                "rec": rec["id"], "cid": cid})
    return carried, inflight, tally, ready


def _match_carried(entries, bid, ch, tally):
    """The one carried result for bill `bid` written at its CURRENT change_hash `ch`, or None. Every
    other carried result for the bill describes a version that is no longer current: it is discarded
    with a log line (counted re-queued), whatever else is true of the bill -- including a newer write
    for it still running in another carried batch. Applying it would card a stale synopsis and record
    the stale hash as seen."""
    hit = None
    for e in entries or ():
        if hit is None and e["item"]["ch"] == ch:
            hit = e
            continue
        tally[e["rec"]][1] += 1
        print("  . legislation-write: discarding carried result for bill %s from batch %s: it was "
              "written at change_hash %s, the bill is now at %s"
              % (bid, e["rec"], e["item"]["ch"] or "?", ch or "?"), flush=True)
    return hit


def _newest_listings(cands, listed):
    """One listing per bill. discover() can list the same bill more than once (it can appear in
    more than one watched session), possibly at different change_hashes; processing each listing
    would screen and write the bill twice, or apply a carried result for one version beside a fresh
    card for another. Keeps the newest listing of each bill: the latest (last_action_date,
    status_date), and on a tie the first listed (discover() lists the newest sessions first). The
    order of first appearance is kept. A bill already in `listed` (a set of bill ids, from an
    earlier jurisdiction this run; updated in place) is dropped too: it has been handled once."""
    best, order = {}, []
    for b, sess in cands:
        bid = str(b.get("bill_id"))
        if bid in listed:
            continue
        if bid not in best:
            best[bid] = (b, sess)
            order.append(bid)
            continue
        cur = best[bid][0]
        newer = ((b.get("last_action_date") or "", b.get("status_date") or "")
                 > (cur.get("last_action_date") or "", cur.get("status_date") or ""))
        if (b.get("change_hash") or "") != (cur.get("change_hash") or ""):
            keep_b, drop_b = (b, cur) if newer else (cur, b)
            print("  . LEGISLATION: bill %s listed twice; using change_hash %s, ignoring the older "
                  "listing at %s" % (bid, keep_b.get("change_hash") or "?",
                                     drop_b.get("change_hash") or "?"), flush=True)
        if newer:
            best[bid] = (b, sess)
    listed.update(order)
    return [best[bid] for bid in order]


def run(key=None, fetch=None, ai=None, today=None, max_run=None, states=None, screen_max=None,
        pollstate=None, now=None, batch_enabled=False, carry=None, budget=None):
    """Full funnel over every configured jurisdiction: discover moved enacted/vetoed bills, screen
    (permissive for Georgia, strict for the federal overlay), fetch detail, write. Returns
    (cards, notes, seen_updates). `seen_updates` maps str(bill_id) -> change_hash for every bill
    that reached a DEFINITIVE outcome this run (carded, or read and declined by the screen or the
    writer), so the caller can record it as seen and never re-pay to screen it unless it changes.
    A bill that only hit a transient error is deliberately absent, so it retries next run. Bounded
    by max_run (bills queued for a card write) and screen_max (screens) so a cold-start stays short.

    `batch_enabled` routes the Opus write pass through the 50%-priced Message Batches API in ONE job
    (screening stays synchronous); it defaults False so a direct/test caller with an injected `ai`
    gets the synchronous path unchanged, and main() passes LEGISLATION_BATCH. The verdict space is
    identical either way, so the seen/card bookkeeping below does not branch on it. Streams progress
    to stdout (flushed) so a long run is never silent. Writes nothing itself. Fail-open.

    `carry` (a watchbatch.CarryBook) holds the write batches earlier runs left running. They are
    collected first: a usable result is applied to exactly the bill and version it was written for,
    without a second screen or write, and a bill still in a running batch is skipped. This run's
    own batch is added to the book if it does not finish. `budget` (a watchbatch.Budget) bounds the
    batch wait and stops the synchronous screen, recall and write loops before the workflow step's
    limit. Both default to inert (no carries, no limit), which is the behavior before they existed."""
    book = carry if carry is not None else watchbatch.CarryBook("legislation")
    budget = budget if budget is not None else watchbatch.Budget()
    key = KEY_LEGISCAN if key is None else key
    ai = ai or _default_ai
    max_run = MAX_RUN if max_run is None else max_run
    screen_max = SCREEN_MAX if screen_max is None else screen_max
    states = states or LEGISLATION_STATES
    notes = []
    seen_updates = {}
    cards = []

    def note(msg):
        notes.append(msg)
        print(msg, flush=True)     # stream live so a long cold-start shows progress, not silence

    if not key:
        note("LEGISLATION: no LEGISCAN_API_KEY; skipping (fail-open no-op).")
        return [], notes, seen_updates
    seen = _load_seen()
    # pollstate (the LegiScan timing guard) is threaded in by the caller so it can be persisted;
    # a direct/test caller that passes none gets the on-disk state, which is empty in tests.
    if pollstate is None:
        pollstate = _load_pollstate()
    now = now or datetime.datetime.now()
    # Carried write batches first: what an earlier run paid for is collected before anything is
    # screened, so a bill whose card is already written is neither re-screened nor re-written.
    carried, inflight, tally, ready = _carried_writes(book, seen)
    confirmed = {}           # bid -> the carried result discovery matched to the bill's current hash
    held = 0
    screened = 0
    stop = False
    # Why discovery stopped matters. Past the card or screen cap, discovery goes on to the remaining
    # jurisdictions only to match carried results (a master list costs no model call, and a paid
    # result is not stranded by a cap). Past the TIME budget it does not: another jurisdiction's
    # LegiScan calls would spend the time that is running out, so the carried results not yet
    # matched are simply carried again (below) and matched next run.
    out_of_time = False
    listed = set()           # bill ids handled this run (one listing per bill; see _newest_listings)
    # Screened-relevant bills awaiting a card write, in discovery order. The write pass runs after
    # this loop -- as one batch (batch_enabled) or a synchronous loop -- so both share the exact
    # downstream seen/card logic. `areas` carries the screen's areas as the writer's fallback.
    pending = []
    # Screen drops, each with the brief the screen read. Audited after the screen loop so the
    # recall pass is one pass over the run's drops rather than a call interleaved per bill.
    drops = []
    drop_bills = {}          # bill_id -> the master-list bill, for an escalation that cannot re-fetch

    def time_low():
        nonlocal stop, out_of_time
        if not out_of_time and budget.low():
            note("LEGISLATION: step time is running low; remaining bills retry next run.")
            stop = out_of_time = True
        return out_of_time

    for state in states:
        time_low()                      # checked every state, even past a cap: a cap-then-time stop must also end discovery
        if out_of_time or (stop and not carried):
            break                       # past a card/screen cap, discovery goes on only to match carried results
        cands = discover(key, state=state, fetch=fetch, today=today, seen=seen,
                         pollstate=pollstate, now=now)
        note("LEGISLATION[%s]: %d enacted/vetoed bill(s) moved since last run." % (state, len(cands)))
        # One listing per bill, the newest: a bill listed twice at different hashes must yield one
        # outcome, and a carried result is applied only if it matches that newest hash.
        for b, _sess in _newest_listings(cands, listed):
            # Carried bills are settled before the caps: they cost no screen and no new write.
            bid, ch = str(b.get("bill_id")), (b.get("change_hash") or "")
            # Carried results are matched FIRST, against the hash discovery just read. A result
            # written at any other hash is discarded here (the bill moved after its batch was
            # submitted, so that card describes an old version), before the in-flight check below
            # can skip the bill and leave a stale result standing to be applied after the loop.
            hit = _match_carried(carried.pop(bid, None), bid, ch, tally)
            if hit is not None:
                confirmed[bid] = hit        # applied below, from the carried result
                continue
            if bid in inflight and inflight[bid] == ch:
                held += 1                   # its write is still running in a carried batch
                continue
            if stop:
                continue                    # past a cap: only carried results are still matched
            if len(pending) >= max_run:
                note("LEGISLATION: hit LEGISLATION_MAX=%d cards; remaining bills retry next run." % max_run)
                stop = True
                continue
            if screened >= screen_max:
                note("LEGISLATION: hit LEGISLATION_SCREEN_MAX=%d; remaining bills retry next run." % screen_max)
                stop = True
                continue
            if time_low():
                continue
            screened += 1
            keep, areas, reason = screen_bill(b, ai, state=state)
            if not keep:
                _dbg("screen dropped %s %s: %s" % (state, b.get("number"), reason))
                # RECORD the drop before deciding anything about it. The reason used to go only to
                # _dbg, so a drop left no trace at all and nothing could audit what was never
                # written down. `brief` is the exact text the screen read, stored so the audit
                # judges the same evidence -- the opinions funnel learned that auditing a reason
                # against a narrower haystack than the model saw produces findings nobody can check.
                drops.append({
                    "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "bill_id": bid, "number": b.get("number") or "", "state": state,
                    "title": (b.get("title") or "")[:300],
                    "status": b.get("status"), "status_date": b.get("status_date") or "",
                    "url": b.get("url") or "", "change_hash": ch,
                    "reason": reason, "brief": _bill_brief(b, state),
                })
                drop_bills[bid] = b
                continue
            detail = bill_detail(b.get("bill_id"), key, fetch=fetch) or b
            # carry the freshest change_hash (the master list's) onto the detail for carding
            if b.get("change_hash"):
                detail["change_hash"] = b.get("change_hash")
            pending.append({"bid": bid, "ch": ch, "detail": detail, "state": state, "areas": areas})

    # ---- RECALL: audit this run's screen drops, and escalate a suspect to the writer ----
    # A drop that survives the audit is recorded seen, exactly as before: settled, never re-screened.
    # A SUSPECT drop is escalated into `pending` instead, so the writer -- the final editor, which
    # reads the full detail and can still decline -- makes the call. That is what terminates the
    # loop: the escalated bill gets a definitive verdict this run either way, so it is never both
    # dropped and locked out, which is the failure this exists to prevent (see RECALL above).
    #
    # Escalations respect max_run, so a pathological audit cannot blow the card budget; anything
    # over the cap is left un-seen and simply comes back next run.
    #
    # A FAILED audit settles nothing either way: the drop is logged recall "error" with the reason
    # and left un-seen, so it is re-screened and re-audited next run -- until RECALL_MAX_FAILS
    # failures, after which it goes to the writer without another audit. A ConfigError stops the
    # pass outright (it would fail identically for every drop left) and leaves the rest un-seen too.
    fails = _recall_failures() if RECALL and drops else {}
    suspect_n = failed_n = escalated_n = late_n = 0
    aborted = ""
    for d in drops:
        bid, ch = d["bill_id"], d["change_hash"]
        if not RECALL:
            d["recall"] = "off"
            seen_updates[bid] = ch
            continue
        n_failed = fails.get((bid, ch), 0)
        if not aborted and n_failed < RECALL_MAX_FAILS and budget.low():
            # Out of step time. Not an audit failure (it does not count toward RECALL_MAX_FAILS):
            # the drop is simply left un-seen, so it is re-screened and audited next run.
            if not late_n:
                note("LEGISLATION: step time is running low; remaining drops are audited next run.")
            late_n += 1
            d["recall"] = "deferred"
            continue
        if aborted:
            suspect, note_txt = None, aborted
        elif n_failed >= RECALL_MAX_FAILS:
            suspect, note_txt = True, "%d earlier audits failed; the writer decides" % n_failed
        else:
            try:
                suspect, note_txt = recall_drop(d, ai)
            except Exception as e:          # only update.ConfigError escapes recall_drop
                aborted = ("recall aborted: %s: %s" % (type(e).__name__, e))[:160]
                suspect, note_txt = None, aborted
                note("LEGISLATION: recall ABORTED (%s); every remaining drop left un-seen." % e)
        if suspect is None:
            failed_n += 1
            d["recall"], d["recall_error"] = "error", note_txt
            continue                        # un-seen: re-screened and re-audited next run
        d["recall"] = "suspect" if suspect else "ok"
        if note_txt:
            d["recall_note"] = note_txt
        if not suspect:
            seen_updates[bid] = ch          # the drop stands: settled, do not re-screen unless it moves
            continue
        if n_failed < RECALL_MAX_FAILS:
            suspect_n += 1                  # a capped drop is escalated, but no auditor called it suspect
        if len(pending) >= max_run:
            d["recall"] = "suspect-deferred"   # un-seen, so it returns next run rather than vanishing
            continue
        # The escalated bill needs the same full detail a screened-relevant bill gets. Fall back to
        # the master-list entry when the detail fetch is unavailable (budget, transient) rather than
        # dropping the escalation: the writer reads what there is, and a bill left unresolved stays
        # un-seen so it returns next run instead of vanishing.
        try:
            detail = bill_detail(int(bid), key, fetch=fetch) or drop_bills.get(bid) or {}
        except (TypeError, ValueError):
            detail = drop_bills.get(bid) or {}
        if not detail:
            d["recall"] = "suspect-unresolved"  # left un-seen deliberately: retry next run
            continue
        if ch:
            detail["change_hash"] = ch
        escalated_n += 1
        d["recall"] = "escalated"
        pending.append({"bid": bid, "ch": ch, "detail": detail, "state": d["state"], "areas": []})
        note("LEGISLATION: recall ESCALATED %s %s to the writer -- %s"
             % (d["state"], d.get("number") or bid, note_txt or "screen drop looks wrong"))
    if drops:
        note("LEGISLATION: recall audited %d screen drop(s), %d failed, %d suspect, %d escalated."
             % (len(drops), failed_n, suspect_n, escalated_n))

    # Carried results discovery confirmed: each is applied to exactly the bill and version it was
    # written for, that version is the bill's current one, and nothing has settled the bill since.
    resumed = []
    # A carried result for a bill discovery did not return this run (its session's master list
    # failed or was skipped, or the bill left the enacted/vetoed list) cannot be checked against the
    # bill's current hash, so it is not applied. It stays carried: the next run collects it again and
    # applies it only if discovery then shows the same version. The carry's age limit bounds it.
    recs = {rec["id"]: rec for rec in ready}
    for entries in carried.values():
        for e in entries:
            tally[e["rec"]][2] += book.recarry(recs[e["rec"]], [e["cid"]])
    for bid, c in confirmed.items():
        it = c["item"]
        tally[c["rec"]][0] += 1
        resumed.append(({"bid": bid, "ch": it["ch"], "detail": dict(it["detail"]), "state": it.get("state")
                         or DEFAULT_STATE, "areas": it.get("areas") or []}, c["verdict"]))
    for rec in ready:
        book.report(rec, *tally[rec["id"]])
    if held:
        note("LEGISLATION: %d bill(s) still in a carried write batch; collected next run." % held)

    # Write pass: one batch job, or the synchronous per-bill path. Same verdict space either way.
    if batch_enabled and pending:
        note("LEGISLATION: batching %d card write(s) (LEGISLATION_BATCH)." % len(pending))
        verdicts = _draft_cards(pending, deadline=budget.deadline(BATCH_SEC), book=book, seen=seen)
    else:
        verdicts = {}
        for p in pending:
            if budget.low():
                verdicts[p["bid"]] = WRITER_ERROR     # out of step time: un-seen, retry next run
                continue
            verdicts[p["bid"]] = write_card(p["detail"], ai, state=p["state"])

    for p, verdict in resumed + [(p, verdicts.get(p["bid"], WRITER_ERROR)) for p in pending]:
        bid, ch, detail, state, areas = p["bid"], p["ch"], p["detail"], p["state"], p["areas"]
        if verdict is WRITER_ERROR:
            continue                        # transient: no seen record, retry next run
        if verdict is None:
            seen_updates[bid] = ch          # writer read it and declined: definitive
            continue
        if not verdict.get("areas") and areas:
            verdict["areas"] = areas        # let the screen's areas fill in if the writer returned none
        card = build_card(detail, verdict, state=state, today=today)
        cards.append(card)
        seen_updates[bid] = ch
        print("  + [%s] %s %s  %s" % (state, card.get("number") or "?", card.get("status") or "?",
                                      (card.get("title") or "")[:60]), flush=True)
    if log_drops(drops):
        _dbg("recorded %d screen drop(s) to %s" % (len(drops), os.path.basename(DROPS_PATH)))
    note("LEGISLATION: screened %d, drafted %d card(s)." % (screened, len(cards)))
    book.announce()
    return cards, notes, seen_updates


# --------------------------------------------------------------------------- #
# State + persistence helpers.                                               #
# --------------------------------------------------------------------------- #
def _load_seen():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        seen = data.get("seen") if isinstance(data, dict) else None
        return seen if isinstance(seen, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def _load_pollstate():
    """Load the LegiScan timing guard state -- {"polls": {opkey: iso}, "sessioncache": {state: [...]}}
    -- from the state file. Missing/malformed keys default to empty so the guard simply never fires
    (every operation reads as stale and is polled), i.e. fail-open to the old always-poll behavior."""
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"polls": {}, "sessioncache": {}}
        polls = data.get("polls")
        scache = data.get("sessioncache")
        return {"polls": polls if isinstance(polls, dict) else {},
                "sessioncache": scache if isinstance(scache, dict) else {}}
    except FileNotFoundError:
        return {"polls": {}, "sessioncache": {}}
    except Exception:
        return {"polls": {}, "sessioncache": {}}


def load_cards():
    try:
        with open(JSON_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except FileNotFoundError:
        return []
    except Exception:
        return []


def save_cards(cards):
    import safeio
    safeio.atomic_write_text(JSON_PATH, json.dumps(cards, ensure_ascii=False, indent=2) + "\n")


def save_seen(seen, today=None, pollstate=None):
    """Persist the seen change_hash map. Stored under a "seen" key (what _load_seen reads) so
    the file can carry run metadata alongside it without touching the lookup shape. When
    `pollstate` is given, its "polls" (opkey -> last-poll ISO) and "sessioncache" (state ->
    raw session list) ride along in the same file so the LegiScan timing guard survives across
    runs; omitting it drops those keys (the guard resets to always-poll, which is safe)."""
    import safeio
    today = (today or datetime.date.today()).isoformat()
    doc = {"seen": seen, "updated": today, "count": len(seen)}
    if pollstate is not None:
        doc["polls"] = pollstate.get("polls", {})
        doc["sessioncache"] = pollstate.get("sessioncache", {})
    safeio.atomic_write_text(
        STATE_PATH,
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n")


def append_log(rec, cap=2000):
    """Append one per-run record to the bounded run log (observability), like the opinion
    pipeline's log. Best-effort: a log failure never fails the run."""
    import safeio
    try:
        lines = []
        try:
            with open(LOG_PATH, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except FileNotFoundError:
            pass
        lines.append(json.dumps(rec, ensure_ascii=False))
        safeio.atomic_write_text(LOG_PATH, "\n".join(lines[-cap:]) + "\n")
    except Exception as e:
        _dbg("log append failed: %s" % e)


def merge_cards(existing, new_cards):
    """Merge new cards into the existing list, keyed on bill_id. A re-carded bill
    (its change_hash moved) replaces its prior card but keeps the original first_seen,
    so a later amendment updates the synopsis without resetting the discovery date.
    Returns (merged, added_count, updated_count), newest status_date first."""
    by_id = {}
    for c in existing:
        if isinstance(c, dict) and c.get("bill_id") is not None:
            by_id[int(c["bill_id"])] = c
    added = updated = 0
    for c in new_cards:
        bid = int(c["bill_id"])
        if bid in by_id:
            c = dict(c, first_seen=by_id[bid].get("first_seen") or c.get("first_seen"))
            updated += 1
        else:
            added += 1
        by_id[bid] = c
    merged = sorted(by_id.values(),
                    key=lambda c: (c.get("status_date") or "", c.get("bill_id") or 0),
                    reverse=True)
    return merged, added, updated


def _pr_body(added, updated, cards):
    """The review-PR body: a person confirms every legislation card before it publishes."""
    lines = ["## Georgia Legislative Watch: newly enacted / vetoed law", "",
             "The watch found Georgia legislation that became law (signed, or allowed to become law "
             "without signature) or was vetoed and is relevant to a civil-litigation practice. "
             "**Every card here is held for your review** — nothing publishes on the machine alone. "
             "Read each against the enrolled bill, edit `legislation.json` on this branch if needed, "
             "and merge to publish.", "",
             "| Bill | Status | Areas | Bill |", "|---|---|---|---|"]
    for c in cards:
        lines.append("| %s | %s | %s | [%s](%s) |" % (
            c.get("number") or "?", c.get("status") or "?",
            ", ".join(c.get("areas") or []) or "—",
            (c.get("title") or "")[:80], c.get("url") or ""))
    lines += ["", "%d new, %d updated." % (added, updated)]
    # Put the lint in front of the reviewer at the moment of review. A card that reports what the
    # STATUTE fails to say is describing a document the writer never saw (see
    # unsourced_silence_claim), and that shape reads as candour -- so it is the least likely thing
    # to catch the eye unaided and the most likely to be believed.
    flagged = [(c, unsourced_silence_claim(c.get("synopsis") or "")) for c in cards]
    flagged = [(c, hits) for c, hits in flagged if hits]
    if flagged:
        lines += ["", "### \u26a0 Check these against the bill first", "",
                  "These cards state what the **bill** does not say. The writer is shown only the "
                  "title and LegiScan's description, never the bill text, so a gap reported this "
                  "way is a claim about a document it did not read -- and it reads as candour, "
                  "which makes it more likely to be believed than caught. Confirm the point really "
                  "is absent from the enrolled bill, or cut the clause.", ""]
        for c, hits in flagged:
            lines.append("- **%s** \u2014 %s" % (c.get("number") or "?",
                                                 ", ".join('"%s"' % h for h in hits)))
    lines += ["", "_AI-drafted summaries; the enrolled bill is the authority._"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    apply = "--apply" in argv
    # Load the LegiScan timing guard here so run() can update it in place and we can persist it
    # below: a re-run inside an operation's min-resolution window must not spend a cache-hit query.
    pollstate = _load_pollstate()
    # run() streams its notes live; do not reprint them here. Production batches the write pass
    # (LEGISLATION_BATCH, default on); LEGISLATION_BATCH=0 is the synchronous rollback.
    # The carried write batches (read on every run; written only by --apply) and this workflow
    # step's time budget, so a slow batch is carried instead of running the job out of time.
    book = watchbatch.CarryBook.load("legislation", persist=apply)
    budget = watchbatch.Budget.for_step("legislation")
    cards, notes, seen_updates = run(pollstate=pollstate, batch_enabled=LEGISLATION_BATCH,
                                     carry=book, budget=budget)

    if apply and not KEY_LEGISCAN:
        # Nothing ran (fail-open no-op); do not touch any file.
        print("LEGISLATION_CONTENT_CHANGED=0")
        return 0

    if apply:
        # Merge new cards into legislation.json (keyed on bill_id, preserving first_seen) and record
        # the seen change_hashes. Persist state on every run (even a no-card run advances seen so a
        # settled non-match is not re-screened); write the PR body only when a card actually changed.
        existing = load_cards()
        merged, added, updated = merge_cards(existing, cards)
        seen = _load_seen()
        seen.update(seen_updates)
        content_changed = bool(added or updated)
        if content_changed:
            save_cards(merged)
        save_seen(seen, pollstate=pollstate)
        book.save()
        append_log({"cards": len(cards), "added": added, "updated": updated,
                    "seen_total": len(seen), "carried": [r["id"] for r in book.carries],
                    "notes": notes})
        pr_path = os.path.join(REPO, "scripts", "pr_body_legislation.md")
        if content_changed:
            import safeio
            safeio.atomic_write_text(pr_path, _pr_body(added, updated, cards))
        # A machine-readable signal for the workflow: did content change (open a PR) or not (skip)?
        print("LEGISLATION_CONTENT_CHANGED=%s" % ("1" if content_changed else "0"))
        print("LEGISLATION: %d added, %d updated; %d bills tracked." % (added, updated, len(seen)))

    if as_json:
        print(json.dumps(cards, ensure_ascii=False, indent=2))
    elif not apply:
        for c in cards:
            print("  %-8s %-8s %s  [%s]" % (c["number"], c["status"],
                                            (c["title"] or "")[:70], ",".join(c["areas"]) or "-"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
