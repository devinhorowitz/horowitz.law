#!/usr/bin/env python3
"""Hermetic unit test for maintain.revalidate.

Covers the wiring that runs both per-card guards on the rotating slice: the fidelity
crosscheck and the completeness check share one opinion-text fetch, each flag is labeled
with the guard that raised it, both can fire on one card, a rate-budget stop defers cleanly,
disabling both guards skips the slice without fetching anything, and a card on which any
enabled guard was undecided ("unavailable") prints "undecided", never "ok", and is counted
apart from the re-validated total.

It also covers the golden check's memo (maintain.golden): a recent remembered pass is reused
with no model calls, a pass is re-earned by a real run once it is GOLDEN_CANARY_DAYS old, a
remembered regression (or an undated or future-dated pass) is never reused, an error is never
remembered, MAINTAIN_BATCH and the canary live in siteconfig.py with an env override, and
maintain.yml commits the memo and no longer reads the batch switch from a repo Variable.

It stubs update.opinion_text_full, update.crosscheck, and update.completeness_check (and, for the
golden check, the screen, pretriage and triage tiers and the Models API effort lookup), so it
makes no Anthropic and no CourtListener calls. Run directly: `python scripts/test_maintain.py`.
"""
import contextlib
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import maintain      # noqa: E402  (sys.path shim must run first)
import update        # noqa: E402
import cl_rate       # noqa: E402
import batch         # noqa: E402

MATCH = {"verdict": "match", "reason": ""}
COMPLETE = {"verdict": "complete", "reason": ""}
UNAVAILABLE = {"verdict": "unavailable", "reason": "no consensus"}


def cc_flag(reason):
    return {"verdict": "flag", "reason": reason}


def cp_flag(reason):
    return {"verdict": "flag", "reason": reason}


def card(cid, name):
    return {"cluster_id": cid, "name": name, "court": "ctapp", "date": "2026-03-01",
            "dockets": ["A26A%04d" % cid], "synopsis": "s", "why": "w", "areas": ["auto"]}


CARDS = [card(1, "Alpha v. X"), card(2, "Beta v. Y")]


class TextStub:
    """Stands in for update.opinion_text_full. Returns fixed text, or raises the real
    rate-budget exception on the first call to exercise the deferral path."""

    def __init__(self, text="OPINION TEXT", raise_budget=False):
        self.text = text
        self.raise_budget = raise_budget
        self.calls = 0

    def __call__(self, req, deadline=None):
        self.calls += 1
        if self.raise_budget:
            raise cl_rate.RateBudgetExceeded("rolling window full")
        return self.text


def _verdicts(by_name, default):
    def f(name, text, entry):
        return by_name.get(name, default)
    return f


def _expect_lines(label, out, exp_ok, exp_undecided):
    """Assert exactly which cards printed "ok" and which printed "undecided"."""
    if exp_ok is not None:
        got = sorted(ln.split(None, 1)[1] for ln in out.splitlines() if ln.startswith("  ok   "))
        assert got == sorted(exp_ok), "%s: 'ok' lines %r != %r" % (label, got, exp_ok)
    if exp_undecided is not None:
        got = sorted(ln.split(None, 1)[1] for ln in out.splitlines() if ln.startswith("  undecided "))
        assert got == sorted(exp_undecided), "%s: 'undecided' lines %r != %r" % (label, got, exp_undecided)


def run(label, cc_map, cp_map, *, text_stub=None, cross_model="x", comp_model="x",
        exp_flags=None, exp_checked=None, exp_deferred=None, exp_fetches=None,
        exp_undecided=0, exp_ok=None, exp_undecided_names=None):
    text_stub = text_stub or TextStub()
    maintain.BATCH = False
    update.CROSSCHECK_MODEL = cross_model
    update.COMPLETENESS_MODEL = comp_model
    update.opinion_text_full = text_stub
    update.crosscheck = _verdicts(cc_map, MATCH)
    update.completeness_check = _verdicts(cp_map, COMPLETE)
    maintain.SLICE = len(CARDS)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        flags, checked, deferred, undecided = maintain.revalidate(CARDS)
    _expect_lines(label, buf.getvalue(), exp_ok, exp_undecided_names)
    if exp_undecided is not None:
        assert undecided == exp_undecided, "%s: undecided %d != %d" % (label, undecided, exp_undecided)
    if exp_checked is not None:
        assert checked == exp_checked, "%s: checked %d != %d" % (label, checked, exp_checked)
    if exp_deferred is not None:
        assert deferred == exp_deferred, "%s: deferred %d != %d" % (label, deferred, exp_deferred)
    if exp_fetches is not None:
        assert text_stub.calls == exp_fetches, "%s: %d text fetches != %d" % (label, text_stub.calls, exp_fetches)
    if exp_flags is not None:
        assert sorted(flags) == sorted(exp_flags), "%s: flags %r != %r" % (label, flags, exp_flags)
    print("  ok  %-26s flags=%d checked=%d undecided=%d deferred=%d fetches=%d"
          % (label, len(flags), checked, undecided, deferred, text_stub.calls))


class BatchStub:
    """Stands in for batch.run: records the request count, then returns canned results
    keyed by the caller's custom_id (the sync guards never run in this path). Can instead
    raise BatchTimeout / BatchError to exercise the deferral branches."""

    def __init__(self, results, raise_timeout=False, raise_error=False):
        self.results = results       # custom_id -> verdict dict, or "UNAVAIL"
        self.raise_timeout = raise_timeout
        self.raise_error = raise_error
        self.n_requests = None

    def __call__(self, reqs, deadline=None, interval=20.0, label="batch"):
        self.n_requests = len(reqs)
        if self.raise_timeout:
            raise batch.BatchTimeout("bid_test", "not finished within budget")
        if isinstance(self.raise_error, BaseException):
            raise self.raise_error
        if self.raise_error:
            raise batch.BatchError("boom")
        out = {}
        for cid, v in self.results.items():
            if v == "UNAVAIL":
                out[cid] = {"ok": False, "type": "errored", "error": {"type": "invalid_request"}}
            else:
                out[cid] = {"ok": True, "text": json.dumps(v), "usage": {}, "stop_reason": "end_turn"}
        return out


