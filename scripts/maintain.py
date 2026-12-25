#!/usr/bin/env python3
"""Budget-gated maintenance for the opinions pipeline.

Runs on a daily schedule and spends only idle CourtListener capacity on quality and
self-healing work. Ingestion always wins. Two pieces, plus a CourtListener-free scan of
every card for missing or malformed fields (completeness()):

  1. The golden regression check (CourtListener-free): re-runs the real screen and
     triage tiers against cached opinion text and reports any keeper that would now be
     dropped, or any control that would now be kept. It costs no CourtListener calls and is
     a standing tripwire for a prompt or model change, but it is memoized: a run on which
     nothing the check sends has changed reuses the last real PASS (golden_check's memo, in
     maintain_state.json), and a real run is forced once that pass is
     siteconfig.GOLDEN_CANARY_DAYS old or the last real run regressed. See golden().

  2. A rotating re-validation of already-published cards (the budget-gated trickle):
     re-runs the independent cross-check and completeness check on a small, date-rotated
     slice of cards in opinions.json, to catch a card whose drafted holding reads wrong
     against its own opinion or that omits a separate material holding. It re-fetches each
     card's opinion text once and reuses it for both, so it is the only part that spends
     CourtListener calls, and it runs only when there is comfortable headroom.

Yielding to ingestion, two layers:
  * Soft gate: sum the funnel's cl_calls over the trailing 24h from the pipeline log
    and skip the re-validation when that is at or above a reserve. The log records only
    the funnel's own calls, not the other workflows, so this is a floor, and the
    reserve stays well under the daily ceiling.
  * Hard net: each text fetch runs under a short wall-clock deadline, so a full rolling
    window or a 429 raises RateBudgetExceeded and the slice defers the rest to the next
    run. Maintenance defers, it never fails the run, and it never runs the funnel.

Findings surface, they do not self-edit. A cross-check or completeness flag on a published
card, or a golden regression, goes to the run summary, and the process exits nonzero so the
workflow opens or updates a tracking issue for a person. Nothing here writes opinions.json.

Imports update, so the cross-check, completeness check, text fetch, rate budget, and paths
are the production ones, reused exactly: what runs here is what the funnel runs.
"""
import os
import sys
import json
import time
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update          # production cross-check, text fetch, paths, model config
import cl_rate         # shared CourtListener REST budget (same singleton update uses)
import batch           # Message Batches transport for the re-validation (BATCH below, on by default)
import golden_check    # the regression guard; reused so it tests what the funnel runs
import siteconfig      # repo-owned config: the senior-review switch lives there, not in the Actions UI
import fable_review    # senior review of a flagged PUBLISHED card (advisory; never suppresses a flag)

