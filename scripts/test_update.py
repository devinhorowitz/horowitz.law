#!/usr/bin/env python3
"""Self-tests for scripts/update.py. Standard library only; no network and no API key.

Covers the guards, the docket and party-token dedup, the batched drafting, triage and guard phases,
the batch carry-over, the since floor and the scan-status output. It began with crosscheck()'s two
false-flag guardrails, added after the 2026-06-28
maintenance run failed on a cross-check flag whose premise the model invented (the
Barnor-Cooper card, cluster 10862301): a "temporary substitute car because of mechanical
issues" rationale the card never stated. The fixture below mirrors that card's shape so the
regression is pinned without depending on the live opinions.json.

It stubs update.anthropic_json, so it makes no Anthropic and no CourtListener calls. CI runs
it in the smoke job; run it directly to check a change:

  python scripts/test_update.py        # prints each case; exits nonzero on any failure
"""
import contextlib
import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import update  # after sys.path, mirroring the other scripts' import-by-sibling-name pattern


# A synthetic card mirroring the 2026-06-28 Barnor-Cooper false positive. Built here on purpose,
# not loaded from opinions.json, so the regression stays pinned even if that card is edited or pruned.
CARD = {
    "name": "Insurer v. Claimant (fixture mirroring the 2026-06-28 Barnor-Cooper false positive)",
    "areas": ["coverage", "auto"],
    "disposition": "reversed",
    "synopsis": (
        "The Court of Appeals reversed the denial of summary judgment to the insurers in a UM claim, "
        "holding the claimant was not entitled to UM benefits: the borrowed vehicle was not a "
        "\"temporary substitute car\" because the scheduled vehicle it would have replaced had been "
        "sold, and the named-insured LLC is a separate legal entity from its members and managers."
    ),
    "why": (
        "Reads the temporary-substitute and named-insured provisions strictly: a borrowed vehicle is "
        "not a temporary substitute once the scheduled car it would replace has been sold."
    ),
}
OPINION = "FULL OPINION TEXT (stubbed; the test never sends it to a model)."

# A span copied verbatim from the fixture synopsis: a flag quoting this is substantiated.
REAL_QUOTE = "the named-insured LLC is a separate legal entity from its members and managers"
# The invented rationale from the real failure: absent from the summary, so a flag quoting it is dismissed.
FAB_QUOTE = "the borrowed vehicle was a temporary substitute car because of mechanical issues with the Dodge Caravan"


class Stub:
    """Scripted stand-in for update.anthropic_json. Each call returns the next item; an Exception
    item is raised; a call past the end fails the test, which catches an unexpected re-ask."""

    def __init__(self, seq):
        self.seq = list(seq)
        self.calls = 0

    def __call__(self, body, label=None):
        i = self.calls
        self.calls += 1
        if i >= len(self.seq):
            raise AssertionError("crosscheck over-called: attempt %d, only %d scripted" % (i + 1, len(self.seq)))
        item = self.seq[i]
        if isinstance(item, Exception):
            raise item
        return item


def match():
    return {"verdict": "match", "quote": "", "reason": "ok"}


def flag(quote, reason="misstates the holding"):
    return {"verdict": "flag", "quote": quote, "reason": reason}


# (label, scripted responses, OPINIONS_CROSSCHECK_TRIES, expected verdict, expected calls,
#  expected flag_count, substring the reason must contain). None means "do not assert".
CASES = [
    # Clean card: every roll matches. Verdict match; early-exit once a majority has cleared.
    ("clean_match", [match()] * 5, 3, "match", 2, 0, None),
    # The 2026-06-28 regression: a flag whose quoted premise is not in the summary is dismissed.
    ("fabricated_premise_dismissed", [flag(FAB_QUOTE)] * 3, 3, "match", 2, 0, None),
    # A genuine, substantiated flag confirmed by consensus: verdict flag, quote folded into the reason.
    ("substantiated_unanimous", [flag(REAL_QUOTE)] * 3, 3, "flag", 2, 2, REAL_QUOTE),
    # A substantiated flag on only a minority of rolls is noise: cleared.
    ("substantiated_minority", [flag(REAL_QUOTE), match(), match()], 3, "match", 3, 1, None),
    # A substantiated flag on a majority of rolls stands.
    ("substantiated_majority", [flag(REAL_QUOTE), match(), flag(REAL_QUOTE)], 3, "flag", 3, 2, None),
    # Every attempt errors: fail-open to unavailable so the card still surfaces for a manual look.
    ("all_errors_unavailable", [RuntimeError("boom")] * 3, 3, "unavailable", 3, None, None),
    # Consensus off (tries=1) but grounding on: a substantiated flag stands.
    ("tries1_substantiated_flag", [flag(REAL_QUOTE)], 1, "flag", 1, 1, REAL_QUOTE),
    # Consensus off, fabricated quote: still dismissed by grounding.
    ("tries1_fabricated_dismissed", [flag(FAB_QUOTE)], 1, "match", 1, 0, None),
    # A too-short quote does not substantiate a flag.
    ("short_quote_dismissed", [flag("is")] * 3, 3, "match", 2, 0, None),
    # An error then two substantiated flags: 2 of the 3 BUDGETED attempts flagged, a real majority.
    ("error_then_two_flags", [RuntimeError("x"), flag(REAL_QUOTE), flag(REAL_QUOTE)], 3, "flag", 3, 2, None),

    # --- the denominator, added 2026-08-23 after a false flag reached a published card ---
    # THE REGRESSION ITSELF: attempts 1 and 3 lost (Gemini v. Zurich lost them to a max_tokens
    # truncation), leaving one roll that flagged. Resolving on attempts-that-returned made that
    # 1-of-1, a "majority", and the outlier stood alone against a card that was right. It is 1 of 3
    # budgeted, no majority, so the verdict is unavailable: undecided and surfaced, not asserted.
    ("two_errors_one_flag_is_undecided",
     [RuntimeError("x"), flag(REAL_QUOTE), RuntimeError("x")], 3, "unavailable", 3, 1, "no majority"),
    # The same shortfall on the clean side must not resolve either. One surviving clear is not the
    # consensus the budget promised, and stamping the card "match" would assert a check that did not
    # happen -- the silent-green shape this guard exists to prevent.
    ("two_errors_one_match_is_undecided",
     [RuntimeError("x"), match(), RuntimeError("x")], 3, "unavailable", 3, 0, "no majority"),
    # One attempt lost and the survivors split 1-1: genuinely undecided, so neither side wins.
    ("one_error_split_is_undecided",
     [RuntimeError("x"), flag(REAL_QUOTE), match()], 3, "unavailable", 3, 1, "no majority"),
    # The rule must not fire when nothing was lost: 1 flag of 3 attempts all made is ordinary noise,
    # cleared as before. Otherwise every minority flag would escalate to a human instead of resolving.
    ("full_budget_minority_still_clears",
     [flag(REAL_QUOTE), match(), match()], 3, "match", 3, 1, None),
]


def run_case(label, seq, tries, verdict, calls, flag_count, reason_has):
    update.anthropic_json = Stub(seq)
    update.CROSSCHECK_TRIES = tries
    r = update.crosscheck(CARD["name"], OPINION, CARD)
    made = update.anthropic_json.calls
    assert isinstance(r, dict), "%s: result is not a dict" % label
    assert r["verdict"] in ("match", "flag", "unavailable"), "%s: bad verdict %r" % (label, r["verdict"])
    assert isinstance(r.get("reason", ""), str), "%s: reason is not a string" % label
    assert r["verdict"] == verdict, "%s: verdict %r != %r (%r)" % (label, r["verdict"], verdict, r)
    if calls is not None:
        assert made == calls, "%s: made %d calls, expected %d" % (label, made, calls)
    if flag_count is not None:
        assert r.get("flag_count") == flag_count, "%s: flag_count %r != %r" % (label, r.get("flag_count"), flag_count)
    if reason_has is not None:
        assert reason_has in r.get("reason", ""), "%s: reason lacks %r (%r)" % (label, reason_has, r.get("reason"))
    print("  ok  %-32s verdict=%-11s calls=%s flag_count=%s" % (label, r["verdict"], made, r.get("flag_count")))