def run_batch(label, results, *, raise_timeout=False, raise_error=False, text_stub=None,
              exp_flags=None, exp_checked=None, exp_deferred=None, exp_fetches=None, exp_requests=None,
              exp_undecided=0, exp_undecided_names=None):
    text_stub = text_stub or TextStub()
    bstub = BatchStub(results, raise_timeout=raise_timeout, raise_error=raise_error)
    maintain.BATCH = True
    update.CROSSCHECK_MODEL = "x"
    update.COMPLETENESS_MODEL = "x"
    update.opinion_text_full = text_stub
    batch.run = bstub
    maintain.SLICE = len(CARDS)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            flags, checked, deferred, undecided = maintain.revalidate(CARDS)
    finally:
        maintain.BATCH = False
    _expect_lines(label, buf.getvalue(), None, exp_undecided_names)
    if exp_undecided is not None:
        assert undecided == exp_undecided, "%s: undecided %d != %d" % (label, undecided, exp_undecided)
    if exp_checked is not None:
        assert checked == exp_checked, "%s: checked %d != %d" % (label, checked, exp_checked)
    if exp_deferred is not None:
        assert deferred == exp_deferred, "%s: deferred %d != %d" % (label, deferred, exp_deferred)
    if exp_fetches is not None:
        assert text_stub.calls == exp_fetches, "%s: %d fetches != %d" % (label, text_stub.calls, exp_fetches)
    if exp_requests is not None:
        assert bstub.n_requests == exp_requests, "%s: %r requests != %d" % (label, bstub.n_requests, exp_requests)
    if exp_flags is not None:
        assert sorted(flags) == sorted(exp_flags), "%s: flags %r != %r" % (label, flags, exp_flags)
    print("  ok  %-30s flags=%d checked=%d undecided=%d deferred=%d reqs=%s"
          % (label, len(flags), checked, undecided, deferred, bstub.n_requests))


def test_batch_errors():
    """The batch path is the default now, so it must fail the way the synchronous path does on an
    operator-fixable error: revalidate() re-raises update.ConfigError there, which fails the run
    and files the maintenance issue. A rejected key (401/403) or a credit/billing refusal (400)
    on the batch submit raises ConfigError too; a transport failure, a 5xx after retries or any
    other 4xx still defers the slice to the next run, as before."""
    print("\nmaintain.revalidate batch errors:")
    run_batch("batch_transport_error_defers", {}, raise_error=True,
              exp_flags=[], exp_checked=0, exp_deferred=2, exp_fetches=2, exp_requests=4)
    run_batch("batch_other_4xx_defers", {},
              raise_error=batch.BatchError("maintain-batch POST -> HTTP 400: request too large", status=400),
              exp_flags=[], exp_checked=0, exp_deferred=2)
    config = (
        ("credit", batch.BatchError("maintain-batch POST -> HTTP 400: {\"type\":\"error\",\"error\":"
                                    "{\"message\":\"Your credit balance is too low\"}}", status=400)),
        ("auth_401", batch.BatchError("maintain-batch POST -> HTTP 401: invalid x-api-key", status=401)),
        ("auth_403", batch.BatchError("maintain-batch POST -> HTTP 403: forbidden", status=403)),
    )
    for label, err in config:
        try:
            run_batch("batch_%s_raises" % label, {}, raise_error=err)
        except update.ConfigError as e:
            assert str(err) in str(e), "%s: the ConfigError lost the API's message: %r" % (label, e)
        else:
            raise AssertionError("%s: a %s on the batch submit was deferred, not raised as a "
                                 "ConfigError" % (label, err.status))
        print("  ok  %-30s raises ConfigError, as the synchronous path does" % ("batch_%s" % label))