# Knobs, each overridable by its env var; the defaults are conservative. maintain.yml passes RESERVE,
# SLICE and BATCH_SEC through from repo Variables; the switches live in siteconfig.py.
RESERVE   = int(os.environ.get("OPINIONS_MAINT_RESERVE", "50"))     # trailing-24h funnel cl_calls at or above which the CL re-validation is skipped
SLICE     = int(os.environ.get("OPINIONS_MAINT_SLICE", "3"))        # published cards to re-validate per run
# Printed on the way out when this run found something SUBSTANTIVE -- a golden regression, a
# flagged card, a completeness gap -- as opposed to having crashed. Both exit nonzero, and the
# workflow cannot otherwise tell them apart: a crash is transient and should stop mattering once
# a later run is clean, while a finding is about a specific card and does NOT stop mattering,
# because the next run re-validates a DIFFERENT rotating slice and would auto-close the issue
# without anyone having looked. maintain.yml greps for this exact string; test_maintain.py
# asserts the two agree.
FINDING_MARKER = "MAINTENANCE_FINDING=1"
# Senior review of a flagged published card.
#
# What it buys: the maintenance issue carries only the guard's one-line reason, so acting on a flag
# means pulling the opinion from CourtListener by hand to find the passage that settles it. The
# 2026-08-09 fidelity flag on cluster 10357471 cost exactly that, and the correction it led to was a
# single clause. The opinion text is already fetched and in hand when the flag is raised, so the
# expensive half is already paid for; this spends one Fable call on top.
#
# It cannot make the run quieter. The flag is appended before this is consulted, and the review is
# printed underneath it -- see _senior_review.
#
# THE VALUE LIVES IN siteconfig.py, not as a repo Variable set by hand in the GitHub UI. The repo
# is the master of its own configuration -- the same rule digest.py states for the Resend and
# digest settings -- because a value kept only in the Actions UI is invisible in review, absent
# from git history, and gone the moment the repo is cloned or moved. Secrets are the only thing
# that may live outside the repo, and a boolean switch is not a secret.
# OPINIONS_MAINT_REVIEW still overrides for a one-off run, and it can turn the review OFF as well
# as on, so an override is never a one-way door.
_MR = os.environ.get("OPINIONS_MAINT_REVIEW", "").strip().lower()
MAINT_REVIEW = (_MR in ("1", "on", "true", "yes")) if _MR else bool(siteconfig.MAINT_REVIEW)
FETCH_SEC = int(os.environ.get("OPINIONS_MAINT_FETCH_SEC", "180"))  # per-run wall-clock budget for the slice's fetches; a full window or 429 defers the rest
# Route the slice's guard calls through the 50%-priced Batch API (_revalidate_batch) instead of
# the synchronous consensus guards (revalidate). THE VALUE LIVES IN siteconfig.MAINTAIN_BATCH, on,
# for the reason MAINT_REVIEW's does: it was a repo Variable that maintain.yml passed through as ''
# when unset, so the scheduled run was synchronous and the real setting showed only in the Actions
# UI. maintain.yml no longer sets it. MAINTAIN_BATCH in the environment overrides for one run, in
# both directions: 1/on/true/yes batches, any other non-empty value (0, off) is synchronous.
_MB = os.environ.get("MAINTAIN_BATCH", "").strip().lower()
BATCH     = (_MB in ("1", "true", "yes", "on")) if _MB else bool(siteconfig.MAINTAIN_BATCH)
# The golden check's memo and its canary. A remembered PASS is reused while it is younger than
# GOLDEN_CANARY_DAYS days; a regression, an older pass or a changed key (a model, prompt, effort or
# golden-set change) runs the set for real. 0 runs it every time. The value lives in
# siteconfig.GOLDEN_CANARY_DAYS; OPINIONS_GOLDEN_CANARY_DAYS overrides for one run. The memo is
# its own file, not model-watch's model_watch_state.json: model-watch judges candidates and keeps a
# regression for good, this judges the production pins and never reuses one, and two workflows
# copying one file onto main would overwrite each other. maintain.yml commits it.
_GC = os.environ.get("OPINIONS_GOLDEN_CANARY_DAYS", "").strip()
GOLDEN_CANARY_DAYS = int(_GC) if _GC else int(siteconfig.GOLDEN_CANARY_DAYS)
GOLDEN_MEMO_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "maintain_state.json")
GOLDEN_MEMO_DOC = ("The daily maintenance golden check's remembered verdicts (scripts/maintain.py, "
                   "golden()), keyed like model_watch_state.json by a fingerprint of the models, "
                   "prompts, max_tokens, effort and golden set. Only a pass younger than "
                   "siteconfig.GOLDEN_CANARY_DAYS is reused. Written by maintain.py and committed "
                   "by the maintain workflow; safe to delete (the next run checks for real).")
