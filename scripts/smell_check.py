#!/usr/bin/env python3
"""smell_check.py -- the weekly report on logged drop REASONS. Free: no model call.

The rejection log (opinions_rejections.jsonl) is the only trace a drop leaves. The daily funnel
audits its own triage drops with a model in the same run (update.py tier 2.5). This script reads the
whole log once a week and reports three things that need no model:

  - unread escalations: triage drops the in-run audit called suspect and sent to the summarizer, but
    whose read never happened (smell_outcome "deferred"). Each comes with a ready-to-paste queue.txt
    line, so a second opinion that was promised is postponed, never lost;
  - unsupported quotes (update.unsupported_quotes): a reason citing a marker that is in neither the
    caption, the docket, nor the stored excerpt -- evidence that does not exist;
  - hedged reasons (update.hedged_reason): a reason that will not commit.

The two lints speak to the REASON, not to the case, so they carry no queue lines. See write_report.

Until 2026-12-25 this job also sent un-audited reasons to the smell model. The owner retired that
pass because no suspect it raised ever became a card (docs/PIPELINE.md, "Standing decision: the
weekly model audit is retired"). The verdicts it wrote ("smell", "smell_note", "smell_outcome":
"review") stay in the log.

It reads the log and never rewrites it. The findings go to scripts/smell_suspects.md, which the
workflow posts to the tracking issue, and to the GitHub step summary.

Env:
  SMELL_STAGES             comma list of log stages the lints read; OVERRIDE only -- the value lives
                           in siteconfig.SMELL_STAGES
  DRY_RUN=1                print and summarize only; do not write the report file

Run directly: `python scripts/smell_check.py`.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update     # noqa: E402  (sys.path shim must run first)
import safeio     # noqa: E402
import siteconfig  # noqa: E402

_STAGES_ENV = os.environ.get("SMELL_STAGES", "")
STAGES  = ([s.strip() for s in _STAGES_ENV.split(",") if s.strip()]
           or list(siteconfig.SMELL_STAGES))   # config file is the source of truth; env overrides for one run
DRY_RUN = os.environ.get("DRY_RUN", "") in ("1", "true", "True", "yes")
OUT     = os.path.join(update.REPO, "scripts", "smell_suspects.md")


def read_log(lines):
    """Parse rejection-log lines, skipping blank and corrupt ones (never machine-written)."""
    parsed = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            parsed.append(json.loads(ln))
        except ValueError:
            continue
    return parsed


def unread_escalations(records):
    """The drops whose promised summarizer read never happened. A drop somebody has since read to the
    bottom is settled (update.audited_to_depth), whatever its smell_outcome still says."""
    return [r for r in records if r.get("smell_outcome") == "deferred"
            and not update.audited_to_depth(r, "full_opinion")]


def queue_line(rec, note):
    """A ready-to-paste queue.txt line forcing this drop past the gate for editor review. Bare
    cluster id (the queue re-derives the court from the docket) + the force flag."""
    return "%s !  # smell: %s -- %s (%s %s)" % (
        rec.get("cluster_id"), note or "suspect reason",
        (rec.get("name") or "").strip(), rec.get("court") or "?", rec.get("date") or "?")


HEDGE_CAP = 40    # rows listed in the hedge section; the count above it is always the full number


def write_report(unread, hedged, quoted=()):
    """Write scripts/smell_suspects.md, the file the workflow surfaces on the tracking issue.

    The sections are INDEPENDENT, and keeping them apart is the point:

      - Unread escalations: a RECALL claim. The case underneath may be recoverable, so each carries a
        queue line.
      - Unsupported quotes and hedged reasons: reason-QUALITY claims only, and deliberately given NO
        queue lines. The 2026-08-29 pass read every hedged drop on issue #293 through the full
        opinions and all six were correct drops, so queueing them would spend an Opus read and an
        editor's attention re-confirming a right answer. What they are evidence of is the screen
        writing reasons it cannot support -- worth fixing at the prompt, not at the queue.

    Written when any section has content, skipped when none does, so the workflow's hashFiles guard
    never opens an issue that says nothing.
    """
    if not unread and not hedged and not quoted:
        return
    L = []
    if unread:
        L += ["## Unread escalations: %d" % len(unread), ""]
        L += ["The funnel's own audit called each of these triage drops suspect and sent it to the "
              "summarizer, but the read never happened (its batch was deferred, or the call failed). "
              "To have it read, paste the line into queue.txt: the `!` forces the case past the "
              "triage gate and the summarizer (the final editor) cards or declines it -- the "
              "editorial PR is still your review gate.", ""]
        for r in unread:
            note = r.get("smell_note")
            L += ["- **%s** (%s %s) -- dropped for: “%s” -- smell: %s"
                  % ((r.get("name") or "").strip(), r.get("court") or "?", r.get("date") or "?",
                     r.get("reason") or "(none)", note or "suspect reason"),
                  "  ```", "  " + queue_line(r, note), "  ```", ""]
    if quoted:
        firm = [r for r in quoted if "evidence" in r]
        prov = [r for r in quoted if "evidence" not in r]
        # Headline the FIRM count, never firm+provisional. A provisional finding is a record whose
        # excerpt was discarded, so the lint compares the quote against a haystack NARROWER than
        # what the model actually saw -- and three spot-checks against the opinions came back TRUE
        # every time (see the note below). Leading with the combined number reported 47 defects
        # where 1 was demonstrable, which is how a lint teaches its reader to discount it.
        L += ["## Unsupported quoted markers: %d firm" % len(firm), ""]
        L += ["A reason that puts a marker in quotes is making a checkable claim about what the "
              "model was shown. These quote something that appears in neither the caption, the "
              "docket, nor the stored excerpt. This is a worse finding than a hedge: a hedge is a "
              "reason that will not commit, an unsupported quote is one that **cites evidence "
              "which does not exist**. The drop itself may still be correct -- most are -- which "
              "is exactly why it cannot be seen from the outcome.", ""]
        # Echoes are called out because they have a DIFFERENT FIX. A misread caption is a model
        # error; a phrase the screen prompt itself supplies in quotes, written back as though it had
        # been observed, is a prompt error -- and it is the majority of this class.
        ech = {r.get("cluster_id"): update.echoed_quotes(
                   r.get("reason"), r.get("name"), r.get("docket"), r.get("evidence"))
               for r in quoted}
        n_ech = sum(1 for v in ech.values() if v)
        if n_ech:
            L += ["**%d of these quote a phrase the screen prompt itself supplies** (marked `ECHO` "
                  "below). Those are not misread captions: the model recited its own instructions "
                  "as observation. Fix them in the prompt, not by re-reading the case." % n_ech, ""]
        for r in firm[:HEDGE_CAP]:
            L += ["- `%s` **%s** (%s %s) -- “%s” -- unsupported: %s%s"
                  % (r.get("cluster_id"), (r.get("name") or "").strip()[:80],
                     r.get("court") or "?", r.get("date") or "?", r.get("reason") or "(none)",
                     ", ".join(repr(q) for q in r.get("unsupported_quote") or []),
                     "  **ECHO**" if ech.get(r.get("cluster_id")) else "")]
        if len(firm) > HEDGE_CAP:
            L += ["- ... and %d more" % (len(firm) - HEDGE_CAP)]
        if prov:
            L += ["", "### %d unverifiable (not findings)" % len(prov), "",
                  "These predate evidence capture, so the excerpt the model actually read was not "
                  "kept and the lint can only check the stored caption and docket -- a strictly "
                  "narrower haystack. **Three were checked against the opinions themselves and all "
                  "three were TRUE markers**, quoted accurately from text the record no longer "
                  "carries:", "",
                  "- `'DR'` -- opinion header reads `LT Case No. 27-2020-DR-2233`; the record keeps "
                  "only the appellate number `5D2025-2554`.",
                  "- `'FC'` -- header reads `Lower Tribunal No. 24-16088-FC-04`; the record's "
                  "docket is `24-16088`, the same number with the `-FC-04` truncated off.",
                  "- `'Executor'` -- the caption in the opinion is *Johnny Brett Gregory v. Cynthia "
                  "Noles Johnson, EXECUTOR*; CourtListener's `case_name` drops the designation.", "",
                  "So treat this count as a **coverage gap, not a defect rate**. It cannot grow: "
                  "every drop logged since evidence capture carries its excerpt and lands in the "
                  "firm section above or nowhere. A rising FIRM count is the signal to act on."]
        L += [""]
    if hedged:
        L += ["## Hedged drop reasons: %d in the log" % len(hedged), ""]
        L += ["Reason quality only -- **not recall claims, and no queue action is wanted.** Each "
              "reason below uses a word the screen prompt bans (`likely`, `appears to be`, "
              "`suggests`, `indicates`); by that prompt's own rule the model was guessing from the "
              "caption and should have passed the case on instead. Every hedged drop read so far has "
              "nonetheless been the right call, so what this measures is an unsupported REASON, not a "
              "lost case. Fix them at the prompt -- do not paste them into queue.txt.", ""]
        for r in hedged[:HEDGE_CAP]:
            L += ["- `%s` **%s** (%s %s) -- “%s” -- hedge: %s"
                  % (r.get("cluster_id"), (r.get("name") or "").strip()[:80],
                     r.get("court") or "?", r.get("date") or "?", r.get("reason") or "(none)",
                     ", ".join(r.get("hedge") or update.hedged_reason(r.get("reason"))))]
        if len(hedged) > HEDGE_CAP:
            L += ["- ... and %d more (see opinions_rejections.jsonl, field `hedge`)"
                  % (len(hedged) - HEDGE_CAP)]
        L += [""]
    open(OUT, "w", encoding="utf-8").write("\n".join(L) + "\n")


def main():
    if not os.path.exists(update.REJECT_PATH):
        print("no rejections log at %s; nothing to report." % update.REJECT_PATH)
        return 0
    with open(update.REJECT_PATH, encoding="utf-8") as f:
        records = read_log(f.read().splitlines())
    # Recomputed over the WHOLE log every run rather than stamped once: the counts stay complete, and
    # stay correct when a lint is tuned or a stage is added.
    in_stage = [r for r in records if r.get("stage") in STAGES]
    unread = unread_escalations(records)
    hedged = [r for r in in_stage if update.hedged_reason(r.get("reason"))]
    quoted = [r for r in in_stage
              if update.unsupported_quotes(r.get("reason"), r.get("name"),
                                           r.get("docket"), r.get("evidence"))]
    lines = ["%d escalation(s) still unread" % len(unread),
             "%d of %d logged %s-stage reason(s) hedge (reason quality, not recall)"
             % (len(hedged), len(in_stage), "/".join(STAGES)),
             "%d quote a marker that is not in the caption, docket or excerpt" % len(quoted)]
    for ln in lines:
        print(ln)
    safeio.step_summary("\n".join(["### Drop-reason report", ""] + ["- " + ln for ln in lines]))
    if (unread or hedged or quoted) and not DRY_RUN:
        write_report(unread, hedged, quoted)
        print("report written to %s." % OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