def test_summary_reports_undecided():
    """main()'s summary line reports the undecided count, and an undecided card alone exits
    clean (exit code unchanged: only a golden regression or a flag needs a person). Fully
    hermetic: the cards file, the run summary, the golden check and the 24h budget are stubbed
    into a temp dir, so no real repo file is read or written."""
    print("\nmaintain.main summary line:")
    import golden_check
    saved = (update.KEY, update.JSON_PATH, golden_check.check, maintain.trailing_24h_cl_calls,
             os.environ.get("GITHUB_STEP_SUMMARY"))
    saved_memo = (maintain.GOLDEN_MEMO_PATH, update.fetch_capabilities, os.environ.pop("GITHUB_OUTPUT", None))
    with tempfile.TemporaryDirectory() as td:
        cards_path = os.path.join(td, "opinions.json")
        summary_path = os.path.join(td, "summary.md")
        # Complete cards, so the field-integrity scan stays quiet and only the guards speak.
        full = [dict(c, disposition="affirmed", url="https://example.invalid/%d" % c["cluster_id"],
                     first_seen="2026-03-02", precedential=True) for c in CARDS]
        with open(cards_path, "w", encoding="utf-8") as f:
            json.dump(full, f)
        try:
            update.KEY = "test-key"
            update.JSON_PATH = cards_path
            # main() reaches the check through golden(), i.e. golden_check's memo, which keeps
            # only a run that judged something (LAST) -- so the stub reports a clean judged run.
            # The memo goes to the temp dir, and the Models API effort lookup that building the
            # memo key could make under a fake key is stubbed out: no network, no repo write.
            golden_check.check = _clean_check
            maintain.GOLDEN_MEMO_PATH = os.path.join(td, "maintain_state.json")
            update.fetch_capabilities = lambda model: None
            maintain.trailing_24h_cl_calls = lambda: (0, 0)
            os.environ["GITHUB_STEP_SUMMARY"] = summary_path
            maintain.BATCH = False
            update.CROSSCHECK_MODEL = "x"
            update.COMPLETENESS_MODEL = "x"
            update.opinion_text_full = TextStub()
            update.crosscheck = _verdicts({"Alpha v. X": UNAVAILABLE}, MATCH)
            update.completeness_check = _verdicts({}, COMPLETE)
            maintain.SLICE = len(CARDS)
            buf = io.StringIO()
            code = None
            with contextlib.redirect_stdout(buf):
                try:
                    maintain.main()
                except SystemExit as e:
                    code = e.code
            out = buf.getvalue()
            with open(summary_path, encoding="utf-8") as f:
                summary = f.read()
            memo = golden_check.load_memo(maintain.GOLDEN_MEMO_PATH)["verdicts"]
        finally:
            (update.KEY, update.JSON_PATH, golden_check.check, maintain.trailing_24h_cl_calls,
             prev) = saved
            maintain.GOLDEN_MEMO_PATH, update.fetch_capabilities, prev_out = saved_memo
            if prev_out is not None:
                os.environ["GITHUB_OUTPUT"] = prev_out
            if prev is None:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
            else:
                os.environ["GITHUB_STEP_SUMMARY"] = prev
    assert [v.get("verdict") for v in memo.values()] == ["pass"], \
        "main() did not run the golden check through the memo: %r" % memo
    assert code == 0, "an undecided card alone must exit clean, got %r:\n%s" % (code, out)
    assert maintain.FINDING_MARKER not in out, "an undecided card is not a finding"
    want = "re-validated 1 published card(s), 0 flag(s), 1 undecided, 0 deferred"
    assert want in out, "summary line missing from stdout:\n%s" % out
    assert want in summary, "summary line missing from the run summary:\n%s" % summary
    assert "  undecided Alpha v. X" in out and "  ok   Alpha v. X" not in out, out
    print("  ok  undecided count in the summary; exit 0")


def test_finding_marker_matches_the_workflow():
    """maintain.py prints FINDING_MARKER when it FOUND something; an uncaught exception exits
    nonzero WITHOUT it. maintain.yml greps for that exact string to decide whether the issue
    gets the sticky maintenance-finding label -- and that label is the only thing stopping the
    self-heal from auto-closing a card flag the next day, when re-validation walks a different
    rotating slice and says nothing about the card that was flagged. If the two strings drift,
    every finding silently becomes auto-closeable again, which is the bug this pair prevents."""
    wf = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      ".github", "workflows", "maintain.yml")
    text = open(wf, encoding="utf-8").read()
    marker = maintain.FINDING_MARKER
    assert ('grep -qx "%s"' % marker) in text, \
        "maintain.yml does not grep for maintain.FINDING_MARKER (%r)" % marker
    assert "\n" not in marker and " " not in marker, \
        "FINDING_MARKER must be one bare token for grep -qx to match a whole line: %r" % marker
    assert 'index(\\"maintenance-finding\\") | not' in text, \
        "the self-heal no longer filters out maintenance-finding-labelled issues"
    assert "--label \"$label\"" in text, "the report step no longer applies the label"
    print("  ok   finding marker and label wiring agree between maintain.py and maintain.yml")