def test_substantiation_helper():
    drafted = "Holding 1 (areas: coverage, auto)\nSynopsis: %s\nWhy it matters: %s" % (CARD["synopsis"], CARD["why"])
    assert update._quote_substantiated(REAL_QUOTE, drafted), "verbatim span should substantiate"
    assert update._quote_substantiated(
        '  "The Named-Insured LLC   is a SEPARATE legal entity from its members and managers"  ', drafted
    ), "wrapping quotes, case, and extra whitespace should still substantiate"
    assert not update._quote_substantiated(FAB_QUOTE, drafted), "an invented premise should not substantiate"
    assert not update._quote_substantiated("", drafted), "empty quote should not substantiate"
    assert not update._quote_substantiated("   ", drafted), "whitespace quote should not substantiate"
    print("  ok  substantiation helper (presence, normalization, empties)")


# --- completeness_check: the same guardrails, with the grounding source flipped to the opinion ---
# The opinion fixture states a separate material holding verbatim; a completeness flag must quote it.
COMP_OPINION = (
    "The trial court granted summary judgment to the defendant and we affirm. The record does not "
    "show the premises were in a hazardous condition. The court further held that the plaintiff's "
    "claim was independently barred because the statute of limitations had run before suit was filed."
)
COMP_REAL = "the plaintiff's claim was independently barred because the statute of limitations had run before suit was filed"
COMP_FAB = "the court awarded treble damages and attorney fees under the civil RICO count"


def complete():
    return {"verdict": "complete", "quote": "", "reason": "ok"}


def cflag(quote, reason="omits a material holding"):
    return {"verdict": "flag", "quote": quote, "reason": reason}


CASES_COMP = [
    # Clean card: every roll says complete. Verdict complete; early-exit once a majority has cleared.
    ("comp_clean_complete", [complete()] * 5, 3, "complete", 2, 0, None),
    # An invented omission whose quoted holding is not in the opinion is dismissed.
    ("comp_fabricated_omission_dismissed", [cflag(COMP_FAB)] * 3, 3, "complete", 2, 0, None),
    # A real omission quoting the opinion, confirmed by consensus: verdict flag, quote folded into reason.
    ("comp_substantiated_unanimous", [cflag(COMP_REAL)] * 3, 3, "flag", 2, 2, COMP_REAL),
    # A substantiated flag on only a minority of rolls is noise: cleared.
    ("comp_substantiated_minority", [cflag(COMP_REAL), complete(), complete()], 3, "complete", 3, 1, None),
    # A substantiated flag on a majority of rolls stands.
    ("comp_substantiated_majority", [cflag(COMP_REAL), complete(), cflag(COMP_REAL)], 3, "flag", 3, 2, None),
    # Every attempt errors: fail-open to unavailable so the card still surfaces.
    ("comp_all_errors_unavailable", [RuntimeError("boom")] * 3, 3, "unavailable", 3, None, None),
    # Consensus off (tries=1) but grounding on: a substantiated flag stands.
    ("comp_tries1_substantiated_flag", [cflag(COMP_REAL)], 1, "flag", 1, 1, COMP_REAL),
    # Consensus off, invented omission: still dismissed by grounding.
    ("comp_tries1_fabricated_dismissed", [cflag(COMP_FAB)], 1, "complete", 1, 0, None),
    # The denominator rule applies to this half too -- both guards share _guard_consensus, and a
    # completeness flag that stands alone because the other attempts were lost is just as unproven.
    ("comp_two_errors_one_flag_is_undecided",
     [RuntimeError("x"), cflag(COMP_REAL), RuntimeError("x")], 3, "unavailable", 3, 1, "no majority"),
    ("comp_two_errors_one_complete_is_undecided",
     [RuntimeError("x"), complete(), RuntimeError("x")], 3, "unavailable", 3, 0, "no majority"),
]


def run_comp_case(label, seq, tries, verdict, calls, flag_count, reason_has):
    update.anthropic_json = Stub(seq)
    update.COMPLETENESS_TRIES = tries
    r = update.completeness_check(CARD["name"], COMP_OPINION, CARD)
    made = update.anthropic_json.calls
    assert isinstance(r, dict), "%s: result is not a dict" % label
    assert r["verdict"] in ("complete", "flag", "unavailable"), "%s: bad verdict %r" % (label, r["verdict"])
    assert isinstance(r.get("reason", ""), str), "%s: reason is not a string" % label
    assert r["verdict"] == verdict, "%s: verdict %r != %r (%r)" % (label, r["verdict"], verdict, r)
    if calls is not None:
        assert made == calls, "%s: made %d calls, expected %d" % (label, made, calls)
    if flag_count is not None:
        assert r.get("flag_count") == flag_count, "%s: flag_count %r != %r" % (label, r.get("flag_count"), flag_count)
    if reason_has is not None:
        assert reason_has in r.get("reason", ""), "%s: reason lacks %r (%r)" % (label, reason_has, r.get("reason"))
    print("  ok  %-32s verdict=%-11s calls=%s flag_count=%s" % (label, r["verdict"], made, r.get("flag_count")))


# --- docket-aware duplicate guard (pure functions; no model or network calls) ---
CASES_DEDUP = [
    # (label, courtA, dateA, docketsA, nameA, courtB, dateB, docketsB, nameB, same_case?)
    # A corrected opinion republished under a new cluster: same court, same docket, later date.
    ("revision_shared_docket_diff_date", "ctapp", "2026-03-01", ["A26A0526"], "Smith v. Jones",
     "ctapp", "2026-04-15", "A26A0526", "Smith v. Jones", True),
    # A split-docket twin of one consolidated appeal: same court and day, dockets differ, parties match.
    ("split_docket_twin_same_day", "ctapp", "2026-03-01", ["A26A0526"], "Barnor-Cooper v. Acme Roofing",
     "ctapp", "2026-03-01", "A26A0550", "Acme Roofing v. Barnor-Cooper", True),
    # A genuine repeat appearance at a higher court is NOT a duplicate: the court differs.
    ("higher_court_repeat_diff_court", "ctapp", "2026-03-01", ["A26A0526"], "Smith v. Jones",
     "scotga", "2026-06-01", "S26G0010", "Smith v. Jones", False),
    # Same court and day but only one shared distinctive token: not enough to merge.
    ("one_shared_token_same_day", "ctapp", "2026-03-01", ["X100"], "Washington v. Lincoln Apartments",
     "ctapp", "2026-03-01", ["X200"], "Washington v. Jefferson Holdings", False),
    # Same parties, no docket signal, different day: too little to merge, kept separate.
    ("same_parties_diff_day_no_docket", "ctapp", "2026-03-01", [], "Barnor-Cooper v. Acme Roofing",
     "ctapp", "2026-05-01", [], "Barnor-Cooper v. Acme Roofing", False),
    # Unrelated cases decided the same day: no shared docket or parties.
    ("unrelated_same_day", "ctapp", "2026-03-01", ["A1234"], "Alpha v. Beta",
     "ctapp", "2026-03-01", ["C5678"], "Gamma v. Delta", False),
]


def run_dedup_case(label, ca, da, ka, na, cb, db, kb, nb, expected):
    a = update._dup_sig(ca, da, ka, na)
    b = update._dup_sig(cb, db, kb, nb)
    got = update._same_case(a, b)
    assert got == expected, "%s: _same_case=%r expected %r" % (label, got, expected)
    assert update._same_case(b, a) == expected, "%s: relation is not symmetric" % label
    print("  ok  %-34s same_case=%s" % (label, got))


def _guard_log(fn, seq, tries, tries_attr):
    """Run one guard with scripted responses and return (verdict, captured stdout)."""
    import contextlib
    prev_json, prev_tries = update.anthropic_json, getattr(update, tries_attr)
    update.anthropic_json = Stub(seq)
    setattr(update, tries_attr, tries)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            if fn is update.crosscheck:
                r = fn(CARD["name"], OPINION, CARD)
            else:
                r = fn(CARD["name"], COMP_OPINION, CARD)
    finally:
        update.anthropic_json = prev_json
        setattr(update, tries_attr, prev_tries)
    return r["verdict"], buf.getvalue()