# Wall-clock budget to wait on the guard batch before deferring the slice. MUST fit the workflow
# timeout (30 min): the golden check + court/feed checks + the FETCH_SEC fetches run first, so this
# leaves comfortable margin. A tiny <=6-request batch almost always ends in a few minutes; on the
# rare slow one this defers the slice gracefully (re-checked next run) rather than risking a hard
# job timeout -- which the old 3300s default (55 min, longer than the whole job) would have caused.
BATCH_SEC = int(os.environ.get("OPINIONS_MAINT_BATCH_SEC", "900"))
REQUIRED_FIELDS = ("cluster_id", "name", "court", "date", "dockets", "disposition",
                   "areas", "url", "synopsis", "why", "first_seen", "precedential")


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _stamp():
    return _now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _summary(text):
    """Append to the Actions run summary, best-effort; a write failure never matters."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception as e:
        print("  . summary write skipped: %s" % e)


def trailing_24h_cl_calls():
    """Sum cl_calls over funnel run records from the last 24h of the pipeline log.

    A floor on real CourtListener usage, since the log records only the funnel's calls,
    used only to decide whether to spend on maintenance, so erring low is safe with a
    conservative reserve. Returns (total_calls, n_runs)."""
    path = update.LOG_PATH
    if not os.path.exists(path):
        return 0, 0
    cutoff = _now() - datetime.timedelta(hours=24)
    total = n = 0
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    ts = datetime.datetime.strptime(
                        rec.get("ts", ""), "%Y-%m-%dT%H:%M:%SZ"
                    ).replace(tzinfo=datetime.timezone.utc)
                except (ValueError, json.JSONDecodeError):
                    continue
                if ts >= cutoff:
                    total += int(rec.get("cl_calls", 0) or 0)
                    n += 1
    except Exception as e:
        print("  . pipeline log read skipped: %s" % e)
    return total, n


def rotating_slice(cards):
    """A deterministic, date-rotated slice of the cards, sorted by cluster_id so the
    order is stable as cards are added. No persisted cursor: the start advances by SLICE
    each UTC day and wraps, so every card is revisited over time. Cards without a
    cluster_id are skipped, since the text fetch needs one."""
    pool = sorted((c for c in cards if c.get("cluster_id")), key=lambda c: c["cluster_id"])
    if not pool:
        return []
    n = len(pool)
    k = min(max(1, SLICE), n)
    epoch_day = int(time.time() // 86400)
    start = (epoch_day * k) % n
    return [pool[(start + i) % n] for i in range(k)]


def _senior_review(card, reason, text):
    """Print a senior review under a flag that has ALREADY been recorded.

    Ordering is the point: every caller appends to `flags` and prints the FLAG line before
    calling this, so no outcome here -- disabled, errored, false-positive, ungrounded quote --
    can reduce what the run reports. The review only ever adds lines beneath a flag that is
    already standing.

    Output goes to stdout because that is what becomes the issue body (maintain.yml tails the
    last 100 lines), which is where a person actually reads the flag. Kept compact for the same
    reason: the tail is a budget shared with the golden-check listing above it.
    """
    if not MAINT_REVIEW:
        return None
    try:
        v = fable_review.review_published(
            card, [reason], text, update.anthropic_json,
            grounded=update._quote_substantiated,  # the house grounding check, injected: fable_review
            model=update.FABLE_MODEL)              # passed in: fable_review imports update only lazily, at call time (update imports it)
    except Exception as e:
        # review_published does not raise, so this is about everything around it -- a renamed
        # update attribute, a missing model constant. The sync caller runs this inside a
        # try/except that decrements `checked` and skips the card, so an escape here would
        # quietly cost a card's re-validation. Belt and braces, in the direction of the flag.
        print("    ~ senior review: unavailable (%s)" % e)
        return None
    if not v.get("available"):
        print("    ~ senior review: %s" % v.get("assessment"))
        return v
    print("    ~ senior review: %s (%s confidence)" % (v["verdict"], v["confidence"]))
    print("      %s" % v["assessment"])
    if v["quote"]:
        print("      opinion says: \"%s\"%s" % (v["quote"], "" if v["grounded"] else
                                                "   [NOT FOUND in the opinion text -- suggestion withheld]"))
    for label, val in (("synopsis", v["suggested_synopsis"]), ("why it matters", v["suggested_why"])):
        if val:
            print("      suggested %s: %s" % (label, val))
    return v


def revalidate(cards):
    """Re-run the per-card guards on the rotating slice. Returns (flags, checked, deferred,
    undecided), where flags is a list of (name, reason) and each reason is prefixed with the guard
    that raised it ("fidelity: ..." for the cross-check, "completeness: ..." for the completeness
    check). The opinion text is fetched once per card and reused by both guards, so adding the
    completeness guard costs model calls but no extra CourtListener calls. Defers cleanly on a
    rate-budget stop.

    A card on which any enabled guard came back "unavailable" is counted in `undecided`, not in
    `checked`, and prints "undecided" rather than "ok": _guard_consensus returns "unavailable"
    precisely so that an undecided card is never stamped clean, and counting it as re-validated
    would do exactly that. A flag the other guard raised on the same card still stands."""
    flags, checked, deferred, undecided = [], 0, 0, 0
    if not update.CROSSCHECK_MODEL and not update.COMPLETENESS_MODEL:
        print("  . both per-card guards disabled (OPINIONS_CROSSCHECK_MODEL and "
              "OPINIONS_COMPLETENESS_MODEL empty); skipping re-validation")
        return flags, checked, deferred, undecided
    if BATCH:
        return _revalidate_batch(cards)
    deadline = time.time() + FETCH_SEC
    for card in rotating_slice(cards):
        name = card.get("name", "(unnamed)")
        try:
            text = update.opinion_text_full({"cluster_id": card["cluster_id"]}, deadline=deadline)
        except cl_rate.RateBudgetExceeded as e:
            deferred += 1
            print("  . rate budget reached; deferring the rest of the slice (%s)" % e)
            break
        if not text:
            print("  . no opinion text fetched for %s; skipping" % name[:50])
            continue
        checked += 1
        raised = unsettled = False
        try:
            if update.CROSSCHECK_MODEL:
                cc = update.crosscheck(name, text, card)
                if cc and cc.get("verdict") == "flag":
                    flags.append((name, "fidelity: " + (cc.get("reason") or "")))
                    print("  FLAG (fidelity) %s: %s" % (name[:50], cc.get("reason") or "")); raised = True
                    _senior_review(card, "fidelity: " + (cc.get("reason") or ""), text)
                elif cc and cc.get("verdict") == "unavailable":
                    print("  . cross-check unavailable for %s" % name[:50]); unsettled = True
            if update.COMPLETENESS_MODEL:
                cp = update.completeness_check(name, text, card)
                if cp and cp.get("verdict") == "flag":
                    flags.append((name, "completeness: " + (cp.get("reason") or "")))
                    print("  FLAG (completeness) %s: %s" % (name[:50], cp.get("reason") or "")); raised = True
                    _senior_review(card, "completeness: " + (cp.get("reason") or ""), text)
                elif cp and cp.get("verdict") == "unavailable":
                    print("  . completeness check unavailable for %s" % name[:50]); unsettled = True
        except update.ConfigError:
            raise                     # a real misconfig must surface, not be swallowed
        except Exception as e:
            # A transient model/network error on one card must not crash the sweep:
            # maintenance defers, it never fails the run. Skip this card, keep going.
            checked -= 1
            print("  . guard error on %s; skipping card (%s)" % (name[:50], e))
            continue
        if unsettled:
            # Undecided is not clean: it must not print "ok" or count toward the re-validated total.
            checked -= 1
            undecided += 1
            print("  undecided %s" % name[:50])
        elif not raised:
            print("  ok   %s" % name[:50])
    return flags, checked, deferred, undecided


def _batch_config_error(e):
    """Whether a batch.BatchError is an operator-fixable failure (a rejected key, or a credit or
    billing refusal) rather than a transient one. The same statuses and wording that
    update.anthropic_json turns into ConfigError on the synchronous path; anything else (a
    transport failure, a 5xx after retries, another 4xx) still defers the slice."""
    if e.status in (401, 403):
        return True
    return e.status == 400 and any(s in str(e).lower() for s in ("credit", "billing", "balance"))


def _revalidate_batch(cards):
    """Batch variant of revalidate (BATCH, on by default). Same (flags, checked, deferred,
    undecided) contract and the same rotating slice, text fetch, defer-on-rate-budget, per-guard
    labeling, and undecided rule -- only the model calls change: instead of a synchronous
    cross-check and completeness per card, it fetches all the slice's texts, submits every guard
    as one Batch API job (billed at 50%), and interprets each result with update.guard_verdict.
    A batch that does not finish within BATCH_SEC defers the whole slice: the job keeps
    running server-side and the next run re-selects and re-submits, so nothing is lost but
    the (already-billed) tokens of that run. The batch path applies the grounding guardrail
    but a single attempt per guard (no consensus) -- see update.guard_verdict."""
    flags, checked, deferred, undecided = [], 0, 0, 0
    deadline = time.time() + FETCH_SEC
    # meta: custom_id -> (kind, name, ground_text, card, opinion_text). The card and text
    # ride along only so a flag raised in the results loop below can be senior-reviewed
    # there; the slice is SLICE cards, so this holds a handful of opinions, not a corpus.
    reqs, meta, picked = [], {}, []
    for card in rotating_slice(cards):
        name = card.get("name", "(unnamed)")
        try:
            text = update.opinion_text_full({"cluster_id": card["cluster_id"]}, deadline=deadline)
        except cl_rate.RateBudgetExceeded as e:
            deferred += 1
            print("  . rate budget reached; deferring the rest of the slice (%s)" % e)
            break
        if not text:
            print("  . no opinion text fetched for %s; skipping" % name[:50])
            continue
        picked.append(name)
        for kind, enabled in (("fidelity", update.CROSSCHECK_MODEL),
                              ("completeness", update.COMPLETENESS_MODEL)):
            if not enabled:
                continue
            body, ground = update.guard_request(kind, name, text, card)
            # custom_id must match ^[a-zA-Z0-9_-]{1,64}$ (the Batch API rejects a colon),
            # so join the cluster id and guard kind with a hyphen.
            cid = "%s-%s" % (card["cluster_id"], kind)
            reqs.append(batch.from_body(cid, body))
            meta[cid] = (kind, name, ground, card, text)
    if not reqs:
        return flags, checked, deferred, undecided

    # One job for the whole slice. The CL fetches above already spent FETCH_SEC of wall clock,
    # so give the batch its own window; on timeout or transport failure, defer the slice.
    try:
        results = batch.run(reqs, deadline=time.time() + BATCH_SEC, label="maintain-batch")
    except batch.BatchTimeout as e:
        print("  . maintenance guard batch %s not finished within the budget; deferring the slice"
              % e.batch_id)
        return flags, checked, deferred + len(picked), undecided
    except batch.BatchError as e:
        if _batch_config_error(e):
            # The synchronous path re-raises update.ConfigError, so a bad key or an empty balance
            # fails the run and files the maintenance issue. Deferring it here instead would turn
            # that into a green run, and with the batch path on by default and the golden check
            # memoized (no model call on most days), nothing else in this job would notice.
            raise update.ConfigError(str(e)) from e
        print("  . maintenance guard batch failed (%s); deferring the slice" % e)
        return flags, checked, deferred + len(picked), undecided

    answered = set()     # custom_ids that came back with a usable verdict
    for cid, res in results.items():
        if cid not in meta:
            # A custom_id we did not submit (should never happen); skip rather than crash --
            # maintenance defers, it never fails the run.
            print("  . batch returned an unknown custom_id %r; skipping" % cid)
            continue
        kind, name, ground, card, text = meta[cid]
        if not res.get("ok"):
            print("  . %s guard unavailable for %s (batch: %s)" % (kind, name[:50], res.get("type")))
            continue
        try:
            r = update.parse_json(res["text"])
        except Exception as pe:
            print("  . %s guard returned unparseable JSON for %s (%s)" % (kind, name[:50], pe))
            continue
        v = update.guard_verdict(kind, r, ground)
        answered.add(cid)
        if v.get("verdict") == "flag":
            reason = "%s: %s" % (kind, v.get("reason") or "")
            flags.append((name, reason))
            print("  FLAG (%s) %s: %s" % (kind, name[:50], v.get("reason") or ""))
            _senior_review(card, reason, text)
    # As in the sync path: a card with any guard that errored, came back unparseable, or never
    # came back at all is undecided, not re-validated.
    unsettled = {card["cluster_id"]: name
                 for cid, (_, name, _, card, _) in meta.items() if cid not in answered}
    for name in unsettled.values():
        print("  undecided %s" % name[:50])
    undecided = len(unsettled)
    return flags, len(picked) - undecided, deferred, undecided


def completeness(cards):
    """Field-integrity scan of published cards (CourtListener-free). Flags any card missing a
    required field, carrying an empty areas/dockets list, or holding an unparseable date. The
    funnel always populates these, so a flag means a regression, a schema drift, or a bad manual
    edit. Surfaces; does not self-edit."""
    issues = []
    for c in cards:
        nm = (c.get("name") or "?")[:60]
        missing = [k for k in REQUIRED_FIELDS if not c.get(k)]
        if missing:
            issues.append((nm, "missing " + ", ".join(missing)))
            continue
        if not isinstance(c.get("areas"), list) or not c["areas"]:
            issues.append((nm, "empty areas"))
        if not isinstance(c.get("dockets"), list) or not c["dockets"]:
            issues.append((nm, "empty dockets"))
        try:
            datetime.date.fromisoformat(c["date"])
        except Exception:
            issues.append((nm, "unparseable date %r" % c.get("date")))
    return issues


def golden():
    """The golden regression check through golden_check's memo, with a canary. Returns 0 (clean)
    or 1 (a keeper would now drop, or a control would now keep), like golden_check.check().

    It used to call check() every day, a screen, pretriage and triage call for each of the ~30
    golden cases, for the same answer: nothing it depends on had changed. Now a remembered PASS
    under the same key -- the request bodies the check sends (model ids, prompts, max_tokens,
    effort) and the golden set -- is reused with no model calls, and a real run happens when the
    key changes, when the last real run regressed (never reused as a pass), and once the pass is
    GOLDEN_CANARY_DAYS old, which still catches a change the key cannot see (the same model id
    served differently, or a change in how update.py reads an answer) within a week. A real run's
    verdict, pass or regression, is written to GOLDEN_MEMO_PATH for maintain.yml to commit. A
    ConfigError or a crash in the check propagates exactly as before: nothing is remembered, and
    the run fails as an error."""
    return golden_check.run_memoized("check", golden_check.check, path=GOLDEN_MEMO_PATH,
                                     canary_days=GOLDEN_CANARY_DAYS, doc=GOLDEN_MEMO_DOC)


def main():
    if not update.KEY:
        print("ERROR: ANTHROPIC_API_KEY is not set.")
        sys.exit(1)

    # 1. Golden regression check (CourtListener-free), memoized with a canary (see golden()).
    #    It writes its own run-summary section and returns 0 (clean) or 1 (a keeper would now
    #    drop or a control would now keep).
    print("== golden regression check ==")
    gc_rc = golden()

    # 1b. Card completeness scan (CourtListener-free, runs every time). Catches a published
    #     card that lost a required field, or carries an empty areas/dockets list or a bad date.
    print("\n== published-card completeness ==")
    cards = json.load(open(update.JSON_PATH, encoding="utf-8")) if os.path.exists(update.JSON_PATH) else []
    comp_issues = completeness(cards)
    if comp_issues:
        print("  %d card(s) with completeness gaps:" % len(comp_issues))
        for nm, why in comp_issues:
            print("    - %s: %s" % (nm, why))
        _summary("\n### Card completeness %s\n\n" % _stamp()
                 + "".join("- GAP: %s (%s)\n" % (nm, why) for nm, why in comp_issues))
    else:
        print("  all %d card(s) complete" % len(cards))

    # 2. Budget-gated re-validation of published cards.
    print("\n== published-card re-validation ==")
    used, n_runs = trailing_24h_cl_calls()
    flags = []
    if used >= RESERVE:
        reason = ("skipped: the funnel used %d CourtListener call(s) in the last 24h across %d run(s), "
                  "at or above the reserve of %d, so the budget is left for ingestion"
                  % (used, n_runs, RESERVE))
        print("  . " + reason)
        _summary("\n### Opinions maintenance %s\n\n- re-validation %s" % (_stamp(), reason))
    else:
        flags, checked, deferred, undecided = revalidate(cards)
        line = ("re-validated %d published card(s), %d flag(s), %d undecided, %d deferred to the "
                "next run; funnel CourtListener calls in the last 24h: %d (reserve %d); this run: %d"
                % (checked, len(flags), undecided, deferred, used, RESERVE, cl_rate.PACER.calls))
        print("  . " + line)
        body = "\n### Opinions maintenance %s\n\n- %s\n" % (_stamp(), line)
        for nm, rs in flags:
            body += "- FLAG: %s (%s)\n" % (nm, rs)
        _summary(body)

    # Exit nonzero only when a person should look: a golden regression or a published-card
    # flag. A deferral, a budget skip, or an undecided card is normal operation and exits clean;
    # the undecided count is in the summary line, and the card comes round again on the rotation.
    # The workflow's failure step opens or updates the maintenance issue.
    #
    # The marker distinguishes "found something" from "fell over". An uncaught exception exits
    # nonzero WITHOUT printing it, so its absence on a failed run means the run really did
    # break -- and that is the only case the workflow may auto-close later, since a crash is
    # transient while a card flag survives until the card is dealt with.
    substantive = bool(gc_rc or flags or comp_issues)
    if substantive:
        print(FINDING_MARKER)
    sys.exit(1 if substantive else 0)


if __name__ == "__main__":
    main()