def test_the_senior_review_can_never_suppress_a_flag():
    """The property the whole feature rests on: whatever the reviewer does -- disabled, errors,
    calls it a false positive, or quotes something the opinion never said -- the flag that was
    already recorded stays recorded, and `checked` is not disturbed.

    Worth an integration test rather than trusting fable_review's unit tests, because the risk
    here is in the WIRING: the sync caller runs guards inside a try/except that decrements
    `checked` and skips the card, so a review that raised in the wrong place would silently cost
    a card's re-validation while looking like a clean run.
    """
    print("senior review never suppresses a flag")
    import fable_review
    flagged = {"verdict": "flag", "reason": "misstates the holding"}
    baseline_prev = maintain.MAINT_REVIEW
    real = fable_review.review_published
    seen = []            # (card_name, reason, opinion_text) per invocation

    def recording(result):
        """Wrap a canned result so the test also proves the reviewer was REACHED, and with the
        flag's own reason and the opinion text already in hand. Without this the whole feature
        could be deleted and every flag assertion below would still pass."""
        def _r(card, reasons, text, call_json, grounded=None, model=None, out_tokens=8000):
            seen.append((card.get("name"), list(reasons), text))
            if callable(result):
                return result()
            return result
        return _r

    try:
        # Baseline: review off (the default) -- one flag.
        maintain.MAINT_REVIEW = False
        run("review off", {"Alpha v. X": flagged}, {}, exp_flags=[("Alpha v. X", "fidelity: misstates the holding")], exp_checked=2)

        maintain.MAINT_REVIEW = True
        for label, stub in (
            ("review raises", lambda: (_ for _ in ()).throw(RuntimeError("fable down"))),
            ("review unavailable", {"available": False, "verdict": "uncertain",
                                    "confidence": "low", "quote": "", "grounded": False,
                                    "assessment": "no", "suggested_synopsis": "", "suggested_why": ""}),
            ("review says false positive", {"available": True, "verdict": "false_positive",
                                    "confidence": "high", "quote": "q", "grounded": True,
                                    "assessment": "mistaken", "suggested_synopsis": "", "suggested_why": ""}),
            ("review drafts a fix", {"available": True, "verdict": "genuine",
                                    "confidence": "high", "quote": "q", "grounded": True,
                                    "assessment": "real", "suggested_synopsis": "fixed",
                                    "suggested_why": "fixed"}),
        ):
            fable_review.review_published = recording(stub)
            del seen[:]
            run(label, {"Alpha v. X": flagged}, {},
                exp_flags=[("Alpha v. X", "fidelity: misstates the holding")], exp_checked=2)
            assert len(seen) == 1, "%s: reviewer reached %d time(s), expected 1" % (label, len(seen))
            nm, reasons, text = seen[0]
            assert nm == "Alpha v. X", "%s: reviewed the wrong card (%r)" % (label, nm)
            assert reasons == ["fidelity: misstates the holding"], "%s: reason not passed (%r)" % (label, reasons)
            assert text == "OPINION TEXT", "%s: opinion text not passed (%r)" % (label, text)

        # The BATCH path is a second, independent call site -- it raises its flags in a later
        # loop where neither the card nor its text is otherwise in scope, so it is exactly the
        # one that would be missed.
        fable_review.review_published = recording({"available": True, "verdict": "genuine",
                                    "confidence": "high", "quote": "q", "grounded": True,
                                    "assessment": "real", "suggested_synopsis": "fixed",
                                    "suggested_why": "fixed"})
        del seen[:]
        # A GROUNDED flag, since the batch path runs verdicts through update.guard_verdict and
        # an unquoted one is dismissed as an invented premise before any review could happen.
        run_batch("batch path reviews too",
                  {"1-fidelity": {"verdict": "flag", "reason": "misread", "quote": "Why it matters"},
                   "1-completeness": {"verdict": "complete"},
                   "2-fidelity": {"verdict": "match"}, "2-completeness": {"verdict": "complete"}},
                  exp_flags=[("Alpha v. X",
                              'fidelity: misread (drafted text at issue: "Why it matters")')],
                  exp_checked=2)
        assert len(seen) == 1, "batch: reviewer reached %d time(s), expected 1" % len(seen)
        assert seen[0][0] == "Alpha v. X" and seen[0][2] == "OPINION TEXT", \
            "batch: card/text not carried to the reviewer (%r)" % (seen[0],)
        assert seen[0][1] == ['fidelity: misread (drafted text at issue: "Why it matters")'], \
            "batch: the flag's own reason was not passed to the reviewer (%r)" % (seen[0][1],)

        # And with the feature off, it is never reached at all.
        maintain.MAINT_REVIEW = False
        del seen[:]
        run("review off, not reached", {"Alpha v. X": flagged}, {},
            exp_flags=[("Alpha v. X", "fidelity: misstates the holding")], exp_checked=2)
        assert not seen, "reviewer was called while disabled"
    finally:
        fable_review.review_published = real
        maintain.MAINT_REVIEW = baseline_prev


def test_the_switch_lives_in_the_config_file():
    """The repo is the master of its own configuration.

    A setting whose real value is a repo Variable typed into the GitHub Actions UI is invisible
    in review, absent from git history, and gone the moment the repo is cloned -- so the value
    belongs in siteconfig.py and the env var is an OVERRIDE for a one-off run, never the place
    the value is kept. Secrets are the only exception, and a boolean switch is not one.

    Pinned rather than trusted: without this, someone "simplifying" maintain.py back to
    os.environ.get(..., "off") would restore the UI-only shape and nothing would notice.
    """
    print("senior review config")
    import importlib
    import siteconfig
    prev = os.environ.pop("OPINIONS_MAINT_REVIEW", None)
    prev_cfg = siteconfig.MAINT_REVIEW
    try:
        importlib.reload(maintain)
        assert maintain.MAINT_REVIEW is False, "the shipped default is not off"
        print("  ok  ships off")

        # The config file -- not an inline default -- decides when the env is unset.
        siteconfig.MAINT_REVIEW = True
        importlib.reload(maintain)
        assert maintain.MAINT_REVIEW is True, "siteconfig.MAINT_REVIEW is not the source of truth"
        print("  ok  siteconfig.py is the source of truth")

        # ...and the env overrides it in BOTH directions, so an override is never a one-way door.
        os.environ["OPINIONS_MAINT_REVIEW"] = "off"
        importlib.reload(maintain)
        assert maintain.MAINT_REVIEW is False, "the env cannot turn a config-on switch off"
        print("  ok  the env can override it off")

        siteconfig.MAINT_REVIEW = False
        for on in ("1", "on", "true", "YES"):
            os.environ["OPINIONS_MAINT_REVIEW"] = on
            importlib.reload(maintain)
            assert maintain.MAINT_REVIEW is True, "%r did not enable it" % on
        print("  ok  the env can override it on (1/on/true/yes, case-insensitive)")
    finally:
        os.environ.pop("OPINIONS_MAINT_REVIEW", None)
        if prev is not None:
            os.environ["OPINIONS_MAINT_REVIEW"] = prev
        siteconfig.MAINT_REVIEW = prev_cfg
        importlib.reload(maintain)


def test_no_workflow_makes_the_switch_ui_only():
    """The other half of the rule: nothing may reintroduce it as a bare `vars.` lookup."""
    print("senior review is not a UI-only variable")
    import glob
    offenders = []
    for path in glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "..", ".github", "workflows", "*.yml")):
        raw = open(path, encoding="utf-8").read()
        if "vars.OPINIONS_MAINT_REVIEW" in raw:
            offenders.append(os.path.basename(path))
    assert not offenders, "the switch is read from the Actions UI in %s" % offenders
    print("  ok  no workflow reads it from vars.*")


# ---- the golden check's memo and canary (maintain.golden) --------------------------------------

def _clean_check():
    """A stand-in for golden_check.check() that judged one case and found nothing. LAST is what the
    memo reads to tell a judged run from one that judged nothing, so a stub has to fill it."""
    import golden_check
    golden_check.LAST.update(ok=1, errors=[], uncached=[], failures=[])
    return 0