def test_guard_log_distinguishes_a_standing_flag():
    """A CONFIRMED flag must never print the line that dismisses one.

    The verdict logic was always right -- _guard_consensus confirms on a majority of the BUDGET,
    so 2 of 3 stands. The report was not: the print branch was a bare `elif flags`, which fires
    on the confirmed path too. Every standing finding in issue #302 carried "NOT CONFIRMED ...
    clearing as noise" on the line above it, and six real defects on published cards were read as
    noise for two weeks. This asserts on the STDOUT, because the bug was invisible to every test
    that only checked the returned verdict."""
    cases = [
        # (label, guard, tries-attr, scripted responses, tries, verdict, must appear, must NOT appear)
        ("fidelity flag stands (2 of 3)", update.crosscheck, "CROSSCHECK_TRIES",
         [flag(REAL_QUOTE), match(), flag(REAL_QUOTE)], 3, "flag", "CONFIRMED", "NOT CONFIRMED"),
        ("fidelity flag stands (unanimous)", update.crosscheck, "CROSSCHECK_TRIES",
         [flag(REAL_QUOTE)] * 3, 3, "flag", "CONFIRMED", "NOT CONFIRMED"),
        ("fidelity minority is noise", update.crosscheck, "CROSSCHECK_TRIES",
         [flag(REAL_QUOTE), match(), match()], 3, "match", "NOT CONFIRMED", None),
        ("completeness flag stands (2 of 3)", update.completeness_check, "COMPLETENESS_TRIES",
         [cflag(COMP_REAL), complete(), cflag(COMP_REAL)], 3, "flag", "CONFIRMED", "NOT CONFIRMED"),
        ("completeness minority is noise", update.completeness_check, "COMPLETENESS_TRIES",
         [cflag(COMP_REAL), complete(), complete()], 3, "complete", "NOT CONFIRMED", None),
    ]
    for label, fn, attr, seq, tries, want, must, must_not in cases:
        verdict, out = _guard_log(fn, seq, tries, attr)
        assert verdict == want, "%s: verdict %r != %r" % (label, verdict, want)
        assert must in out, "%s: stdout lacks %r\n%s" % (label, must, out)
        if must_not:
            assert must_not not in out, (
                "%s: a standing flag printed the dismissal line %r\n%s" % (label, must_not, out))
        # A confirmed flag must also name the budget, so the reader can check the majority itself.
        if want == "flag":
            assert "budgeted" in out, "%s: confirmed line omits the budget\n%s" % (label, out)
    # An unavailable verdict prints neither consensus line: nothing was decided either way.
    verdict, out = _guard_log(update.crosscheck, [RuntimeError("x"), flag(REAL_QUOTE), RuntimeError("x")],
                              3, "CROSSCHECK_TRIES")
    assert verdict == "unavailable", verdict
    assert "CONFIRMED" not in out, "an undecided guard must not claim a verdict\n%s" % out
    print("  ok  guard log distinguishes a standing flag from a cleared one (6 cases)")


def test_guard_log_keeps_unconfirmed_reason():
    """A grounded flag that consensus does not stand up must still leave its reason and quote in
    the log. The NOT CONFIRMED and no-majority lines printed only counts, so a 1-of-3 fidelity flag
    on a card that later proved to misstate the facts was unrecoverable: the one attempt that saw
    the defect had said what it was, and nothing kept it."""
    why = "card says the LLC sold the scheduled car but the opinion says a member sold it"
    why_c = "omits the independent statute-of-limitations holding in civil procedure"
    cases = [
        # (label, guard, tries-attr, scripted responses, tries, verdict, reason, quote, consensus line)
        ("fidelity minority", update.crosscheck, "CROSSCHECK_TRIES",
         [flag(REAL_QUOTE, why), match(), match()], 3, "match", why, REAL_QUOTE, "NOT CONFIRMED"),
        ("fidelity no majority", update.crosscheck, "CROSSCHECK_TRIES",
         [RuntimeError("x"), flag(REAL_QUOTE, why), RuntimeError("x")], 3, "unavailable", why, REAL_QUOTE,
         "no majority"),
        ("completeness minority", update.completeness_check, "COMPLETENESS_TRIES",
         [cflag(COMP_REAL, why_c), complete(), complete()], 3, "complete", why_c, COMP_REAL, "NOT CONFIRMED"),
        ("completeness no majority", update.completeness_check, "COMPLETENESS_TRIES",
         [RuntimeError("x"), cflag(COMP_REAL, why_c), RuntimeError("x")], 3, "unavailable", why_c, COMP_REAL,
         "no majority"),
    ]
    for label, fn, attr, seq, tries, want, reason, quote, line in cases:
        verdict, out = _guard_log(fn, seq, tries, attr)
        assert verdict == want, "%s: verdict %r != %r" % (label, verdict, want)
        assert line in out, "%s: stdout lacks the consensus line %r\n%s" % (label, line, out)
        assert reason in out, "%s: the unconfirmed flag's reason was not printed\n%s" % (label, out)
        assert quote[:120] in out, "%s: the unconfirmed flag's quote was not printed\n%s" % (label, out)
    # A confirmed flag already carries its reason in the verdict; it is not "unconfirmed".
    verdict, out = _guard_log(update.crosscheck, [flag(REAL_QUOTE, why)] * 3, 3, "CROSSCHECK_TRIES")
    assert verdict == "flag", verdict
    assert "unconfirmed flag" not in out, "a standing flag printed as unconfirmed\n%s" % out
    print("  ok  guard log keeps an unconfirmed flag's reason and quote (5 cases)")


def test_crosscheck_why_carveout():
    """The fidelity guard must not report the EDITOR'S relevance line as a misstatement of the
    holding -- while still catching a fact about THIS case that the opinion does not support.

    Of the four live fidelity flags standing on issue #302, three were false positives of exactly
    this shape, verified against the sources: SMG Constr. Servs. v. Cook's "the decision the Mejia
    panel applied" (Mejia does say Cook "is particularly applicable to this case"), Giles v.
    Greenhouse Apartments' SB 68 era note (this repo's own doctrine, and the Richardson v. Thunder
    card states it sourced to a court), and Monsanto v. Durnell's Eleventh Circuit impact note (the
    Court does cite Carson v. Monsanto). The fourth, Mejia's red tape, was real -- the opinion places
    the red-taped "Danger" X's AFTER the fall the card attached them to -- so the carve-out must not
    swallow it.

    Pins the INSTRUCTION, like test_screen_caption_rule: a prompt fix can only be guarded by
    asserting the prompt still carries it. Fails if the carve-out is edited back out, and fails if
    it is widened into a blanket excuse for unsupported facts."""
    p = update.CROSSCHECK_SYSTEM
    # The carve-out itself, scoped to the relevance line and to the editor as its author.
    for phrase in ('"Why it matters"', "EDITOR'S", "NOT a fidelity defect",
                   "NOT by itself a", "a later decision that applied it"):
        assert phrase in p, "cross-check prompt lost the Why-it-matters carve-out: %r" % phrase
    # The limit on it: facts about THIS case are still checked wherever they appear, so the one
    # real defect in that batch would still be caught.
    for phrase in ("WHEREVER", "sequence of events", "imported from somewhere else"):
        assert phrase in p, "carve-out widened past context into facts about the case: %r" % phrase
    # The original scope must survive; the carve-out narrows what counts, it does not replace it.
    for phrase in ("misstates the holding", "overstates how broadly",
                   "gets the disposition or who prevailed backwards"):
        assert phrase in p, "cross-check prompt lost its original flag ground: %r" % phrase
    # The completeness guard is a different question (omission, not import) and must not have
    # acquired the carve-out: an omitted holding is omitted whoever was speaking.
    assert '"Why it matters"' not in update.COMPLETENESS_SYSTEM, (
        "the completeness guard must not exempt the relevance line; it checks omissions")
    print("  ok  cross-check prompt carries the Why-it-matters carve-out, and its limit")