class GoldenSandbox:
    """maintain.golden() for real -- golden_check.run_memoized, check() and _kept() -- against a
    two-case synthetic golden set (a keeper and a control) with the three model tiers stubbed and
    counted, the memo in a temp dir, and the memo's clock under the test's control. No model call,
    no network (the Models API effort lookup is stubbed too) and no repo file written."""

    def __init__(self):
        import datetime
        self.today = datetime.date(2026, 12, 23)
        self.calls = 0
        self.regress = False         # the triage tier keeps the control: a regression
        self.error = None            # an exception every tier call raises
        self.cases = [{"name": "Keeper v. Co", "docket": "A1", "expect_relevant": True, "text": "op"},
                      {"name": "Control v. Co", "docket": "A2", "expect_relevant": False, "text": "op"}]

    def _tier(self, verdict):
        def stub(name, docket, text):
            self.calls += 1
            if self.error:
                raise self.error
            return verdict(name)
        return stub

    def __enter__(self):
        import golden_check
        self.gc = golden_check
        self.dir = tempfile.TemporaryDirectory()
        self.saved = (golden_check._load, golden_check._today, golden_check.MEMO_STATE_PATH,
                      update.screen, update.pretriage, update.triage, update.fetch_capabilities,
                      maintain.GOLDEN_MEMO_PATH, maintain.GOLDEN_CANARY_DAYS,
                      {k: os.environ.get(k) for k in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY")})
        golden_check._load = lambda: self.cases
        golden_check._today = lambda: self.today
        # model-watch's memo is pointed at the sandbox too, only so the test can prove it is
        # never written: maintenance keeps its own file.
        self.watch_path = os.path.join(self.dir.name, "model_watch_state.json")
        golden_check.MEMO_STATE_PATH = self.watch_path
        update.screen = self._tier(lambda name: {"pass": True, "reason": "stub"})
        update.pretriage = self._tier(lambda name: {"pass": True, "reason": "stub"})
        update.triage = self._tier(lambda name: {
            "relevant": name.startswith("Keeper") or self.regress, "significance": "medium",
            "reason": "stub"})
        update.fetch_capabilities = lambda model: None
        maintain.GOLDEN_MEMO_PATH = os.path.join(self.dir.name, "maintain_state.json")
        maintain.GOLDEN_CANARY_DAYS = 7
        self.out = os.path.join(self.dir.name, "github_output")
        open(self.out, "w").close()
        os.environ["GITHUB_OUTPUT"] = self.out
        os.environ["GITHUB_STEP_SUMMARY"] = os.path.join(self.dir.name, "summary.md")
        return self

    def __exit__(self, *exc):
        (self.gc._load, self.gc._today, self.gc.MEMO_STATE_PATH,
         update.screen, update.pretriage, update.triage, update.fetch_capabilities,
         maintain.GOLDEN_MEMO_PATH, maintain.GOLDEN_CANARY_DAYS, env) = self.saved
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.dir.cleanup()
        return False

    def day(self, n):
        """Move the memo's clock to n days after 2026-12-23."""
        import datetime
        self.today = datetime.date(2026, 12, 23) + datetime.timedelta(days=n)

    def run(self):
        """(exit code, model calls this run made, stdout, memo_check output) for one golden()."""
        before = self.calls
        open(self.out, "w").close()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = maintain.golden()
        outputs = open(self.out, encoding="utf-8").read().split()
        memo = [o.split("=", 1)[1] for o in outputs if o.startswith("memo_check=")]
        return rc, self.calls - before, buf.getvalue(), (memo[-1] if memo else "")

    def verdicts(self):
        return self.gc.load_memo(maintain.GOLDEN_MEMO_PATH)["verdicts"]

    def plant(self, **entry):
        """Store a hand-made verdict under the key the next run will compute."""
        key, meta = self.gc.memo_key("check")
        data = self.gc.load_memo(maintain.GOLDEN_MEMO_PATH)
        data["verdicts"][key] = dict(meta, **entry)
        self.gc.save_memo(data, maintain.GOLDEN_MEMO_PATH, maintain.GOLDEN_MEMO_DOC)


def test_golden_memo_reuses_a_recent_pass():
    """The saving: a day on which nothing the check sends has changed reuses the last real pass,
    with zero model calls, and a changed input is judged for real at once."""
    print("\nmaintain.golden memo reuse:")
    with GoldenSandbox() as g:
        rc, calls, out, memo = g.run()
        assert rc == 0 and calls > 0 and memo == "miss", (rc, calls, memo, out)
        v = list(g.verdicts().values())
        assert len(v) == 1 and v[0]["verdict"] == "pass" and v[0]["evaluated"] == "2026-12-23", v
        data = g.gc.load_memo(maintain.GOLDEN_MEMO_PATH)
        assert data.get("_doc") == maintain.GOLDEN_MEMO_DOC, data.get("_doc")
        assert not os.path.exists(g.watch_path), "maintenance wrote model-watch's memo file"
        print("  ok  a first run judges the set and remembers the pass in its own file")

        rc, calls, out, memo = g.run()
        assert rc == 0 and calls == 0 and memo == "hit", (rc, calls, memo, out)
        assert "REMEMBERED verdict pass from 2026-12-23" in out, out
        assert "from 2026-12-30" in out, "the reuse line does not say when the canary is due:\n" + out
        print("  ok  the same day: the remembered pass, zero model calls")

        g.day(6)
        rc, calls, out, memo = g.run()
        assert rc == 0 and calls == 0 and memo == "hit", (rc, calls, memo, out)
        print("  ok  six days on: still reused")

        g.cases.append({"name": "Keeper Two v. Co", "docket": "A3", "expect_relevant": True, "text": "op"})
        rc, calls, out, memo = g.run()
        assert rc == 0 and calls > 0 and memo == "miss", (rc, calls, memo, out)
        print("  ok  a changed golden set (a new key) is judged for real the same day")


def test_golden_canary_expires_a_pass():
    """The weekly canary: the key cannot see the same model id served differently, so a pass is
    re-earned by a real run once it is GOLDEN_CANARY_DAYS old -- and a regression that appeared
    behind an unchanged key is caught then."""
    print("\nmaintain.golden canary:")
    with GoldenSandbox() as g:
        g.run()                                   # a real pass on day 0
        g.day(7)
        rc, calls, out, memo = g.run()
        assert rc == 0 and calls > 0 and memo == "miss", (rc, calls, memo, out)
        assert "7 day(s) old" in out, out
        assert [v["evaluated"] for v in g.verdicts().values()] == ["2026-12-30"], g.verdicts()
        print("  ok  at seven days the pass expires; a real run re-earns it and restamps the date")

        g.day(8)
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls == 0, (rc, calls)
        print("  ok  the fresh pass is reused the next day")

        # Drift behind an unchanged key: the tiers start keeping the control. Within the window
        # the remembered pass still stands (that is the trade); at the canary it is caught.
        g.regress = True
        g.day(13)
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls == 0, (rc, calls)
        g.day(14)
        rc, calls, out, memo = g.run()
        assert rc == 1 and calls > 0 and memo == "miss", (rc, calls, memo, out)
        assert [v["verdict"] for v in g.verdicts().values()] == ["regression"], g.verdicts()
        print("  ok  a regression behind an unchanged key is caught at the canary (exit 1)")

        maintain.GOLDEN_CANARY_DAYS = 0
        g.regress = False
        g.run()
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls > 0, (rc, calls)
        print("  ok  a 0-day canary reuses nothing: every run is real")


def test_golden_regression_is_never_reused():
    """A failing memo is never read back as a pass, nor as a standing failure: the next run judges
    the set again, the same day, and a fixed set goes back to green at once."""
    print("\nmaintain.golden regression memo:")
    with GoldenSandbox() as g:
        g.regress = True
        rc, calls, _, _ = g.run()
        assert rc == 1 and calls > 0, (rc, calls)
        rc, calls, out, memo = g.run()
        assert rc == 1 and calls > 0 and memo == "miss", (rc, calls, memo, out)
        assert "only a pass is ever reused" in out, out
        print("  ok  a remembered regression is judged again the same day (still exit 1)")

        g.regress = False
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls > 0, (rc, calls)
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls == 0, (rc, calls)
        print("  ok  once fixed, the next run is a real pass, and that pass is what gets reused")

        # A planted regression (e.g. carried in a hand-edited file) is no different.
        g.plant(verdict="regression", ok=1, failures=["Control v. Co: expected drop, got keep"],
                uncached=[], evaluated="2026-12-23", run="", reported="")
        rc, calls, _, _ = g.run()
        assert rc == 0 and calls > 0, (rc, calls)
        print("  ok  a stored regression for today's key still forces a real run")

        # A pass the canary cannot date, or one dated in the future, is not trusted either.
        for evaluated in ("", "not-a-date", "2027-01-05"):
            g.plant(verdict="pass", ok=2, failures=[], uncached=[], evaluated=evaluated, run="",
                    reported="")
            rc, calls, out, _ = g.run()
            assert rc == 0 and calls > 0, (evaluated, rc, calls, out)
        print("  ok  an undated, unreadable or future-dated pass forces a real run")

        # A hand-edited date that is not a string (here a JSON number) is read the way canary_due
        # reads it, as text, so naming the canary day cannot crash the reuse it already allowed.
        g.plant(verdict="pass", ok=2, failures=[], uncached=[], evaluated=20261223, run="",
                reported="")
        rc, calls, out, memo = g.run()
        assert rc == 0 and calls == 0 and memo == "hit" and "from 2026-12-30" in out, (rc, calls, memo, out)
        print("  ok  a non-string date is read as text, not a crash")


def test_golden_error_is_never_remembered():
    """A ConfigError (no credit, bad key) or a crashed tier judged nothing: it propagates exactly
    as it did before the memo, so the run fails as an error, and the memo is left as it was."""
    print("\nmaintain.golden errors:")
    with GoldenSandbox() as g:
        g.run()
        before = g.verdicts()
        g.day(7)                                   # the canary is due, so a real run is attempted
        for err in (update.ConfigError("credit balance is too low"), RuntimeError("transport")):
            g.error = err
            try:
                g.run()
            except type(err):
                pass
            else:
                raise AssertionError("%s was swallowed" % type(err).__name__)
            assert g.verdicts() == before, "a run that judged nothing changed the memo: %r" % g.verdicts()
        print("  ok  a ConfigError or a crash propagates and leaves the memo untouched")


def test_batch_and_canary_live_in_the_config_file():
    """Devin's rule, as for MAINT_REVIEW: a non-secret setting lives in siteconfig.py, and the env
    var is a one-run override in both directions. MAINTAIN_BATCH used to be a repo Variable that
    the workflow passed through as '' (off) when unset; it now ships on, from the config file."""
    print("\nmaintain batch and canary config:")
    import importlib
    import siteconfig
    names = ("MAINTAIN_BATCH", "OPINIONS_GOLDEN_CANARY_DAYS")
    prev = {k: os.environ.pop(k, None) for k in names}
    prev_cfg = (siteconfig.MAINTAIN_BATCH, siteconfig.GOLDEN_CANARY_DAYS)
    try:
        importlib.reload(maintain)
        assert siteconfig.MAINTAIN_BATCH is True and maintain.BATCH is True, "batching does not ship on"
        assert siteconfig.GOLDEN_CANARY_DAYS == 7 and maintain.GOLDEN_CANARY_DAYS == 7, \
            "the canary does not ship at 7 days"
        assert os.path.basename(maintain.GOLDEN_MEMO_PATH) == "maintain_state.json"
        assert os.path.dirname(maintain.GOLDEN_MEMO_PATH) == os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))), "the memo is not at the repo root"
        print("  ok  ships batched, with a 7-day canary, memo at the repo root")

        siteconfig.MAINTAIN_BATCH, siteconfig.GOLDEN_CANARY_DAYS = False, 3
        importlib.reload(maintain)
        assert maintain.BATCH is False and maintain.GOLDEN_CANARY_DAYS == 3, \
            "siteconfig.py is not the source of truth"
        print("  ok  siteconfig.py is the source of truth")

        for off in ("0", "off", "false", "no"):
            siteconfig.MAINTAIN_BATCH = True
            os.environ["MAINTAIN_BATCH"] = off
            importlib.reload(maintain)
            assert maintain.BATCH is False, "MAINTAIN_BATCH=%s did not turn batching off" % off
        siteconfig.MAINTAIN_BATCH = False
        for on in ("1", "on", "true", "YES"):
            os.environ["MAINTAIN_BATCH"] = on
            importlib.reload(maintain)
            assert maintain.BATCH is True, "MAINTAIN_BATCH=%s did not turn batching on" % on
        os.environ["OPINIONS_GOLDEN_CANARY_DAYS"] = "0"
        importlib.reload(maintain)
        assert maintain.GOLDEN_CANARY_DAYS == 0, "OPINIONS_GOLDEN_CANARY_DAYS does not override"
        print("  ok  the env overrides both, for one run, in both directions")
    finally:
        for k, v in prev.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
        siteconfig.MAINTAIN_BATCH, siteconfig.GOLDEN_CANARY_DAYS = prev_cfg
        importlib.reload(maintain)


def test_the_workflow_commits_the_memo_and_not_the_batch_switch():
    """The memo saves nothing unless it reaches main, and the switch is the config file's alone.
    So: no workflow reads vars.MAINTAIN_BATCH, maintain.yml does not set MAINTAIN_BATCH at all (an
    empty value would silently mean off again), and a step after the maintenance run commits the
    memo file maintain.py writes -- on every outcome, since a card flag fails that step after the
    verdict is written -- with the skip token the repo's other state commits carry, so a
    bookkeeping commit outside public/ starts no Cloudflare Pages build."""
    print("\nmaintain.yml wiring for the memo and the batch switch:")
    import glob
    import yaml
    wf_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".github", "workflows")
    readers = [os.path.basename(p) for p in glob.glob(os.path.join(wf_dir, "*.yml"))
               if "vars.MAINTAIN_BATCH" in open(p, encoding="utf-8").read()]
    assert not readers, "MAINTAIN_BATCH is read from the Actions UI in %s" % readers
    raw = open(os.path.join(wf_dir, "maintain.yml"), encoding="utf-8").read()
    doc = yaml.safe_load(raw)
    setters = [s.get("name") for job in doc["jobs"].values() for s in (job.get("steps") or [])
               if "MAINTAIN_BATCH" in (s.get("env") or {})]
    setters += ["job " + n for n, job in doc["jobs"].items() if "MAINTAIN_BATCH" in (job.get("env") or {})]
    if "MAINTAIN_BATCH" in (doc.get("env") or {}):
        setters.append("workflow env")
    assert not setters, "maintain.yml still sets MAINTAIN_BATCH (%s); siteconfig decides" % setters
    print("  ok  no workflow sets or reads MAINTAIN_BATCH")

    steps = doc["jobs"]["maintain"]["steps"]
    names = [s.get("name") for s in steps]
    run_i = names.index("Run maintenance")
    memo = os.path.basename(maintain.GOLDEN_MEMO_PATH)
    rec = [i for i, s in enumerate(steps)
           if ("git add %s" % memo) in (s.get("run") or "") and "push_main.sh" in (s.get("run") or "")]
    assert len(rec) == 1, "expected one step committing %s, found %d" % (memo, len(rec))
    step = steps[rec[0]]
    assert rec[0] > run_i, "the memo is committed before maintain.py writes it"
    assert "always()" in str(step.get("if")), "the memo commit is skipped when maintenance found something"
    assert "[skip ci]" in step["run"], "the memo commit would start a Cloudflare Pages build"
    assert steps[run_i].get("id") == "maint" and "steps.maint.outputs.memo_check" in raw, \
        "the run summary no longer reads whether the golden check was remembered"
    print("  ok  the memo is committed after the run, on any outcome, without a deploy")