def test_docket_set():
    assert update._docket_set("A26A0526, A26A0550") == {"A26A0526", "A26A0550"}, "comma split"
    assert update._docket_set(["No. 21-1234"]) == {"21-1234"}, "list and No. prefix dropped"
    assert update._docket_set("") == set(), "empty string"
    assert update._docket_set(["A1", "and", "S24G0123"]) == {"S24G0123"}, "short token and noise dropped"
    print("  ok  docket-set normalization (split, noise, empties)")


def test_draft_pending():
    """The tier-3 summarize-batch orchestration (OPINIONS_BATCH, update._draft_pending): result
    mapping by custom_id, the ok / errored-line / unparseable-body / whole-batch-defer branches, and
    the drafted (evaluated) set it returns. Stubs batch.run, so it exercises the real summarize_request
    + batch.from_body request building with no network."""
    print("tier-3 summarize batch (_draft_pending):")
    pend = [{"cid": c, "r": {}, "name": nm, "court_id": "ga", "docket": "A%d" % c,
             "date_filed": "2026-07-0%d" % i, "text": "t%d" % c, "note": "", "cl_status": "published"}
            for i, (c, nm) in enumerate([(111, "A v. B"), (222, "C v. D"), (333, "E v. F")], 1)]
    real_run = update.batch.run
    finished = []

    def finish_fn(v, p):
        finished.append((p["cid"], v))

    def mixed_run(reqs, deadline=None, interval=20.0, label="batch", **_kw):
        assert sorted(rq["custom_id"] for rq in reqs) == ["summarize-111", "summarize-222", "summarize-333"], \
            [rq["custom_id"] for rq in reqs]
        return {"summarize-111": {"ok": True, "text": '{"relevant": true, "significance": "high"}',
                                  "stop_reason": "end_turn"},
                "summarize-222": {"ok": False, "type": "errored", "error": "x"},
                "summarize-333": {"ok": True, "text": "not json {{{", "stop_reason": "end_turn"}}
    update._PENDING_BATCHES.clear(); update._RESUME_BATCHES.clear()
    update.batch.run = mixed_run
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            drafted = update._draft_pending(pend, deadline=123.0, finish_fn=finish_fn)
    finally:
        update.batch.run = real_run
    assert drafted == {111}, drafted
    assert finished == [(111, {"relevant": True, "significance": "high"})], finished
    log = buf.getvalue()
    assert "! undrafted: 222 C v. D (summarize batch: result errored)" in log, log
    assert "! undrafted: 333 E v. F (summarize batch: unparseable draft" in log, log
    assert update._PENDING_BATCHES == {}, update._PENDING_BATCHES     # collected: nothing carried
    print("  ok  ok line drafts+finishes; errored and unparseable lines are logged undrafted (retry next run)")

    for name, exc in (("timeout", update.batch.BatchTimeout("bid", "still running")),
                      ("transport error", update.batch.BatchError("submit failed"))):
        finished.clear()

        def raiser(reqs, deadline=None, interval=20.0, label="batch", _e=exc, **_kw):
            raise _e
        update.batch.run = raiser
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                drafted = update._draft_pending(pend, deadline=123.0, finish_fn=finish_fn)
        finally:
            update.batch.run = real_run
        assert drafted == set() and finished == [], (name, drafted, finished)
        assert buf.getvalue().count("! undrafted:") == 3, buf.getvalue()
        print("  ok  batch %s defers the whole draft set (nothing evaluated, every case logged)" % name)


def test_guard_cards_batch():
    """The post-draft fidelity-guard batch (OPINIONS_GUARD_BATCH, update.guard_cards_batch): one request
    per (card, guard kind), results mapped by custom_id, grounding applied via guard_verdict, and
    crosschecks/completeness populated in place. A per-line failure -> 'unavailable' for that guard; a
    whole-batch failure -> every (card, kind) pair is returned for the synchronous guards, unpopulated.
    Stubs batch.run, so it exercises the real guard_request + batch.from_body building with no network."""
    print("post-draft guard batch (guard_cards_batch):")
    items = [{"cid": 111, "name": CARD["name"], "text": OPINION, "entry": CARD},
             {"cid": 222, "name": CARD["name"], "text": OPINION, "entry": CARD}]
    real_run = update.batch.run

    def guard_run(reqs, deadline=None, interval=20.0, label="batch", **_kw):
        ids = sorted(rq["custom_id"] for rq in reqs)
        assert ids == ["guards-111-completeness", "guards-111-fidelity",
                       "guards-222-completeness", "guards-222-fidelity"], ids
        return {
            "guards-111-fidelity": {"ok": True, "text": '{"verdict": "match"}'},
            "guards-111-completeness": {"ok": True, "text": '{"verdict": "complete"}'},
            # 222 fidelity flags with a quote copied verbatim from the drafted summary (grounded).
            "guards-222-fidelity": {"ok": True, "text": '{"verdict": "flag", "reason": "misstates", "quote": "%s"}'
                                    % REAL_QUOTE},
            "guards-222-completeness": {"ok": False, "type": "errored"},   # per-line failure -> sync fallback
        }
    cc, cp = {}, {}
    update.batch.run = guard_run
    try:
        left = update.guard_cards_batch(items, cc, cp, deadline=1.0)
    finally:
        update.batch.run = real_run
    assert [(it["cid"], kind) for it, kind in left] == [(222, "completeness")], left
    assert cc[111]["verdict"] == "match", cc[111]
    assert cp[111]["verdict"] == "complete", cp[111]
    assert cc[222]["verdict"] == "flag" and REAL_QUOTE in cc[222].get("quote", ""), cc[222]
    assert 222 not in cp, cp     # never stamped 'unavailable' as if guarded: it goes to the sync guard
    print("  ok  batched guards map by custom_id, ground a flag, and hand an errored line to the sync guard")

    cc2, cp2 = {}, {}

    def raiser(reqs, deadline=None, interval=20.0, label="batch", **_kw):
        raise update.batch.BatchTimeout("bid", "still running")
    update.batch.run = raiser
    try:
        left2 = update.guard_cards_batch(items, cc2, cp2, deadline=1.0)
    finally:
        update.batch.run = real_run
    assert sorted((it["cid"], kind) for it, kind in left2) == [
        (111, "completeness"), (111, "fidelity"), (222, "completeness"), (222, "fidelity")], left2
    assert cc2 == {} and cp2 == {}, (cc2, cp2)
    print("  ok  a whole-batch failure hands every guard to the sync fallback without populating")


def test_triage_batch():
    """The tier-2 triage-batch orchestration (OPINIONS_TRIAGE_BATCH, update._triage_batch): result
    mapping by custom_id, and -- unlike the summarize batch -- a SYNCHRONOUS FALLBACK for any line the
    batch does not usably return, so the returned {cid: verdict} space is always complete and the gate
    is never silently changed. Exercises the ok line, the per-line errored + unparseable-body fallbacks,
    and a whole-batch timeout/error fallback. Stubs batch.run and update.triage (the sync path), so it
    runs the real triage_request + batch.from_body building with no network."""
    print("tier-2 triage batch (_triage_batch):")
    items = [{"cid": 111, "name": "A v. B", "docket": "A111", "text": "t111"},
             {"cid": 222, "name": "C v. D", "docket": "A222", "text": "t222"},
             {"cid": 333, "name": "E v. F", "docket": "A333", "text": "t333"}]
    real_run, real_triage = update.batch.run, update.triage
    sync_calls = []

    def fake_triage(name, docket, text, feed_index=""):
        sync_calls.append(name)
        return {"relevant": True, "significance": "high", "note": "sync:%s" % name}

    # 111 ok from the batch; 222 errored line -> sync fallback; 333 unparseable body -> sync fallback.
    def mixed_run(reqs, deadline=None, interval=20.0, label="batch", **_kw):
        assert sorted(rq["custom_id"] for rq in reqs) == ["triage-111", "triage-222", "triage-333"], \
            [rq["custom_id"] for rq in reqs]
        return {"triage-111": {"ok": True, "text": '{"relevant": true, "significance": "high", "note": "batch"}'},
                "triage-222": {"ok": False, "type": "errored", "error": "x"},
                "triage-333": {"ok": True, "text": "not json {{{"}}
    update.batch.run, update.triage = mixed_run, fake_triage
    try:
        verdicts = update._triage_batch(items, "", deadline=123.0)
    finally:
        update.batch.run, update.triage = real_run, real_triage
    assert set(verdicts) == {111, 222, 333}, verdicts                 # every candidate has a verdict
    assert verdicts[111]["note"] == "batch", verdicts[111]            # ok line came from the batch
    assert verdicts[222]["note"] == "sync:C v. D", verdicts[222]      # errored line fell back to sync
    assert verdicts[333]["note"] == "sync:E v. F", verdicts[333]      # unparseable body fell back to sync
    assert sorted(sync_calls) == ["C v. D", "E v. F"], sync_calls     # only the two missing lines
    print("  ok  ok line from batch; errored and unparseable lines fall back to synchronous triage")

    for label, exc in (("timeout", update.batch.BatchTimeout("bid", "still running")),
                       ("transport error", update.batch.BatchError("submit failed"))):
        sync_calls.clear()

        def raiser(reqs, deadline=None, interval=20.0, label="batch", _e=exc, **_kw):
            raise _e
        update.batch.run, update.triage = raiser, fake_triage
        try:
            verdicts = update._triage_batch(items, "", deadline=123.0)
        finally:
            update.batch.run, update.triage = real_run, real_triage
        assert set(verdicts) == {111, 222, 333}, (label, verdicts)          # whole set still triaged
        assert sorted(sync_calls) == ["A v. B", "C v. D", "E v. F"], (label, sync_calls)
        print("  ok  batch %s: every candidate falls back to synchronous triage (gate unchanged)" % label)

    # --- containment, added 2026-08-25 after issue #292 ---
    # A candidate whose synchronous fallback RAISES must not take the run down with it. Before this,
    # the fallback loop had no per-candidate guard: one truncated verdict
    # ("triage claude-sonnet-5 hit max_tokens (2048); response truncated") raised out of
    # _triage_batch, out of main(), and killed the whole scheduled run -- discarding the verdicts
    # already collected for every other candidate. The non-batch path in main() had always contained
    # this, so the two paths disagreed, and batch is the default.
    #
    # "Never skip" means no candidate is silently dropped from the gate. It does not mean one bad
    # candidate costs every other candidate. A verdict-less candidate is read with .get() in PASS 2,
    # is never marked seen, and returns on the next run.
    sync_calls.clear()

    def one_bad(name, docket, text, feed_index=""):
        sync_calls.append(name)
        if name == "C v. D":
            raise RuntimeError("triage claude-sonnet-5 hit max_tokens (2048); response truncated")
        return {"relevant": True, "significance": "high", "note": "sync:%s" % name}

    def all_missing(reqs, deadline=None, interval=20.0, label="batch", **_kw):
        raise update.batch.BatchTimeout("bid", "still running")
    update.batch.run, update.triage = all_missing, one_bad
    try:
        verdicts = update._triage_batch(items, "", deadline=123.0)
    finally:
        update.batch.run, update.triage = real_run, real_triage
    assert set(verdicts) == {111, 333}, verdicts            # the survivors kept their verdicts
    assert 222 not in verdicts, verdicts                    # the bad one has none: it rolls forward
    assert sorted(sync_calls) == ["A v. B", "C v. D", "E v. F"], sync_calls   # and 333 was still tried
    print("  ok  one candidate raising leaves the others triaged and rolls itself to the next run")

    # ConfigError is NOT per-candidate. A bad key or a retired model would fail identically for every
    # remaining candidate, so it propagates and main() stops the run and commits nothing, rather than
    # burning the rest of the list rediscovering the same misconfiguration.
    def cfg_bad(name, docket, text, feed_index=""):
        raise update.ConfigError("invalid x-api-key")
    update.batch.run, update.triage = all_missing, cfg_bad
    try:
        raised = None
        try:
            update._triage_batch(items, "", deadline=123.0)
        except update.ConfigError as e:
            raised = e
    finally:
        update.batch.run, update.triage = real_run, real_triage
    assert raised is not None, "ConfigError must propagate, not be swallowed per candidate"
    print("  ok  a ConfigError still stops the run instead of being retried per candidate")


def test_treatment_citer_seen():
    """Claim-1 regression (the vetoed-treatment loop): route_and_publish marks a treatment citer SEEN,
    not held-out like a card. Held out, a vetoed treatment finding was redraft-logged, re-discovered,
    and re-escalated every run forever; marked seen, the loop cannot form. Held CARDS still stay out of
    seen (their veto is meant to redraft)."""
    import json as _json
    import os as _os
    import shutil as _sh
    import tempfile as _tf
    tmp = _tf.mkdtemp(prefix="route-test-")
    saved = {}

    def sv(obj, name, val):
        saved[(id(obj), name)] = (obj, name, getattr(obj, name))
        setattr(obj, name, val)
    try:
        sv(update, "STATE_PATH", _os.path.join(tmp, "state.json"))
        sv(update, "REVIEW_PR_PATH", _os.path.join(tmp, "review_pr.md"))
        sv(update.review_store, "REVIEW_DIR", _os.path.join(tmp, "review"))
        sv(update.review_store, "CARDS_DIR", _os.path.join(tmp, "review", "cards"))
        sv(update.review_store, "TREAT_DIR", _os.path.join(tmp, "review", "treatments"))
        sv(update.review_store, "PENDING_PATH", _os.path.join(tmp, "pending.json"))
        citer = {"cluster_id": 5555, "name": "Later v. State", "court": "ctapp",
                 "date": "2026-06-01", "kind": "overruled"}
        state = {"seen_clusters": []}
        counts = update.route_and_publish(
            added=[], treat_events=[{"card_cid": 111, "citer": citer}], clean_entries=[],
            flagged=[], crosschecks={}, completeness={}, overruling_cids=set(), pending_review=set(),
            state=state, seen=set(), evaluated={5555}, have=set(), now_iso="2026-07-16T00:00:00Z",
            treat_flags=[("Old Card", "Later v. State", "overruled")])
        written = _json.load(open(update.STATE_PATH))
        assert 5555 in written.get("seen_clusters", []), "treatment citer must be marked seen (no veto loop)"
        assert counts["treatments"] == 1, counts
    finally:
        for obj, name, val in saved.values():
            setattr(obj, name, val)
        _sh.rmtree(tmp, ignore_errors=True)
    print("  ok  a treatment citer is marked seen (breaks the vetoed-treatment loop)")


def test_quote_substantiated():
    """A flag's verbatim quote must be a non-trivial span really present in the source: a lone short
    word ("that", "held") no longer rubber-stamps a hallucinated flag, but a real phrase or a
    distinctive long single term still substantiates. The guard fails closed (substantiated -> held)."""
    src = "the court held that the temporary substitute provision did not apply to the borrowed car"
    assert update._quote_substantiated("that", src) is False, "lone short word rejected"
    assert update._quote_substantiated("held", src) is False, "lone short word rejected"
    assert update._quote_substantiated("", src) is False, "empty rejected"
    assert update._quote_substantiated("temporary substitute", src) is True, "real phrase substantiates"
    assert update._quote_substantiated("provision", src) is True, "distinctive long single term substantiates"
    assert update._quote_substantiated("mechanical breakdown clause", src) is False, "absent phrase is not substantiated"
    print("  ok  quote substantiation rejects lone short words, keeps real spans")


def test_party_tokens():
    """The three-char floor (lowered from four): common short surnames survive so an individual-vs-
    individual case's higher-court reappearance still clears the two-token dedup/escalation bar, while
    institution words and sub-three-char noise stay out."""
    assert update.party_tokens("Lee v. Cox") == {"lee", "cox"}, "short surnames retained at floor 3"
    assert update.party_tokens("Smith v. Jones") == {"smith", "jones"}, "normal surnames unchanged"
    assert update.party_tokens("In re Wu") == set(), "2-char tokens (in, re, wu) all out"
    assert update.party_tokens("State Farm Mutual v. Kim") == {"kim"}, "institution stopped -> one token"
    print("  ok  party tokens keep short surnames, drop institutions and <3-char noise")