def main():
    print("maintain.revalidate wiring:")
    # Both guards clean: no flags, both cards checked, one fetch per card.
    run("both_clean", {}, {}, exp_flags=[], exp_checked=2, exp_deferred=0, exp_fetches=2,
        exp_ok=["Alpha v. X", "Beta v. Y"], exp_undecided_names=[])
    # A fidelity flag is labeled and surfaced; completeness clean.
    run("fidelity_flag_labeled", {"Alpha v. X": cc_flag("holding misread")}, {},
        exp_flags=[("Alpha v. X", "fidelity: holding misread")], exp_checked=2)
    # A completeness flag is labeled and surfaced; fidelity clean.
    run("completeness_flag_labeled", {}, {"Beta v. Y": cp_flag("omits the SOL holding")},
        exp_flags=[("Beta v. Y", "completeness: omits the SOL holding")], exp_checked=2)
    # Both guards can fire on one card: two distinctly labeled flags, one fetch.
    run("both_flags_one_card", {"Alpha v. X": cc_flag("misread")}, {"Alpha v. X": cp_flag("omits")},
        exp_flags=[("Alpha v. X", "fidelity: misread"), ("Alpha v. X", "completeness: omits")],
        exp_checked=2)
    # A rate-budget stop on the first fetch defers the slice: nothing checked, one fetch attempted.
    run("defer_on_rate_budget", {"Alpha v. X": cc_flag("x")}, {"Alpha v. X": cp_flag("y")},
        text_stub=TextStub(raise_budget=True), exp_flags=[], exp_checked=0, exp_deferred=1, exp_fetches=1)
    # Both guards disabled: the slice is skipped entirely, with no fetch.
    run("both_guards_disabled", {}, {}, cross_model="", comp_model="",
        exp_flags=[], exp_checked=0, exp_deferred=0, exp_fetches=0)
    # An undecided guard is never stamped clean: a card whose cross-check came back
    # "unavailable" prints "undecided", not "ok", and is counted apart from `checked`.
    run("fidelity_unavailable_undecided", {"Alpha v. X": UNAVAILABLE}, {},
        exp_flags=[], exp_checked=1, exp_undecided=1, exp_fetches=2,
        exp_ok=["Beta v. Y"], exp_undecided_names=["Alpha v. X"])
    # Same for the completeness guard.
    run("completeness_unavailable_undecided", {}, {"Beta v. Y": UNAVAILABLE},
        exp_flags=[], exp_checked=1, exp_undecided=1,
        exp_ok=["Alpha v. X"], exp_undecided_names=["Beta v. Y"])
    # Both guards undecided on every card: nothing re-validated, nothing "ok".
    run("all_unavailable", {"Alpha v. X": UNAVAILABLE, "Beta v. Y": UNAVAILABLE},
        {"Alpha v. X": UNAVAILABLE, "Beta v. Y": UNAVAILABLE},
        exp_flags=[], exp_checked=0, exp_undecided=2, exp_ok=[],
        exp_undecided_names=["Alpha v. X", "Beta v. Y"])
    # A flag from one guard still stands when the other is undecided; the card is undecided.
    run("flag_stands_when_other_undecided", {"Alpha v. X": cc_flag("misread")},
        {"Alpha v. X": UNAVAILABLE},
        exp_flags=[("Alpha v. X", "fidelity: misread")], exp_checked=1, exp_undecided=1,
        exp_ok=["Beta v. Y"], exp_undecided_names=["Alpha v. X"])
    # A disabled guard is not "unavailable": with only the cross-check enabled, clean is clean.
    run("disabled_guard_not_undecided", {}, {"Alpha v. X": UNAVAILABLE}, comp_model="",
        exp_flags=[], exp_checked=2, exp_undecided=0, exp_ok=["Alpha v. X", "Beta v. Y"])

    print("\nmaintain.revalidate batch path (MAINTAIN_BATCH=1):")
    # All guards clean via one batch: no flags, both cards checked, 4 requests (2 cards x 2 guards).
    run_batch("batch_both_clean",
              {"1-fidelity": {"verdict": "match"}, "1-completeness": {"verdict": "complete"},
               "2-fidelity": {"verdict": "match"}, "2-completeness": {"verdict": "complete"}},
              exp_flags=[], exp_checked=2, exp_deferred=0, exp_fetches=2, exp_requests=4)
    # Grounded flags on both guards, one per card, are surfaced and labeled, with the quote folded in.
    run_batch("batch_grounded_flags",
              {"1-fidelity": {"verdict": "flag", "reason": "misread", "quote": "Why it matters"},
               "1-completeness": {"verdict": "complete"},
               "2-fidelity": {"verdict": "match"},
               "2-completeness": {"verdict": "flag", "reason": "omits X", "quote": "OPINION"}},
              exp_flags=[("Alpha v. X", 'fidelity: misread (drafted text at issue: "Why it matters")'),
                         ("Beta v. Y", 'completeness: omits X (opinion text omitted: "OPINION")')],
              exp_checked=2)
    # An ungrounded flag (quote not in the grounding text) is dismissed, not surfaced.
    run_batch("batch_ungrounded_dismissed",
              {"1-fidelity": {"verdict": "flag", "reason": "x", "quote": "not in the summary zzzzz"},
               "1-completeness": {"verdict": "complete"},
               "2-fidelity": {"verdict": "match"}, "2-completeness": {"verdict": "complete"}},
              exp_flags=[], exp_checked=2)
    # A per-request failure (ok=False) yields no flag and does not sink the rest of the batch,
    # but that card is undecided, not re-validated.
    run_batch("batch_unavailable_line",
              {"1-fidelity": "UNAVAIL", "1-completeness": {"verdict": "complete"},
               "2-fidelity": {"verdict": "match"}, "2-completeness": {"verdict": "complete"}},
              exp_flags=[], exp_checked=1, exp_undecided=1, exp_undecided_names=["Alpha v. X"])
    # A guard line that never comes back at all is likewise undecided.
    run_batch("batch_missing_line_undecided",
              {"1-fidelity": {"verdict": "match"}, "1-completeness": {"verdict": "complete"},
               "2-fidelity": {"verdict": "match"}},
              exp_flags=[], exp_checked=1, exp_undecided=1, exp_undecided_names=["Beta v. Y"])
    # A batch that does not finish within the budget defers the whole (already-fetched) slice.
    run_batch("batch_timeout_defers", {}, raise_timeout=True,
              exp_flags=[], exp_checked=0, exp_deferred=2, exp_fetches=2, exp_requests=4)
    test_batch_errors()
    test_summary_reports_undecided()

    test_finding_marker_matches_the_workflow()
    test_the_senior_review_can_never_suppress_a_flag()
    test_the_switch_lives_in_the_config_file()
    test_no_workflow_makes_the_switch_ui_only()

    test_golden_memo_reuses_a_recent_pass()
    test_golden_canary_expires_a_pass()
    test_golden_regression_is_never_reused()
    test_golden_error_is_never_remembered()
    test_batch_and_canary_live_in_the_config_file()
    test_the_workflow_commits_the_memo_and_not_the_batch_switch()

    print("\nALL TESTS PASSED (18 cases + batch errors + marker wiring + golden memo, canary and batch config)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