def test_parse_json_extraction():
    """parse_json's fallback extracts the FIRST brace-balanced object even amid prose -- including
    trailing prose that itself contains braces (a greedy regex over-grabbed to invalid JSON) and a
    nested object (a lazy regex stopped at the first })."""
    assert update.parse_json('{"a": 1}') == {"a": 1}
    assert update.parse_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert update.parse_json('{"a": {"b": 1}} then prose {oops}') == {"a": {"b": 1}}, "nested + trailing-brace prose"
    assert update.parse_json('Sure! {"ok": true} hope that helps') == {"ok": True}, "leading + trailing prose"
    assert update._first_json_object('{"s": "a } b"}') == '{"s": "a } b"}', "brace inside a string is not counted"
    raised = False
    try:
        update.parse_json("no json here")
    except Exception:
        raised = True
    assert raised, "parse_json should raise when there is no object"
    print("  ok  json extraction: nested, prose-braces, string-braces, no-object")


def test_today_eastern():
    """_today_eastern is today's UTC date or the day before (Eastern is UTC-4/-5), never ahead -- so a
    late-Eastern-evening discovery is not stamped a day forward on the UTC runner."""
    import datetime as _dt
    te = update._today_eastern()
    utc = _dt.datetime.now(_dt.timezone.utc).date()
    assert te in (utc.isoformat(), (utc - _dt.timedelta(days=1)).isoformat()), te
    print("  ok  _today_eastern is UTC-today or the day before, never ahead")


def test_funnel_pr_body():
    """The run's PR/dry-run markdown assembly (update._funnel_pr_body), extracted verbatim from
    main(). Pure: given this run's accumulated results it must fold in each section -- the added card
    with its cross-check flag, the treatment flag on an existing card, and the dropped tail -- and, on
    an empty run, say so."""
    print("funnel PR body:")
    card = {"cluster_id": 4321, "name": "Alpha v. Beta", "court": "ctapp", "date": "2026-06-01",
            "dockets": ["A26A0001"], "areas": ["auto"], "disposition": "affirmed",
            "synopsis": "Held a thing.", "why": "It matters.", "url": "https://cl/4321/",
            "precedential": "published", "additional_holdings": []}
    body = update._funnel_pr_body(
        added=[card], flagged=[("Alpha v. Beta", ["low confidence"])],
        crosschecks={4321: {"verdict": "flag", "reason": "the synopsis overstates the holding"}},
        completeness={4321: {"verdict": "ok", "reason": ""}},
        treat_flags=[("Old Card v. State", "Alpha v. Beta", "overruled")],
        audit_notes=[], sa_events=[], skipped=[("Noise v. State", "screen: out of scope")])
    for needle in ("## Georgia Appellate Watch: 1 new opinion(s)", "Alpha v. Beta",
                   "cross-check FLAG: the synopsis overstates the holding", "review: low confidence",
                   "Treatment flags this run", "Old Card v. State", "Screened or dropped this run",
                   "Noise v. State"):
        assert needle in body, "missing %r in PR body" % needle
    assert body.endswith("\n"), "trailing newline preserved"
    print("  ok  full run folds in card, checks, treatment flag, and dropped tail")

    empty = update._funnel_pr_body([], [], {}, {}, [], [], [], [])
    assert "No new relevant opinions this run." in empty, empty
    assert empty.startswith("## Georgia Appellate Watch: 0 new opinion(s)"), empty
    print("  ok  empty run says 'no new relevant opinions'")


def test_guard_token_budget():
    """The guard output budget was a hardcoded 400 -- the smallest in the funnel, given to the
    two tiers that must quote source text VERBATIM. It fails SOFT: a truncated response becomes
    verdict "unavailable", not an error, so the guard silently stops guarding. On 2026-08-05
    the fidelity cross-check for Universal Property & Casualty burned all three attempts on
    "hit max_tokens (400); response truncated" and that card went un-cross-checked.

    2048 was not enough either. On 2026-08-23 the fidelity check on Gemini Ins. Co. v. Zurich
    American lost two of three attempts to "hit max_tokens (2048)", and the single survivor
    carried a flag that was wrong. Raised to 8000, and the floor below moved to 4096 so a
    revert to either known-bad value fails here.

    Pin it here because nothing else would notice it shrinking back: no test asserts on a
    verdict that only appears when the budget is too small.
    """
    # The triage tier has its own budget and its own history of being too small, and until
    # 2026-08-25 nothing pinned it -- which is how it drifted from 1024 to 2048 to overflowing
    # again. Issue #292: a scheduled run died on "triage claude-sonnet-5 hit max_tokens (2048)"
    # mid-sentence through a good verdict. Pinned alongside the guards so all three of this file's
    # model-output budgets are defended by one test.
    assert update.TRIAGE_TOKENS >= 4096, update.TRIAGE_TOKENS
    assert update.TRIAGE_TOKENS not in (1024, 2048), \
        "%d is a value that truncated in production" % update.TRIAGE_TOKENS
    assert 'os.environ.get("OPINIONS_TRIAGE_MAX_TOKENS"' in open(
        os.path.join(HERE, "update.py"), encoding="utf-8").read(), "must stay env-overridable"

    assert update.GUARD_TOKENS >= 4096, update.GUARD_TOKENS
    assert update.GUARD_TOKENS not in (400, 2048), \
        "%d is a value that truncated in production" % update.GUARD_TOKENS
    # Both guard kinds build through one function, so both must get the budget.
    entry = {"areas": ["procedure"], "synopsis": "s", "why": "w", "disposition": "affirmed"}
    for kind in ("fidelity", "completeness"):
        body, ground = update.guard_request(kind, "Case v. Case", "opinion text", entry)
        assert body["max_tokens"] == update.GUARD_TOKENS, (kind, body["max_tokens"])
        assert "max_tokens" in body and body["max_tokens"] != 400, kind
    # It must be env-overridable like every other tier's budget, not a literal.
    src = open(os.path.join(HERE, "update.py"), encoding="utf-8").read()
    assert 'OPINIONS_GUARD_MAX_TOKENS' in src, "the budget should be settable without an edit"
    assert '"max_tokens": 400' not in src, "a hardcoded 400 is back somewhere"
    print("  ok  guard output budget is raised, shared by both kinds, and env-overridable")


def test_batch_carry_over():
    """pending_batches bookkeeping. Only summarize carries (it has no synchronous fallback); triage,
    smell and guards never carry and a legacy carry for them is cleared, not resumed. A carry stays in
    state until it is collected or expires -- a run that never reaches the summarize phase must
    write it back untouched (on 2026-09-30 such a run deleted the carry holding Benedetto v. Cuatt
    10987874's escalated re-read). The end-to-end resume behaviour, against a fake Batch API, is
    in test_batch_resume.py."""
    DAY = 86400.0
    try:
        update._PENDING_BATCHES.clear(); update._RESUME_BATCHES.clear()
        state = {"pending_batches": {
            "funnel-summarize": {"id": "bid_sum", "at": 1000.0, "n": 2},            # legacy shape
            "msgbatch_new": {"label": "funnel-summarize", "id": "msgbatch_new", "at": 2000.0,
                             "n": 2, "cids": [11, "12"]},
            "funnel-triage": {"id": "bid_tri", "at": 1000.0},
            "funnel-smell": {"id": "bid_sme", "at": 1000.0},
            "funnel-guards": {"id": "bid_gua", "at": 1000.0}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            expired = update.adopt_pending_batches(state, now=3000.0)
        log = buf.getvalue()
        assert expired == set(), expired
        assert set(update._RESUME_BATCHES) == {"bid_sum", "msgbatch_new"}, update._RESUME_BATCHES
        assert update._RESUME_BATCHES["msgbatch_new"]["cids"] == [11, 12], update._RESUME_BATCHES
        assert update._RESUME_BATCHES["bid_sum"]["cids"] is None     # legacy: covered set unknown
        for lab in ("funnel-triage", "funnel-smell", "funnel-guards"):
            assert "clearing legacy %s carry" % lab in log, log
        print("  ok  summarize carries load (legacy and new shapes); triage/smell/guard carries are cleared")

        # A run that never reaches the summarize phase keeps both carries, timestamps untouched.
        st = update.stamp_pending_batches(dict(state))
        assert set(st["pending_batches"]) == {"bid_sum", "msgbatch_new"}, st
        assert st["pending_batches"]["bid_sum"]["at"] == 1000.0, st
        assert update.pending_batches_changed(state)                 # the legacy keys were cleared
        assert not update.pending_batches_changed(st)                # and now it is stable
        print("  ok  a run that never reaches the phase writes its carries back untouched")

        # Collected -> gone; a healthy run removes the key rather than committing an empty dict.
        update._PENDING_BATCHES.clear()
        st2 = update.stamp_pending_batches({"pending_batches": {"stale": {"id": "x"}}})
        assert "pending_batches" not in st2, st2
        print("  ok  nothing outstanding removes the key")

        # Expiry: older than the window -> dropped with a log naming its clusters, which come back.
        old = {"pending_batches": {"b_old": {"label": "funnel-summarize", "id": "b_old", "at": 0.0,
                                             "cids": [10987874]}}}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            carries, exp = update.load_pending_batches(old, now=update.BATCH_CARRY_MAX_AGE_SEC + 1.0)
        assert carries == {} and exp == {10987874}, (carries, exp)
        assert "expired" in buf.getvalue() and "10987874" in buf.getvalue(), buf.getvalue()
        carries, exp = update.load_pending_batches(old, now=DAY)
        assert set(carries) == {"b_old"} and exp == set(), (carries, exp)
        assert update.BATCH_CARRY_MAX_AGE_SEC >= 20 * DAY, update.BATCH_CARRY_MAX_AGE_SEC
        print("  ok  an expired carry is dropped, logged with its clusters, and they are made eligible")

        # Junk in a committed file must never crash the run that reads it.
        with contextlib.redirect_stdout(io.StringIO()):
            for junk in ({"pending_batches": {"a": "not-a-dict"}},
                         {"pending_batches": {"a": {"at": 1.0}}},
                         {"pending_batches": None},
                         {}):
                assert update.load_pending_batches(junk, now=1000.0) == ({}, set()), junk
            c, e = update.load_pending_batches(
                {"pending_batches": {"funnel-summarize": {"id": "x", "at": "nonsense"}}}, now=1000.0)
            assert c == {} and e == set(), (c, e)
        print("  ok  malformed carry-over state reads as empty instead of crashing")

        # The no-op routing path writes when only the carries changed (it used to write only when
        # seen moved, so a deferral was lost and a collected carry was resumed again).
        import tempfile
        import json as _json
        tmp = tempfile.mkdtemp()
        real_state = update.STATE_PATH
        try:
            update.STATE_PATH = os.path.join(tmp, "state.json")
            st0 = {"seen_clusters": [1, 2], "pending_batches": {"funnel-triage": {"id": "t", "at": 1.0}}}
            update._PENDING_BATCHES.clear()
            update._PENDING_BATCHES["b_def"] = {"label": "funnel-summarize", "id": "b_def", "at": 5.0,
                                                "n": 1, "cids": [3]}
            counts = update.route_and_publish([], [], [], [], {}, {}, set(), set(), st0, {1, 2},
                                              set(), set(), "2026-10-01T00:00:00Z", [])
            assert counts["noop"], counts
            with open(update.STATE_PATH, encoding="utf-8") as fh:
                written = _json.load(fh)
            assert set(written["pending_batches"]) == {"b_def"}, written
            print("  ok  a no-op run still writes a changed pending_batches")
        finally:
            update.STATE_PATH = real_state
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        update._PENDING_BATCHES.clear(); update._RESUME_BATCHES.clear()


def test_screen_caption_rule():
    """The screen judges from a caption and an opening excerpt, so a caption CONVENTION it
    misreads costs the feed whole cases silently. Nothing catches it either: update.py's tier 2.5
    smells TRIAGE-drop reasons only, and of 1,502 logged rejections the 1,163 screen drops are
    100% unaudited.

    Twelve adversarial 'In re: A v. B' captions were discarded this way, including two Supreme
    Court of Alabama insurance decisions: SC-2025-0918 (Ex parte State Farm Fire & Cas. Co.,
    'sharing' provisions in a protective order in a first-party bad-faith case), dropped as
    "dependency or juvenile proceeding ('In re' with minor names)" though no minor is named and
    State Farm is a party; and SC-2025-1015 (Ex parte Assn. of County Commissions of Ala.
    Liability Self-Insurance Fund, duty to defend), dropped as "dependency or receivership
    proceeding". In Alabama that prefix heads a mandamus petition and says nothing about subject.

    This pins the INSTRUCTION, not the model's behavior -- a prompt fix can only be guarded by
    asserting the prompt still carries it. It fails if the rule is edited back out.
    """
    sys_prompt = update.SCREEN_SYSTEM
    for phrase in ("A CAPTION IS NOT A CATEGORY", "Ex parte", "In the Matter of", "mandamus",
                   "PARTIES", "self-insurance fund"):
        assert phrase in sys_prompt, "screen prompt lost the caption-wrapper rule: %r" % phrase
    for hedge in ("likely", "appears to be", "suggests"):
        assert hedge in sys_prompt, "screen prompt no longer forbids the hedge %r" % hedge
    # It must stay DISCRIMINATING. A blanket "always pass In re" would readmit the probate and
    # rules-amendment captions the screen currently discards correctly.
    for marker in ("In the Interest of", "In re Estate of", "Rules", "initials"):
        assert marker in sys_prompt, "screen prompt lost the true subject marker %r" % marker
    # The exclusion list must still be closed; that is what makes "if you cannot, PASS" bite.
    assert "That list is CLOSED" in sys_prompt

    # State of origin is not a ground, and may not ride along on one. The prompt already said to
    # screen supplementary states "on the same out-of-area grounds as any other" -- and the model
    # wrote it into the reason anyway, twice in the 2026-08-25 batch (issue #293): "Civil forfeiture
    # case from Florida supplementary court; outside Georgia focus" and "Election/political challenge
    # to Governor; out-of-area Florida case". The second even named a valid closed-list category
    # (election) and appended the invalid one. Guidance on the DECISION was not a rule about the
    # REASON TEXT, so the ban is now explicit and pinned here.
    assert "NEVER WRITE THE STATE INTO YOUR REASON" in sys_prompt, \
        "screen prompt lost the ban on citing state of origin"
    for banned in ("outside Georgia focus", "out-of-area", "supplementary court"):
        assert banned in sys_prompt, "screen prompt lost the named bad-reason example %r" % banned
    print("  ok  screen prompt separates caption wrappers from subject markers, bans hedged reasons "
          "and state-of-origin grounds")


def test_since_floor_drop_count():
    """The since floor (last_filed - 2 days) used to drop old-dated feed items with a bare `continue`.
    juriscraper stamps every new Supreme Court of Georgia release 2026-06-16, so that court's
    intake fell under the floor for three months and nothing said so. _select_candidates now counts
    the NEVER-SEEN items the floor drops, per court. Logging only: selection must be unchanged, an
    item already carded, seen or held is not "never-seen", and a redraft id is still exempt."""
    import json as _json
    import shutil as _sh
    import tempfile as _tf

    def item(cid, court, filed):
        return {"cluster_id": cid, "caseName": "Case %d" % cid, "court_id": court, "dateFiled": filed}
    results = [
        item(1, "ga", "2026-06-16"), item(2, "ga", "2026-06-16"), item(3, "ga", "2026-06-16"),
        item(1, "ga", "2026-06-16"),       # the same cluster twice in the feed counts once
        item(4, "ga", "2026-06-16"),       # already in seen_clusters: skipped before the floor, not counted
        item(10, "ala", "2026-09-01"),
        item(11, "ala", "2026-09-01"),     # held in an open review PR: not never-seen
        item(12, "ala", "2026-09-01"),     # already carded
        item(20, "scotus", "2026-09-10"),
        item(21, "scotus", "2026-09-10"),  # vetoed-and-redrafting: exempt from the floor, so selected
        item(30, "gactapp", "2026-06-16"),  # floored here, but selected from its in-window copy below
        item(30, "gactapp", "2026-09-25"),
        item(31, "gactapp", "2026-10-01"),  # future-dated: dropped, but not by the floor
        item(32, "ca11", ""),              # undated: the floor does not apply
    ]
    cand, fd = update._select_candidates(results, "2026-09-20", "2026-09-27", have={12}, seen={4},
                                         pending_review={11}, redraft_pending={21})
    assert [update.cluster_id_of(r) for r in cand] == [21, 30, 32], cand
    assert fd == {"ga": 3, "ala": 1, "scotus": 1}, fd
    assert list(fd) == ["ga", "ala", "scotus"], "largest first, then by court id: %r" % list(fd)
    print("  ok  never-seen floor drops counted per court; selection unchanged")

    cand, fd = update._select_candidates([item(30, "gactapp", "2026-09-25")], "2026-09-20", "2026-09-27",
                                         set(), set(), set(), set())
    assert len(cand) == 1 and fd == {}, (cand, fd)
    print("  ok  nothing under the floor -> empty map")

    # The map rides the run-log record and renders on the Actions summary. Paths stubbed to a
    # tempdir so the test never touches the committed opinions_pipeline_log.jsonl.
    tmp = _tf.mkdtemp(prefix="floor-test-")
    real_log, real_summary = update.LOG_PATH, os.environ.get("GITHUB_STEP_SUMMARY")
    try:
        update.LOG_PATH = os.path.join(tmp, "log.jsonl")
        os.environ["GITHUB_STEP_SUMMARY"] = os.path.join(tmp, "summary.md")
        update._log_run({"ts": "2026-09-27T12:00:00Z", "floor_dropped": {"ga": 15, "ala": 3, "scotus": 1}})
        rec = _json.loads(open(update.LOG_PATH, encoding="utf-8").read().splitlines()[-1])
        assert rec["floor_dropped"] == {"ga": 15, "ala": 3, "scotus": 1}, rec
        summ = open(os.environ["GITHUB_STEP_SUMMARY"], encoding="utf-8").read()
        assert "- since floor dropped 19 never-seen item(s): ga=15, ala=3, scotus=1\n" in summ, summ
        update._log_run({"ts": "2026-09-27T16:00:00Z", "floor_dropped": {}})
        assert open(os.environ["GITHUB_STEP_SUMMARY"], encoding="utf-8").read().count("since floor") == 1, \
            "an empty map adds no summary line"
    finally:
        update.LOG_PATH = real_log
        if real_summary is None:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
        else:
            os.environ["GITHUB_STEP_SUMMARY"] = real_summary
        _sh.rmtree(tmp, ignore_errors=True)
    src = open(os.path.join(HERE, "update.py"), encoding="utf-8").read()
    assert '"floor_dropped": floor_dropped' in src, "main() must pass the map to _log_run"
    print("  ok  floor_dropped rides the run-log record and the Actions summary")


def test_scan_status_output():
    """opinions.yml's scan-status step stamps a fresh scanned_at unless the funnel step reports
    scanned=false, and that stamp is what the MCP's trust_silence and the heartbeat's 48h stall
    check read. A run that read no feed -- the status-page outage skip, or every CourtListener feed
    failing or empty -- must report false while still exiting 0; a run that read one reports true.
    Everything main() touches before the feed loop is pointed at a temp dir, and the feeds are stubbed."""
    import contextlib
    import shutil as _sh
    import tempfile as _tf
    tmp = _tf.mkdtemp(prefix="scan-status-test-")
    out = os.path.join(tmp, "github_output")
    saved, saved_env = {}, {k: os.environ.get(k) for k in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")}

    class _Stop(Exception):
        """Raised by the first call after the feed loop, so the real-scan case stops there."""

    def sv(obj, name, val):
        saved[(id(obj), name)] = (obj, name, getattr(obj, name))
        setattr(obj, name, val)

    def stop():
        raise _Stop()

    def run(status, feed):
        """Run main() against a fresh $GITHUB_OUTPUT; return (what it wrote, whether it exited)."""
        open(out, "w").close()
        sv(update, "anthropic_status", lambda: status)
        sv(update, "feed_court", feed)
        exited = False
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                update.main()
        except SystemExit:
            exited = True
        except _Stop:
            pass
        return open(out, encoding="utf-8").read(), exited

    def failing(court, deadline=None):
        raise OSError("feed unreachable")

    try:
        os.environ["GITHUB_OUTPUT"] = out
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        sv(update, "KEY", "test-key-not-used")
        sv(update, "STATUS_MODE", "on")
        sv(update, "COURTS", ["ga", "gactapp"])
        for name in ("JSON_PATH", "STATE_PATH", "SA_MANIFEST_PATH", "SA_STATE_PATH"):
            sv(update, name, os.path.join(tmp, name.lower() + ".json"))
        sv(update, "PR_PATH", os.path.join(tmp, "pr_body.md"))
        sv(update.review_store, "load_pending", lambda path=None: set())
        sv(update.review_store, "load_redraft_ids", lambda path=None: stop())

        got, exited = run(("outage", "Major outage"), failing)
        assert got == "scanned=false\n" and not exited, (got, exited)
        print("  ok  the status-page outage skip reports scanned=false and exits 0")

        # One court's feed raises, the other returns nothing: no feed was read.
        feeds = {"ga": failing, "gactapp": lambda court, deadline=None: []}
        got, exited = run(("operational", "All Systems Operational"),
                          lambda court, deadline=None: feeds[court](court, deadline))
        assert got == "scanned=false\n" and not exited, (got, exited)
        print("  ok  every feed failing or empty reports scanned=false and exits 0")

        # A feed that returned candidates is a real scan, even if another court's feed failed.
        feeds["gactapp"] = lambda court, deadline=None: [{"cluster_id": 1, "dateFiled": "2026-09-01"}]
        got, exited = run(("operational", "All Systems Operational"),
                          lambda court, deadline=None: feeds[court](court, deadline))
        assert got == "scanned=true\n" and not exited, (got, exited)
        print("  ok  a run that read a feed reports scanned=true")

        # Outside Actions there is no $GITHUB_OUTPUT, and the helper must be a silent no-op.
        os.environ.pop("GITHUB_OUTPUT", None)
        update._step_output("scanned", "false")
        assert open(out, encoding="utf-8").read() == "scanned=true\n"
        print("  ok  no $GITHUB_OUTPUT (a local run) writes nothing")
    finally:
        for obj, name, val in saved.values():
            setattr(obj, name, val)
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _sh.rmtree(tmp, ignore_errors=True)


def main():
    print("crosscheck guardrails:")
    for c in CASES:
        run_case(*c)
    print("completeness guardrails:")
    for c in CASES_COMP:
        run_comp_case(*c)
    print("duplicate guard:")
    for c in CASES_DEDUP:
        run_dedup_case(*c)
    print("helpers:")
    test_substantiation_helper()
    test_guard_log_distinguishes_a_standing_flag()
    test_guard_log_keeps_unconfirmed_reason()
    test_crosscheck_why_carveout()
    test_docket_set()
    test_treatment_citer_seen()
    test_quote_substantiated()
    test_party_tokens()
    test_parse_json_extraction()
    test_today_eastern()
    test_draft_pending()
    test_guard_cards_batch()
    test_triage_batch()
    test_funnel_pr_body()
    test_guard_token_budget()
    test_screen_caption_rule()
    test_batch_carry_over()
    test_since_floor_drop_count()
    test_scan_status_output()
    print("\nALL TESTS PASSED (%d cases)" % (len(CASES) + len(CASES_COMP) + len(CASES_DEDUP) + 19))
    return 0


if __name__ == "__main__":
    sys.exit(main())
