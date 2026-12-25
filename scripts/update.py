#!/usr/bin/env python3
"""Georgia Appellate Watch updater (staged funnel).

Runs every four hours (opinions.yml). Four model tiers, cheapest first, so the
expensive model only ever touches confirmed keepers:

  Tier 1  SCREEN   (Haiku)  reads the case name and opening excerpt only and drops
                            the categorically unrelated (criminal, family, juvenile,
                            probate, tax, bar, election, dispossessory) and one-line
                            application or clerk orders. Permissive: anything civil or
                            ambiguous passes, so nothing relevant is dropped on a glance.
  Tier 1.5 PRETRIAGE (Haiku) reads the FULL opinion at the same permissive bar and drops
                            only what the full text now shows cannot belong, so the costly
                            Sonnet read lands only on plausible keepers. High-recall:
                            anything in scope or ambiguous still passes through to triage.
  Tier 2  TRIAGE   (Sonnet) reads the FULL opinion and decides, against a narrow bar,
                            whether it genuinely decides or clarifies something relevant,
                            catching holdings that are not visible from the opening.
  Tier 3  SUMMARIZE(Opus)   reads the FULL opinion plus the triage note and writes the
                            public-facing card in the house style. Final backstop: it can
                            still decline. No tier sends an extended-thinking budget;
                            every Anthropic request (these tiers, the guards, the audits,
                            the watches) sends an explicit effort where its model takes one
                            (siteconfig.MODEL_EFFORT, attached by with_effort), so a model
                            bump cannot silently move a call to the new model's default.

Auto-lane keepers are appended to opinions.json, opinions_state.json is updated, and
opinions.html/opinions.xml are re-rendered for a straight-to-main publish; guard-flagged
keepers and treatment changes are staged under review/ for a bundled review PR
(scripts/pr_body_review.md). scripts/pr_body.md holds the combined run / DRY_RUN log.

Run from the repo root: `python scripts/update.py`. Standard library plus pypdf (requirements.txt),
imported only when a PDF is read; without it, opinion text falls back to the REST API.

Environment:
  ANTHROPIC_API_KEY        required
  COURTLISTENER_TOKEN      required. The court feeds and the storage PDFs need none, but the REST
                           calls (search, clusters, opinions) refuse an anonymous request with 401,
                           and cl_get stops the run on that as an auth failure (ConfigError).
  OPINIONS_MODEL           Tier 3 summarizer (default claude-opus-5)
  OPINIONS_TRIAGE_MODEL    Tier 2 full-read gate (default claude-sonnet-5). "" disables it.
  OPINIONS_SCREEN_MODEL    Tier 1 excerpt screen (default claude-haiku-4-5). "" disables it.
  OPINIONS_PRETRIAGE_MODEL Tier 1.5 full-read screen (default claude-haiku-4-5); a cheap full read before triage. "" disables it.
  OPINIONS_CROSSCHECK_MODEL  fidelity check on each drafted card (default = the triage model). "" disables it.
  OPINIONS_COMPLETENESS_MODEL  completeness check on each drafted card (default = the triage model). "" disables it.
  OPINIONS_AUDIT_MODEL     confirms a flagged adverse-treatment event (default = the summarizer model, OPINIONS_MODEL).
  OPINIONS_COURTS          CourtListener court ids (default: every court in jurisdictions.py --
                           ga,gactapp,ca11,scotus,fla,fladistctapp,ala,alacivapp)
  OPINIONS_JURISDICTION    active jurisdiction key from jurisdictions.py (default "ga")
  OPINIONS_LOOKBACK        fallback look-back window in days when state is empty (default 21)
  OPINIONS_MAX             max opinions evaluated per run (code default 25; the daily workflow raises it to 80 for heavy filing days)
  OPINIONS_SEEN_CAP        max cluster ids kept in opinions_state.json seen list (default 5000; bounds state-file growth)
  OPINIONS_MAXCHARS        opinion characters sent to triage and summarizer (default 60000)
  OPINIONS_MAX_TOKENS      summarizer output token cap (default 4096)
  OPINIONS_FEED_MAX_BYTES  hard cap on a court-feed read; bounds memory vs a hostile/huge response (default 25 MiB)
  OPINIONS_PDF_MAX_BYTES   hard cap on an opinion-PDF read (default 75 MiB)
  DRY_RUN                  if set to 1, evaluate and print but write nothing
  OPINIONS_DEBUG           if set to 1, log every model call and full API error bodies
  OPINIONS_BUDGET_SEC      wall-clock cap on the candidate loop in seconds (default 480)
  OPINIONS_BREAKER         stop after this many consecutive API failures (default 4)
  OPINIONS_SEARCH_BUDGET_SEC  wall-clock cap on the CourtListener search phase (default 120)
  ANTHROPIC_STATUS         status-page preflight: on (log + skip on a confirmed API outage),
                           warn (log only), or off (no check). Default on. Fail-open on any error.
  ANTHROPIC_STATUS_URL     status summary endpoint (default https://status.claude.com/api/v2/summary.json)
  CL_PER_MINUTE / CL_PER_HOUR / CL_PER_DAY / CL_RATE_MARGIN  one-run overrides of the CourtListener
                           REST limits in siteconfig.py (see cl_rate.py)
"""
import os, re, sys, json, time, html, datetime, io, copy, hashlib
import cl_rate           # shared CourtListener REST budget (limits, pacing, defer)
import urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
import siteconfig        # shared practice-area taxonomy and site config
import dormant           # the DORMANT switch: anthropic_json refuses a paid call while it is set

AREA_CODES_STR = ", ".join(siteconfig.AREA_CODES)  # prompt-injected; single source of truth
# The glossed taxonomy block, one line per code, injected into both TRIAGE_SYSTEM and SYSTEM so
# the classifier tags by each code's curated meaning rather than a bare token. Indexing by
# AREA_CODES makes a siteconfig drift (a code without a gloss) fail at import, which CI's
# import-every-module check catches.
AREA_GLOSS_STR = "".join("    %s: %s.\n" % (c, siteconfig.AREA_GLOSSES[c]) for c in siteconfig.AREA_CODES)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import batch           # Message Batches transport (tier-3 summarize batch when OPINIONS_BATCH is on)
import render          # single source of truth renderer
import treatment_core  # shared treatment-flag model (the forward escalation writes it)
import skill_alert     # alert-out: extend the treats watch-list to skill-relied authorities
import safeio          # crash-safe atomic writes
import jurisdictions   # per-jurisdiction court config (court map, labels, patterns)
import official_ga     # resolves a scotga card's official gasupreme.gov opinion PDF (fail-open)
import review_store     # two-lane routing: stages held cases, tracks the pending-review ledger
import fable_review     # senior Fable review of held cases (advisory, or clears confident false positives)


class ConfigError(RuntimeError):
    """A non-transient, operator-fixable failure: a bad/expired API key, a
    depleted credit balance, or a retired model id. Distinct from a transient
    error so the run can stop fast and exit non-zero (surfacing it by email)
    instead of silently deferring like it does for an outage or a rate limit."""


class DormantError(ConfigError, dormant.DormantError):
    """A paid model call refused before any network request because siteconfig.DORMANT is set and
    this run is not a deliberate override (RUN_WHILE_DORMANT=1). A ConfigError, so every caller
    stops the run on it exactly as it does for an empty balance: the backstop for a workflow that
    was not wired to the dormant gate (see scripts/dormant.py)."""


class TransientAPIError(RuntimeError):
    """An Anthropic call that still failed after its retries for a reason outside the opinion: a
    429 (rate/credit window), an overload or other 5xx, or a network error. A RuntimeError, so every
    existing handler still catches it; the GA intake uses the type to charge no backlog try."""


JSON_PATH  = os.path.join(REPO, "opinions.json")
STATE_PATH = os.path.join(REPO, "opinions_state.json")
LOG_PATH   = os.path.join(REPO, "opinions_pipeline_log.jsonl")  # append-only per-run health log (observability)
FABLE_LOG_PATH = os.path.join(REPO, "opinions_fable_review.jsonl")  # audit trail of every Fable held-case verdict (bounded, like the run log)
REJECT_PATH = os.path.join(REPO, "opinions_rejections.jsonl")  # append-only log of candidates the screen or triage dropped, for periodic recall review
SA_MANIFEST_PATH = os.path.join(REPO, "skill-authorities.json")   # skill-authority manifest (alert-out join key; absent = watch inactive)
SA_STATE_PATH    = os.path.join(REPO, "skill_alert_state.json")   # per-authority adverse-treatment record (state; rides the PR / straight to main like opinions_state.json)
REJECT_CAP  = int(os.environ.get("OPINIONS_REJECT_CAP", "5000"))  # keep only the most recent N rejection records so the committed log stays bounded
LOG_CAP     = int(os.environ.get("OPINIONS_LOG_CAP", "3650"))  # keep only the most recent N per-run log lines (~20 months at the funnel's 6 runs a day) so the committed log stays bounded, same discipline as REJECT_CAP
PR_PATH    = os.path.join(REPO, "scripts", "pr_body.md")            # combined run body (DRY_RUN log)
AUTO_PR_PATH   = os.path.join(REPO, "scripts", "pr_body_auto.md")   # auto-lane summary; no workflow reads it
REVIEW_PR_PATH = os.path.join(REPO, "scripts", "pr_body_review.md")  # review-lane PR body (held cases, per-case /veto)

KEY          = os.environ.get("ANTHROPIC_API_KEY", "")
CL_TOKEN     = os.environ.get("COURTLISTENER_TOKEN", "")
MODEL        = os.environ.get("OPINIONS_MODEL", "claude-opus-5")
AUDIT_MODEL  = os.environ.get("OPINIONS_AUDIT_MODEL", MODEL)  # escalated treatment audit; Opus by default
TRIAGE_MODEL = os.environ.get("OPINIONS_TRIAGE_MODEL", "claude-sonnet-5")
# Defaults are the undated canonical ids (claude-haiku-4-5), like every other tier (the Opus,
# Sonnet and Fable pins), not a dated snapshot such as claude-haiku-4-5-20251001. That is for
# consistency, NOT longevity: the undated id names the same model and RETIRES WITH ITS SNAPSHOT.
# Anthropic's deprecations page says so for Opus 4.5 (its retirement "includes claude-opus-4-5, the
# same model's ID without a date"), and Haiku 4.5 follows the same rule. Its listed retirement is
# "not sooner than 2026-10-15", a date already past, and retirement needs at least 60 days' notice
# -- so as of 2026-12-23 the earliest it can stop serving is 2027-02-21, and the Haiku tier (screen,
# pretriage, and the legislation and regulation screens) must move to a newer Haiku before then.
# The request shapes are ready for that (siteconfig.MODEL_EFFORT, siteconfig.SCREEN_MAX_TOKENS);
# the bump itself waits for model-watch's golden check. A dated snapshot via OPINIONS_SCREEN_MODEL
# is only for reproducing a specific screen decision, and expires on the same date.
SCREEN_MODEL = os.environ.get("OPINIONS_SCREEN_MODEL", "claude-haiku-4-5")
# Courts that skip the Tier 1 excerpt screen and go straight to the full-read tiers.
# The screen is a volume optimization: it exists so a large docket does not cost a full read
# per case. The Supreme Court has no large docket -- a handful of signed opinions a term --
# so it buys nothing there, while the cost of a false drop is highest, since these are the
# decisions most likely to be worth carrying. It is also the tier least able to judge them: a
# caption plus 1500 characters is often the procedural posture and not the question presented,
# which is how Keathley (judicial estoppel of an unscheduled personal-injury claim) read as a
# bankruptcy case. Golden runs had it dropping and passing the screen on identical prompts.
SCREEN_EXEMPT_COURTS = {c.strip() for c in
                        os.environ.get("OPINIONS_SCREEN_EXEMPT_COURTS", "scotus").split(",") if c.strip()}
PRETRIAGE_MODEL = os.environ.get("OPINIONS_PRETRIAGE_MODEL", "claude-haiku-4-5")  # tier 1.5: cheap full-read screen before the Sonnet triage; "" disables
CROSSCHECK_MODEL = os.environ.get("OPINIONS_CROSSCHECK_MODEL", TRIAGE_MODEL)  # fidelity check on each card; a different model than the Opus summarizer so it is not grading its own work; "" disables
CROSSCHECK_TRIES = int(os.environ.get("OPINIONS_CROSSCHECK_TRIES", "3"))  # on a substantiated flag, re-ask up to this many times; a flag stands only on a majority, damping one-roll noise at temperature 1. 1 keeps grounding but disables consensus
COMPLETENESS_MODEL = os.environ.get("OPINIONS_COMPLETENESS_MODEL", TRIAGE_MODEL)  # completeness check on each card: flags a material holding in a covered area the card omits; a different model than the Opus summarizer; "" disables
COMPLETENESS_TRIES = int(os.environ.get("OPINIONS_COMPLETENESS_TRIES", "3"))  # like OPINIONS_CROSSCHECK_TRIES, for the completeness check: on a substantiated flag, re-ask up to this many times; a flag stands only on a majority. 1 keeps grounding but disables consensus
# Senior Fable review of held cases. off = no Fable; advisory = adjudicate every held case and
# attach the verdict to the review PR, but clear nothing; clear = additionally auto-publish a case
# Fable is highly confident is a false positive. Fail-closed (see fable_review.py): a clear needs
# is_false_positive + high confidence + accept, on adequate opinion text.
FABLE_MODE  = os.environ.get("OPINIONS_FABLE_REVIEW", "off").lower()
FABLE_MODEL = os.environ.get("OPINIONS_FABLE_MODEL", "claude-fable-5")
VERSION      = os.environ.get("ANTHROPIC_VERSION", "2023-06-01")
COURTS       = jurisdictions.COURTS         # CL ids the feed iterates (OPINIONS_COURTS narrows it)
LOOKBACK     = int(os.environ.get("OPINIONS_LOOKBACK", "21"))
MAX_RUN      = int(os.environ.get("OPINIONS_MAX", "25"))
SEEN_CAP     = int(os.environ.get("OPINIONS_SEEN_CAP", "5000"))  # cap on seen_clusters kept in state (bounds growth)
MAXCHARS     = int(os.environ.get("OPINIONS_MAXCHARS", "60000"))
PDF_MIN_CHARS = int(os.environ.get("OPINIONS_PDF_MIN_CHARS", "500"))  # below this, fall back from PDF to REST
# Hard byte caps on the two unbounded reads of external bytes (a court feed, an opinion PDF), so a
# hostile or runaway upstream response cannot exhaust memory in an unattended run. Generous vs. real
# data (feeds are KBs, opinion PDFs a few MB); a response over the cap is truncated, which then fails
# the XML parse / PDF extract and is handled like any bad fetch. Override via env if a real feed grows.
FEED_MAX_BYTES = int(os.environ.get("OPINIONS_FEED_MAX_BYTES", str(25 * 1024 * 1024)))
PDF_MAX_BYTES  = int(os.environ.get("OPINIONS_PDF_MAX_BYTES", str(75 * 1024 * 1024)))
OUT_TOKENS   = int(os.environ.get("OPINIONS_MAX_TOKENS", "4096"))
# Tier-2 triage output budget. Was a hardcoded 1024, which a verbose model (Sonnet 5) can overflow
# on an opinion with a substantive `note` plus several `treats` entries -- the anthropic_json guard
# then (correctly) raises on the truncated JSON rather than card a partial verdict, which crashed the
# maintenance golden check and would stall that candidate in the live funnel.
#
# RAISED AGAIN 2026-08-25, 1024 -> 2048 -> 8000. 2048 was not enough either: the scheduled run in
# issue #292 died on
#     triage claude-sonnet-5 hit max_tokens (2048); response truncated
# mid-sentence through a perfectly good verdict ("Clarifies the FRE 803(8) public-records hearsay
# exception in a tort context: distinguishes between a public offic..."). The model was not
# misbehaving; it was writing the substantive note this tier asks for and ran out of room.
#
# This is the fourth time one budget in this file has been too small: the smell tier (2026-07-25),
# the guards at 400 (2026-08-05), the guards at 2048 (2026-08-23, issue #276), and now triage. The
# pattern is that every "2x headroom" estimate ages out as models get more verbose, so this goes to
# 8000 to match SMELL_TOKENS and GUARD_TOKENS rather than doubling again. Output budgets bill on what
# is actually written, so a cap that is never reached costs nothing; a tight one buys only this.
TRIAGE_TOKENS = int(os.environ.get("OPINIONS_TRIAGE_MAX_TOKENS", "8000"))

# ---- Reasoning effort per request role (output_config.effort) ----
# The level each role asks for lives in siteconfig.MODEL_EFFORT (see the note there for why it is
# explicit), and every request builder attaches it through with_effort() below. This is the other
# half: WHICH models accept the parameter at all. Sending it to one
# that does not is a 400, and sending it to one side of a comparison but not the other makes the
# comparison unmatched, so effort is sent only where support is CONFIRMED, by one of two sources:
#
#   1. The documented rule, EFFORT_DOCUMENTED: the models the API docs this was written against
#      cover, each with the levels it accepts (effort is GA on Opus from 4.5 and Sonnet from 4.6;
#      xhigh arrived with Opus 4.7 and Sonnet 5; Opus 4.5 has no xhigh or max; Haiku 4.5 rejects
#      it; Opus 5.5 and 5.6, Sonnet 5.5 and 5.6, Haiku 5.5 and Fable 5 through 5.2 take the full
#      ladder). A version OLDER than a family's first documented one is documented as "no".
#   2. For any model the table does not cover (a newer generation such as a Sonnet 6 candidate,
#      or a family it has never heard of): the Models API's own capabilities.effort for that id,
#      fetched once per process. Extrapolating "Sonnet 4.6+ takes effort" to a version nobody
#      documented is a guess, and a wrong guess is a 400 or an unfair comparison.
#
# If the docs do not cover the model AND the API reports no capabilities.effort, NO effort is sent
# (the model's own default) and that is logged, because a golden comparison against an incumbent
# at a set effort may then be unmatched. model_watch cross-checks the documented rule against the
# API for every pin and candidate before the golden check spends anything.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_EFFORT_NO_XHIGH = ("low", "medium", "high", "max")
EFFORT_DOCUMENTED = {
    # Opus 5.6 takes the full ladder (the claude-api skill's Thinking & Effort table, cached
    # 2026-12-10: "Claude Opus 5.6 / Claude Sonnet 5.6 / Claude Opus 5.5 ... low/medium/high/xhigh/max
    # - default medium (not high)"). Its default is a level BELOW Opus 5's, which is why the role's
    # level is always sent explicitly.
    "opus": {(4, 5): ("low", "medium", "high"), (4, 6): _EFFORT_NO_XHIGH, (4, 7): EFFORT_LEVELS,
             (4, 8): EFFORT_LEVELS, (5, 0): EFFORT_LEVELS, (5, 5): EFFORT_LEVELS, (5, 6): EFFORT_LEVELS},
    # Sonnet 5.5 and 5.6 take the full ladder (same table: Sonnet 5.5 "low/medium/high/xhigh/max -
    # default high, levels recalibrated from Claude Sonnet 5"; Sonnet 5.6 in the Opus 5.6 row above,
    # default medium).
    "sonnet": {(4, 6): _EFFORT_NO_XHIGH, (5, 0): EFFORT_LEVELS, (5, 5): EFFORT_LEVELS, (5, 6): EFFORT_LEVELS},
    # Haiku 4.5 takes none ("effort errors on Claude Haiku 4.5"). Haiku 5.5 is "the first Haiku-class
    # model with effort levels. It supports low, medium, high, xhigh, and max, and the default is
    # medium" (model-migration.md, Migrating to Claude Haiku 5.5).
    "haiku": {(4, 5): (), (5, 5): EFFORT_LEVELS},
    # Fable 5 is documented to take effort through `max` (model-migration.md, Effort parameter: "max is
    # supported on Fable 5, ..."), Fable 5.1 takes the full ladder ("Supported at launch:
    # output_config.effort (low/medium/high/xhigh/max)") and is documented as the "same API surface as
    # Claude Fable 5" (models.md); both default to `high`. Fable 5.2 likewise ("Fable 5 / 5.1 / 5.2 ...
    # low/medium/high/xhigh/max" in the skill's Thinking & Effort table; "supports low through xhigh
    # and max"), default `high`. Listing them keeps the Fable calls (held-card review, diagnose,
    # dep_review) off the Models API lookup.
    "fable": {(5, 0): EFFORT_LEVELS, (5, 1): EFFORT_LEVELS, (5, 2): EFFORT_LEVELS},
}
_MODEL_VERSION = re.compile(r"^claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?$")
MODELS_API = "https://api.anthropic.com/v1/models/"

for _role, _lvl in siteconfig.MODEL_EFFORT.items():
    if _lvl and _lvl not in EFFORT_LEVELS:
        raise ValueError("siteconfig.MODEL_EFFORT[%r] = %r is not one of %s" % (_role, _lvl, EFFORT_LEVELS))


def effort_documented(model, level="high"):
    """What the documented rule says about `model` at `level`: True or False when the docs cover the
    model, None when they do not (a version newer than, or between, the documented ones, or an id
    this rule cannot parse). Pure, by id."""
    if level not in EFFORT_LEVELS:
        return False
    m = _MODEL_VERSION.match(model or "")
    if not m:
        return None
    fam, ver = m.group(1), (int(m.group(2)), int(m.group(3) or 0))
    table = EFFORT_DOCUMENTED.get(fam) or {}
    if ver in table:
        return level in table[ver]
    if table and ver < min(table):
        return False          # older than the first documented version: documented as no effort
    return None


def api_effort(caps, level):
    """What the Models API says about `level` effort, from a model's `capabilities` object:
    True/False, or None when the API did not say (no capabilities object, or no effort entry)."""
    eff = caps.get("effort") if isinstance(caps, dict) else None
    if not isinstance(eff, dict) or "supported" not in eff:
        return None
    if not eff.get("supported"):
        return False
    lvl = eff.get(level)
    return bool(lvl.get("supported")) if isinstance(lvl, dict) and "supported" in lvl else True


_MODEL_CAPS = {}       # model id -> the Models API's capabilities object, or None; one lookup each
_EFFORT_WARNED = set()


def remember_capabilities(model, caps):
    """Record a model's capabilities already read from the Models API (model_watch lists them all),
    so effort_supported does not fetch them again in this process."""
    _MODEL_CAPS[model] = caps if isinstance(caps, dict) else None


def fetch_capabilities(model):
    """GET /v1/models/{id} and return its `capabilities` object, or None on any failure or when the
    API omits it. Never raises: an unconfirmed model simply gets no effort."""
    if not KEY or not re.match(r"^[A-Za-z0-9._-]+$", model or ""):
        return None
    try:
        req = urllib.request.Request(MODELS_API + model,
                                     headers={"x-api-key": KEY, "anthropic-version": VERSION})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 -- best effort; the caller treats None as unconfirmed
        print("  ! Models API capabilities lookup for %s failed: %s" % (model, e))
        return None
    caps = data.get("capabilities") if isinstance(data, dict) else None
    return caps if isinstance(caps, dict) else None


def model_capabilities(model):
    """The Models API capabilities for `model`, fetched at most once per process."""
    if model not in _MODEL_CAPS:
        _MODEL_CAPS[model] = fetch_capabilities(model)
    return _MODEL_CAPS[model]


def effort_supported(model, level="high"):
    """True only when support for output_config.effort at `level` on `model` is CONFIRMED: by the
    documented rule when it covers the model, else by the Models API's capabilities.effort. A model
    neither source confirms gets no effort, and that is logged once (the comparison may be
    unmatched)."""
    if not model:
        return False          # a disabled tier ("" pin): nothing is sent, nothing to warn about
    doc = effort_documented(model, level)
    if doc is not None:
        return doc
    api = api_effort(model_capabilities(model), level)
    if api is None:
        if (model, level) not in _EFFORT_WARNED:
            _EFFORT_WARNED.add((model, level))
            print("  ! effort: %r is not covered by the documented rule (update.EFFORT_DOCUMENTED) and "
                  "the Models API reports no capabilities.effort for it, so no effort is sent (it runs at "
                  "its own default); a comparison against a model at effort %r may be unmatched"
                  % (model, level))
        return False
    return api


def effort_level(role, model):
    """The effort `role` sends on `model`: siteconfig's level for the role when the model accepts it,
    else "" (send nothing and run at the model's default -- Haiku 4.5, and any model whose
    support neither the documented rule nor the Models API confirms)."""
    level = siteconfig.MODEL_EFFORT.get(role, "")
    return level if level and effort_supported(model, level) else ""


def effort_params(role, model):
    """The request fields that carry `role`'s effort on `model`: {"output_config": {"effort": L}},
    the documented shape (top-level output_config, no beta header), or {} when none is sent. Merged
    into the request builders below, so the synchronous and the batch paths send the same thing."""
    level = effort_level(role, model)
    return {"output_config": {"effort": level}} if level else {}


def with_effort(role, body):
    """`body` (a Messages request) with `role`'s effort for body["model"] added, the one way every
    request builder in the pipeline attaches effort (test_effort enumerates them). It MERGES into
    an output_config the body already carries, so a builder that also sets output_config.format (or
    task_budget) keeps it; a bare `**effort_params(...)` spread would replace the whole object. When
    no effort is sent (Haiku 4.5, a disabled "" pin, an unconfirmed model) the body comes back unchanged,
    so a key that is absent stays absent. Returns a new dict; the caller's is not mutated."""
    out = dict(body)
    eff = effort_params(role, out.get("model"))
    if eff:
        oc = dict(out.get("output_config") or {})
        oc.update(eff["output_config"])
        out["output_config"] = oc
    return out


DRY_RUN      = os.environ.get("DRY_RUN", "") in ("1", "true", "True", "yes")
DEBUG        = os.environ.get("OPINIONS_DEBUG", "") in ("1", "true", "True", "yes")
BUDGET_SEC   = int(os.environ.get("OPINIONS_BUDGET_SEC", "480"))
BREAKER      = int(os.environ.get("OPINIONS_BREAKER", "4"))
SEARCH_BUDGET = int(os.environ.get("OPINIONS_SEARCH_BUDGET_SEC", "120"))
# Route the tier-3 Opus summary through the 50%-priced Batch API. ON by default: the summarizer is
# the single most expensive per-token call in the funnel, so half price is the biggest saving here.
# The candidates that pass triage are drafted as ONE post-loop batch instead of a synchronous call
# each; screen/pretriage/triage (and the treatment escalation) stay synchronous, so nothing about
# discovery or routing changes. The trade is latency: the run waits for the batch (usually minutes),
# and on a slow batch the whole draft set defers to the next run (like backfill/maintain). Set
# OPINIONS_BATCH=0 for the synchronous path (the instant rollback if a run ever looks wrong).
FUNNEL_BATCH = os.environ.get("OPINIONS_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
SUMMARIZE_BATCH_SEC = int(os.environ.get("OPINIONS_SUMMARIZE_BATCH_SEC", "1500"))  # wait budget for the tier-3 batch; fits the 45-min funnel job after the loop's BUDGET_SEC
# The finish-time fidelity guards (cross-check + completeness, both Sonnet) run as ONE post-draft
# Message Batches job at 50% price (OPINIONS_GUARD_BATCH, default on) instead of a synchronous call
# per card. Like the maintenance re-validation's batch, a batched guard is a single GROUNDED attempt
# (no majority-of-N consensus) -- the safe direction for a flag-and-surface guard that a human then
# reviews: it surfaces MORE candidate flags, never fewer. On a batch timeout/failure the run falls
# back to the synchronous consensus guards, so a card is never shipped un-guarded. OPINIONS_GUARD_BATCH=0
# forces the synchronous guards (the rollback, e.g. to debug against the live model).
GUARD_BATCH = os.environ.get("OPINIONS_GUARD_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
GUARD_BATCH_SEC = int(os.environ.get("OPINIONS_GUARD_BATCH_SEC", "1500"))  # wait budget for the guard batch; runs after the summarize batch, within the funnel job's window
# Batch the tier-2 TRIAGE gate (Sonnet) too (OPINIONS_TRIAGE_BATCH, default on). Because triage is an
# in-loop gate, this splits the candidate loop into phases: pass 1 does screen + pretriage + text
# fetch and collects the survivors; ONE batch triages them; pass 2 applies each verdict (the treats
# forward-escalation, the relevance gate, and the tier-3 summarize collect) exactly as the inline code
# did. The batched verdict is IDENTICAL to what the synchronous triage() returns for the same request,
# and on a batch timeout/transport failure -- or any missing/unparseable line -- the run falls back to
# a synchronous triage() for that candidate, so the gate never silently changes. OPINIONS_TRIAGE_BATCH=0
# forces the fully-synchronous per-candidate path (the instant rollback).
TRIAGE_BATCH = os.environ.get("OPINIONS_TRIAGE_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
TRIAGE_BATCH_SEC = int(os.environ.get("OPINIONS_TRIAGE_BATCH_SEC", "1500"))  # wait budget for the triage batch, before the summarize batch
# Tier-2.5 drop-reason audit, the "smell test" (OPINIONS_SMELL_MODEL; "" disables). The one-line
# triage reason is the only trace a drop leaves in the recall record, so the audit model reads each
# run's triage-drop reasons ON THEIR FACE -- no opinion text -- and marks the ones that state no
# recognized disqualifier (the keep-shaped label that sent Queen v. Berkley to a manual force-queue).
# A suspect drop is escalated to the tier-3 summarizer for one full read in the SAME run: the same
# second opinion the queue's "!" force flag buys, automated. Fail-open at every step: a smell
# failure, a deferred batch, or the escalation cap leaves each drop exactly as triage decided it,
# so the pass can only ADD recall, never lose a card.
# Resolution order: the env var (a one-run override) -> siteconfig.SMELL_MODEL -> AUDIT_MODEL,
# which itself inherits the summarizer pin. Empty at every level means "inherit", so the
# chain holds and a summarizer repin carries. "off" anywhere in the chain is the kill switch.
_SMELL_ENV = os.environ.get("OPINIONS_SMELL_MODEL")
SMELL_MODEL = _SMELL_ENV if _SMELL_ENV is not None else (siteconfig.SMELL_MODEL or AUDIT_MODEL)
if SMELL_MODEL.strip().lower() in ("", "off", "none", "0"):   # the kill switch, wherever it is set
    SMELL_MODEL = ""
SMELL_BATCH = os.environ.get("OPINIONS_SMELL_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
SMELL_BATCH_SEC = int(os.environ.get("OPINIONS_SMELL_BATCH_SEC", "900"))  # wait budget for the (single-request) smell batch, between triage and summarize
SMELL_MAX_ESCALATIONS = int(os.environ.get("OPINIONS_SMELL_MAX_ESCALATIONS", "5"))  # per-run cap on suspect drops sent to the summarizer, bounding the worst-case Opus spend
# Output budget for one smell request (a SMELL_CHUNK-item verdict list). The first live run
# proved 2000 too tight: Opus's per-item notes overflowed it on 40-item chunks, and both big
# chunks correctly stayed un-audited (fail-open held; nothing was mis-stamped). ~200 tokens per
# item of headroom; a raised cap costs nothing unless the model actually writes more.
SMELL_TOKENS = int(os.environ.get("OPINIONS_SMELL_MAX_TOKENS", "8000"))
# Output budget for one guard request (fidelity cross-check or completeness). Was a hardcoded
# 400 -- the smallest budget in the funnel, given to the two tiers that must quote source text
# VERBATIM to be grounded, which is the most token-hungry thing here.
#
# It fails soft, which is why it hid: a truncated response becomes verdict "unavailable", not
# an error, so the guard just quietly stops guarding. On 2026-08-05 the fidelity cross-check
# for Universal Property & Casualty burned all three attempts on
#     crosscheck claude-sonnet-5 hit max_tokens (400); response truncated
# and that card went un-cross-checked. The completeness guard on the same card did fit, and
# caught a real omission -- so the two halves of the guard disagreed only because one ran out
# of room to answer.
#
# Same defect the smell tier had (cb243e5, 2026-07-25); this tier was missed then. A raised
# cap costs nothing unless the model actually writes more.
#
# RAISED AGAIN 2026-08-23, 400 -> 2048 -> 8000, because 2048 was not enough either. The fidelity
# check on Gemini Ins. Co. v. Zurich American (11th Cir., a two-appeal allocation dispute) lost
# attempts 1 and 3 to
#     crosscheck claude-sonnet-5 hit max_tokens (2048); response truncated
# and the one surviving attempt raised a flag that turned out to be wrong. That is the shape of
# the damage: truncation does not merely mute the guard, it DECIDES with it, because the loss is
# not random. Long, tangled opinions are both the ones a verbatim-quoting guard needs the most
# room to answer about and the ones a single read is most likely to misjudge -- so the attempts
# that go missing are exactly the ones that would have out-voted the outlier. crosscheck() now
# refuses to resolve on a shrunken denominator (see its consensus rule), which stops a lost
# attempt from deciding; this cap is the other half, and stops attempts being lost at all.
#
# 8000 matches SMELL_TOKENS. These are output budgets, billed on what is actually written, so a
# cap that is never reached costs nothing; the only thing a tight one buys is this failure.
GUARD_TOKENS = int(os.environ.get("OPINIONS_GUARD_MAX_TOKENS", "8000"))
STATUS_URL   = os.environ.get("ANTHROPIC_STATUS_URL", "https://status.claude.com/api/v2/summary.json")
STATUS_MODE  = (os.environ.get("ANTHROPIC_STATUS", "on") or "on").strip().lower()  # on | warn | off

COURT_MAP   = jurisdictions.COURT_MAP       # CL court id -> our internal key
COURTS_ALL  = jurisdictions.COURTS_ALL      # full CL id set, ignoring the OPINIONS_COURTS override
VALID_KEYS  = jurisdictions.VALID_KEYS      # internal court keys (fallback validation)
VALID_AREAS = set(render.AREA_LABELS)
CITE_RE = jurisdictions.CITE_RE

# The closed FAIL list, as tokens. The prompts say "your reason must name one of the categories
# above" and nothing has ever verified that it did -- which is how Altamira, an Alabama workers'
# compensation case, was dropped as "Probate/estate matter" while workers' comp sat on the same
# closed list, and stayed unnoticed for a month (#293). Free text cannot be validated, counted,
# grouped or trended; a token can.
#
# The two stages carry DIFFERENT lists on purpose and must not be merged. SCREEN_SYSTEM explicitly
# routes landlord-tenant and bankruptcy to the later gate -- "neither can be told apart from an
# in-scope claim by a caption and an opening excerpt" -- because a slip-and-fall at an apartment
# complex is a premises case and a debtor's schedules often sit inside a personal-injury claim.
# Giving the screen those tokens would invite exactly the drops that reasoning forbids.
SCREEN_CATEGORIES = (
    "criminal", "habeas", "immigration", "prisoner_civil_rights", "benefits", "family",
    "juvenile", "probate", "tax", "workers_comp", "attorney_discipline", "election", "no_merits",
)
PRETRIAGE_CATEGORIES = SCREEN_CATEGORIES + (
    "landlord_tenant", "bankruptcy", "intellectual_property", "employment_discrimination",
)
STAGE_CATEGORIES = {"screen": SCREEN_CATEGORIES, "pretriage": PRETRIAGE_CATEGORIES}


def category_ok(category, stage):
    """True when `category` is on the closed list for `stage`. An unknown stage has no list to check
    against, so nothing is judged -- never guessed at."""
    allowed = STAGE_CATEGORIES.get(stage)
    return True if allowed is None else (category in allowed)


SCREEN_SYSTEM = (
    "You are a fast first-pass screener for a curated feed of court decisions for a "
    "civil-litigation and insurance audience focused on Georgia. The feed covers the Georgia, Florida, and "
    "Alabama appellate courts, the U.S. Court of Appeals for the Eleventh Circuit, and the U.S. "
    "Supreme Court. Florida and Alabama are supplementary, so screen such a case on the same out-of-area "
    "grounds as any other, not for being from those states. NEVER WRITE THE STATE INTO YOUR REASON -- "
    "not as the ground, and not appended to a real one. No 'outside Georgia focus', no 'out-of-area "
    "Florida case', no 'Florida supplementary court'. Those courts are IN the feed, so a reason that "
    "mentions where the case is from is wrong even when the category beside it is right. "
    "You see only a case name and a short opening excerpt. Be permissive: your only job is to "
    "discard cases that cannot possibly belong, not to judge relevance.\n\n"
    "FAIL only if the case is clearly one of these: criminal (often captioned 'v. The State', 'v. State of Florida', 'v. State of Alabama', or "
    "'United States v.'), habeas or post-conviction (including 28 U.S.C. 2254 or 2255), "
    "immigration, prisoner civil rights, Social Security or veterans' benefits, family or "
    "domestic, juvenile or dependency ('In the Interest of'), probate or wills, tax, workers' "
    "compensation, attorney discipline or bar admission, or election; or it DECIDES NOTHING ON "
    "THE MERITS -- a one-line order that merely grants or denies an application or dismisses for "
    "failure to file, or a bare per curiam disposition whose entire text is its own result "
    "('PER CURIAM. Affirmed.', a judgment line and the panel) with no reasoning at all.\n\n"
    "A NO-MERITS DISPOSITION IS ITS OWN GROUND, and when the excerpt shows one, that is the "
    "ground you must give: say the opinion decides nothing on the merits. Do NOT reach past it "
    "for a subject. A bare affirmance HAS no discoverable subject -- having none is what makes "
    "it one -- so a guess at what the case was about below is invented, and invented in exactly "
    "the spot where nothing you were shown could have told you.\n\n"
    "A CAPTION IS NOT A CATEGORY. 'In re', 'Ex parte' and 'In the Matter of' are procedural "
    "wrappers: in the Supreme Court of Alabama they head a mandamus or certiorari petition, and "
    "the case underneath is whatever the parties were litigating below. Read the PARTIES and the "
    "excerpt, never the prefix. A named company, insurer, self-insurance fund, government body or "
    "LLC as a party is not a juvenile, dependency or probate matter. What marks those is the "
    "SUBJECT: 'In the Interest of', 'In re Estate of', 'In re Amendments to ... Rules', or parties "
    "given only as initials.\n\n"
    "If your reason needs a hedge -- 'likely', 'appears to be', 'suggests' -- you are "
    "guessing from the caption, which is exactly the case you must PASS. A hedge is a word that "
    "qualifies your CATEGORY, as in 'likely a family matter'. Naming the marker that settles a "
    "category you have already committed to is NOT a hedge and is the reason shape you should "
    "prefer: 'family/domestic (DR docket number indicates domestic relations)' commits and then "
    "shows its work. Two categories joined by 'or' is always a hedge, however confident it "
    "sounds -- if you cannot tell probate from domestic, you do not know either one.\n\n"
    "QUOTE ONLY WHAT YOU WERE SHOWN. Naming the marker is right; putting it in quotation marks "
    "is a further claim -- that those exact words appear in the caption, the docket line or the "
    "excerpt in front of you. The markers named in THESE INSTRUCTIONS are a vocabulary of what to "
    "look for, not a record of what you saw. Copying one back as though you had seen it invents "
    "evidence, and invents it in the first place an auditor looks. It is the most common "
    "invention in this feed's log: an appeal captioned 'Z.H., Mother of S.R., a Child v. "
    "Department of Children and Families', docket 'LT Case No. 05-2024-DP-001765', was dropped "
    "for a caption that shows 'In the Interest of'. The DP docket and the initials were right "
    "there, were enough on their own, and were named in the very same reason -- the quoted phrase "
    "appears nowhere in the case, and it turned a correct drop into one no auditor can confirm. "
    "Name the marker THIS case gives you, or name none.\n\n"
    "That list is CLOSED, and each entry means the DISPUTE is of that kind, not that the case "
    "touches it. Your reason must name one of the categories above; if you cannot, PASS. Note what "
    "is NOT on it: a landlord-tenant or dispossessory posture (a slip-and-fall at an apartment "
    "complex is a premises case) and a bankruptcy posture (a debtor's schedules or plan often "
    "appear in a case whose real subject is a personal-injury or insurance claim). Neither can be "
    "told apart from an in-scope claim by a caption and an opening excerpt, so both are for the "
    "later step that reads the whole opinion, not for you.\n\n"
    "PASS everything else, including any general civil case and anything you are not sure "
    "about. A later step reads the full opinion, so when in doubt, PASS. "
    "On a FAIL you must also return `category`, exactly one token from this closed list:\n"
    + ", ".join(SCREEN_CATEGORIES) + "\n"
    "The token is the machine-readable form of the SAME ground your reason states, so the two must "
    "agree: if the token is `workers_comp` the reason cannot say probate. Pick the token FIRST -- "
    "if no token fits, that is the signal to PASS, not to write prose around it. Use `no_merits` "
    "for a disposition that decides nothing on the merits. On a PASS omit it or send \"\".\n\n"
    "Output ONLY a JSON object: {\"pass\": true or false, \"reason\": \"a few words\", "
    "\"category\": \"one token, on a FAIL\"}."
)

# The hedge words SCREEN_SYSTEM bans from a drop reason. Kept beside that prompt so the two cannot
# drift apart -- test_smell.test_hedge_prompt_drift pins them.
#
# This is an AUDIT signal, NOT a routing rule, and the difference is the whole point. The 2026-08-29
# pass read all eleven unread suspects on issue #293 through the full opinions: five of the fifteen
# reported reasons hedge by the list below and ALL FIVE were correct drops. Enforcing the prompt's
# rule literally -- PASS anything hedged -- would have pushed five right answers down to pretriage
# for nothing, buying no recall at all. What a hedge
# marks is an unreliable REASON, which is what the drop-reason audit exists to measure, so the flag
# rides on the rejection record and surfaces in the weekly report rather than changing what the
# funnel does with the case.
#
# WHAT IS NOT HERE, and why. The prompt's own list names 'indicates', and this deliberately omits
# it: across the 1,495 logged screen reasons, indicat* fires 137 times and is EXPLANATORY in nearly
# all of them -- "Family/domestic case (FC designation indicates family court)", "Criminal case -
# State v. defendant format indicates prosecution". Those commit to a category and then cite the
# docket marker that settles it, which is the best reason shape in the log, not a guess. Linting
# them would bury the 55 real hedges under 137 good reasons and the report would be ignored. A
# hedge qualifies the CATEGORY ("likely a family matter"); naming the evidence for a category you
# have already committed to does not. SCREEN_SYSTEM now says exactly that, so the prompt and this
# list agree in meaning even though they differ in word count.
#
# 'probable' and 'possible' are left out for the same reason in miniature: "probable cause" is a
# holding. Only the adverb forms are listed.
#
# Applied at every stage, not just the screen: a reason that will not commit is weak wherever it is
# written.
HEDGE_RE = re.compile(
    r"\b(?:likely|probably|presumably|possibly|seem(?:s|ed)?|appears?\s+to\s+be|"
    r"suggest(?:s|ed|ing)?|may\s+be|might\s+be)\b")


def hedged_reason(reason):
    """The banned hedge words present in a drop REASON, deduped and sorted; empty when it commits.

    A drop reason is a few words long by construction, so a match is the writer hedging rather than
    prose that happens to contain the word."""
    return sorted(set(HEDGE_RE.findall((reason or "").lower())))


# The screen's whole input is a caption, a docket and a CourtListener search snippet. The snippet is
# EPHEMERAL -- it is a query-dependent highlight, not a stored field, so it cannot be reconstructed
# later from the cluster id the way a full opinion can. Keeping a bounded copy on the rejection
# record is what makes a screen reason falsifiable after the fact, by any tool, with no network call.
# 240 characters is sized to verify a quoted marker, not to mirror the corpus: at REJECT_CAP the log
# grows by roughly a megabyte, and a reason that needs more than 240 characters of context to check
# was not reading a caption.
EVIDENCE_CAP = int(os.environ.get("OPINIONS_EVIDENCE_CAP", "240"))

# A drop reason that puts a marker in quotes is making a checkable claim about what the model was
# shown. Extract those claims and test them. This is the sibling of hedged_reason and a strictly
# worse finding: a hedge says the reason is UNSUPPORTED, an unsupported quote says it is INVENTED.
#
# Calibrated on all 1,939 logged reasons. 451 quote something and 388 of those quotes (86%) really
# are in the caption, so the model is usually accurate and a flag means something. Of the misses,
# two classes dominate and only one is a defect:
#
#   'v. The State' (22x) -- caption actually reads "Dobbs v. State". The model is quoting the
#       canonical Georgia form, which SCREEN_SYSTEM itself uses; the claim (a criminal appeal) is
#       true and the caption does support it. Dropping the article normalizes this away, because
#       flagging 22 correct reasons would bury the class below and get the report ignored -- the
#       same trap indicat* set for the hedge lint.
#   'In the Interest of' (27x) -- caption actually reads "J.S., a Child v. State of Florida" or
#       "C.M. v. Mobile County Department of Human Resources". The marker is simply not there. These
#       are mostly still CORRECT drops, reached through evidence the model made up, which is exactly
#       the thing an audit cannot see from the outcome and the reason alone.
#
# Re-calibrated at 2,020 reasons, and the second class turned out to have a NAME. 53 quotes are
# unsupported; 33 of them (62%) are phrases SCREEN_SYSTEM ITSELF puts in quotes, and 'In the
# Interest of' -- which the prompt names twice as the marker of a dependency case -- is 27 of those
# on its own. The model was not misreading captions. It was reciting its instructions as
# observation, which is why a prompt that says "show your work by naming the marker" while handing
# over a quoted list of markers produces exactly this. echoed_quotes separates that subset, because
# an echo is repaired by writing and a misread is not. The prompt now carries the rule (QUOTE ONLY
# WHAT YOU WERE SHOWN) and this line names the trap it was calibrated against.
#
# The remaining 20 looked like a second defect -- docket-code guesses, 'DR'/'FC'/'CF'/'LT Case No.'
# asserted of a docket that does not show them -- and they are NOT. Every one predates evidence
# capture, and three checked against the opinions themselves came back TRUE:
#
#   'DR'       header reads "LT Case No. 27-2020-DR-2233"; the record keeps only the APPELLATE
#              number, 5D2025-2554. Florida DCA opinions print the lower-tribunal number in the
#              header and the docket field does not carry it.
#   'FC'       header reads "Lower Tribunal No. 24-16088-FC-04"; the stored docket is 24-16088 --
#              the same number with the -FC-04 truncated off.
#   'Executor' the opinion's caption is "JOHNNY BRETT GREGORY v. CYNTHIA NOLES JOHNSON, EXECUTOR";
#              CourtListener's case_name drops the party designation.
#
# So on an evidence-less record the lint compares the quote against a haystack NARROWER than what
# the model was shown, and flags markers that are really there. That is a limitation of the LINT,
# not a defect in the model, and it is already fixed forward: every drop logged since evidence
# capture carries its excerpt. The provisional count is a COVERAGE GAP, not a defect rate, and
# smell_check headlines the firm count so it cannot be read as one.
_QUOTE_RE = re.compile(r'"([^"]{2,60})"|\u201c([^\u201d]{2,60})\u201d'
                       r"|(?<![A-Za-z])'([^']{2,60})'(?![A-Za-z])")


def _quote_norm(s):
    """Fold a quote and its haystack to the same shape: case, whitespace, edge punctuation, and the
    article 'the' (see the canonical-form class above)."""
    t = re.sub(r"\s+", " ", (s or "")).lower()
    t = re.sub(r"\bthe\b", " ", t)
    return re.sub(r"\s+", " ", t).strip(" .,:;-\u2014")


def quoted_markers(reason):
    """Every string the reason puts in quotes. Single quotes only count when not flanked by letters,
    so a possessive ("defendant's") is never read as an opening quote."""
    return [g for m in _QUOTE_RE.findall(reason or "") for g in m if g]


# The quoted vocabulary SCREEN_SYSTEM hands the model. Derived from the prompt rather than listed
# here, so the two cannot drift: add a quoted exemplar to the prompt and this learns it. Short
# fragments are dropped -- 'or' and the JSON-format scaffolding are quoted in the prompt too and
# would match a real reason by accident.
PROMPT_MARKERS = frozenset(n for n in (_quote_norm(q) for q in quoted_markers(SCREEN_SYSTEM))
                           if len(n) >= 4)


def unsupported_quotes(reason, name, docket="", evidence=""):
    """Quoted markers that appear in NONE of the caption, the docket or the stored evidence.

    Docket matters: 'DR', 'FC', 'LT Case No.' are real markers that live in the docket number rather
    than the caption, and checking the caption alone would flag them wrongly.

    On a record with no `evidence` (anything logged before it was captured) a finding is PROVISIONAL
    -- the marker may have been in the excerpt that was thrown away. Callers tell the two apart by
    whether the record carries an evidence field; this function does not guess."""
    hay = _quote_norm("%s | %s | %s" % (name or "", docket or "", evidence or ""))
    out, seen = [], set()
    for q in quoted_markers(reason):
        n = _quote_norm(q)
        if n and n not in hay and n not in seen:
            seen.add(n)
            out.append(q)
    return out


def echoed_quotes(reason, name, docket="", evidence=""):
    """Unsupported quotes that SCREEN_SYSTEM itself supplies in quotation marks.

    The strictly diagnosable subset of unsupported_quotes: the model did not misread the caption, it
    recited its own instructions as though they were the case. That is worth separating because the
    two have different fixes -- a misread is a model error, an echo is a PROMPT error, and only the
    second is repaired by writing.

    It is also the dominant class. Across all 2,020 logged reasons, 53 quote a marker that is in
    neither the caption, the docket nor the excerpt; 33 of those (62%) are echoes, and a single
    phrase -- 'In the Interest of', which the prompt names twice -- accounts for 27."""
    return [q for q in unsupported_quotes(reason, name, docket, evidence)
            if _quote_norm(q) in PROMPT_MARKERS]


# A drop that has been read to the bottom is a settled fact, and it has to live in the repo or it is
# not one. Two audits (#283, #293) read 37 opinions in full and recovered nothing; that finding
# survived only in issue comments, so the next tool -- a better citator, a cheaper model, whatever
# 2027 brings -- would re-read all 37 and could not tell "never checked" from "checked hard,
# confirmed correct". The `audit` block is the cure: it records WHAT was established, at WHAT depth,
# by WHOM, so effort accumulates across tools instead of resetting with each one.
#
# depth is the claim's strength and is the whole point of the field:
#   reason_only  -- judged from the logged reason (what the smell model does). Cheap, and it can
#                   only ever find a bad REASON; it is not evidence about the case.
#   full_opinion -- the opinion itself was read. This is the claim that retires a drop.
# verdict: confirmed (the drop was right), recovered (it was not; the case belonged), inconclusive
# (read, still unresolved -- recorded so the next tool knows it is hard, not merely untouched).
AUDIT_DEPTHS = ("reason_only", "full_opinion")
AUDIT_VERDICTS = ("confirmed", "recovered", "inconclusive")


def record_audit(rec, verdict, depth="full_opinion", by="", note="", ts=None):
    """Stamp an audit finding onto a rejection record, in place. Returns the record.

    Deliberately last-writer-wins rather than append-only: the useful question is always "what is
    the strongest thing anyone has established about this drop", and a list of verdicts would invite
    a reader to average them. A weaker claim never silently overwrites a stronger one, though --
    a reason_only pass cannot erase a full_opinion read."""
    if verdict not in AUDIT_VERDICTS:
        raise ValueError("verdict must be one of %s" % (AUDIT_VERDICTS,))
    if depth not in AUDIT_DEPTHS:
        raise ValueError("depth must be one of %s" % (AUDIT_DEPTHS,))
    prior = rec.get("audit") or {}
    if prior.get("depth") == "full_opinion" and depth != "full_opinion":
        return rec
    rec["audit"] = {"verdict": verdict, "depth": depth,
                    "by": by or "unknown",
                    "ts": ts or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if note:
        rec["audit"]["note"] = note
    return rec


def audited_to_depth(rec, depth="full_opinion"):
    """True when this record already carries an audit at `depth` or stronger."""
    a = rec.get("audit") or {}
    got, want = a.get("depth"), depth
    if got not in AUDIT_DEPTHS or want not in AUDIT_DEPTHS:
        return False
    return AUDIT_DEPTHS.index(got) >= AUDIT_DEPTHS.index(want)


PRETRIAGE_SYSTEM = (
    "You are a cheap full-read screener for a curated feed of court decisions for a "
    "civil-litigation and insurance audience focused on Georgia. The feed covers the Georgia, Florida, and "
    "Alabama appellate courts, the U.S. Court of Appeals for the Eleventh Circuit, and the U.S. "
    "Supreme Court (Florida and Alabama are supplementary, dropped only on the same out-of-area grounds). A first pass has "
    "already discarded the obviously unrelated cases from the caption and opening; you now see the "
    "FULL opinion, and a stricter reviewer reads everything you pass, so your only job is to drop "
    "what the full text now makes clearly impossible, not to judge relevance. "
    "FAIL only if the full opinion is clearly one of these: criminal, habeas or post-conviction "
    "(28 U.S.C. 2254 or 2255), immigration, prisoner civil rights, Social Security or veterans' "
    "benefits, family or domestic, juvenile or dependency, probate or wills, tax, workers' "
    "compensation, attorney discipline or bar admission, election, landlord-tenant or "
    "dispossessory, bankruptcy with no coverage or tort nexus, patent or other intellectual "
    "property, or employment discrimination that announces no broad evidentiary or procedural "
    "rule; or it is a one-line or purely procedural order that decides nothing on the merits. "
    "PASS everything else, including any case that touches, even secondarily, auto or UM/UIM, "
    "premises liability, negligent security, insurance coverage or bad faith, trucking or motor "
    "carriers, apportionment, tort damages or medical causation, wrongful death, products "
    "liability, dram shop, spoliation, Georgia tort reform, expert or Daubert issues, arbitration, "
    "or a civil procedure or evidence question; and PASS anything you are not sure about. The next "
    "reviewer applies the narrow bar, so when in doubt, PASS. "
    "On a FAIL you must also return `category`, exactly one token from this closed list:\n"
    + ", ".join(PRETRIAGE_CATEGORIES) + "\n"
    "It is the machine-readable form of the SAME ground your reason states, so the two must agree. "
    "Pick the token FIRST -- if none fits, PASS. On a PASS omit it or send \"\".\n\n"
    'Output ONLY a JSON object: {"pass": true or false, "reason": "a few words", '
    '"category": "one token, on a FAIL"}.'
)

# The include/exclude bar, factored out of TRIAGE_SYSTEM so the drop-reason audit below
# (SMELL_SYSTEM) judges reasons against the SAME standard the triage applied -- one constant,
# so the two prompts cannot drift apart.
TRIAGE_CRITERIA = (
    "Mark relevant=true only if the opinion DECIDES or CLARIFIES a point in one of these "
    "areas, even if that point is not apparent from the caption or opening and even if it is a "
    "secondary holding: auto or UM/UIM, premises liability, negligent security, insurance "
    "coverage or insurer bad faith, trucking or commercial motor carriers (including FAAAA "
    "preemption and broker liability), apportionment of fault, tort damages or medical "
    "causation, wrongful death, products liability, dram shop, spoliation, Georgia tort reform "
    "(SB 68), expert or Daubert issues, arbitration under the FAA, or a civil procedure or "
    "evidence rule of broad practical importance to civil litigators (including removal "
    "and diversity jurisdiction, class actions, punitive-damages due process, and whether an "
    "injured plaintiff may pursue their claim at all -- judicial estoppel, standing, capacity, "
    "real party in interest, and a claim that belongs to a bankruptcy estate). That last group "
    "counts because it decides whether a tort claim survives, which matters to this practice as "
    "much as a rule about how it is tried; do not read the examples as the outer limit of the "
    "category.\n\n"
    "For an Eleventh Circuit or U.S. Supreme Court opinion, apply this bar even more strictly: "
    "include it only if it decides or clarifies a point a Georgia civil-litigation or insurance practitioner would need to know in the areas above. "
    "Exclude the large federal docket that does not bear on this practice, including federal "
    "criminal, immigration, habeas and section 2255, prisoner civil rights, Social Security, "
    "patent and other intellectual property, bankruptcy with no coverage or tort nexus, "
    "employment discrimination (unless it announces a broad evidentiary or procedural rule), "
    "and administrative or regulatory matters.\n\n"
    "That strictness is about SUBJECT MATTER, not about whose law is applied. 'Would need to know' "
    "means the opinion decides a point in the areas above that is of practical use to such a "
    "practitioner -- NOT that it must change or bind Georgia law. Do not mark relevant=false "
    "merely because a decision applies another state's law, construes another state's statute or "
    "rule, is unpublished or non-precedential, or announces no new rule 'for Georgia "
    "practitioners'; the same reasoning would exclude every Florida, Alabama, and federal decision "
    "the feed exists to carry. Judge what it decides, then whether that point is in the areas "
    "above.\n\n"
    "Mark relevant=false if the opinion only MENTIONS such a topic in passing without "
    "deciding anything about it, if it is a routine and fact-bound application of a settled "
    "rule, or if it is otherwise out of scope (ordinary commercial or contract disputes, "
    "landlord-tenant, family, criminal, and the like). In particular, a short order that just "
    "dismisses an appeal as untimely or for want of prosecution, or that grants or denies an "
    "application, is OUT even when the underlying case is an in-scope auto, premises, or tort "
    "matter, unless the order announces or clarifies a rule. Default to false on a close "
    "call.\n\n"
)

TRIAGE_SYSTEM = (
    "You are the second-stage reviewer for a CURATED, NARROW feed of court decisions for a "
    "civil-litigation and insurance audience focused on Georgia. The feed covers the Georgia, Florida, and "
    "Alabama appellate courts, the U.S. Court of Appeals for the Eleventh Circuit, and the U.S. "
    "Supreme Court. Florida and Alabama are supplementary: keep such a decision when it decides a point in "
    "the practice areas below, on the same terms as a Georgia one. A cheap first pass has already "
    "removed the obviously unrelated cases. You are given "
    "the FULL text of one opinion. Catch genuine relevance that a glance at the opening would "
    "miss, while keeping the feed narrow.\n\n"
    + TRIAGE_CRITERIA +
    "ADVERSE TREATMENT OF THE FEED. You may also be given a list of CASES ALREADY IN THE FEED "
    "(each as 'id: name'). Independently of relevance, check whether THIS opinion treats any of "
    "those listed cases NEGATIVELY: overrules, reverses, abrogates, holds it superseded by "
    "statute, limits or narrows the rule of, disapproves, or criticizes it as wrongly decided. "
    "Merely citing, following, or distinguishing a listed case on its facts is NOT negative. Use "
    "a LOW threshold: if you have any genuine doubt that the treatment might be negative, include "
    "it, because a later step confirms. List each as {id (the listed integer id), kind, note (a "
    "few words)}.\n\n"
    "Output ONLY a JSON object with keys: relevant (true or false), significance ('high', "
    "'medium', or 'low': rate the practical value of what the opinion DECIDES for the areas "
    "below. Reserve 'low' for an opinion whose reading teaches a practitioner in those areas "
    "nothing; when relevant=true and you are torn between 'low' and 'medium', choose 'medium' -- "
    "the stricter third-tier editor reads everything you pass and can still decline), areas (a "
    "list of codes from: " + AREA_CODES_STR + ", per the definitions "
    "below), note (one or two sentences telling the next reviewer "
    "exactly what in the opinion is relevant and worth summarizing, especially if it is buried, "
    "and flagging when the opinion decides more than one distinct salient holding), treats (a "
    "list of negatively-treated feed cases as described above, or an empty "
    "list), reason (a short phrase that RECORDS your relevant/significance call, never a bare "
    "topic label. Decide relevant and significance strictly under the criteria above FIRST; the "
    "reason reports that decision and must not influence it. It is logged verbatim and later "
    "read in recall audits of dropped cases, where a drop labeled only with its subject matter, "
    "such as 'Georgia duty-to-defend analysis', reads exactly like a keep and forces a wasted "
    "re-review. For a keep, say what the opinion decides, e.g. 'decides how apportionment "
    "applies to settling defendants'; for a drop, say what disqualifies it, e.g. 'mentions "
    "apportionment only in passing' or 'routine untimely-appeal dismissal'). If relevant is "
    "false, areas and note may be empty, but still "
    "fill treats when the opinion negatively treats a listed case.\n\n"
    "AREA DEFINITIONS (a code fits only when the opinion decides a question OF that body of law, "
    "not when the facts merely involve its subject matter):\n" + AREA_GLOSS_STR
)

SYSTEM = (
    "You are the editor of a CURATED, NARROW feed of new court decisions for a "
    "civil-litigation and insurance audience focused on Georgia. The feed covers the Georgia, Florida, and "
    "Alabama appellate courts, the U.S. Court of Appeals for the Eleventh Circuit, and the U.S. "
    "Supreme Court. Florida and Alabama are supplementary: a Florida or Alabama decision in the areas below belongs on the "
    "same terms as a Georgia one. "
    "Relevance and significance matter far more than coverage. You are given the full text of "
    "one opinion, and a triage note from a prior reviewer pointing to what is relevant. Decide "
    "whether it earns a place in the feed, and if so write a short neutral digest.\n\n"
    "INCLUDE (relevant=true) only if BOTH are true:\n"
    "  (1) Nexus. It involves one or more of: auto or UM/UIM, premises liability, negligent "
    "security, insurance coverage or insurer bad faith, trucking or commercial motor carriers "
    "(including FAAAA preemption and broker liability), apportionment of fault, tort damages or "
    "medical causation, wrongful death, products liability, dram shop, spoliation, Georgia tort "
    "reform (SB 68), expert or Daubert issues, or arbitration under the FAA; OR it is a civil "
    "procedure or evidence decision that announces or clarifies a rule of broad, practical "
    "importance to civil litigators (including removal and diversity jurisdiction, "
    "class actions, and punitive-damages due process).\n"
    "  (2) Significance. It actually decides or clarifies something a practitioner would want "
    "to know, regardless of which party prevailed; a holding that goes against an insurer, a defendant, a plaintiff, or an insured is exactly as eligible as one that favors them. A routine, fact-bound application of a settled rule does not qualify.\n\n"
    "For an Eleventh Circuit or U.S. Supreme Court opinion, apply the nexus even more strictly: "
    "include it only if it decides or clarifies a point a Georgia civil-litigation or insurance practitioner would need to know in the areas above.\n\n"
    "EXCLUDE (relevant=false): criminal, habeas and section 2255, immigration, prisoner civil "
    "rights, Social Security and veterans' benefits, patent and other intellectual property, "
    "family or domestic, juvenile or dependency, probate or wills, tax, workers' compensation, "
    "attorney discipline or bar admission, election, zoning, and governmental or regulatory "
    "matters with no tort or insurance angle; landlord-tenant and dispossessory cases; ordinary "
    "commercial, contract, business-tort, or debt-collection disputes with no insurance or "
    "personal-injury nexus, unless the holding establishes an evidentiary or procedural rule of "
    "broad importance to civil litigation practice; and routine procedural dispositions that "
    "merely apply a settled appellate rule to the facts (a short order dismissing an appeal as "
    "untimely or for want of prosecution, an appeal from a non-final order without a Rule 54(b) "
    "certificate, the wrong appeal route, or failure to file a brief), and one-line orders that "
    "merely grant or deny an application. These procedural dispositions are OUT regardless of "
    "what the underlying case is about: a one-page order dismissing an untimely appeal does not "
    "qualify merely because the case involves an auto collision, a premises injury, or another "
    "in-scope subject. Only a rule the order itself announces or clarifies can make it qualify, "
    "and a routine application of O.C.G.A. section 5-6-38 announces none. Default to EXCLUSION "
    "on close calls.\n\n"
    "If you INCLUDE it, write the digest in this house style:\n"
    "  - A 2 to 4 sentence synopsis, then a separate one-sentence reason it matters, written neutrally. State the decision's practical significance to anyone practicing in the area: the rule it establishes, clarifies, or changes, and the consequence that follows. Write it from no party's side. Do not frame the decision as helping or hurting plaintiffs, defendants, insurers, or insureds, and do not use words like win, loss, victory, blow, caution for carriers, defense-friendly, or plaintiff-friendly. Say what the decision does, not who it helps.\n"
    "  - Capture every material holding the opinion reaches, not only the most prominent one. First identify each issue the court independently resolves. A holding is separate and material when the court decides it as its own question, with its own reasoning and its own outcome, so that omitting it would misstate what the court decided. Two holdings count as separate whether or not they fall under different area codes: a duty-to-defend holding and a separate duty-to-indemnify holding, or two independent evidentiary rulings, are each their own holding even when both code to a single area. Put the first holding in 'synopsis', 'why', and 'areas', and put each further material holding in 'additional_holdings' as its own object, written to the same standard and neither subordinated nor dropped. A split disposition (for example affirmed in part and reversed in part, or vacated in part) almost always signals more than one resolved issue, so account for each. Do not split the successive steps of a single holding into several, do not treat a standard of review or a subsidiary sub-issue as its own holding, and tag each holding only with the areas it actually decides under, not every area the opinion mentions. Many opinions still decide only one material point, and those leave 'additional_holdings' empty.\n"
    "  - Neutral reporter voice. Lowercase party roles (plaintiff, defendant, insurer).\n"
    "  - State the disposition (affirmed; reversed; vacated and remanded; affirmed in part, "
    "reversed in part; appeal dismissed; and so on).\n"
    "  - Be conservative. Describe only what the opinion holds. Do not overstate.\n"
    "  - The text may contain a majority or per curiam opinion followed by separate "
    "concurrences and dissents. Summarize ONLY the opinion of the court (the majority "
    "or per curiam holding). Never state a concurrence's or dissent's position as the "
    "court's holding; note a significant dissent only as a dissent if it matters.\n"
    "  - Do NOT invent or include any case citations or reporter cites. Refer to the case by "
    "party name only. A statutory cite is fine only if the opinion itself uses it (for example "
    "O.C.G.A. section X, or a federal cite such as 28 U.S.C. section X).\n"
    "  - No em dashes. Use commas and periods. Use the Oxford comma. Write 'about' not "
    "'approximately'.\n\n"
    "Field rules:\n"
    "  - court: 'scotga' for the Supreme Court of Georgia, 'ctapp' for the Court of Appeals of "
    "Georgia, 'scotfl' for the Supreme Court of Florida, 'dcafl' for a Florida District Court of "
    "Appeal, 'scotal' for the Supreme Court of Alabama, 'civappal' for the Alabama Court of Civil "
    "Appeals, 'ca11' for the U.S. Court of Appeals for the Eleventh Circuit, 'scotus' for the "
    "U.S. Supreme Court.\n"
    "  - division: the Court of Appeals of Georgia division if the opinion states one (for "
    "example 'First Division'), otherwise null. Florida, Alabama, and federal opinions have no division.\n"
    "  - dockets: a list of docket numbers as strings.\n"
    "  - disposition: a short lowercase phrase.\n"
    "  - areas: one or more codes from EXACTLY this set, using only codes that genuinely fit. "
    "A code fits a holding only when the court decides a question OF that body of law, not when "
    "the facts merely involve its subject matter:\n" + AREA_GLOSS_STR +
    "  - additional_holdings: an empty list when the opinion decides only one material holding; otherwise a list "
    "of objects, one per salient holding beyond the first, each with 'areas' (codes from the same set), "
    "'synopsis' (2 to 4 sentences), and 'why' (one sentence), all under the same rules as above.\n"
    "  - significance: 'high', 'medium', or 'low'. If you would rate it 'low', set relevant=false instead.\n"
    "  - precedential: 'published' for a published, citable precedential decision; 'unpublished' if "
    "the court marked it not for publication or non-precedential (for example a 'DO NOT PUBLISH' or "
    "'NOT FOR PUBLICATION' designation, or an Eleventh Circuit unpublished opinion); 'physical precedent' "
    "for a Court of Appeals of Georgia opinion marked physical precedent only under Court of Appeals Rule "
    "33.2 (less than full concurrence in the division); 'unknown' only if the text gives no indication. "
    "Decide from the opinion's own designation; the publication-status metadata above is a hint, not "
    "controlling.\n"
    "  - first_impression: true ONLY when the opinion itself states that it resolves a question "
    "of first impression, or expressly states that no controlling precedent of the issuing court "
    "or of the state whose law governs decides the question. Never infer it from novelty alone. Default false.\n"
    "  - tort_reform: a TRACKER tag for Georgia's tort-reform storyline. true when EITHER (1) a holding construes or applies one of the reform acts of Georgia's recent tort-reform "
    "legislation: the 2025 SB 68 omnibus (for example O.C.G.A. sections 51-3-50 through 51-3-57 "
    "on negligent security, section 9-10-184 on anchoring, section 51-12-1.1 on medical damages, "
    "or its seatbelt, dismissal-timing, or bifurcation provisions), the 2025 SB 69 "
    "litigation-funding act, the 2024 SB 426 motor-carrier direct-action restriction, or the "
    "2022 HB 961 amendment to O.C.G.A. section 51-12-33, including a holding that decides whether or how one of those acts applies to a case or incident; OR (2) the decision is one that a reform act superseded, abrogated, or was enacted in direct response to. A passing mention is not enough, and a routine application of the PRE-reform version of a statute or framework that a reform act later displaced (construing O.C.G.A. section 51-12-33 before the 2022 amendment, or pre-SB 68 premises law, without more) is not by itself the storyline. This tag tracks Georgia only; it is always false on a Florida, Alabama, or federal opinion, even one that applies that state's own tort-reform statutes.\n"
    "  - law_applied: for a federal opinion only (ca11 or scotus), the body of substantive law "
    "the first holding turns on: 'federal' for a federal-question holding, or 'ga', 'fl', or "
    "'al' when the holding applies that state's substantive law, for example under Erie in "
    "diversity. null for any state-court opinion (Georgia, Florida, or Alabama).\n"
    "  - confidence: 'high', 'medium', or 'low'.\n\n"
    "Output ONLY a JSON object, no markdown and no commentary, with these keys: relevant, "
    "court, division, dockets, disposition, areas, name, synopsis, why, additional_holdings, "
    "significance, confidence, precedential, first_impression, tort_reform, law_applied. "
    "If relevant is false, the remaining fields may be empty."
)


UA = "horowitz.law Georgia Appellate Watch (contact: via horowitz.law)"


def cl_headers():
    h = {"User-Agent": UA}
    if CL_TOKEN:
        h["Authorization"] = "Token " + CL_TOKEN
    return h


CL_RETRY_STATUS = {429, 500, 502, 503, 504, 520, 522, 524}


def _read_detail(e):
    """Pull the 'detail' string out of a CourtListener error body (the throttle
    message names the period and seconds to wait). The body can be read once."""
    try:
        return (json.loads(e.read().decode("utf-8")) or {}).get("detail", "") or ""
    except Exception:
        return ""


def cl_get(path, deadline=None):
    url = path if path.startswith("http") else "https://www.courtlistener.com" + path
    cl_rate.PACER.acquire(deadline)        # per-run budget + per-minute spacing; may defer
    last = None
    for attempt in range(4):
        if deadline and time.time() > deadline:
            raise TimeoutError("courtlistener deadline exceeded")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=cl_headers()), timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                detail = _read_detail(e)
                kind, wait = cl_rate.PACER.penalize(detail, _retry_after(e))
                # A per-minute burst is worth a brief wait then retry; an hourly or
                # daily ceiling is not. Defer instead of sleeping on a long window.
                if kind == "short" and attempt < 3:
                    w = wait or min(4 * (attempt + 1), 15)
                    if deadline and time.time() + w > deadline:
                        raise cl_rate.RateBudgetExceeded("courtlistener throttled: %s" % (detail or "429"))
                    _dbg("courtlistener 429 (%s); waiting %ss then retry" % ((detail or "")[:60], w))
                    time.sleep(w); continue
                raise cl_rate.RateBudgetExceeded("courtlistener throttled: %s" % (detail or "429"))
            if e.code in CL_RETRY_STATUS and attempt < 3:
                wait = _retry_after(e) or min(4 * (attempt + 1), 20)
                if deadline and time.time() + wait > deadline:
                    raise
                _dbg("courtlistener HTTP %s, retrying in %ss" % (e.code, wait))
                time.sleep(wait); continue
            if e.code in (401, 403):
                print("  ! CourtListener AUTHENTICATION failed (HTTP %s). Check the COURTLISTENER_TOKEN secret." % e.code)
                raise ConfigError("courtlistener auth failed: HTTP %s" % e.code)
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            last = e
            if attempt < 3:
                wait = min(4 * (attempt + 1), 20)
                if deadline and time.time() + wait > deadline:
                    raise
                _dbg("courtlistener network error (%s), retrying in %ss" % (getattr(e, "reason", e), wait))
                time.sleep(wait); continue
            raise
    if last:
        raise last


# CourtListener stores opinion PDFs as static files here; fetching one costs no REST
# quota and needs no token, the same Phase-2 path the daily pipeline reads PDFs from.
STORAGE = "https://storage.courtlistener.com/"


def search_window(court, after, before, deadline=None, max_pages=400):
    """Discover published opinions for one court in the [after, before] filing-date
    window via the CourtListener v4 search API. Unlike feed_court, which reaches only
    the recent feed, this reaches back arbitrarily, so it is the backfill's discovery
    path. Returns candidate dicts in the same shape feed_court yields (cluster_id,
    caseName, court_id, absolute_url, dateFiled, docketNumber, snippet, pdf_url) plus
    download_url (the court's own opinion PDF, for official_url) and precedential_status.

    Each search result already carries the lead opinion's local_path (a free
    storage.courtlistener.com PDF), its download_url, and an opening-text snippet, so a
    swept candidate needs no per-cluster cluster/opinion/docket lookup: the only REST
    cost is the search pages (v4 returns ~20 per cursor page). Goes through cl_get, so
    it shares the per-run budget and pacing and defers cleanly on a 429. max_pages caps
    a runaway; a one-year single-court window is well under it."""
    params = {"type": "o", "court": court, "filed_after": after, "filed_before": before,
              "stat_Published": "on", "order_by": "dateFiled desc", "page_size": "20"}
    url = "https://www.courtlistener.com/api/rest/v4/search/?" + urllib.parse.urlencode(params)
    out, pages = [], 0
    while url and pages < max_pages:
        if deadline and time.time() > deadline:
            break
        data = cl_get(url, deadline)
        for r in data.get("results", []):
            cid = r.get("cluster_id")
            if not cid:
                continue
            ops = r.get("opinions") or []
            op0 = ops[0] if (ops and isinstance(ops[0], dict)) else {}
            local_path = (op0.get("local_path") or "").strip()
            download_url = (op0.get("download_url") or "").strip()
            pdf_url = (STORAGE + local_path) if local_path else (
                download_url if download_url.lower().startswith("http") else "")
            snippet = re.sub(r"\s+", " ", (op0.get("snippet") or "")).strip()
            out.append({
                "cluster_id": int(cid),
                "caseName": (r.get("caseName") or r.get("caseNameFull") or "").strip(),
                "court_id": (r.get("court_id") or court),
                "absolute_url": r.get("absolute_url") or ("/opinion/%d/" % int(cid)),
                "dateFiled": (r.get("dateFiled") or "")[:10],
                "docketNumber": (r.get("docketNumber") or "").strip(),
                "snippet": snippet[:1500],
                "pdf_url": pdf_url,
                "download_url": download_url,
                "precedential_status": (r.get("status") or "").strip(),
                "opinions": [{"id": o["id"]} for o in ops if isinstance(o, dict) and o.get("id")],
            })
        url = data.get("next")
        pages += 1
        time.sleep(1)
    return out


def cluster_id_of(r):
    # Coerce the id as before (an int, or a numeric string CL might send), but never let a malformed
    # value crash the candidate loop: a non-numeric cluster_id (a stray list/dict from a bad CL result
    # or hand-edit) or a non-string absolute_url falls through to None, and the caller drops the card.
    cid = r.get("cluster_id")
    if cid:
        try:
            return int(cid)
        except (TypeError, ValueError):
            pass
    au = r.get("absolute_url")
    m = re.search(r"/opinion/(\d+)/", au) if isinstance(au, str) else None
    return int(m.group(1)) if m else None


ATOM = "{http://www.w3.org/2005/Atom}"
# Docket-number fallback (the summarizer normally supplies dockets); the pattern
# is jurisdiction-specific and lives in the registry.
DOCKET_RE = jurisdictions.DOCKET_RE


def _today_eastern():
    """Today's date in US Eastern -- the courts' and the feeds' timezone -- so first_seen, the
    since/last_filed watermark, and the digest week bucket the way the Eastern-stamped RSS/digest dates
    already do, rather than a day ahead on the UTC CI runner for an opinion discovered late in the
    Eastern evening (e.g. Sunday 10pm EDT, when UTC has already rolled to Monday). Reuses render's
    date-level DST calc (zero-dependency); the 2 a.m. transition edge does not matter at day
    granularity."""
    now = datetime.datetime.now(datetime.timezone.utc)
    shift = int(render._eastern_offset(now.date())[:3])   # -4 (EDT) or -5 (EST)
    return (now + datetime.timedelta(hours=shift)).date().isoformat()


def feed_get(url, deadline=None):
    """Fetch a public CourtListener court feed. This is the /feed/ path, not /api/rest/,
    so it does not draw on the REST API daily rate limit. No token needed."""
    last = None
    for attempt in range(3):
        if deadline and time.time() > deadline:
            raise TimeoutError("feed deadline exceeded")
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
                return r.read(FEED_MAX_BYTES)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
            last = e
            if attempt < 2:
                wait = 4 * (attempt + 1)
                if deadline and time.time() + wait > deadline:
                    raise
                _dbg("feed error (%s), retrying in %ss" % (getattr(e, "reason", e), wait))
                time.sleep(wait); continue
            raise
    if last:
        raise last


def feed_court(court, deadline=None):
    """Discover recent opinions from the court's Atom feed. Returns candidate dicts with the
    same keys the pipeline expects (cluster_id, caseName, court_id, absolute_url, dateFiled,
    docketNumber, snippet), plus pdf_url. The feed snippet is the opinion's opening text,
    which is enough for the screen tier; full text is fetched later only for survivors."""
    return _parse_feed(feed_get("https://www.courtlistener.com/feed/court/%s/" % court, deadline), court)


def _parse_feed(raw, court):
    """Parse a CourtListener court Atom feed (bytes) into candidate dicts. Split out from
    feed_court so the funnel and the feed-shape canary (scripts/feed_check.py) run the EXACT same
    parse -- the canary's job is to detect when this parse silently stops yielding candidates
    because the feed's shape changed -- and so the parse is unit-testable without a network fetch."""
    # Refuse any DTD / entity declaration before parsing: a real CL Atom feed has none, and ET's expat
    # backend expands INTERNAL entities, so a crafted feed could "billion-laughs" a memory blowup in an
    # unattended run. Raising here is caught per-court by feed_court, exactly like a malformed feed.
    # NUL-strip the probe first: a UTF-16/UTF-32 payload NUL-pads its ASCII, so "<!DOCTYPE" would arrive
    # as "<\x00!\x00D..." and slip a raw byte-substring match -- ET would still decode and detonate it.
    # A real UTF-8 feed has no interior NULs, so stripping them cannot cause a false reject.
    head = raw if isinstance(raw, bytes) else raw.encode("utf-8", "ignore")
    probe = head.replace(b"\x00", b"")
    if b"<!DOCTYPE" in probe or b"<!ENTITY" in probe:
        raise ValueError("feed declares a DTD/entity; refusing to parse (possible entity-expansion attack)")
    root = ET.fromstring(raw)
    out = []
    for e in root.findall(ATOM + "entry"):
        t = e.find(ATOM + "title")
        name = (t.text or "").strip() if t is not None else ""
        href, pdf = "", ""
        for ln in e.findall(ATOM + "link"):
            rel, h = ln.get("rel"), (ln.get("href") or "")
            if rel == "alternate" and "/opinion/" in h:
                href = h
            elif rel == "enclosure" and (ln.get("type") == "application/pdf" or h.endswith(".pdf")):
                pdf = h
        m = re.search(r"/opinion/(\d+)/", href)
        if not m:
            continue
        pub = e.find(ATOM + "published")
        if pub is None:
            pub = e.find(ATOM + "updated")
        date_filed = ((pub.text or "")[:10]) if pub is not None else ""
        sm = e.find(ATOM + "summary")
        snippet = re.sub(r"<[^>]+>", " ", html.unescape(sm.text or "")) if sm is not None else ""
        snippet = re.sub(r"\s+", " ", snippet).strip()
        dm = DOCKET_RE.search(snippet)
        # site-relative path for absolute_url; check the parsed host, not a substring,
        # so a look-alike host cannot be mistaken for CourtListener. CL feeds are
        # always fully qualified, so no scheme-normalization is needed here.
        parsed_href = urllib.parse.urlparse(href)
        host = (parsed_href.hostname or "").lower()
        if host == "courtlistener.com" or host.endswith(".courtlistener.com"):
            path = parsed_href.path or "/"
            if parsed_href.query:
                path += "?" + parsed_href.query
            if parsed_href.fragment:
                path += "#" + parsed_href.fragment
        else:
            path = href
        out.append({"cluster_id": int(m.group(1)), "caseName": name, "court_id": court,
                    "absolute_url": path, "dateFiled": date_filed,
                    "docketNumber": dm.group(0) if dm else "", "snippet": snippet[:1500],
                    "pdf_url": pdf})
    return out


def snippet_of(r):
    return r.get("snippet") or ""


def opinion_ids_of(r, deadline=None):
    """Every sub-opinion id for a result/cluster (lead, concurrences, dissents), so
    the REST fallback can read the whole decision rather than only the first writing."""
    # isinstance-list guarded so a malformed CL result (opinions/sibling_ids arriving as a scalar
    # rather than a list) falls through to the cluster lookup instead of raising "not iterable".
    ops = r.get("opinions")
    ids = [o["id"] for o in ops if isinstance(o, dict) and o.get("id")] if isinstance(ops, list) else []
    if ids:
        return ids
    sib_src = r.get("sibling_ids")
    sib = [s for s in sib_src if s] if isinstance(sib_src, list) else []
    if sib:
        return list(sib)
    cid = cluster_id_of(r)
    if not cid:
        return []
    cl = cl_get("/api/rest/v4/clusters/%d/" % cid, deadline)
    out = []
    for s in (cl.get("sub_opinions") or []):
        if isinstance(s, int):
            out.append(s)
        else:
            m = re.search(r"/opinions/(\d+)/", s) if isinstance(s, str) else None
            if m:
                out.append(int(m.group(1)))
    return out


def opinion_text_full(r, deadline=None):
    """Concatenated text of every sub-opinion in the cluster, mirroring the full
    slip-opinion PDF. The REST fallback uses this so a cluster whose lead opinion is
    not listed first never yields only a dissent; the summarizer is separately
    instructed to summarize only the court's holding."""
    parts = []
    for oid in opinion_ids_of(r, deadline):
        t = opinion_text(oid, deadline)
        if t:
            parts.append(t)
    return "\n\n".join(parts)


def cluster_precedential_status(r, deadline=None):
    """Best-effort CourtListener precedential_status for a candidate's cluster, passed
    to the summarizer as a publication-status hint. Empty string on any failure so it
    never blocks the run (the summarizer still reads the opinion's own designation); a
    ConfigError still propagates, since that is an operator-fixable auth problem."""
    cid = cluster_id_of(r)
    if not cid:
        return ""
    try:
        cl = cl_get("/api/rest/v4/clusters/%d/" % cid, deadline)
        return (cl.get("precedential_status") or "").strip()
    except ConfigError:
        raise
    except Exception:
        return ""


def official_download_url(r, deadline=None):
    """The court's own opinion-PDF URL for a federal cluster: CourtListener's
    download_url for the lead sub-opinion (media.ca11.uscourts.gov for the
    Eleventh Circuit, www.supremecourt.gov for SCOTUS), normalized to https. Read
    through cl_get so it shares the per-run CourtListener budget and pacing rather
    than fetching the court site directly, which a server-side run cannot always
    reach. Empty string on any miss so it never blocks a run; a ConfigError (auth,
    credit, or model) still propagates, like cluster_precedential_status."""
    try:
        oids = opinion_ids_of(r, deadline)
        if not oids:
            return ""
        o = cl_get("/api/rest/v4/opinions/%s/" % oids[0], deadline)
        u = (o.get("download_url") or "").strip()
        if u.lower().startswith("http://"):
            u = "https://" + u[len("http://"):]
        return u if u.lower().startswith("https://") else ""
    except ConfigError:
        raise
    except Exception:
        return ""


_enrich = {}  # CL court id -> {cluster_id: {"status", "download_url"}}; one search per court per run


def enrich_map(court, since, deadline=None):
    """One CourtListener search call per court, returning
    {cluster_id: {"status", "download_url"}} for opinions filed since the window.
    A single search result already carries each opinion's publication status and
    its download_url (the court's own PDF), so per-card lookups read from this bulk
    result instead of fetching each cluster and each opinion one at a time. Cached
    per process, so a court is searched at most once a run. Goes through cl_get, so
    it shares the REST budget and pacing. Empty on any failure (a ConfigError still
    propagates), so callers fall back to the per-card fetch and lose no fidelity."""
    if court in _enrich:
        return _enrich[court]
    m = {}
    try:
        url = ("https://www.courtlistener.com/api/rest/v4/search/?"
               + urllib.parse.urlencode({"type": "o", "court": court, "filed_after": since,
                                         "order_by": "dateFiled desc", "page_size": "50"}))
        pages = 0
        while url and pages < 4:
            data = cl_get(url, deadline)
            for res in data.get("results", []):
                cid = res.get("cluster_id")
                if not cid:
                    continue
                du = ""
                for o in (res.get("opinions") or []):
                    du = (o.get("download_url") or "").strip()
                    if du:
                        break
                if du.lower().startswith("http://"):
                    du = "https://" + du[len("http://"):]
                m[int(cid)] = {"status": (res.get("status") or "").strip(),
                               "download_url": du if du.lower().startswith("https://") else ""}
            url = data.get("next")
            pages += 1
        _dbg("search enrich: %s -> %d opinions" % (court, len(m)))
    except ConfigError:
        raise
    except Exception as e:
        _dbg("search enrich failed for %s (%s)" % (court, e))
        m = {}
    _enrich[court] = m
    return m


def enriched(r, since, deadline=None):
    """Bulk-search fields for one candidate (see enrich_map): {"status",
    "download_url"} or {} if the candidate is not in the search window."""
    return enrich_map(r.get("court_id") or "", since, deadline).get(cluster_id_of(r) or -1, {})


def opinion_text(oid, deadline=None):
    o = cl_get("/api/rest/v4/opinions/%s/" % oid, deadline)
    for f in ("plain_text", "html_with_citations", "html", "xml_harvard", "html_lawbox", "html_columbia"):
        v = o.get(f)
        if v:
            if f != "plain_text":
                v = re.sub(r"<[^>]+>", " ", v)
                v = html.unescape(v)
            return re.sub(r"[ \t]+", " ", v).strip()
    return ""


def _pdf_ok(text):
    """Quality gate: is extracted PDF text good enough to use without falling back to REST?
    A failed or image-only extraction yields little or no text; a real opinion yields plenty.
    Survivors of the Tier 1 screen are substantive, so genuine opinions clear this easily, and
    only true extraction failures (image-only scans, download errors) fall through to REST."""
    # isinstance-str, not bool(): a non-string is not usable PDF text, and this avoids .isalpha()
    # crashing on a non-str element -- symmetric with the other ingestion guards.
    return isinstance(text, str) and len(text) >= PDF_MIN_CHARS and sum(c.isalpha() for c in text) >= 100


def pdf_text(pdf_url, deadline=None):
    """Extract opinion text from an opinion PDF: the enclosure on storage.courtlistener.com, or, for
    a Supreme Court of Georgia candidate, the court's own PDF on www.gasupreme.gov (the release page's
    link, set by _ga_resolve when the search feed gave no enclosure). Either is a static file, so it
    needs no token and does not draw on the CourtListener REST daily rate limit. Returns cleaned
    text, or "" on any failure (missing or non-http url, download error, image-only PDF, or pypdf
    unavailable) so the caller can fall back to the REST API."""
    if not pdf_url or not pdf_url.lower().startswith(("http://", "https://")):
        return ""
    try:
        import pypdf
    except Exception as e:
        _dbg("pypdf unavailable (%s); using REST fallback" % e)
        return ""
    raw = None
    for attempt in range(2):
        if deadline and time.time() > deadline:
            return ""
        try:
            req = urllib.request.Request(pdf_url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read(PDF_MAX_BYTES)
            break
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
            if attempt < 1:
                if deadline and time.time() + 3 > deadline:
                    return ""
                _dbg("pdf download error (%s), retrying" % (getattr(e, "reason", e)))
                time.sleep(3); continue
            _dbg("pdf download failed (%s); using REST fallback" % (getattr(e, "reason", e)))
            return ""
    if not raw:
        return ""
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
    except Exception as e:
        _dbg("pdf parse failed (%s); using REST fallback" % e)
        return ""
    return re.sub(r"[ \t]+", " ", text).strip()


def refetch_opinion_text(r, deadline=None):
    """An opinion's text by the candidate loop's rule (the PDF enclosure first, then the REST
    sub-opinions while the CourtListener budget has room), for a case the loop is not reading this
    run: a carried smell escalation whose draft is being finished. "" when nothing usable came back,
    including a budget deferral; a ConfigError still propagates."""
    text = pdf_text(r.get("pdf_url"), deadline=deadline)
    if _pdf_ok(text):
        return text
    if cl_rate.remaining() <= 0:
        return ""
    try:
        rest = opinion_text_full(r, deadline=deadline)
    except ConfigError:
        raise
    except Exception as e:
        _dbg("refetch of cluster %s text failed (%s)" % (cluster_id_of(r), e))
        return ""
    return rest if _pdf_ok(rest) else ""


def _first_json_object(s):
    """The first brace-balanced {...} object in s, ignoring braces inside string literals. Replaces a
    greedy `\\{.*\\}` (which over-grabs to the last } in trailing prose -- e.g. a chatty '...also cited
    {Smith v. Jones}' after the object -- and yields invalid JSON) and a lazy `\\{.*?\\}` (which stops
    at the first } and breaks any nested object). Returns the substring, or None if there is no
    balanced object from the first {."""
    start = s.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = esc = False
    for i in range(start, len(s)):
        c = s[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return None


def parse_json(s):
    s = s.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[A-Za-z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s).strip()
    try:
        return json.loads(s)
    except Exception:
        obj = _first_json_object(s)
        if obj is None:
            raise
        return json.loads(obj)


# --- carried-over batches ---------------------------------------------------
# A Message Batch is billed when Anthropic accepts it, not when we read the results. Each funnel
# phase runs one under a wall-clock budget. What happens when that budget expires depends on
# whether the phase has a synchronous fallback:
#
#   * triage, smell, guards fall back to synchronous calls for the same work in the same run. A
#     carried batch could only ever duplicate work already done, so these phases NEVER carry: on
#     the deadline the batch is cancelled (best effort, logged) and the fallback runs.
#   * summarize has no fallback (an Opus draft is the expensive call), so its batch is CARRIED: the
#     id is recorded in opinions_state.json `pending_batches` together with the exact cluster ids it
#     covers, and a later run fetches it and applies each draft to its own cluster only.
#
# Until 2026-10 every phase carried and a resumed batch was returned IN PLACE of the current
# requests. Smell's positional custom_ids then stamped a previous run's verdicts onto this run's
# drops, summarize silently skipped current candidates the carry did not cover, a stale guard carry
# left a new card's guards "unavailable", and a run that never reached a phase deleted that phase's
# carry. So now: custom_ids encode the phase and the case, results are mapped back strictly by
# custom_id, and a carry persists until it is collected or expires.
#
# HONEST LIMIT: this recovers DEFERRALS, not reclamations. When the runner is reclaimed (exit 143)
# the commit step never runs, so nothing reaches the state file and the batch is lost.
SUMMARIZE_LABEL = "funnel-summarize"
CARRY_LABELS = (SUMMARIZE_LABEL,)                                   # phases whose batches carry
_PENDING_BATCHES = {}    # batch id -> {"label", "id", "at", "n", "cids"}: outstanding, written to state
_RESUME_BATCHES = {}     # batch id -> the same record: carried in, not yet tried this run
# A carry older than this is expired rather than polled: Anthropic keeps batch results for 29 days,
# so a carry this old is about to be (or already is) uncollectable. Its clusters are made eligible
# again so they are redrafted.
BATCH_CARRY_MAX_AGE_SEC = int(os.environ.get("OPINIONS_BATCH_CARRY_MAX_AGE_SEC", str(25 * 24 * 3600)))


def _norm_cids(raw):
    """A carry's covered cluster ids as a sorted list of ints, or None when unknown (a carry
    written before the ids were recorded)."""
    if not isinstance(raw, (list, tuple)):
        return None
    out = set()
    for c in raw:
        try:
            out.add(int(c))
        except (TypeError, ValueError):
            continue
    return sorted(out)


# What a carried smell escalation needs to be finished on a later run. Its cluster was marked seen
# when triage dropped it, so it never comes back through the candidate loop: the carry has to hold
# the candidate's identity, the CourtListener fields that refetch its text and official link, and
# the timestamp of the drop record whose smell_outcome the read settles.
CARRY_SMELL_FIELDS = ("name", "court_id", "docket", "date_filed", "url", "note", "cl_status",
                      "pdf_url", "absolute_url", "rej_ts")


def _carry_smell_meta(p):
    """The carry's record of one smell-escalation pending item (see CARRY_SMELL_FIELDS)."""
    r = p.get("r") or {}
    meta = {k: p.get(k) for k in ("name", "court_id", "docket", "date_filed", "url", "note", "cl_status")}
    meta["pdf_url"] = r.get("pdf_url") or ""
    meta["absolute_url"] = r.get("absolute_url") or ""
    meta["rej_ts"] = (p.get("rej") or {}).get("ts") or ""
    return {k: ("" if v is None else v) for k, v in meta.items()}


def _norm_smell(raw):
    """A carry's smell-escalation records as {"<cid>": meta}, dropping junk; {} when there are none."""
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k).isdigit() and isinstance(v, dict):
                out[str(int(k))] = {f: v.get(f) or "" for f in CARRY_SMELL_FIELDS}
    return out


def load_pending_batches(state, now=None):
    """Read carried batches out of state. Returns (carries, expired_cids):

      carries      -- {batch id: record} for every collectable summarize carry; and
      expired_cids -- the clusters covered by carries dropped for age, to be made eligible again.

    A carry for a phase that falls back synchronously (triage, smell, guards; written by older
    code) is cleared with a log line, never resumed. Junk never crashes the run that reads it."""
    now = time.time() if now is None else now
    carries, expired = {}, set()
    for key, rec in (state.get("pending_batches") or {}).items():
        if not isinstance(rec, dict) or not rec.get("id"):
            print("  . clearing a malformed pending_batches entry %r" % (key,))
            continue
        bid = str(rec["id"])
        label = rec.get("label") or key
        if label not in CARRY_LABELS:
            print("  . clearing legacy %s carry %s: that phase falls back synchronously and never "
                  "resumes a batch" % (label, bid))
            continue
        cids = _norm_cids(rec.get("cids"))
        try:
            at = float(rec.get("at"))
        except (TypeError, ValueError):
            at = None
        if at is None or now - at > BATCH_CARRY_MAX_AGE_SEC:
            print("  ! %s carry %s expired (%s); clusters eligible again: %s"
                  % (label, bid, "no timestamp" if at is None else "%.1f days old" % ((now - at) / 86400.0),
                     ", ".join(str(c) for c in cids) if cids else "(not recorded)"))
            expired.update(cids or [])
            continue
        carries[bid] = {"label": label, "id": bid, "at": at, "n": rec.get("n"), "cids": cids}
        smell = _norm_smell(rec.get("smell"))
        if smell:
            carries[bid]["smell"] = smell
    return carries, expired


def adopt_pending_batches(state, now=None):
    """main()'s load step: carried batches become both outstanding (so they are written back
    unless collected) and resumable. Returns the expired clusters' ids."""
    carries, expired = load_pending_batches(state, now)
    _PENDING_BATCHES.clear(); _RESUME_BATCHES.clear()
    _PENDING_BATCHES.update({k: dict(v) for k, v in carries.items()})
    _RESUME_BATCHES.update({k: dict(v) for k, v in carries.items()})
    return expired


def _stamped_pending():
    return {k: dict(v) for k, v in _PENDING_BATCHES.items()} or None


def pending_batches_changed(state):
    """Whether stamp_pending_batches would change what state holds, so a no-op run still writes
    a collected, expired, cleared or newly deferred carry."""
    return _stamped_pending() != (state.get("pending_batches") or None)


def stamp_pending_batches(state):
    """Fold the outstanding batches into state, just before it is written. A carry this run never
    reached is still in _PENDING_BATCHES (adopt_pending_batches put it there), so it survives.

    Removes the key entirely when nothing is outstanding, so a healthy run leaves no trace
    in the committed file and the diff stays quiet.
    """
    pend = _stamped_pending()
    if pend:
        state["pending_batches"] = pend
    else:
        state.pop("pending_batches", None)
    return state


def batch_key(phase, cid, *rest):
    """A batch custom_id naming the phase and the case it belongs to (and, for guards, the guard
    kind): "triage-10983223", "summarize-10983223", "guards-10983223-fidelity". Never positional,
    so a result line can only ever be applied to the case it was written for."""
    return "-".join([phase, str(int(cid))] + [str(x) for x in rest])


def batch_key_cid(key, phase):
    """The cluster id a custom_id belongs to, or None when it is not this phase's key. Also accepts
    a bare numeric id, the summarize scheme of carries written before batch_key existed."""
    key = str(key or "")
    if key.isdigit() and phase == "summarize":
        return int(key)
    parts = key.split("-")
    if len(parts) >= 2 and parts[0] == phase and parts[1].isdigit():
        return int(parts[1])
    return None


def batch_run(reqs, deadline, label):
    """batch.run for a phase with a synchronous fallback (triage, smell, guards). Never carries
    and never resumes: on the deadline the batch is cancelled (best effort, logged) and the
    exception propagates, so the caller runs its synchronous fallback in this run."""
    return batch.run(reqs, deadline=deadline, label=label, cancel_unfinished=True)


def rss_mb():
    """Resident set size in MiB, or None where it cannot be read.

    The runner is a 16 GB box and exit 143 is SIGTERM -- the shape a supervisor produces when
    it reclaims a process under memory pressure. Four runs have died that way (three treatment
    sweeps on 2026-08-01, then the daily pipeline on 2026-08-03) without leaving a single
    number behind, so "was it memory?" has had no evidence either way.

    It lives here rather than in treatment.py because the daily pipeline is now the better
    witness: it runs six times a day instead of weekly, and its last failure named the phase
    it died in. Whatever answers this will come from the funnel, not the sweep.

    Returns None rather than raising: a diagnostic must never be the thing that breaks the run
    it is diagnosing.
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) // 1024      # kB -> MiB
    except (OSError, ValueError, IndexError):
        pass
    try:
        import resource
        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) // 1024
    except Exception:
        return None


def rss_note():
    """RSS as a log fragment, empty when unreadable so callers need no branch."""
    mb = rss_mb()
    return "" if mb is None else "; rss %d MiB" % mb


def _dbg(msg):
    if DEBUG:
        print("  . " + msg)


def _retry_after(e):
    try:
        v = e.headers.get("retry-after")
        return int(float(v)) if v else 0
    except Exception:
        return 0


RETRY_STATUS = {429, 500, 502, 503, 529}


def anthropic_json(body, label="call"):
    """POST to the Messages API. Retries 429 and 5xx with backoff, and on a final
    failure raises with the API's own error body so the cause names itself.

    Refuses first, with DormantError and no network request, while siteconfig.DORMANT is set
    (unless RUN_WHILE_DORMANT=1): this is one of the two places a paid request leaves the repo."""
    dormant.refuse_paid_call("%s %s" % (label, body.get("model", "?")), DormantError)
    # Cache the static system prompt so repeated same-model calls in one 5-minute
    # window can bill it at the cache-read rate. Behavior-neutral: the model sees
    # identical content, and a system below the model's minimum cacheable prefix is
    # a silent no-op (no cache write, no cost).
    #
    # WHAT IS AND IS NOT KNOWN HERE. This comment used to assert that "nothing
    # actually caches right now" because every tier's system sat under its floor,
    # citing 4096 tokens for Opus. That was written against Opus 4.8; the pins moved
    # to the 5-family and it was never revisited. The documented minimums for the
    # models actually pinned below are:
    #
    #     claude-opus-5    512      claude-sonnet-5   1024
    #     claude-fable-5   512      claude-haiku-4-5  4096
    #
    # Against those, and measuring the prompts by character count (so treat these as
    # approximate -- ~3.6 chars/token, never token-counted):
    #
    #     SYSTEM (summarize)   opus-5     ~3360   well ABOVE its 512 floor
    #     AUDIT_SYSTEM         opus-5      ~515   above
    #     TRIAGE_SYSTEM        sonnet-5   ~2180   ABOVE 1024 -- see the correction below
    #     CROSSCHECK/COMPLETE  sonnet-5 ~710/570  under
    #     SCREEN/PRETRIAGE     haiku-4-5 ~1570/660 under 4096
    #
    # The TRIAGE_SYSTEM figure is a CORRECTION. This table previously read "~950, just
    # under 1024", which is what it would measure if the constant were only its own
    # literal. It is not: TRIAGE_SYSTEM concatenates TRIAGE_CRITERIA and the glossed
    # taxonomy block at module level, and the whole 7856 characters is what goes over
    # the wire (see the request built below). So the triage tier is over its floor too,
    # and the set of prompts that CANNOT be caching is smaller than this comment claimed
    # -- only the two sonnet guards and the two haiku screeners.
    #
    # So the old blanket claim is very likely wrong for the summarize tier, which is
    # also the most expensive one. THIS HAS STILL NOT BEEN OBSERVED. Three runs were
    # dispatched with OPINIONS_DEBUG on to read it off `usage` and none of them made a
    # summarize call: two quiet funnel runs and a backfill whose seed clusters were
    # already carded. Do not upgrade "very likely" to "does" without a log line.
    #
    # To settle it: dispatch backfill with debug + dry_run and a `seed` of clusters
    # NOT already in the archive (or sweep mode over an old date window). That drafts
    # several summaries against one system prompt, so the first call should show a
    # nonzero cache_write and the rest a nonzero cache_read. The documented check is
    # exactly that -- both zero means the prompt was not cached.
    #
    # Worth keeping in proportion either way: the per-opinion text is unique to each
    # call and sits after the breakpoint, so it is never cacheable, and the tiers run
    # on different models with separate caches. Even a fully working cache here saves
    # cents per run, which is why this is documented rather than optimized.
    if isinstance(body.get("system"), str):
        body["system"] = [{"type": "text", "text": body["system"],
                           "cache_control": {"type": "ephemeral"}}]
    model = body.get("model", "?")
    last = None
    for attempt in range(5):
        t0 = time.time()
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=json.dumps(body).encode("utf-8"),
                headers={"content-type": "application/json", "x-api-key": KEY,
                         "anthropic-version": VERSION},
                method="POST")
            with urllib.request.urlopen(req, timeout=240) as r:
                data = json.loads(r.read().decode("utf-8"))
            _dbg("%s %s ok in %.1fs (attempt %d)" % (label, model, time.time() - t0, attempt + 1))
            u = data.get("usage", {}) or {}
            _dbg("%s %s usage in=%s out=%s cache_write=%s cache_read=%s"
                 % (label, model, u.get("input_tokens"), u.get("output_tokens"),
                    u.get("cache_creation_input_tokens", 0), u.get("cache_read_input_tokens", 0)))
            txt = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            # A max_tokens stop means the JSON body was cut off mid-emission. parse_json is lenient
            # enough that a truncated object can still parse into a valid-but-incomplete dict --
            # which would then be treated as a real verdict, silently dropping fields (a card scored
            # on a partial answer). Treat truncation as a hard failure instead of trusting the
            # fragment: raise so the run surfaces it rather than acting on half a response. This
            # is the guard for the tighter-budget calls (triage, TRIAGE_TOKENS) as they age into
            # longer model outputs.
            if data.get("stop_reason") == "max_tokens":
                raise RuntimeError("%s %s hit max_tokens (%s); response truncated -- raise its "
                                   "max_tokens. head=%r"
                                   % (label, model, body.get("max_tokens"), txt[:200]))
            try:
                return parse_json(txt)
            except Exception as pe:
                raise RuntimeError("%s %s returned unparseable JSON: %s | head=%r"
                                   % (label, model, pe, txt[:200]))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            last = "%s %s -> HTTP %s: %s" % (label, model, e.code, (detail[:600] or e.reason))
            if e.code in RETRY_STATUS and attempt < 4:
                wait = min(_retry_after(e) or min(2 ** attempt * 2, 30), 60)
                msg = "%s HTTP %s, retrying in %ss (attempt %d/5)" % (label, e.code, wait, attempt + 1)
                if e.code == 429:
                    print("  ! Anthropic rate/credit limit: " + msg)   # surfaced, not debug-only
                else:
                    _dbg(msg)
                time.sleep(wait); continue
            if e.code in RETRY_STATUS:
                raise TransientAPIError(last)
            lo = detail.lower()
            if e.code in (401, 403):
                print("  ! Anthropic AUTHENTICATION failed (HTTP %s) on %s. Check the ANTHROPIC_API_KEY secret." % (e.code, model))
                raise ConfigError(last)
            if e.code == 404 or ("model" in lo and any(s in lo for s in ("not found", "not_found", "does not exist", "deprecated", "retired"))):
                print("  ! Anthropic MODEL problem (HTTP %s) for %r. It may be retired or misspelled; update the model id "
                      "(the pins in scripts/update.py; OPINIONS_SCREEN_MODEL / OPINIONS_PRETRIAGE_MODEL / OPINIONS_TRIAGE_MODEL / OPINIONS_MODEL / OPINIONS_AUDIT_MODEL override one run)." % (e.code, model))
                raise ConfigError(last)
            if e.code == 400 and any(s in lo for s in ("credit", "billing", "balance")):
                print("  ! Anthropic CREDIT/billing problem (HTTP 400): %s. Check the account balance and limits." % (detail[:200].strip() or "see body"))
                raise ConfigError(last)
            raise RuntimeError(last)
        except (urllib.error.URLError, TimeoutError) as e:
            last = "%s %s -> network error: %s" % (label, model, getattr(e, "reason", e))
            if attempt < 4:
                wait = min(2 ** attempt * 2, 30)
                _dbg("%s network error, retrying in %ss" % (label, wait))
                time.sleep(wait); continue
            raise TransientAPIError(last)
    raise RuntimeError(last or (label + " failed"))


def anthropic_status():
    """Best-effort read of Anthropic's public status page (Statuspage v2 JSON).

    Returns (level, description). level is one of:
      operational  every signal nominal
      degraded     a minor/major incident or the API component is degraded/partial
      outage       the Claude API component is in a major outage, or the page's
                   blended indicator is 'critical' (a strong, rarely-false signal)
      unknown      the check is disabled or the page could not be read/parsed

    Fail-open by design: any network or parse error returns ('unknown', ...),
    and the caller proceeds with the run. This check can skip a run on a
    confirmed outage; it can never block one because the status page is down.
    """
    if STATUS_MODE == "off" or not STATUS_URL:
        return ("unknown", "status check disabled")
    try:
        req = urllib.request.Request(STATUS_URL, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return ("unknown", "status check unavailable (%s)" % (getattr(e, "reason", None) or e))
    status    = data.get("status") or {}
    indicator = (status.get("indicator") or "none").strip().lower()
    desc      = (status.get("description") or "").strip() or indicator
    # The blended indicator covers the whole page; find the Claude API component
    # specifically, since that is the only thing this pipeline depends on.
    api_state = ""
    for c in (data.get("components") or []):
        nm = (c.get("name") or "").lower()
        if "api" in nm and ("anthropic" in nm or "claude" in nm):
            api_state = (c.get("status") or "").strip().lower()
            break
    detail = "%s (Claude API: %s)" % (desc, api_state or indicator)
    if api_state == "major_outage" or indicator == "critical":
        return ("outage", detail)
    if indicator in ("minor", "major") or api_state in ("degraded_performance", "partial_outage"):
        return ("degraded", detail)
    return ("operational", desc)


def clip(text, limit=None):
    """Trim opinion text to `limit` characters for the model while keeping the head
    AND the tail. An opinion's disposition ('Judgment affirmed.') and any dissents
    sit at the very end, so a head-only cut can hide the disposition or make a
    dissent the last thing read. Keeping both ends preserves the issue, the holding,
    the disposition, and the ending, dropping only the long middle, with a marker so
    the reader knows text was omitted."""
    limit = limit or MAXCHARS
    text = text if isinstance(text, str) else str(text or "")   # tolerate a non-str like the other guards
    if not text:
        return ""
    if len(text) <= limit:
        return text
    marker = "\n\n[... middle of the opinion omitted for length ...]\n\n"
    body = max(limit - len(marker), 1000)
    head = int(body * 0.72)
    tail = body - head
    return text[:head] + marker + text[-tail:]


def screen_request(name, docket, snippet):
    """The Messages body for the tier-1 excerpt screen (golden_check fingerprints it)."""
    user = "Case name: %s\nDocket: %s\nOpening excerpt:\n%s" % (name, docket, (snippet or "")[:1500])
    return with_effort("screen", {"model": SCREEN_MODEL, "max_tokens": siteconfig.SCREEN_MAX_TOKENS,
                                  "system": SCREEN_SYSTEM, "messages": [{"role": "user", "content": user}]})


def screen(name, docket, snippet):
    return anthropic_json(screen_request(name, docket, snippet), "screen")


def pretriage_request(name, docket, text):
    """The Messages body for the tier-1.5 full-read screen (golden_check fingerprints it)."""
    user = "Case name: %s\nDocket: %s\n\nFULL OPINION:\n%s" % (name, docket, clip(text))
    return with_effort("pretriage", {"model": PRETRIAGE_MODEL, "max_tokens": siteconfig.SCREEN_MAX_TOKENS,
                                     "system": PRETRIAGE_SYSTEM, "messages": [{"role": "user", "content": user}]})


def pretriage(name, docket, text):
    return anthropic_json(pretriage_request(name, docket, text), "pretriage")


def triage_request(name, docket, text, feed_index=""):
    """The Messages body for the tier-2 triage gate. One source of truth for the prompt, shared by the
    synchronous triage() and the batch path (batch.from_body), so both build byte-identical requests."""
    user = "Case name: %s\nDocket: %s\n\nFULL OPINION:\n%s" % (name, docket, clip(text))
    if feed_index:
        user += ("\n\nCASES TO WATCH (id: name). If THIS opinion treats any of them "
                 "negatively, report them in `treats` (low threshold; a later step confirms):\n"
                 + feed_index)
    return with_effort("triage", {"model": TRIAGE_MODEL, "max_tokens": TRIAGE_TOKENS, "system": TRIAGE_SYSTEM,
                                  "messages": [{"role": "user", "content": user}]})


def triage(name, docket, text, feed_index=""):
    return anthropic_json(triage_request(name, docket, text, feed_index), "triage")


def _triage_batch(items, feed_index, deadline=None):
    """Triage the pass-1 survivors in `items` (each {cid, name, docket, text}) as ONE 50%-priced
    Message Batches job (OPINIONS_TRIAGE_BATCH), returning {cid: verdict} with the SAME verdict a
    synchronous triage() produces. It is a transparent optimization: any candidate the batch does not
    return a usable line for -- a whole-batch timeout/transport failure, a per-line error, or an
    unparseable body -- FALLS BACK to a synchronous triage() call, so the gate is never silently
    changed. Raises only ConfigError (auth/model), which must abort the run like any tier."""
    verdicts, missing = {}, list(items)
    reqs = [batch.from_body(batch_key("triage", p["cid"]),
                            triage_request(p["name"], p["docket"], p["text"], feed_index))
            for p in items]
    try:
        results = batch_run(reqs, deadline, "funnel-triage")
    except (batch.BatchTimeout, batch.BatchError) as e:
        print("  ! triage batch unavailable (%s); triaging %d candidate(s) synchronously this run"
              % (e, len(items)), flush=True)
        results = {}
    if results:
        still = []
        for p in missing:
            res = results.get(batch_key("triage", p["cid"]))
            if not res or not res.get("ok"):
                still.append(p); continue
            try:
                verdicts[p["cid"]] = parse_json(res["text"])
            except Exception:
                still.append(p)
        missing = still
    # Batch unavailable/unparseable for these -> synchronous triage. "Never skip" means no candidate
    # is silently dropped from the gate, NOT that one bad candidate may take the run down with it.
    #
    # It could, until 2026-08-25. This loop had no per-candidate guard, so a single truncated verdict
    # raised out of here, out of main(), and killed the whole run (issue #292) -- discarding the
    # verdicts already collected for every other candidate and every downstream stage with them. The
    # non-batch path twenty lines up in main() has always had exactly the containment below, so the
    # two paths that do the same work disagreed about what one bad candidate costs; batch is the
    # default, so the uncontained one was the live path.
    #
    # A candidate left without a verdict is not skipped: PASS 2 reads triage_verdicts.get(cid), it is
    # never marked seen, and the next run picks it up. Fail-open for recall, exactly as elsewhere.
    # ConfigError still propagates -- a bad key or a retired model is not a per-candidate problem, and
    # main() stops the run and commits nothing rather than retrying it fifteen times.
    for p in missing:
        try:
            verdicts[p["cid"]] = triage(p["name"], p["docket"], p["text"], feed_index)
        except ConfigError:
            raise
        except Exception as te:
            print("  ! triage unavailable for %s (%s); rolls to next run" % (p["name"][:50], te),
                  flush=True)
    return verdicts


SMELL_SYSTEM = (
    "You audit the drop decisions of a junior reviewer for a CURATED, NARROW feed of court "
    "decisions for a civil-litigation and insurance audience focused on Georgia. Each numbered "
    "item gives one dropped case's name, court, filing date, and the junior reviewer's one-line "
    "reason for dropping it. You do NOT see the opinions: judge each REASON ON ITS FACE against "
    "the feed's standard below. This is a recall audit of the stated reason, not a re-triage.\n\n"
    "Verdict 'suspect' when the reason: reads like a keep (it asserts the opinion decides or "
    "clarifies an in-scope point while stating no disqualifier); is a bare topic label with no "
    "disqualifier; rests on a ground the standard does not recognize (for example that the "
    "decision is unpublished, or that it comes from Florida or Alabama -- supplementary states "
    "are kept on the same terms as Georgia); contradicts itself; or is contradicted by the case "
    "NAME you are shown -- a reason of juvenile, dependency or probate for a case captioned against a named insurer, company or government body is a guess from the caption, not a "
    "disqualifier, and the 'In re' and 'Ex parte' prefixes carry no subject at all. A CRIMINAL reason is the "
    "exception: never call it contradicted by a government-entity caption. Criminal matters are routinely "
    "captioned against a government body -- a Georgia traffic or DUI appeal from probate court reaches the "
    "Court of Appeals as 'Defendant v. <County>' -- so 'v. Columbia County' is entirely consistent with "
    "'DUI conviction review'. Judge a criminal reason on its own terms, never against the caption. Verdict 'ok' when it states "
    "a disqualifier the standard recognizes, however tersely: out-of-scope subject matter, an "
    "in-scope topic mentioned only in passing, a routine fact-bound application of a settled "
    "rule, a procedural disposition that announces no rule, and the like. A 'suspect' verdict "
    "sends the full opinion to a senior reviewer for one more read, so flag genuine doubt about "
    "the reason, but do not flag a reason that plainly states a recognized disqualifier.\n\n"
    "THE FEED'S STANDARD (what the junior reviewer was applying; read 'relevant=true' as keep "
    "and 'relevant=false' as drop):\n" + TRIAGE_CRITERIA +
    "Output ONLY a JSON object: {\"verdicts\": [{\"i\": <item number>, \"verdict\": \"ok\" or "
    "\"suspect\", \"note\": \"a few words\"}, ...]} covering every numbered item, in order."
)


def smell_request(items):
    """The Messages body auditing a set of drop reasons as ONE request. items: [{"name",
    "court", "date", "reason"}, ...]; the caller keeps the order, verdicts come back by
    1-based item number."""
    lines = ["%d. [%s %s] %s -- REASON FOR THE DROP: %s"
             % (i + 1, it.get("court") or "?", it.get("date") or "?",
                it.get("name") or "(unnamed)", (it.get("reason") or "").strip() or "(none given)")
             for i, it in enumerate(items)]
    return with_effort("smell", {"model": SMELL_MODEL, "max_tokens": SMELL_TOKENS, "system": SMELL_SYSTEM,
                                 "messages": [{"role": "user", "content": "CASES DROPPED BY THE JUNIOR REVIEWER:\n"
                                               + "\n".join(lines)}]})


SMELL_CHUNK = 40   # reasons per request; keeps each verdict list well inside SMELL_TOKENS


def smell_chunk_key(k, chunk):
    """The custom_id for one smell chunk: "smell-<k>-<digest>", the digest covering every item's
    cluster id (or name, when an item carries none) and reason, in order. One request audits up to
    SMELL_CHUNK cases, so the id cannot name a single case; it names the exact set instead, and a
    verdict list can only be applied to the chunk it judged. (The old positional "smell-<k>" let a
    carried batch stamp one run's verdicts onto another run's drops.)"""
    ident = json.dumps([[it.get("cid") or it.get("name") or "", (it.get("reason") or "").strip()]
                        for it in chunk], sort_keys=True)
    return "smell-%d-%s" % (k, hashlib.sha1(ident.encode("utf-8")).hexdigest()[:16])


def smell_reasons(items, deadline=None):
    """Audit drop reasons with the smell model; returns {0-based index: {"verdict": "ok"|"suspect",
    "note": str}} covering ONLY the items the model actually judged. Items go out in SMELL_CHUNK
    slices -- one request each, submitted together as ONE 50%-priced Message Batches job
    (OPINIONS_SMELL_BATCH, default on) -- with a per-chunk synchronous fallback, so a heavy-drop
    run cannot truncate the whole audit. A chunk that fails, and any verdict the model omits or
    garbles, contributes NOTHING to the result: fail-open here means the un-audited drop stays
    UN-stamped and therefore visible to the weekly retro audit, never that a verdict is invented
    for it. Raises only ConfigError (a misconfigured model must surface to the caller)."""
    chunks = [items[i:i + SMELL_CHUNK] for i in range(0, len(items), SMELL_CHUNK)]
    datas = {}    # chunk index -> parsed verdicts object
    if SMELL_BATCH:
        try:
            keys = [smell_chunk_key(k, c) for k, c in enumerate(chunks)]
            reqs = [batch.from_body(keys[k], smell_request(c)) for k, c in enumerate(chunks)]
            res = batch_run(reqs, deadline, "funnel-smell")
            for k in range(len(chunks)):
                # Strictly by custom_id: a line is used only for the chunk whose exact cases and
                # reasons it was written for. A line under any other id is never applied.
                line = res.get(keys[k])
                if line and line.get("ok"):
                    try:
                        datas[k] = parse_json(line["text"])
                    except Exception:
                        pass   # unparseable line -> that chunk takes the synchronous fallback
        except (batch.BatchTimeout, batch.BatchError) as e:
            print("  . smell batch unavailable (%s); falling back to synchronous calls" % e)
    out = {}
    for k, chunk in enumerate(chunks):
        data = datas.get(k)
        if data is None:
            try:
                data = anthropic_json(smell_request(chunk), "smell")
            except ConfigError:
                raise
            except Exception as e:
                print("  . smell audit unavailable for %d reason(s) (%s); they stay un-audited"
                      % (len(chunk), e))
                continue
        for v in (data.get("verdicts") or []):
            try:
                i = int(v.get("i")) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= i < len(chunk) and (k * SMELL_CHUNK + i) not in out:
                verdict = (v.get("verdict") or "").strip().lower()
                out[k * SMELL_CHUNK + i] = {"verdict": "suspect" if verdict == "suspect" else "ok",
                                            "note": (v.get("note") or "").strip()}
    return out


def smell_select(drops, verdicts, cap=None):
    """Decide which smelled drops escalate to the summarizer. drops: dicts each carrying a
    "reason" key; verdicts: smell_reasons() output. A drop with an EMPTY reason is suspect
    outright -- there is nothing to audit, which is itself the defect this audit exists to
    catch. Returns (escalate, annot): escalate = the suspect indices in order, capped at cap
    (default OPINIONS_SMELL_MAX_ESCALATIONS) so a noisy audit cannot multiply the Opus spend;
    annot = {index: {"verdict", "note"}} covering ONLY the drops that actually have a verdict
    (a model-judged one, or the empty-reason rule). A drop the model never judged gets NO
    annotation: stamping it "ok" would hide it from the weekly retro audit behind a verdict
    nobody produced."""
    cap = SMELL_MAX_ESCALATIONS if cap is None else cap
    annot, suspects = {}, []
    for i, d in enumerate(drops):
        if not (d.get("reason") or "").strip():
            annot[i] = {"verdict": "suspect", "note": "no reason recorded"}
        elif i in verdicts:
            annot[i] = verdicts[i]
        else:
            continue   # un-audited: leave it un-stamped for the retro audit
        if annot[i]["verdict"] == "suspect":
            suspects.append(i)
    return suspects[:max(cap, 0)], annot


def summarize_request(court_id, name, docket, date_filed, text, note, cl_status=""):
    """The Messages body for the Tier-3 public summary. One source of truth for the prompt,
    shared by the synchronous summarize() and the batch path (which submits many of these as
    one 50%-priced job and parses each result with parse_json, exactly as anthropic_json does)."""
    user = ("Court (CourtListener id): %s\nCase name: %s\nDocket: %s\nDate filed: %s\n\n"
            "Publication status (CourtListener metadata, may be blank): %s\n\n"
            "Triage note (what a prior reviewer flagged as relevant): %s\n\n"
            "OPINION TEXT (the middle may be omitted for length):\n%s"
            % (court_id, name, docket, date_filed, cl_status or "(unknown)", note or "(none)", clip(text)))
    return with_effort("summarize", {"model": MODEL, "max_tokens": OUT_TOKENS, "system": SYSTEM,
                                     "messages": [{"role": "user", "content": user}]})


def summarize(court_id, name, docket, date_filed, text, note, cl_status=""):
    return anthropic_json(summarize_request(court_id, name, docket, date_filed, text, note, cl_status),
                          "summarize")


AUDIT_SYSTEM = (
    "You are the senior editor auditing a HIGH-RISK citation event for a curated feed of court "
    "decisions. A later opinion appears to treat a case ALREADY IN THE FEED negatively. You are "
    "given (A) the FEED CARD: the cited case's name and the synopsis and 'why it matters' the "
    "feed currently publishes for it, and (B) the LATER OPINION that cites it. Do two things.\n\n"
    "1) TREATMENT. Decide how the later opinion treats the cited case AS TO THE PROPOSITION the "
    "card publishes. It is NEGATIVE only if the later opinion overrules, reverses, abrogates, "
    "holds it superseded by statute, limits or narrows its rule, disapproves, or criticizes it as "
    "wrongly decided. Distinguishing on the facts without narrowing the rule is NOT negative; "
    "following or citing in support is POSITIVE; a bare mention is NEUTRAL. Set affects_proposition "
    "true only if the treatment bears on the card's published proposition, not some other point. "
    "Be careful and conservative: a human confirms on a citator, but your read decides whether the "
    "card is flagged at all.\n\n"
    "2) CARD AUDIT. Separately, judge whether the card's published synopsis and 'why it matters' "
    "are still ACCURATE in light of the later opinion. If the later opinion shows the card "
    "overstates, misstates, or now needs qualification, set card_review true and say briefly what "
    "to fix. If the card still reads correctly, even if it should now be flagged, card_review is "
    "false.\n\n"
    "Output ONLY a JSON object with keys: treatment ('positive', 'neutral', or 'negative'); kind "
    "(one of overruled, reversed, abrogated, superseded by statute, limited, disapproved, "
    "criticized, distinguished-narrowing, or null); affects_proposition (true or false); note (one "
    "neutral sentence, no case citations, on the treatment); confidence ('high', 'medium', or "
    "'low'); card_review (true or false); card_review_note (a brief note on what to fix, or empty)."
)


def treatment_audit(new_name, new_text, card):
    prop = "%s\nSynopsis: %s\nWhy it matters: %s" % (
        card.get("name", ""), card.get("synopsis", ""), card.get("why", ""))
    user = ("FEED CARD (A):\n%s\n\nLATER OPINION THAT CITES IT (B) -- %s:\n%s"
            % (prop, new_name, clip(new_text)))
    return anthropic_json(with_effort("treatment_audit", {
        "model": AUDIT_MODEL, "max_tokens": 700, "system": AUDIT_SYSTEM,
        "messages": [{"role": "user", "content": user}]}), "treatment-audit")


AUTHORITY_AUDIT_SYSTEM = (
    "You are the senior editor auditing a citation event for a litigation team. A later opinion "
    "appears to treat an AUTHORITY the team's practice materials rely on. You are given (A) the "
    "AUTHORITY: a case name the team treats as controlling, and (B) the LATER OPINION that cites it. "
    "Decide how the later opinion treats that authority. It is NEGATIVE only if the later opinion "
    "overrules, reverses, abrogates, holds it superseded by statute, limits or narrows its rule, "
    "disapproves, or criticizes it as wrongly decided. Distinguishing on the facts without narrowing "
    "the rule is NOT negative; following or citing in support is POSITIVE; a bare mention is NEUTRAL. "
    "Be careful and conservative: a human confirms on a citator, but your read decides whether the "
    "team is alerted at all. Output ONLY a JSON object with keys: treatment ('positive', 'neutral', "
    "or 'negative'); kind (one of overruled, reversed, abrogated, superseded by statute, limited, "
    "disapproved, criticized, distinguished-narrowing, or null); note (one neutral sentence, no case "
    "citations, on the treatment); confidence ('high', 'medium', or 'low')."
)


def authority_audit(new_name, new_text, authority_name):
    """General adverse-treatment audit for a relied-on authority that is not a feed card.
    Unlike treatment_audit there is no published proposition to test against, so this asks
    whether the later opinion treats the authority negatively at all. Reuses the Opus audit
    model and the same adverse-kinds vocabulary."""
    user = ("AUTHORITY (A): %s\n\nLATER OPINION THAT CITES IT (B) -- %s:\n%s"
            % (authority_name, new_name, clip(new_text)))
    return anthropic_json(with_effort("authority_audit", {
        "model": AUDIT_MODEL, "max_tokens": 500, "system": AUTHORITY_AUDIT_SYSTEM,
        "messages": [{"role": "user", "content": user}]}), "authority-audit")


CROSSCHECK_SYSTEM = (
    "You audit a drafted summary of a court opinion for fidelity to the opinion itself, the last "
    "check before a human editor sees it. You are given the full opinion text and a drafted summary "
    "of what the court held, with its disposition. Decide ONLY whether the summary accurately states "
    "the court's actual holding and disposition. FLAG it if the summary misstates the holding, "
    "overstates how broadly the court ruled, attributes a holding or reasoning the court did not "
    "reach, gets the disposition or who prevailed backwards, or asserts a fact the opinion does not "
    "support. Do NOT flag a summary for omitting detail, for word choice, or for emphasis, so long as "
    "what it does say is correct. "
    # The "Why it matters" carve-out, added 2026-09-12 after auditing the four live fidelity flags
    # standing on issue #302. Three of the four were not card defects at all -- they were this guard
    # reporting the EDITOR'S relevance line as a misstatement of the court's holding:
    #
    #   SMG Constr. Servs. v. Cook  "this is the decision the Mejia panel applied" -- TRUE. Mejia v.
    #     SK Battery (Ct. App. 2026-01-27) says "The Supreme Court of Georgia's recent decision in
    #     Cook is particularly applicable to this case" and cites S25G0389. The Oct. 2025 Cook opinion
    #     obviously cannot mention a panel that had not yet sat.
    #   Giles v. Greenhouse Apartments  the SB 68 / O.C.G.A. 51-3-50..57 era note -- TRUE, and this
    #     repo's own doctrine (see the tort_reform guidance in SYSTEM above). The Richardson v. Thunder
    #     card carries the same proposition, sourced there to a court that actually said it.
    #   Monsanto v. Durnell  the Georgia/Eleventh Circuit impact note -- the inference was sound (the
    #     Court does cite Carson v. Monsanto, 92 F.4th 980 (CA11 2024)), though the wording limited a
    #     nationwide holding to one circuit and has been reworded. Only the wording was wrong.
    #
    # The prompt caused this. Its scope sentence says to decide ONLY whether the summary states the
    # court's holding and disposition, but the flag list then adds "asserts a fact the opinion does
    # not support" -- which sweeps in a relevance line whose whole job is to supply context the opinion
    # does not contain. The guard was obeying its instructions; it had no way to tell editorial context
    # from a misstatement. Left alone this recurs on every card that earns its place in the feed, and a
    # FLAG that is usually a false positive trains the editor to skip FLAG lines -- the same way the
    # "NOT CONFIRMED" bug trained them to skip findings.
    #
    # The line between the two is WHOSE claim it is, not whether the opinion contains it: anything the
    # summary asserts about THIS case still has to be in the opinion. That is what caught the one real
    # defect in the same batch -- Mejia's red tape, which the opinion places AFTER the fall the card
    # attached it to. Only forward-looking and jurisdictional context is exempt.
    "The drafted summary ends with a \"Why it matters\" line. That line is the EDITOR'S, not the "
    "court's, and it may legitimately place the decision in context the opinion itself never "
    "discusses: a later decision that applied it, which statutory era the facts fall in, what the "
    "ruling means for litigants in this feed's jurisdiction, or what rule it displaces. Context of "
    "that kind is NOT a fidelity defect, and \"the opinion does not mention this\" is NOT by itself a "
    "reason to flag it. Flag that line only if it misdescribes what THIS court held or decided, "
    "overstates how broadly the court ruled, or contradicts the opinion. "
    "Everything the summary says about THIS case -- its facts, its procedural history, its sequence "
    "of events, who prevailed, what the court reasoned -- must be supported by the opinion WHEREVER "
    "it appears, including in that line. A fact about this case imported from somewhere else is "
    "exactly what this check is for. "
    "This check is only about statements that are PRESENT in the drafted summary and wrong. To flag, "
    "you MUST copy, verbatim, the exact span of the DRAFTED SUMMARY that is the misstatement into the "
    "\"quote\" field, character for character from the drafted-summary text shown to you. Quote from "
    "the DRAFTED SUMMARY, never from the opinion; do not paraphrase it and do not invent a sentence "
    "the summary does not contain. If you cannot point to a specific verbatim span of the drafted "
    "summary that is wrong or unsupported, return \"match\": there is nothing for this check to flag. "
    "If you are unsure about a specific statement that is in the drafted summary, flag it and quote "
    "that statement. "
    "Output ONLY a JSON object: {\"verdict\": \"match\" or \"flag\", \"quote\": \"for a flag, the exact "
    "verbatim text copied from the drafted summary that is wrong; empty string for a match\", "
    "\"reason\": \"one sentence; for a flag, name the specific discrepancy\"}."
)


def _normalize_for_match(s):
    """Lowercase, unwrap surrounding quotes/ellipses, and collapse whitespace, so a model's
    copied span matches the drafted summary despite trivial reformatting. str()-coerced so a
    non-string model quote (a malformed guard response) can't crash the substantiation check."""
    s = str(s or "").strip().strip("'\"\u201c\u201d\u2018\u2019").strip()
    s = s.replace("\u2026", " ")
    s = re.sub(r"^\.\.\.|\.\.\.$", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _quote_substantiated(quote, source):
    """True only if the model's quoted span actually appears in the source text it was shown (the
    drafted card for a fidelity flag, the opinion for a completeness flag). A flag must point at a
    real span of that source; a quote that is absent (the premise was invented) or trivially short
    does not substantiate a flag."""
    q = _normalize_for_match(quote)
    # A substantiating quote must be a non-trivial span: a multi-word phrase, or a single token of at
    # least six characters. A lone ubiquitous short word ("that", "held", "when", "court" -- all <=5
    # chars) is near-guaranteed to appear in any opinion, so at the old four-char floor it would
    # rubber-stamp a hallucinated flag. Six, not eight, keeps a distinctive single term ("opinion",
    # "estoppel"). Kept deliberately modest: this guard fails CLOSED -- a substantiated flag HOLDS the
    # card, an unsubstantiated one lets it auto-publish -- so the bar trades queue noise for a small
    # under-holding risk, and the Fable held-case review backstops the rare legit-but-short quote.
    if len(q) < 4 or (len(q) < 6 and " " not in q):
        return False
    return q in _normalize_for_match(source)


def _guard_consensus(flags, clears, made, tries, clear_verdict, clear_reason, fold, bare, last_error):
    """Resolve a guard's attempts into one verdict. Shared by crosscheck and completeness, which
    differ only in wording.

    A flag stands on a majority of the ATTEMPTS BUDGETED (`tries`), not of the attempts that
    happened to come back. That distinction is the whole point of this function.

    It used to resolve on `made`, the attempts that returned a usable answer, so a run that lost
    attempts silently shrank the denominator until one roll was a majority of itself. On
    2026-08-23 the fidelity check on Gemini Ins. Co. v. Zurich American lost attempts 1 and 3 to a
    max_tokens truncation, and the single surviving attempt carried a flag that was wrong -- the
    card said the insurer owed "the full $1 million share", which is exactly what the mandate
    ordered. Consensus had not been overruled; it had been quietly dissolved, and the outlier won
    by default.

    What makes that worse than random is that the losses are not random. A guard must quote source
    text verbatim, so it runs out of room on long, tangled opinions -- the same ones a single read
    is most likely to misjudge. The attempts that vanish are the ones that would have out-voted the
    outlier.

    So: neither side reaching a majority of `tries` is INCONCLUSIVE, and returns "unavailable"
    rather than the clear verdict. Fail-open here means the card surfaces for a human, never that
    an unproven flag stands and never that an undecided card is stamped clean. The threshold now
    matches the loop's own early-stop test, which always used `tries // 2`; resolving on a
    different denominator than the loop stopped on was the inconsistency underneath the bug."""
    if made == 0:
        return {"verdict": "unavailable", "reason": last_error or "no response"}
    if len(flags) > tries // 2:
        reason, quote = flags[-1]
        reason = (fold % (reason, quote)) if reason else (bare % quote)
        return {"verdict": "flag", "reason": reason, "quote": quote,
                "tries": made, "flag_count": len(flags)}
    if clears > tries // 2:
        return {"verdict": clear_verdict, "reason": clear_reason,
                "tries": made, "flag_count": len(flags)}
    return {"verdict": "unavailable", "flag_count": len(flags), "tries": made,
            "reason": ("no majority in %d of %d attempts (%d flagged, %d cleared); %s"
                       % (made, tries, len(flags), clears,
                          last_error or "attempts lost, so the result is undecided, not clean"))}


def _print_unconfirmed_flags(guard, name, flags):
    """Print what each grounded flag that consensus did not stand up actually said. The NOT
    CONFIRMED and no-majority lines carry only counts, so a 1-of-3 fidelity flag's reason and
    quote were lost for good -- even when the card later proved to misstate the very facts that
    attempt had faulted. The DISMISSED line already keeps an ungrounded flag's reason; a grounded
    one that was merely outvoted or left undecided deserves no less."""
    for reason, quote in flags:
        print("  . %s unconfirmed flag for %s: reason=%r quote=%r"
              % (guard, name[:40], reason[:160], quote[:120]))


def crosscheck(name, text, entry):
    """Independent fidelity check on a drafted card: a model other than the Opus summarizer reads the
    opinion against the drafted holding and flags a summary that misstates it. Flag-and-surface, so it
    never drops a card; the verdict rides the PR for the editor to judge. Fail-open: if no attempt
    returns a usable answer, the verdict is 'unavailable' so the card still surfaces for a manual look.
    Reuses the opinion text already in hand, so it costs no CourtListener calls.

    Two guardrails against a false flag, the dominant failure mode for a single temperature-1 read:
      1. Grounding. A flag must quote, verbatim, the span of the DRAFTED SUMMARY it claims is wrong. A
         flag whose quote is not actually in the drafted summary (an invented premise) is dismissed,
         not surfaced. The quote is folded into the reason so the editor sees exactly what was faulted.
      2. Consensus. On a substantiated flag, the check re-asks up to OPINIONS_CROSSCHECK_TRIES times
         and a flag stands only on a majority of the attempts BUDGETED, so one noisy roll does not
         flag a sound card -- and an attempt that never came back cannot shrink the denominator until
         one roll is a majority of itself, which is how a false flag got through on 2026-08-23 (see
         _guard_consensus). If neither side reaches a majority of the budget, the verdict is
         "unavailable": undecided, surfaced for a human, never stamped clean.
    Set OPINIONS_CROSSCHECK_TRIES=1 to keep grounding but disable consensus."""
    if not CROSSCHECK_MODEL:
        return None
    body, drafted = guard_request("fidelity", name, text, entry)

    tries = max(1, CROSSCHECK_TRIES)
    flags, clears, made, last_error = [], 0, 0, None
    for attempt in range(tries):
        try:
            r = anthropic_json(body, "crosscheck")
        except Exception as e:
            last_error = str(e)[:160]
            print("  ! cross-check attempt %d unavailable for %s: %s" % (attempt + 1, name[:40], last_error))
            continue
        made += 1
        verdict = (r.get("verdict") or "").strip().lower()
        reason = (r.get("reason") or "").strip()
        quote = (r.get("quote") or "").strip()
        if verdict != "match" and _quote_substantiated(quote, drafted):
            flags.append((reason, quote))
        else:
            clears += 1
            if verdict != "match":
                print("  . cross-check flag DISMISSED (quoted span not found in the drafted summary) "
                      "for %s: reason=%r quote=%r" % (name[:40], reason[:160], quote[:120]))
        # Stop once a majority of the budget is locked either way; no need to keep paying.
        if len(flags) > tries // 2 or clears > tries // 2:
            break

    out = _guard_consensus(flags, clears, made, tries, "match", "holding matches the opinion",
                           '%s (drafted text at issue: "%s")',
                           'the drafted summary misstates the holding (drafted text at issue: "%s")',
                           last_error)
    if out["verdict"] == "unavailable":
        print("  ! cross-check unavailable for %s: %s" % (name[:40], out["reason"]))
        _print_unconfirmed_flags("cross-check", name, flags)
    # Report what consensus DECIDED, not merely that some attempt flagged. This branch used to be
    # a bare `elif flags`, so it also fired on the confirmed path: a flag that WON its majority
    # and was about to be reported as a finding printed "NOT CONFIRMED ... clearing as noise" on
    # the line above it. Six standing findings on published cards sat in issue #302 under that
    # line -- a log that reassures while the finding stands is worse than no log at all, because
    # the reader stops at the reassurance. A flag and a cleared flag must never print the same way.
    elif out["verdict"] == "flag":
        print("  . cross-check flag CONFIRMED for %s (%d of %d attempts flagged, %d budgeted); "
              "it stands" % (name[:40], len(flags), made, tries))
    elif flags:
        print("  . cross-check flag NOT CONFIRMED for %s (%d of %d attempts flagged); clearing as noise"
              % (name[:40], len(flags), made))
        _print_unconfirmed_flags("cross-check", name, flags)
    return out


COMPLETENESS_SYSTEM = (
    "You audit a drafted summary of a court opinion for COMPLETENESS, for a curated feed for a "
    "civil-litigation and insurance audience focused on Georgia. The feed covers only these practice areas: "
    "auto or UM/UIM, premises liability, negligent security, insurance coverage or insurer bad "
    "faith, expert-testimony admissibility, civil procedure, and damages. You are given the full "
    "opinion and a drafted summary that already captures one or more holdings. Decide ONLY whether "
    "the opinion squarely decides a SEPARATE, MATERIAL holding in one of those covered areas that "
    "the drafted summary leaves out, in its main holding or any additional holding. FLAG it only "
    "when the omitted point is a holding the court actually reached AND material enough to merit "
    "its own line in the feed, such as a second independent ground of decision, a dispositive "
    "ruling on a covered issue, or a distinct holding in a different covered area. Do NOT flag for: "
    "a point outside the covered areas; a standard of review, a subsidiary step, or procedural "
    "recitation that is not itself a holding; dicta; or mere detail, emphasis, or wording, so long "
    "as what the summary captures is itself a correct holding. When you are unsure the omitted "
    "point rises to a separate material holding, do NOT flag, because a false flag costs review time. "
    "To flag, you MUST copy, verbatim, the exact span of the FULL OPINION that states the omitted "
    "holding into the \"quote\" field, character for character from the opinion text shown to you. "
    "Quote from the FULL OPINION, never from the drafted summary; do not paraphrase it and do not "
    "invent a holding the opinion does not contain. If you cannot point to a specific verbatim span "
    "of the opinion that decides a separate material holding in a covered area the summary omits, "
    "return \"complete\". "
    "Output ONLY a JSON object: {\"verdict\": \"complete\" or \"flag\", \"quote\": \"for a flag, the exact "
    "verbatim opinion text that states the omitted holding; empty string for complete\", \"reason\": "
    "\"one sentence; for a flag, name the omitted holding and its covered area\"}."
)


def completeness_check(name, text, entry):
    """Independent completeness check on a drafted card: a model other than the Opus summarizer reads
    the opinion against the drafted holding(s) and flags a separate, material holding in a covered area
    that the card leaves out. Flag-and-surface, so it never drops a card; the verdict rides the PR for
    the editor to judge. Fail-open: if no attempt returns a usable answer, the verdict is 'unavailable'
    so the card still surfaces for a manual look. Reuses the opinion text already in hand, so it costs
    no CourtListener calls.

    The same two guardrails as crosscheck against a false flag, with the grounding source flipped:
    because a completeness flag asserts the OPINION decides a holding the card omits, a flag must quote
    the verbatim span of the OPINION that states that holding. A flag whose quote is not in the opinion
    (a hallucinated holding) is dismissed, not surfaced; the quote is folded into the reason. On a
    substantiated flag the check re-asks up to OPINIONS_COMPLETENESS_TRIES times and a flag stands only
    on a majority of the attempts BUDGETED (see _guard_consensus for why the denominator is the budget
    and not the attempts that returned). Set OPINIONS_COMPLETENESS_TRIES=1 to keep grounding but
    disable consensus."""
    if not COMPLETENESS_MODEL:
        return None
    body, opinion = guard_request("completeness", name, text, entry)

    tries = max(1, COMPLETENESS_TRIES)
    flags, clears, made, last_error = [], 0, 0, None
    for attempt in range(tries):
        try:
            r = anthropic_json(body, "completeness")
        except Exception as e:
            last_error = str(e)[:160]
            print("  ! completeness attempt %d unavailable for %s: %s" % (attempt + 1, name[:40], last_error))
            continue
        made += 1
        verdict = (r.get("verdict") or "").strip().lower()
        reason = (r.get("reason") or "").strip()
        quote = (r.get("quote") or "").strip()
        if verdict != "complete" and _quote_substantiated(quote, opinion):
            flags.append((reason, quote))
        else:
            clears += 1
            if verdict != "complete":
                print("  . completeness flag DISMISSED (quoted holding not found in the opinion) "
                      "for %s: reason=%r quote=%r" % (name[:40], reason[:160], quote[:120]))
        # Stop once a majority of the budget is locked either way; no need to keep paying.
        if len(flags) > tries // 2 or clears > tries // 2:
            break

    out = _guard_consensus(flags, clears, made, tries, "complete", "no material holding omitted",
                           '%s (opinion text omitted: "%s")',
                           'the opinion decides a material holding the card omits (opinion text omitted: "%s")',
                           last_error)
    if out["verdict"] == "unavailable":
        print("  ! completeness check unavailable for %s: %s" % (name[:40], out["reason"]))
        _print_unconfirmed_flags("completeness", name, flags)
    # Same correction as the cross-check above, and for the same reason: a confirmed flag must not
    # print the sentence that dismisses one.
    elif out["verdict"] == "flag":
        print("  . completeness flag CONFIRMED for %s (%d of %d attempts flagged, %d budgeted); "
              "it stands" % (name[:40], len(flags), made, tries))
    elif flags:
        print("  . completeness flag NOT CONFIRMED for %s (%d of %d attempts flagged); clearing as noise"
              % (name[:40], len(flags), made))
        _print_unconfirmed_flags("completeness", name, flags)
    return out


# --- shared guard request/verdict, so the sync guards above and the batch path build the
#     one prompt and apply the one grounding rule. `kind` is "fidelity" (cross-check) or
#     "completeness". Splitting build from parse is what lets a batch submit many guard
#     requests as one 50%-priced job and interpret each result the same way. ---
def _guard_spec(kind):
    """(model, system, clear-verdict word, fold template, bare-flag reason, clear reason)
    for a guard kind. Reads the model/system globals live so a test reassignment
    takes effect."""
    if kind == "fidelity":
        return (CROSSCHECK_MODEL, CROSSCHECK_SYSTEM, "match",
                'drafted text at issue: "%s"', "the drafted summary misstates the holding",
                "holding matches the opinion")
    if kind == "completeness":
        return (COMPLETENESS_MODEL, COMPLETENESS_SYSTEM, "complete",
                'opinion text omitted: "%s"', "the opinion decides a material holding the card omits",
                "no material holding omitted")
    raise ValueError("unknown guard kind %r" % kind)


GUARD_ROLES = {"fidelity": "guard_fidelity", "completeness": "guard_completeness"}   # siteconfig.MODEL_EFFORT keys


def guard_request(kind, name, text, entry):
    """Build one guard's Messages body plus the text a flag must quote to be grounded (the
    DRAFTED summary for fidelity, the FULL OPINION for completeness). One source of truth for
    the prompt: crosscheck()/completeness_check() and the batch path all build it here."""
    model, system = _guard_spec(kind)[:2]
    holdings = [{"areas": entry["areas"], "synopsis": entry["synopsis"], "why": entry["why"]}]
    holdings += entry.get("additional_holdings", [])
    drafted = "\n\n".join(
        "Holding %d (areas: %s)\nSynopsis: %s\nWhy it matters: %s"
        % (i + 1, ", ".join(h["areas"]), h["synopsis"], h["why"])
        for i, h in enumerate(holdings))
    opinion = clip(text)
    user = ("Case name: %s\nDisposition as drafted: %s\n\nDRAFTED SUMMARY:\n%s\n\nFULL OPINION:\n%s"
            % (name, entry.get("disposition") or "(none stated)", drafted, opinion))
    body = with_effort(GUARD_ROLES[kind], {"model": model, "max_tokens": GUARD_TOKENS, "system": system,
                                           "messages": [{"role": "user", "content": user}]})
    return body, (drafted if kind == "fidelity" else opinion)


def guard_verdict(kind, r, ground):
    """Interpret ONE guard response into the same verdict shape the sync guards return.
    Applies the grounding guardrail (a flag must quote the grounding text verbatim, else it
    is cleared as an invented premise) but not the multi-attempt consensus: each batch line
    is a single attempt, so the batch path keeps the primary defense (grounding) and trades
    the secondary one (majority-of-N) for the 50% batch price -- and the sweep re-runs on its
    rotating schedule anyway. Equivalent to the sync guard run with TRIES=1."""
    _, _, clear, fold, bare, clear_reason = _guard_spec(kind)
    verdict = (r.get("verdict") or "").strip().lower()
    reason = (r.get("reason") or "").strip()
    quote = (r.get("quote") or "").strip()
    if verdict != clear and _quote_substantiated(quote, ground):
        folded = fold % quote
        reason = ("%s (%s)" % (reason, folded)) if reason else ("%s (%s)" % (bare, folded))
        return {"verdict": "flag", "reason": reason, "quote": quote, "tries": 1, "flag_count": 1}
    return {"verdict": clear, "reason": clear_reason, "tries": 1, "flag_count": 0}


def guard_cards_batch(items, crosschecks, completeness, deadline=None):
    """Run the finish-time fidelity guards (cross-check + completeness) for a set of freshly drafted
    cards as ONE 50%-priced Message Batches job, populating crosschecks[cid] / completeness[cid] in
    place with the SAME verdict shape the synchronous guards produce (via guard_request/guard_verdict,
    a single grounded attempt each -- the maintenance-batch precedent). `items` is a list of
    {cid, name, text, entry}.

    Returns the (item, kind) pairs the batch did NOT guard, which the caller must run through the
    synchronous guards (guard_sync): every pair on a whole-batch timeout or transport failure, and
    each pair whose line errored, was missing, or was unparseable. Those pairs are left unpopulated
    here. A card is never reported guarded while a verdict is 'unavailable' -- that is how a stale
    batch once left a new card's guards unavailable with the synchronous fallback skipped.

    Results are mapped strictly by custom_id ("guards-<cid>-<kind>"), and this phase never carries
    or resumes a batch: one that misses the deadline is cancelled and the fallback runs now."""
    reqs, meta = [], {}    # custom_id -> (item, kind, ground)
    for it in items:
        for kind, enabled in (("fidelity", CROSSCHECK_MODEL), ("completeness", COMPLETENESS_MODEL)):
            if not enabled:
                continue
            body, ground = guard_request(kind, it["name"], it["text"], it["entry"])
            ckey = batch_key("guards", it["cid"], kind)
            reqs.append(batch.from_body(ckey, body))
            meta[ckey] = (it, kind, ground)
    if not reqs:
        return []
    try:
        results = batch_run(reqs, deadline, "funnel-guards")
    except (batch.BatchTimeout, batch.BatchError) as e:
        print("  ! finish-guard batch unavailable (%s); falling back to the synchronous guards" % e)
        return [(it, kind) for it, kind, _ in meta.values()]
    fallback = []
    for ckey, (it, kind, ground) in meta.items():
        res = results.get(ckey)
        v = None
        if res and res.get("ok"):
            try:
                v = guard_verdict(kind, parse_json(res["text"]), ground)
            except Exception:
                v = None
        if v is None or v.get("verdict") == "unavailable":
            fallback.append((it, kind))
            continue
        (crosschecks if kind == "fidelity" else completeness)[it["cid"]] = v
    if fallback:
        print("  ! finish-guard batch left %d guard(s) without a verdict; running them synchronously: %s"
              % (len(fallback), ", ".join("%s %s" % (it["cid"], kind) for it, kind in fallback)))
    return fallback


def guard_sync(pairs, crosschecks, completeness):
    """The synchronous guards for the (item, kind) pairs guard_cards_batch could not guard."""
    for it, kind in pairs:
        if kind == "fidelity":
            cc = crosscheck(it["name"], it["text"], it["entry"])
            if cc:
                crosschecks[it["cid"]] = cc
        else:
            cp = completeness_check(it["name"], it["text"], it["entry"])
            if cp:
                completeness[it["cid"]] = cp


# Party-name matching for the screen override in the candidate loop. A case can
# return to the feed at a higher court under the same caption (the Supreme Court
# reviewing a decision we carded from the Court of Appeals), and the caption can
# flip on appeal, so match on distinctive surname tokens, order-independent.
# Institutional and noise words are dropped so a shared insurer name alone cannot
# trigger a match, and the threshold is two shared tokens.
_NAME_STOP = {
    "the", "and", "for", "versus", "etal", "et", "al", "ex", "rel",
    "inc", "incorporated", "llc", "llp", "corp", "corporation", "company", "companies",
    "ltd", "limited", "group", "holdings", "partners", "partnership", "associates",
    "association", "services", "service", "systems", "enterprises", "trust", "estate",
    "bank", "fund", "foundation", "insurance", "insurers", "insurer", "indemnity",
    "casualty", "mutual", "auto", "automobile", "assurance", "underwriters", "national",
    "american", "general", "first", "united", "state", "states", "farm", "county",
    "city", "department", "board", "commission", "authority", "district", "georgia",
    "hospital", "health", "medical", "center", "transport", "transportation", "logistics",
    "trucking", "construction", "properties", "property", "management", "realty",
    "investments", "capital", "financial", "credit", "wrecker", "towing", "doe", "john",
    "jane", "unknown",
}


GOLDEN_PATH = os.path.join(REPO, "scripts", "golden_set.json")
GOLDEN_THIN = int(os.environ.get("OPINIONS_GOLDEN_THIN", "2"))  # an area with fewer positive anchors than this is "thin"


def golden_nominations(added, crosschecks, flagged_names):
    """Phase 4 golden-set NOMINATION -- never self-adoption. When a freshly carded
    opinion covers a practice area the golden set anchors thinly, propose it in the
    PR body as a paste-ready entry. The set's labels must stay independent of the
    system under test, so the pipeline only nominates; adoption is the editor's merge
    plus a paste, the same human ratification the original seed went through. Only
    clean cards qualify: anything the run itself flagged, or the cross-check disputed,
    would anchor the benchmark on a card whose own verdict is in doubt."""
    try:
        gset = json.load(open(GOLDEN_PATH, encoding="utf-8"))
    except Exception:
        return []
    gids = {c.get("cluster_id") for c in gset}
    cover = {}
    for c in gset:
        if c.get("expect_relevant", True):
            for ar in (c.get("expect_areas") or []):
                cover[ar] = cover.get(ar, 0) + 1
    out = []
    for e in added:
        if e["cluster_id"] in gids or e["name"] in flagged_names:
            continue
        cc = crosschecks.get(e["cluster_id"]) or {}
        if cc.get("verdict") == "flag":
            continue
        thin = sorted({ar for ar in render.all_areas(e) if cover.get(ar, 0) < GOLDEN_THIN})
        if not thin:
            continue
        out.append((thin, {
            "cluster_id": e["cluster_id"], "name": e["name"],
            "docket": (e.get("dockets") or [""])[0],
            "expect_relevant": True, "expect_areas": thin,
            "note": "thin-area anchor (%s): nominated by the %s run; adopted by editor paste + merge"
                    % (", ".join(thin), _today_eastern()),
            "text": ""}))
    return out


def party_tokens(name):
    """Distinctive party tokens from a case caption, lowercased and split on
    non-alphanumerics (so a hyphenated surname yields two tokens); drops digits,
    the institutional/noise stoplist, and tokens under three characters. The floor is
    3, not 4, so common short surnames (Lee, Cox, Kim, Ali) survive -- at 4 they
    vanished, and an individual-vs-individual case's higher-court reappearance then
    yielded no tokens and slipped past the two-token dedup/escalation bar. Two-letter
    noise (in, re, et, al, ex) stays out via the length floor or the stoplist. Note a
    structural limit the floor cannot fix: an institution-vs-individual caption (State
    Farm v. Wu) reduces to a single token because the institution words are stopped, so
    the two-token override never fires for it -- that case rides its own merits through
    the screen. str()-coerced so a malformed hand-edit (a non-string `name` in
    opinions.json) can't crash the dedup index this feeds -- it is built directly from
    the entries with no shape guard."""
    toks = re.split(r"[^a-z0-9]+", str(name or "").lower())
    return {t for t in toks if len(t) >= 3 and not t.isdigit() and t not in _NAME_STOP}


def party_match(name, card_token_sets):
    """True if `name` shares at least two distinctive party tokens with any carded
    case, identifying a likely repeat appearance regardless of caption order."""
    t = party_tokens(name)
    return any(len(t & cs) >= 2 for cs in card_token_sets)


# Docket-aware duplicate guard. CourtListener can issue two cluster ids for one
# consolidated appeal (twin clusters), or republish a corrected opinion under a new
# cluster id; the cluster-id dedup in the candidate pre-pass catches neither, so a
# second card would publish for one case. Two records are the same case when they
# share a court and either a docket number (unique within a court, so a shared docket
# also catches a revision refiled on a later date) or, filed the same day, at least
# two distinctive party tokens (the split-docket twin, whose dockets differ). A match
# must clear one of those bars; mere caption similarity is not enough. A repeat
# appearance at a higher court is not caught, because the court differs, so the
# screen-override treatment path still sees it.
_DOCKET_SPLIT = re.compile(r"[^A-Za-z0-9-]+")


def _docket_set(d):
    """Normalized docket tokens from a card's `dockets` list or a feed `docketNumber`
    string: uppercased, punctuation-trimmed, with noise words and short fragments dropped."""
    parts = []
    for piece in (d if isinstance(d, (list, tuple)) else [d]):
        parts += _DOCKET_SPLIT.split(str(piece or ""))
    out = set()
    for p in parts:
        p = p.upper().strip("-")
        if len(p) >= 4 and p not in ("CASE", "NOS", "AND"):
            out.add(p)
    return out


def _dup_sig(court_key, date, dockets, name):
    """A comparison signature for the duplicate guard: (court key, YYYY-MM-DD,
    docket-token set, party-token set). str()-coerced (like party_tokens / _docket_set) so a
    non-string date/court from a malformed hand-edit can't crash the dedup index built from the
    entries with no shape guard."""
    return (str(court_key or ""), str(date or "")[:10], _docket_set(dockets), party_tokens(name or ""))


def _same_case(a, b):
    """True if two `_dup_sig` signatures denote one case: the same court and either a
    shared docket token, or the same filing date with two or more shared party tokens."""
    if not a[0] or a[0] != b[0]:
        return False
    if a[2] & b[2]:
        return True
    return bool(a[1]) and a[1] == b[1] and len(a[3] & b[3]) >= 2


def _select_candidates(results, since, today, have, seen, pending_review, redraft_pending,
                       exempt=frozenset(), held_back=frozenset()):
    """The run's candidate filter, moved out of main() with its selection unchanged so the since-floor
    count below is unit-testable. Returns (cand, floor_dropped): the feed items to evaluate, in feed order, and
    {court_id: n} of NEVER-SEEN items the since floor dropped, largest first. The count is logging
    only; it changes nothing that is selected. It exists because the floor drops silently: juriscraper
    stamps every new Supreme Court of Georgia release 2026-06-16, so ~15 unseen items from that court
    fell under the floor every run for three months with no log line. An item already carded, seen
    or held never reaches the floor check, so every count here is a case the pipeline never looked at.

    `exempt` is the Supreme Court of Georgia backlog admitted this run (see _ga_backlog): never-seen
    clusters above the GA high-water mark, which pass the floor like a redraft id. `held_back` is the
    rest of that backlog, waiting for a later run: skipped quietly, NOT counted as floor drops,
    because they are carried, not lost."""
    cand, ids, floored = [], set(), {}
    for r in results:
        cid = cluster_id_of(r)
        if not cid or cid in have or cid in seen or cid in ids or cid in pending_review:
            continue
        if cid in held_back:
            continue
        if (r.get("dateFiled") or "") and r["dateFiled"] < since and cid not in redraft_pending \
                and cid not in exempt:
            floored.setdefault(cid, r.get("court_id") or "?")   # by cid: a repeated feed item counts once
            continue
        if (r.get("dateFiled") or "") and r["dateFiled"][:10] > today:
            continue        # future-dated filing (typo'd CL metadata): never card it, never let it advance the watermark
        ids.add(cid)
        cand.append(r)
    counts = {}
    for cid, court in floored.items():
        if cid not in ids:          # a cluster the feed also carried in-window was selected, not dropped
            counts[court] = counts.get(court, 0) + 1
    return cand, dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


# ---- Supreme Court of Georgia intake ------------------------------------------------------------
# Since the 2026-06-30 release the court's site (gasupreme.gov, formerly gasupreme.us) prints each
# release date inside an <h3>, and juriscraper still reads the first <p> after the heading, so
# CourtListener stamps every new Supreme Court of Georgia opinion date_filed 2026-06-16. The funnel
# lost them two ways: the since floor dropped the ones the 20-entry /feed/court/ga/ carried, and
# most never reached that feed at all, because 20 tied-date slots fill arbitrarily. So, for GA only:
#   A. discovery does not depend on the date: every run lists GA clusters above a high-water mark
#      (opinions_state.json ga_high_water) by cluster-id range on the free search feed;
#   B. each GA candidate is re-dated from the court's own release page (official_ga.release_index),
#      falling back to the opinion's "Decided:" line, with CourtListener's date kept for audit;
#   C. never-seen clusters the since floor would drop are admitted GA_BACKLOG_PER_RUN at a time,
#      oldest first, and the mark never passes one that is still waiting or unresolved;
#   D. discovery and dating cost no CourtListener REST call: feeds, storage PDFs, and gasupreme.gov
#      only (opinions.yml must allow www.gasupreme.gov). Text is fetched as for any court: a candidate
#      with no PDF from the feed or the release page falls back to the REST text path.
# A re-scrape (a second cluster for a docket already seen or carded) is skipped and marked seen.
GA_CL = "ga"                                             # CourtListener's id for the Supreme Court of Georgia
FEED_SEARCH = "https://www.courtlistener.com/feed/search/"
_GA_DOCKET_RE = re.compile(r"\bS\d{2}[A-Z]\d{4}\b")


def _sc(name, default):
    """A siteconfig value with a built-in default, so an older siteconfig cannot crash the run."""
    return getattr(siteconfig, name, default)


_GA_INFRA_MSG_RE = re.compile(r"-> HTTP (?:429|5\d\d)\b|-> network error|overloaded_error|rate_limit_error", re.I)


def _ga_infra_error(e):
    """True when an exception that stopped a GA candidate's evaluation says nothing about the
    opinion itself: the run's time budget (TimeoutError), the CourtListener REST budget
    (cl_rate.RateBudgetExceeded), a transport failure (URLError/HTTPError, a reset connection, a
    truncated read), or the Anthropic API still overloaded, rate-limited or 5xx after its retries
    (TransientAPIError, or a wrapper whose message carries the same status). Such a failure spends
    no backlog try: only a genuine evaluation failure (no text after a real fetch, an answer that
    cannot be used) does. See _ga_next_mark."""
    import http.client
    if isinstance(e, urllib.error.HTTPError):
        # An HTTP status is an answer, not a transport failure: only 408, 429 and 5xx are transient.
        # A permanent 4xx (a 404/410 opinion record) must charge a try, or the cluster never
        # reaches GA_BACKLOG_MAX_TRIES and pins the high-water mark forever.
        code = getattr(e, "code", None) or 0
        return code == 408 or code in CL_RETRY_STATUS or code >= 500
    if isinstance(e, (TimeoutError, cl_rate.RateBudgetExceeded, TransientAPIError, urllib.error.URLError,
                      ConnectionError, http.client.HTTPException)):
        return True
    if isinstance(e, OSError) and not isinstance(e, (FileNotFoundError, PermissionError, IsADirectoryError)):
        return True    # socket-level errors that are not ConnectionError subclasses (EHOSTUNREACH, ...)
    return bool(_GA_INFRA_MSG_RE.search(str(e) or ""))


def ga_search_feed(q, deadline=None):
    """One free CourtListener search-feed query for Supreme Court of Georgia opinions (the /feed/
    path, not /api/rest/, so no REST quota). Returns _parse_feed items. The search feed carries no
    PDF enclosure (pdf_url is "") and returns at most GA_FEED_ITEM_CAP entries, with no paging."""
    url = FEED_SEARCH + "?" + urllib.parse.urlencode({"type": "o", "court": GA_CL, "q": q})
    return _parse_feed(feed_get(url, deadline), GA_CL)


def ga_docket_peers(docket, deadline=None):
    """{cluster_id: CourtListener dateFiled} of every GA cluster filed under `docket`: one free
    search-feed query. Used both to confirm a caption guess and to spot a re-scrape."""
    out = {}
    for it in ga_search_feed('docketNumber:"%s"' % docket, deadline):
        c = cluster_id_of(it)
        if c:
            out[c] = (it.get("dateFiled") or "")[:10]
    return out


def ga_enumerate(after, ceiling, deadline=None, max_queries=None, search=None):
    """Every GA cluster with id > `after`, by cluster-id range queries on the search feed. The feed
    returns at most GA_FEED_ITEM_CAP entries in no useful order, ignores page=, and returns nothing
    with order_by=cluster_id, so a FULL page means "maybe more": the range is split in half and the
    halves are queried, lowest first. The closed range (after, ceiling] is walked first (`ceiling` is
    the highest cluster id any feed carried this run, so it bounds the ids CourtListener has issued),
    then the open tail; a full open tail is bounded at the highest id it returned and split.

    Returns (items {cid: item}, covered, complete, queries). Ranges finish in ascending order, so
    every GA cluster <= `covered` has been listed; `complete` means the open tail was listed too. On
    the query cap, the deadline, or a feed error it stops early with complete=False, and the caller
    never moves the high-water mark past what was covered."""
    search = search or ga_search_feed
    cap = int(_sc("GA_FEED_ITEM_CAP", 20))
    max_queries = int(max_queries if max_queries is not None else _sc("GA_ENUM_MAX_QUERIES", 40))
    after = int(after)
    ceiling = max(int(ceiling or 0), after)
    found, queries, covered = {}, 0, after
    work = [(ceiling + 1, None)]           # a stack: pushed high-to-low, so popped lowest first
    if ceiling > after:
        work.append((after + 1, ceiling))
    while work:
        if queries >= max_queries or (deadline and time.time() > deadline):
            return found, covered, False, queries
        lo, hi = work.pop()
        if queries:
            time.sleep(0.5)                # polite pacing on a free endpoint
        queries += 1
        try:
            items = search("cluster_id:[%d TO %s]" % (lo, "*" if hi is None else hi), deadline)
        except Exception as e:
            print("  ! ga discovery: search feed failed (%s); stopping at cluster %d" % (e, covered))
            return found, covered, False, queries
        got, stray = {}, set()
        for it in items:
            c = cluster_id_of(it)
            if c and c >= lo and (hi is None or c <= hi):
                got[c] = it
            elif c:
                stray.add(c)
        if stray:
            # Any page, full or partial, carrying a cluster outside the queried range: the feed ignored
            # the range filter (as ga_lookup_ids treats it). Its in-range entries cannot be trusted to
            # be the whole range, so nothing from it is listed and `covered` does not advance.
            print("  ! ga discovery: the search feed answered cluster_id:[%d TO %s] with %d entr%s, including "
                  "out-of-range cluster(s) %s; it ignored the range filter (feed malfunction). Stopping the "
                  "walk at cluster %d; the high-water mark will not pass it"
                  % (lo, "*" if hi is None else hi, len(items), "y" if len(items) == 1 else "ies",
                     ", ".join(map(str, sorted(stray)[:5])), covered))
            return found, covered, False, queries
        if len(items) >= cap:
            # A full page whose entries are not in the queried range means the feed ignored the
            # range filter (a single id can match at most one cluster). Splitting cannot help, and
            # taking the page as "listed" would let `covered` pass clusters never seen: stop here.
            if not got or (hi is not None and hi == lo and len(items) > 1):
                print("  ! ga discovery: the search feed returned a full page (%d entries, %d in range) for "
                      "cluster_id:[%d TO %s]; it ignored the range filter (feed malfunction). Stopping the "
                      "walk at cluster %d; the high-water mark will not pass it"
                      % (len(items), len(got), lo, "*" if hi is None else hi, covered))
                return found, covered, False, queries
            if hi is None:
                top = max(got)
                work.append((top + 1, None))
                hi = top
            if hi > lo:
                mid = (lo + hi) // 2
                work.append((mid + 1, hi))
                work.append((lo, mid))
                continue
        found.update(got)
        if hi is None:
            return found, max([covered] + list(found)), True, queries
        covered = hi
    return found, covered, True, queries   # not reached: the open tail always ends the walk


def ga_lookup_ids(ids, deadline=None, max_queries=None, search=None):
    """Look up specific cluster ids on the free search feed, one cluster_id:[x TO x] query each (in
    the order given), for clusters below the high-water mark the enumeration no longer walks: vetoed
    cases awaiting a redraft and abandoned backlog due a retry. Returns (items {cid: item}, absent,
    queries): `absent` are ids the feed answered with no entry, i.e. not a Supreme Court of Georgia
    cluster (the query is court=ga). A response carrying any OTHER cluster means the feed ignored
    the range filter: the lookups stop there, loudly, and nothing from that page is used."""
    search = search or ga_search_feed
    max_queries = len(ids) if max_queries is None else int(max_queries)
    found, absent, queries = {}, set(), 0
    for cid in ids:
        cid = int(cid)
        if queries >= max_queries or (deadline and time.time() > deadline):
            break
        if queries:
            time.sleep(0.5)
        queries += 1
        try:
            items = search("cluster_id:[%d TO %d]" % (cid, cid), deadline)
        except Exception as e:
            print("  ! ga lookup: search feed failed for cluster %d (%s); stopping the lookups" % (cid, e))
            break
        items = [it for it in items if cluster_id_of(it)]
        stray = sorted({cluster_id_of(it) for it in items} - {cid})
        if stray:
            print("  ! ga lookup: the search feed answered cluster_id:[%d TO %d] with %d entr%s, including "
                  "cluster(s) %s; it ignored the range filter (feed malfunction). Stopping the lookups"
                  % (cid, cid, len(items), "y" if len(items) == 1 else "ies", ", ".join(map(str, stray[:5]))))
            break
        if items:
            found[cid] = items[0]
        else:
            absent.add(cid)
    return found, absent, queries


def _ga_abandoned_due(abandoned, known, today, retry_days, per_run):
    """The abandoned GA clusters to re-admit this run: not yet seen, carded or held, last tried at
    least `retry_days` before `today`, oldest last try first, at most `per_run`. Re-admitting one
    is how a fix for whatever stopped it (a text source, a parser) reaches it without a hand edit."""
    try:
        cutoff = (datetime.date.fromisoformat(today) - datetime.timedelta(days=int(retry_days))).isoformat()
    except ValueError:
        return []
    due = [a for a in abandoned if int(a.get("cluster_id") or 0) not in known
           and (a.get("last_try") or "") <= cutoff]
    due.sort(key=lambda a: (a.get("last_try") or "", int(a.get("cluster_id") or 0)))
    return [int(a["cluster_id"]) for a in due[:max(0, int(per_run))]]


def _ga_abandon_update(abandoned, gave_up, retried, resolved, reasons, names, today, tries):
    """The ga_abandoned list after this run: drop entries now resolved (seen, carded, held, or
    evaluated this run), stamp last_try on the ones re-admitted this run (with the new failure
    reason, if any), and append the clusters the mark passed this run. Returns (list, newly)."""
    out, have = [], set()
    for a in abandoned:
        c = int(a.get("cluster_id") or 0)
        if not c or c in resolved or c in have:
            continue
        a = dict(a)
        if c in retried:
            a["last_try"] = today
            a["retries"] = int(a.get("retries") or 0) + 1
            if reasons.get(c):
                a["reason"] = reasons[c]
        have.add(c)
        out.append(a)
    newly = []
    for c in gave_up:
        if c in have:
            continue
        rec = {"cluster_id": int(c), "name": (names.get(c) or "")[:120],
               "reason": reasons.get(c) or "unresolved", "tries": int(tries),
               "abandoned": today, "last_try": today}
        out.append(rec)
        newly.append(rec)
        have.add(c)
    out.sort(key=lambda a: int(a["cluster_id"]))
    return out, newly


def _ga_stall_update(prev, old_mark, new_mark, blocker, stall_runs):
    """Track how many consecutive runs the GA high-water mark has not moved while a cluster above it
    is still outstanding (`blocker`, the lowest one; None when no backlog remains). Returns
    (record, loud): the {"mark", "runs", "blocker"} record to keep in opinions_state.json
    ga_mark_stall (None to clear it), and whether this run must say so loudly, i.e. the mark has
    held for at least `stall_runs` runs. A moved mark or an empty backlog resets the count."""
    if blocker is None or new_mark != old_mark:
        return None, False
    prev = prev if isinstance(prev, dict) else {}
    try:
        runs = int(prev.get("runs") or 0) + 1 if int(prev.get("mark") or -1) == int(new_mark) else 1
    except (TypeError, ValueError):
        runs = 1
    rec = {"mark": int(new_mark), "runs": runs, "blocker": int(blocker)}
    return rec, runs >= max(1, int(stall_runs))


def _ga_seed_mark(entries, reject_path=None):
    """The first GA high-water mark, for a state that has none: the highest Supreme Court of Georgia
    cluster id already known from a card or a logged rejection (seen_clusters carries no court), or
    siteconfig.GA_HIGH_WATER_SEED if neither has one. Everything above it is enumerated, which is
    how the 2026-06-30-onward backlog enters the funnel."""
    best = 0
    for e in entries:
        if e.get("court") == "scotga":
            try:
                best = max(best, int(e.get("cluster_id") or 0))
            except (TypeError, ValueError):
                pass
    if reject_path and os.path.exists(reject_path):
        try:
            with open(reject_path, encoding="utf-8") as f:
                for ln in f:
                    try:
                        rec = json.loads(ln)
                        if isinstance(rec, dict) and rec.get("court") == "scotga":
                            best = max(best, int(rec.get("cluster_id") or 0))
                    except (ValueError, TypeError):
                        continue
        except OSError:
            pass
    return best or int(_sc("GA_HIGH_WATER_SEED", 0))


def _ga_backlog(found, mark, since, known, per_run):
    """Split the enumerated never-seen GA clusters the since floor would drop into (admitted, waiting),
    oldest cluster id first: `per_run` enter this run exempt from the floor, the rest wait for a later
    one. An in-window cluster is neither; it is an ordinary candidate, bounded only by OPINIONS_MAX."""
    pool = sorted(c for c, r in found.items()
                  if c > mark and c not in known and (r.get("dateFiled") or "") and r["dateFiled"] < since)
    per_run = max(0, int(per_run))
    return pool[:per_run], pool[per_run:]


def _ga_next_mark(old, found, covered, complete, resolved, waiting, tries, max_tries, failed=frozenset()):
    """The GA high-water mark after this run, plus the updated tries map and the clusters given up on.
    The mark rises to the highest listed cluster (or to `covered`, on an incomplete walk) but stops
    just below the lowest cluster still outstanding: one not yet seen, carded, held, or evaluated this
    run. An outstanding cluster spends a try ONLY when this run actually evaluated it and it failed
    (`failed`: no text after a real fetch, or an error while evaluating it). One the run never
    reached -- waiting in the backlog, cut by OPINIONS_MAX, stopped by the time budget, deferred on
    the CourtListener REST budget -- holds the mark for free, so a quota-starved run cannot burn a
    cluster's tries. After `max_tries` failed runs the mark passes it so one broken cluster cannot
    stall the intake; the caller records it in ga_abandoned (never a silent drop). Tries of a
    cluster this run did not list (an incomplete walk) are carried, not forgotten."""
    outstanding, gave_up = [], []
    new_tries = {int(c): int(n) for c, n in tries.items() if int(c) not in found}
    for c in sorted(found):
        if c <= old or c in resolved:
            continue
        if c not in waiting:
            n = int(tries.get(c, 0)) + (1 if c in failed else 0)
            if n >= max_tries:
                gave_up.append(c)
                continue
            if n:
                new_tries[c] = n
        outstanding.append(c)
    top = max([old] + list(found)) if complete else covered
    if outstanding:
        top = min(top, outstanding[0] - 1)
    new = max(int(old), int(top))
    return new, {c: n for c, n in new_tries.items() if c > new}, gave_up


_GA_INDEX_WARNED = []   # set once per process (one run), so the release-index warning prints once


def _ga_release_index(years):
    """The gasupreme.gov release index for each year in `years`, merged (a newer year's entry wins a
    docket clash). Fails open to {}, but never quietly: when the merged index is empty, or a year
    page failed to fetch or parse, one loud line per run says so, because every GA candidate is then
    dated from its PDF's Decided: line alone (and one without it is held for review)."""
    idx, reasons = {}, []
    for y in sorted({str(y) for y in years if y}, reverse=True):
        errs = []
        try:
            got = official_ga.release_index(y, errors=errs)
        except Exception as e:     # release_index fails open; this guards a future change to that
            got, errs = {}, errs + ["%s: %s" % (type(e).__name__, e)]
        for d, ent in got.items():
            idx.setdefault(d, ent)
        # A missing page is expected for a year the court has not opened yet (January); it is only
        # worth a warning when nothing else was found either.
        reasons += ["%s %s" % (y, r) for r in errs if r != "page not found" or not got]
    hard = [r for r in reasons if not r.endswith("page not found")]
    if (hard or not idx) and not _GA_INDEX_WARNED:
        _GA_INDEX_WARNED.append(True)
        why = "; ".join(hard or reasons) or "no releases parsed from the year page(s)"
        print("  ! ga: release index unavailable (%s); dating falls back to PDF Decided: lines" % why, flush=True)
    return idx


def _ga_name_guesses(name, idx, not_before, limit):
    """Official-page entries whose title shares a distinctive party token with a CourtListener caption,
    best overlap first, released on or after `not_before` (CourtListener's stuck date is the last date
    it read correctly, so nothing it carries was released earlier). Only a guess: the caller confirms
    each one by a docket query before using it, since "Walker v. State" names several opinions."""
    toks = party_tokens(name)
    if not toks or limit <= 0:
        return []
    scored, ents = [], {id(e): e for e in idx.values()}
    for ent in ents.values():
        if not_before and ent.get("date", "") < not_before:
            continue
        et = party_tokens(ent.get("title", ""))
        ov = len(toks & et)
        if ov:
            scored.append((ov / len(toks | et), ov, ent.get("date", ""), ent["dockets"][0], ent))
    scored.sort(key=lambda t: t[:4], reverse=True)
    return [t[4] for t in scored[:limit]]


def _ga_resolve(r, ga, text=None):
    """Find a GA candidate's docket and official release date, without CourtListener REST. Mutates r:
    docketNumber (every docket of the opinion), dateFiled (the official date), cl_dateFiled
    (CourtListener's original, kept for audit), and pdf_url (the gasupreme.gov PDF when the search feed
    gave none). `ga` carries idx (the release index), known (seen | carded | held cluster ids),
    deadline, today, and a stats Counter.

    Docket: the candidate's own docketNumber; else the caption of its PDF ("No. S26G0149"); else a
    caption guess against the release page confirmed by a docket search-feed query. Date: the release
    page's date for the docket; else the PDF's "Decided:" line. A docket another KNOWN cluster carries
    under the same date (CourtListener's original scrape of the same release) is a re-scrape.

    Returns "resolved", "dup" (r["_ga_twin"] names the earlier cluster), "pending" (no text yet:
    r["_ga_pending"] is set and pass 1 calls again once it has fetched the text), or "unresolved" (keeps CourtListener's date; on the
    stuck date the card is flagged r["_ga_unverified"] and held from auto-publication)."""
    cid = cluster_id_of(r)
    r.pop("_ga_pending", None)
    if "cl_dateFiled" not in r:
        r["cl_dateFiled"] = (r.get("dateFiled") or "")[:10]
    cl_date = r["cl_dateFiled"]
    idx, dl, stats = ga.get("idx") or {}, ga.get("deadline"), ga["stats"]
    dockets = _GA_DOCKET_RE.findall(str(r.get("docketNumber") or "").upper())
    if text is None and r.get("pdf_url"):
        t = pdf_text(r["pdf_url"], deadline=dl)
        if _pdf_ok(t):
            text = r["_text"] = t
            # The court feed's GA snippet is only the NOTICE boilerplate; give the screen the caption
            # and opening of the opinion instead, as every other court's snippet does.
            r["snippet"] = re.sub(r"\s+", " ", t).strip()[:1500]
    if text and not dockets:
        dockets = official_ga.dockets_in_text(text)
    peers = None
    if not dockets and idx and not text and not r.get("_ga_guessed"):
        r["_ga_guessed"] = True
        for ent in _ga_name_guesses(r.get("caseName") or "", idx, cl_date, int(_sc("GA_NAME_GUESSES", 3))):
            try:
                p = ga_docket_peers(ent["dockets"][0], dl)
            except Exception as e:
                _dbg("ga docket lookup failed (%s)" % e)
                continue
            if cid in p:
                dockets, peers = list(ent["dockets"]), p
                stats["guessed"] += 1
                break
    if dockets:
        r["docketNumber"] = ", ".join(dockets)
    ent = next((idx[d] for d in dockets if d in idx), None)
    date, source = "", ""
    if ent:
        date, source = ent["date"], "gasupreme.gov"
        if not r.get("pdf_url"):
            r["pdf_url"] = ent["url"]       # the court's own PDF: free, and spares the REST text fallback
    elif text:
        date = official_ga.decided_date(text)
        source = "Decided: line" if date else ""
    if dockets and not r.get("_ga_dup_checked"):
        r["_ga_dup_checked"] = True
        if peers is None:
            try:
                peers = ga_docket_peers(dockets[0], dl)
            except Exception as e:
                _dbg("ga docket lookup failed (%s)" % e)
                peers = {}
        twins = sorted(p for p, pd in peers.items()
                       if p != cid and p in ga["known"] and pd and pd in {date, cl_date})
        if twins:
            r["_ga_twin"] = twins[0]
            stats["dups"] += 1
            return "dup"
    if date and date <= ga["today"]:
        r["dateFiled"] = date
        r["_ga_date_source"] = source
        r["_ga_resolved"] = True
        r.pop("_ga_unverified", None)
        stats["dated"] += 1
        return "resolved"
    if not text:
        r["_ga_pending"] = True
        return "pending"
    r["_ga_unverified"] = cl_date == _sc("GA_BOGUS_DATE_FILED", "2026-06-16")
    stats["unresolved"] += 1
    print("  ! ga: no official release date for %s (cluster %s, docket %s); keeping CourtListener's %s%s"
          % ((r.get("caseName") or "")[:50], cid, r.get("docketNumber") or "?", cl_date or "(none)",
             " and holding the card for review" if r["_ga_unverified"] else ""))
    return "unresolved"


def _drop_counts(skipped):
    """Break the run's dropped candidates down by the tier that dropped them, read
    from the reason prefix. The screen and triage counts are the recall signal: how
    much each cheap tier discarded before a human ever saw it."""
    c = {"screen": 0, "pretriage": 0, "triage": 0, "summarizer": 0, "other": 0}
    for _name, reason in skipped:
        if reason.startswith("screen:"):
            c["screen"] += 1
        elif reason.startswith("pretriage:"):
            c["pretriage"] += 1
        elif reason.startswith("triage:"):
            c["triage"] += 1
        elif reason.startswith("summarizer:"):
            c["summarizer"] += 1
        else:
            c["other"] += 1
    return c


def _log_run(rec):
    """Append one JSON line of per-run stats to LOG_PATH for observability, and, when
    running under Actions, also write a readable summary to the run page. Best-effort:
    a logging failure must never fail the run. Kept to the most recent LOG_CAP lines so the
    committed log stays bounded (it is re-read in full by the daily maintenance run), the same
    discipline REJECT_PATH and seen_clusters use. Atomic, because the workflow commits it."""
    try:
        old = []
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, "r", encoding="utf-8") as f:
                old = [ln for ln in f.read().splitlines() if ln.strip()]
        new = old + [json.dumps(rec, separators=(",", ":"))]
        safeio.atomic_write_text(LOG_PATH, "\n".join(new[-LOG_CAP:]) + "\n")
    except Exception as e:
        print("  . run-log append skipped: %s" % e)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        d = rec.get("drops", {})
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(
                    "### Funnel run %s\n\n"
                    "- screened %d, triaged %d, summarized %d, audited %d\n"
                    "- carded %d, flagged %d, treatment %d\n"
                    "- dropped %d (screen %d, pretriage %d, triage %d, summarizer %d, other %d)\n"
                    "- CourtListener calls %d, cross-check flags %d, completeness flags %d\n"
                    % (rec.get("ts", ""), rec.get("screened", 0), rec.get("triaged", 0),
                       rec.get("summarized", 0), rec.get("audited", 0), rec.get("carded", 0),
                       rec.get("flagged", 0), rec.get("treatment", 0), rec.get("dropped", 0),
                       d.get("screen", 0), d.get("pretriage", 0), d.get("triage", 0), d.get("summarizer", 0), d.get("other", 0),
                       rec.get("cl_calls", 0), rec.get("crosscheck_flags", 0), rec.get("completeness_flags", 0)))
                fd = rec.get("floor_dropped") or {}
                if fd:
                    f.write("- since floor dropped %d never-seen item(s): %s\n"
                            % (sum(fd.values()), ", ".join("%s=%d" % kv for kv in fd.items())))
                ga = rec.get("ga") or {}
                if ga:
                    f.write("- ga intake: %d listed above the mark, backlog %d admitted / %d remain, "
                            "%d re-dated, %d re-scrape(s) skipped, %d undated; mark %s\n"
                            % (ga.get("found", 0), ga.get("admitted", 0), ga.get("remain", 0),
                               ga.get("dated", 0), ga.get("dups", 0), ga.get("unresolved", 0), ga.get("mark")))
        except Exception as e:
            print("  . run summary write skipped: %s" % e)


def _settle_logged_smell(outcomes):
    """Stamp smell_outcome on triage-drop records an EARLIER run logged, for smell escalations whose
    carried draft this run finished. `outcomes` is [(cluster_id, drop ts, outcome)]; a record is
    matched on its stage, cluster id and ts, so only the drop that was escalated is touched. Returns
    how many records were updated. Best-effort like _log_rejections: a record that has aged out of the
    capped log is skipped, and a write failure never fails the run."""
    want = {(int(c), str(ts)): o for c, ts, o in outcomes if ts}
    if not want or not os.path.exists(REJECT_PATH):
        return 0
    try:
        with open(REJECT_PATH, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        n = 0
        for i, ln in enumerate(lines):
            try:
                r = json.loads(ln)
                key = (int(r.get("cluster_id")), str(r.get("ts")))
            except (ValueError, TypeError):
                continue
            if r.get("stage") == "triage" and key in want:
                r["smell_outcome"] = want[key]
                lines[i] = json.dumps(r, separators=(",", ":"), ensure_ascii=False)
                n += 1
        if n:
            safeio.atomic_write_text(REJECT_PATH, "\n".join(lines) + "\n")
        return n
    except Exception as e:
        print("  . rejection-log smell settle skipped: %s" % e)
        return 0


def _log_rejections(records):
    """Append this run's screen and triage rejections to REJECT_PATH, one JSON line each, so the
    cases the funnel threw out can be reviewed for false negatives. Kept to the most recent
    REJECT_CAP lines so the committed log stays bounded, the same discipline seen_clusters uses.
    Best-effort: a logging failure must never fail the run. When running under Actions, also list
    them on the run page."""
    if not records:
        return
    # Zero-cost reason lint at the single choke point every stage funnels through, so a stage added
    # later is covered without anyone remembering to. Annotate only; see HEDGE_RE for why a hedge
    # never changes the funnel's decision.
    for r in records:
        h = hedged_reason(r.get("reason"))
        if h:
            r["hedge"] = h
        # Only meaningful where the model's whole input is on the record. A stage that read the full
        # opinion can quote it legitimately, and the opinion is refetchable from the cluster id, so
        # there is nothing here to reconstruct and nothing to falsify.
        if "evidence" in r:
            u = unsupported_quotes(r.get("reason"), r.get("name"), r.get("docket"), r.get("evidence"))
            if u:
                r["unsupported_quote"] = u
                e = [q for q in u if _quote_norm(q) in PROMPT_MARKERS]
                if e:
                    r["echoed_quote"] = e
        # Membership in the stage's closed list. Recorded, never acted on: a drop is not rerouted
        # because a token was misspelled, or a formatting slip would start flipping correct verdicts
        # -- the same fail-open rule the reason lints follow. A missing token on a stage that has a
        # list is itself the finding, so it is flagged rather than skipped.
        if r.get("stage") in STAGE_CATEGORIES and not category_ok((r.get("category") or "").strip(),
                                                                  r.get("stage")):
            r["category_invalid"] = (r.get("category") or "").strip() or "(none)"
    try:
        old = []
        if os.path.exists(REJECT_PATH):
            with open(REJECT_PATH, "r", encoding="utf-8") as f:
                old = [ln for ln in f.read().splitlines() if ln.strip()]
        new = old + [json.dumps(r, separators=(",", ":"), ensure_ascii=False) for r in records]
        # Atomic: this file is staged and committed by the workflow, so a truncating
        # write killed mid-flight would commit a corrupt log. Same discipline as
        # opinions.json and opinions_state.json.
        safeio.atomic_write_text(REJECT_PATH, "\n".join(new[-REJECT_CAP:]) + "\n")
    except Exception as e:
        print("  . rejection-log write skipped: %s" % e)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("\n### Screened out this run (%d)\n\n" % len(records))
                for r in records[:40]:
                    f.write("- [%s] %s (%s): %s\n" % (r.get("stage", ""), r.get("name") or "(unnamed)",
                                                       r.get("court") or "", r.get("reason") or ""))
                if len(records) > 40:
                    f.write("- ... and %d more (see opinions_rejections.jsonl)\n" % (len(records) - 40))
        except Exception as e:
            print("  . rejection summary write skipped: %s" % e)


def assemble_entry(v, cluster_id, name, court, areas, docket, date_filed, url, first_seen):
    """Build the opinions.json card dict from a summarize() result (v) plus the
    candidate's metadata. Shared by the daily pipeline (main) and the backfill
    (scripts/backfill.py) so both produce identically shaped cards.

    Pure: no network and no official_url enrichment -- the official-link source
    differs by pipeline, so the caller sets entry["official_url"] itself. The caller
    has already resolved and gated `areas` and `court` and (for the live feed)
    confirmed v is relevant; this only shapes the stored record. Phase-4 badges and
    the Erie field are stored only when set, matching the lean-JSON pattern the
    renderer keys on. `first_seen` is supplied by the caller (today for the daily
    run; the filing date for a backfilled card, so the digest never treats it as new)."""
    dockets = [str(d).strip() for d in (v.get("dockets") or []) if str(d).strip()] or ([docket] if docket else [""])
    disp = (v.get("disposition") or "").strip().lower()
    synopsis = (v.get("synopsis") or "").strip()
    why = (v.get("why") or "").strip()

    # Additional distinct holdings (rare). Each is validated like the primary
    # and dropped if malformed; stored only when present, so a single-holding
    # card's shape is unchanged.
    additional_holdings = []
    for h in (v.get("additional_holdings") or []):
        if not isinstance(h, dict):
            continue
        h_areas = [a for a in (h.get("areas") or []) if a in VALID_AREAS]
        h_syn = (h.get("synopsis") or "").strip()
        h_why = (h.get("why") or "").strip()
        if h_areas and h_syn and h_why:
            additional_holdings.append({"areas": h_areas, "synopsis": h_syn, "why": h_why})

    entry = {"cluster_id": cluster_id, "name": (v.get("name") or name).strip(), "court": court,
             "division": (v.get("division") or None), "date": date_filed, "dockets": dockets,
             "disposition": disp, "areas": areas, "url": url, "synopsis": synopsis, "why": why,
             "precedential": (v.get("precedential") or "unknown"),
             "first_seen": first_seen}
    # Phase 4 taxonomy. Badges are stored only when true (lean JSON, and render
    # keys on truthiness); the Erie field only for a federal court with a
    # recognized value. editor_note is human-only: the pipeline never writes it.
    if v.get("first_impression") is True:
        entry["first_impression"] = True
    if v.get("tort_reform") is True:
        entry["tort_reform"] = True
    _la = v.get("law_applied")
    _la = _la.strip().lower() if isinstance(_la, str) else ""
    if entry["court"] in ("ca11", "scotus") and _la in ({"federal"} | set(jurisdictions.JURISDICTIONS)):
        entry["law_applied"] = _la
    # A state court outside the active jurisdiction carries its state so the
    # renderer files the card under the right jurisdiction filter instead of the
    # active-jurisdiction fallback (a Supreme Court of Florida card is stamped
    # "fl"). Active-jurisdiction state cards stay unstamped, so their stored shape
    # is unchanged; federal cards derive bindingness from the court at render time.
    _jx = jurisdictions.COURT_JURISDICTION.get(entry["court"])
    if jurisdictions.COURT_SYSTEM.get(entry["court"]) == "state" and _jx and _jx != jurisdictions.JURISDICTION:
        entry["jurisdiction"] = _jx
    if additional_holdings:
        entry["additional_holdings"] = additional_holdings
    return entry


def _pr_card(e, i):
    """Full, phone-readable markdown for one pending card, so a reviewer can read
    and vet it from the PR's main page without opening the diff. Mirrors the site
    card's vocabulary (the synopsis, "Why it matters", the first-impression and
    tort-reform badges, the editor's note), so the PR reads like the card it will
    become. Returns markdown lines; the per-card review and check flags are
    appended by the caller."""
    prec = (e.get("precedential") or "").strip().lower()
    prec_note = {"unpublished": "unpublished, not binding precedent",
                 "physical precedent": "physical precedent only, not binding"}.get(prec, "")
    meta = "%s \u00b7 decided %s \u00b7 %s \u00b7 %s" % (
        render.COURT_LABELS[e["court"]], render._date_label(e["date"]),
        render._no_label(e["dockets"]), e["disposition"] or "(disposition not stated)")
    if prec_note:
        meta += " \u00b7 " + prec_note
    areas = ", ".join(render.AREA_LABELS[c] for c in render.all_areas(e))
    if e.get("first_impression"):
        areas += " \u00b7 first impression"
    if e.get("tort_reform"):
        areas += " \u00b7 tort reform"
    out = ["### %d. %s" % (i, e["name"]), "", meta, "", "areas: %s" % areas,
           "", "> %s" % e["synopsis"], "", "**Why it matters:** %s" % e["why"]]
    for h in (e.get("additional_holdings") or []):
        ha = ", ".join(render.AREA_LABELS[c] for c in (h.get("areas") or []))
        label = ("**Also (%s):** " % ha) if ha else "**Also:** "
        out += ["", "> %s%s" % (label, h.get("synopsis") or ""),
                "", "**Why it matters:** %s" % (h.get("why") or "")]
    la = (e.get("law_applied") or "").strip().lower()
    if la and la != "federal":
        jl = jurisdictions.JURISDICTIONS.get(la, {}).get("label")
        out += ["", "**Law applied:** %s law" % (jl or la)]
    note = (e.get("editor_note") or "").strip()
    if note:
        out += ["", "**Editor's note:** %s" % note]
    links = "CourtListener: %s" % e["url"]
    if e.get("official_url"):
        links += " \u00b7 Official PDF: %s" % e["official_url"]
    out += ["", links]
    return out


def _funnel_pr_body(added, flagged, crosschecks, completeness, treat_flags, audit_notes, sa_events, skipped):
    """Assemble the funnel run's PR / dry-run markdown body from this run's accumulated results: the
    added cards (each with its review + cross-check + completeness lines), treatment flags and audit
    notes on existing cards, skill-authority alerts, golden-set nominations, and the screened/dropped
    tail. Pure -- no state, no I/O -- so it is unit-testable and keeps main()'s orchestration free of
    ~50 lines of formatting. Extracted verbatim from main(); byte-identical output."""
    lines = ["## Georgia Appellate Watch: %d new opinion(s)" % len(added), ""]
    flagged_map = dict(flagged)
    for i, e in enumerate(added, 1):
        lines += _pr_card(e, i)
        checks = []
        fr = flagged_map.get(e["name"])
        if fr:
            checks.append("review: %s" % "; ".join(fr))
        cc = crosschecks.get(e["cluster_id"])
        if cc and cc["verdict"] == "flag":
            checks.append("cross-check FLAG: %s" % (cc["reason"] or "the summary may misstate the holding; verify against the opinion"))
        elif cc and cc["verdict"] == "unavailable":
            checks.append("cross-check could not run (%s); verify this card manually" % cc["reason"])
        elif cc:
            checks.append("cross-check: holding matches the opinion")
        cp = completeness.get(e["cluster_id"])
        if cp and cp["verdict"] == "flag":
            checks.append("completeness FLAG: %s" % (cp["reason"] or "the opinion may decide a material point in a covered area the card omits; verify against the opinion"))
        elif cp and cp["verdict"] == "unavailable":
            checks.append("completeness check could not run (%s); verify this card manually" % cp["reason"])
        elif cp:
            checks.append("completeness: no material holding omitted")
        if checks:
            lines += ["", "**Checks:**"] + ["- %s" % c for c in checks]
        lines.append("")
    if treat_flags or audit_notes:
        lines += ["", "Treatment flags this run (existing cards; confirm on Shepard\u2019s before relying):"]
        for cardnm, newnm, kind in treat_flags:
            lines.append("- **%s** -- possibly %s by the new decision %s. Raised to caution; confirm, "
                         "then set `treatment` to negative or superseded, or back to ok." % (cardnm, kind, newnm))
        for cardnm, newnm, rev in audit_notes:
            if rev:
                lines.append("- audit -- the **%s** card may need an edit in light of %s: %s" % (cardnm, newnm, rev))
    lines += skill_alert.digest_lines(sa_events)
    noms = golden_nominations(added, crosschecks, {n for n, _ in flagged})
    if noms:
        lines += ["", "Golden-set nominations (the set never adopts on its own; to adopt one, paste the "
                      "object into scripts/golden_set.json, merge, and run golden-check in build mode):"]
        for thin, nom in noms:
            lines.append("- **%s** would anchor thin area(s): %s" % (nom["name"], ", ".join(thin)))
            lines.append("```json\n%s\n```" % json.dumps(nom, ensure_ascii=False, indent=2))
    if skipped:
        lines += ["", "Screened or dropped this run (not added):"]
        lines += ["- %s: %s" % (n, why) for n, why in skipped]
    if not added and not treat_flags and not sa_events:
        lines += ["", "No new relevant opinions this run."]
    return "\n".join(lines) + "\n"


def _log_fable(records):
    """Append this run's Fable held-case verdicts to FABLE_LOG_PATH, one JSON line each, so every
    auto-clear (and every held-with-recommendation) is auditable. Kept to the most recent LOG_CAP
    lines, atomic, like the run and rejection logs. Best-effort: never fatal."""
    if not records:
        return
    try:
        old = []
        if os.path.exists(FABLE_LOG_PATH):
            with open(FABLE_LOG_PATH, "r", encoding="utf-8") as f:
                old = [ln for ln in f.read().splitlines() if ln.strip()]
        new = old + [json.dumps(r, separators=(",", ":"), ensure_ascii=False) for r in records]
        safeio.atomic_write_text(FABLE_LOG_PATH, "\n".join(new[-LOG_CAP:]) + "\n")
    except Exception as e:
        print("  . fable-review log write skipped: %s" % e)


def fable_review_pass(added, flagged, crosschecks, completeness, overruling_cids, texts):
    """Run the senior Fable review over this run's held cards (the only network here). Returns
    (cleared_cids, verdicts): cleared_cids is the set the funnel may auto-publish -- only in
    OPINIONS_FABLE_REVIEW=clear, and only high-confidence false positives on adequate opinion text;
    verdicts maps cluster_id -> the verdict dict, for the review PR body. A no-op (empty, empty)
    unless the mode is 'advisory' or 'clear'. Never raises: fable_review is fail-closed per case."""
    if FABLE_MODE not in ("advisory", "clear"):
        return set(), {}
    flagged_map = dict(flagged)
    cleared, verdicts, logs = set(), {}, []
    for e in added:
        reasons = review_store.hold_reasons(e, flagged_map, crosschecks, completeness, overruling_cids)
        if not reasons:
            continue
        cid = int(e["cluster_id"])
        v = fable_review.review_held(e, reasons, texts.get(cid), anthropic_json, model=FABLE_MODEL)
        verdicts[cid] = v
        did_clear = bool(v["clear"]) and FABLE_MODE == "clear"
        if did_clear:
            cleared.add(cid)
        print("  . Fable review %s: %s (%s conf, rec %s) -- %s"
              % ("CLEARED -> auto-publish" if did_clear else "held",
                 e.get("name", "")[:48], v["confidence"], v["recommendation"], "; ".join(reasons)))
        logs.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cluster_id": cid, "name": e.get("name", ""),
                     "reasons": reasons, "mode": FABLE_MODE, "action": "cleared" if did_clear else "held",
                     "is_false_positive": v["is_false_positive"], "confidence": v["confidence"],
                     "recommendation": v["recommendation"], "available": v["available"],
                     "assessment": v["assessment"]})
    _log_fable(logs)
    return cleared, verdicts


def route_and_publish(added, treat_events, clean_entries, flagged, crosschecks, completeness,
                      overruling_cids, pending_review, state, seen, evaluated, have, now_iso,
                      treat_flags, fable_cleared=None, fable_verdicts=None, state_changed=False):
    """Route this run's carded output into the two lanes and write each. Returns a counts dict
    {auto, held, treatments, wrote_auto, noop}.

      AUTO   -- a new card that is additive, unflagged, and touches no existing card. Written to
                opinions.json (from clean_entries, the pre-treatment snapshot) and rendered, for
                a straight-to-main publish.
      REVIEW -- a new card that a guard flagged or that overrules/modifies an existing card, and
                every adverse-treatment change. Staged under review/ and added to the pending
                ledger; held clusters are kept OUT of seen so a veto lets a later run redraft them.

    A held card whose cluster is in `fable_cleared` (the senior Fable review judged its flag a
    false positive, in OPINIONS_FABLE_REVIEW=clear) is routed to AUTO instead, carrying its hold
    reasons so the auto commit records that it was Fable-cleared. `fable_verdicts` maps cluster_id
    -> the verdict dict for the review PR body. The Fable network pass already ran in main(), so
    this stays pure of network and unit-tested (test_review.py). `state_changed` says the caller
    changed `state` in a way a no-op run must still persist (the GA high-water mark)."""
    flagged_map = dict(flagged)
    fable_cleared = fable_cleared or set()
    fable_verdicts = fable_verdicts or {}
    auto_cards, held_items, cleared_items = [], [], []
    for e in added:
        reasons = review_store.hold_reasons(e, flagged_map, crosschecks, completeness, overruling_cids)
        if reasons and int(e["cluster_id"]) in fable_cleared:
            auto_cards.append((e, reasons)); cleared_items.append((e, reasons))   # Fable-cleared -> auto
        elif reasons:
            held_items.append((e, reasons))
        else:
            auto_cards.append((e, []))
    held_card_cids = {int(e["cluster_id"]) for e, _ in held_items}
    treat_citer_cids = {int(ev["citer"]["cluster_id"]) for ev in treat_events}
    held_cids = held_card_cids | treat_citer_cids

    if not added and not treat_events:
        seen_all = seen | evaluated | have
        # Write when seen moved, the carried batches did (collected, expired, cleared, newly
        # deferred), or the GA intake state did (high-water mark, tries, abandoned, stall count).
        if seen_all != seen or state_changed or pending_batches_changed(state):
            state["seen_clusters"] = sorted(seen_all)[-SEEN_CAP:]
            state["updated"] = now_iso
            safeio.atomic_write_json(STATE_PATH, stamp_pending_batches(state))
        return {"auto": 0, "held": 0, "treatments": 0, "wrote_auto": False, "noop": True}

    # AUTO lane: write + render only when there is additive content. Held treatment changes are
    # absent from clean_entries, so an auto write can never publish a held change.
    if auto_cards:
        auto_entries = clean_entries + [e for e, _ in auto_cards]
        safeio.atomic_write_json(JSON_PATH, auto_entries)
        # Clamp the watermark to today: a card carrying a typo'd future dateFiled (bad
        # CourtListener metadata, or a hand-edit) must never push last_filed into the
        # future, which would make every later run compute a future `since` and silently
        # filter out all real opinions until wall-clock time caught up.
        _lf = max(e["date"] for e in auto_entries if e.get("date"))
        state["last_filed"] = min(_lf, _today_eastern())
        render.render(auto_entries)
        ab = ["## Georgia Appellate Watch: %d new opinion(s) (auto-published)" % len(auto_cards), ""]
        if cleared_items:
            ab += ["_%d of these were held for review, then cleared by the Fable senior review as a "
                   "false positive:_" % len(cleared_items), ""]
        for i, (e, r) in enumerate(auto_cards, 1):
            ab += _pr_card(e, i)
            if r:   # a Fable-cleared card: record the flag it cleared and Fable's read
                v = fable_verdicts.get(int(e["cluster_id"]), {})
                ab += ["", "_Fable-cleared from review (was held: %s). Fable: %s_"
                       % ("; ".join(r), v.get("assessment", ""))]
            ab += [""]
        safeio.atomic_write_text(AUTO_PR_PATH, "\n".join(ab) + "\n")

    # REVIEW lane: stage each held card and each treatment change; extend the pending ledger and
    # write the review PR body, which tells the reviewer how to veto a single case.
    for e, reasons in held_items:
        review_store.stage_card(e, reasons)
    for ev in treat_events:
        review_store.stage_treatment(ev["card_cid"], ev["citer"],
                                     "adverse treatment of an already-published card")
    if held_items or treat_events:
        review_store.save_pending(pending_review | held_cids, stamp=now_iso)
        rb = ["## Georgia Appellate Watch: %d case(s) held for review" % (len(held_items) + len(treat_events)),
              "",
              "Accept a case by leaving it in this PR and merging. Drop one by commenting "
              "`/veto <cluster_id>` (redraft it later) or `/decline <cluster_id>` (a permanent no). "
              "Merging applies only the cases still present.", ""]
        for i, (e, reasons) in enumerate(held_items, 1):
            rb += _pr_card(e, i)
            rb += ["", "**Held because:** " + "; ".join(reasons)]
            v = fable_verdicts.get(int(e["cluster_id"]))
            if v:
                rb += ["**Fable review:** %s _(recommendation: %s; confidence: %s%s)_"
                       % (v.get("assessment", ""), v.get("recommendation", "?"), v.get("confidence", "?"),
                          "" if v.get("available") else "; unavailable")]
            rb += ["**Drop this case:** `/veto %d` or `/decline %d`"
                   % (int(e["cluster_id"]), int(e["cluster_id"])), ""]
        for cardnm, newnm, kind in treat_flags:
            rb.append("- treatment: **%s** may be %s by the new decision %s." % (cardnm, kind, newnm))
        if treat_events:
            rb += ["", "To veto a treatment change, `/veto <citing cluster id>`.", ""]
        safeio.atomic_write_text(REVIEW_PR_PATH, "\n".join(rb) + "\n")

    # Seen-state: advance for everything evaluated EXCEPT held CARDS. A held card stays out of seen so
    # a veto lets a later run rediscover and redraft it; the pending ledger suppresses it meanwhile. A
    # treatment citer, by contrast, IS marked seen: "redraft" is meaningless for a treatment finding,
    # and leaving it un-seen made a vetoed treatment loop forever (re-discovered, re-escalated, re-held
    # every run). Marking it seen ends that loop; the reverse sweep (treatment.py, its own state)
    # remains the thorough backstop that re-checks the citation graph if the finding was in fact real.
    seen_all = (seen | evaluated | have | {int(e["cluster_id"]) for e, _ in auto_cards}) - held_card_cids
    state["seen_clusters"] = sorted(seen_all)[-SEEN_CAP:]
    state["updated"] = now_iso
    safeio.atomic_write_json(STATE_PATH, stamp_pending_batches(state))
    return {"auto": len(auto_cards), "held": len(held_items), "treatments": len(treat_events),
            "wrote_auto": bool(auto_cards), "noop": False}


def revive_smell_escalation(cid, meta, dedup_index, deadline=None):
    """_draft_pending's `revive` for main(): a carried smell-escalation draft whose cluster was marked
    seen at its triage drop, so it is never pending again. Rebuilds the candidate from the carry's
    record (see CARRY_SMELL_FIELDS) and refetches its text, so the caller finishes it exactly as an
    in-run escalation draft is finished (finish_card: the guards, then the publish/hold routing).

    Returns the pending-shaped item (with "rej_ts", the drop record to settle), False to drop the
    draft (the same in-run twin recheck an in-run escalation passes), or None to keep the carry for a
    later run (no usable text this run). Appends the case to dedup_index when it returns an item."""
    csig = _dup_sig(COURT_MAP.get(meta["court_id"]) or meta["court_id"], meta["date_filed"],
                    meta["docket"], meta["name"])
    dup = next((nm for sig, nm in dedup_index if _same_case(csig, sig)), None)
    if dup:
        print("  ~ smell: carried escalation draft for %s dropped (twin of %s)" % (meta["name"][:40], dup[:40]))
        return False
    r = {"cluster_id": cid, "court_id": meta["court_id"], "caseName": meta["name"],
         "docketNumber": meta["docket"], "dateFiled": meta["date_filed"],
         "absolute_url": meta["absolute_url"], "pdf_url": meta["pdf_url"]}
    text = refetch_opinion_text(r, deadline=deadline)
    if not text:
        print("  . smell: no opinion text for carried escalation %s %s this run; its draft is kept"
              % (cid, meta["name"][:40]))
        return None
    dedup_index.append((csig, meta["name"]))
    return {"r": r, "cid": cid, "name": meta["name"], "court_id": meta["court_id"],
            "docket": meta["docket"], "date_filed": meta["date_filed"], "url": meta["url"],
            "text": text, "note": meta["note"], "cl_status": meta["cl_status"], "rej_ts": meta["rej_ts"]}


def _draft_pending(pending, deadline, finish_fn, carded=frozenset(), closed=frozenset(), revive=None):
    """Draft the tier-3 summaries for the collected `pending` candidates through the 50%-priced Batch
    API (OPINIONS_BATCH), then call finish_fn(v, p) for each that succeeds. Returns the set of cluster
    ids that were drafted, to fold into the run's `evaluated` set.

    Summarize is the one funnel phase whose batch CARRIES across runs (it has no synchronous
    fallback), so this first settles any carried summarize batch, strictly by custom_id:

      1. Each carry is checked once without waiting. An ended carry is collected and each draft is
         applied only to its OWN cluster. A carry still running stays carried, and the clusters it
         covers wait for it. A carry the API says is gone (404/410) is dropped and its clusters are
         drafted fresh; one that could not be reached (a transport failure) stays carried and its
         clusters wait for it, so the batch is never paid for twice.
      2. Every pending candidate without a usable carried draft and not waiting on a carry gets a
         FRESH request in this run. On the deadline that batch is carried (its id, the exact cluster
         ids it covers, and the smell-escalation records among them go to pending_batches), never
         cancelled.
      3. A carry that was still running is polled again with what is left of the deadline.

    A carried draft whose cluster is not pending this run is a finished, paid read, so it is not
    thrown away lightly:

      * a smell escalation (recorded in the carry's "smell" map) is handed to revive(cid, meta),
        unless the cluster is in `carded`. Its cluster was marked seen at the triage drop, so it can
        never be pending again. revive returns a pending-shaped item to finish now, None to keep the
        draft for a later run (its text could not be fetched), or False to drop it;
      * any other draft is dropped if its cluster is in `carded` (carded or staged for review) or
        `closed` (seen or evaluated: permanently rejected) and otherwise KEPT: the carry stays in
        pending_batches narrowed to those clusters, and a later run that has them pending applies
        them. That is a cluster this run never reached (the CourtListener budget, the breaker, a
        feed cut). It expires with the carry like any other.

    Every candidate that ends the call undrafted is logged ("! undrafted: <cid> <name> (reason)")
    and is not marked evaluated, so it stays un-seen and is retried. A per-result error or an
    unparseable body is one of those reasons. finish_fn owns its own exceptions, except ConfigError,
    which propagates so the run can abort.

    A candidate is counted drafted (evaluated) the moment its summary is produced, before finish_fn --
    exactly where the synchronous path calls evaluated.add(cid), so a card that summarizes but fails
    to finish is not re-summarized next run."""
    by_cid = {int(p["cid"]): p for p in pending}
    drafts = {}       # cid -> parsed summarize verdict
    revived = {}      # cid -> pending-shaped item revive() built for a carried smell escalation
    why = {}          # cid -> why it has no draft (yet)
    waiting = {}      # carried batch id -> record, for carries still running (or unreachable)
    unreachable = set()   # carried batch ids a transport failure kept from being read this run

    def _take(results, source, rec=None):
        """Apply one batch's lines by custom_id. Returns (drafts supplied, cluster ids kept for a
        later run). Only a carried batch (`rec`) can keep a draft."""
        n, kept = 0, []
        smell = (rec or {}).get("smell") or {}
        # A carry kept for some of its clusters is narrowed to them; the batch still returns every
        # line, and the others were settled by the run that narrowed it.
        live = set(rec["cids"]) if rec and rec.get("cids") is not None else None
        for key, res in results.items():
            cid = batch_key_cid(key, "summarize")
            if cid is None:
                print("  . %s: ignoring a result line under an unexpected custom_id %r" % (source, key))
                continue
            if live is not None and cid not in live:
                continue
            p = by_cid.get(cid)
            if p is None:
                if cid in revived or cid in drafts:
                    continue
                meta = smell.get(str(cid))
                if rec is None:
                    print("  . %s: draft for cluster %s dropped; it was not requested this run" % (source, cid))
                elif not res.get("ok"):
                    print("  . %s: no draft for cluster %s to keep (result %s)"
                          % (source, cid, res.get("type") or "errored"))
                elif cid in carded:
                    print("  . %s: draft for cluster %s dropped; that case is already carded or staged"
                          % (source, cid))
                elif meta is not None and revive is not None:
                    try:
                        v = parse_json(res["text"])
                    except Exception as pe:
                        print("  . %s: smell-escalation draft for cluster %s unparseable (%s); dropped"
                              % (source, cid, str(pe)[:80]))
                        continue
                    item = revive(cid, meta)
                    if item:
                        drafts[cid] = v
                        revived[cid] = item
                        n += 1
                    elif item is None:
                        kept.append(cid)
                elif meta is None and cid in closed:
                    print("  . %s: draft for cluster %s dropped; it is not eligible for drafting (seen)"
                          % (source, cid))
                else:
                    kept.append(cid)
                continue
            if cid in drafts:
                continue
            if not res.get("ok"):
                why[cid] = "%s: result %s" % (source, res.get("type") or "errored")
                continue
            try:
                drafts[cid] = parse_json(res["text"])
                why.pop(cid, None)
                n += 1
            except Exception as pe:
                why[cid] = "%s: unparseable draft (%s)" % (source, str(pe)[:80])
        return n, kept

    def _collect_carry(bid, rec, wait_deadline):
        try:
            got = batch.fetch(bid, deadline=wait_deadline, label=SUMMARIZE_LABEL)
        except batch.BatchTimeout:
            waiting[bid] = rec
            for c in rec.get("cids") or []:
                if c in by_cid and c not in drafts:
                    why[c] = "carried batch %s still running; kept for the next run" % bid
            return
        except batch.BatchError as e:
            if not batch.gone(e):
                # A transport failure says nothing about the batch: it is still running (and billed),
                # so keep the carry and its clusters' claim on it, and try again next run.
                print("  ! summarize carry %s unreachable (%s); kept for the next run" % (bid, e))
                waiting[bid] = rec
                unreachable.add(bid)
                for c in rec.get("cids") or []:
                    if c in by_cid and c not in drafts:
                        why[c] = "carried batch %s unreachable; kept for the next run" % bid
                return
            print("  ! summarize carry %s is gone (%s); dropped, its clusters are drafted fresh" % (bid, e))
            waiting.pop(bid, None)
            _PENDING_BATCHES.pop(bid, None)
            for c in rec.get("cids") or []:
                if c in by_cid and c not in drafts:
                    why[c] = "carried batch %s gone" % bid
            return
        waiting.pop(bid, None)
        # The batch has ended: a covered cluster with no line in it is not "still running" any more.
        for c in rec.get("cids") or []:
            if c in by_cid and c not in drafts:
                why[c] = "carried batch %s finished without a result line for it" % bid
        n, kept = _take(got, "carried batch %s" % bid, rec)
        if kept:
            keep = dict(rec, cids=sorted(kept), n=len(kept))
            smell = {k: v for k, v in (rec.get("smell") or {}).items() if int(k) in kept}
            if smell:
                keep["smell"] = smell
            else:
                keep.pop("smell", None)
            _PENDING_BATCHES[bid] = keep
            print("  . %s: carried batch %s kept for a later run, for the finished draft(s) of cluster(s) "
                  "not pending this run: %s" % (SUMMARIZE_LABEL, bid, ", ".join(str(c) for c in sorted(kept))))
        else:
            _PENDING_BATCHES.pop(bid, None)
        print("  . %s: collected carried batch %s (%d line(s), %d applied this run)"
              % (SUMMARIZE_LABEL, bid, len(got), n), flush=True)

    # 1. Carried batches: one status read each, no waiting yet.
    for bid in [b for b, r in _RESUME_BATCHES.items() if r.get("label") == SUMMARIZE_LABEL]:
        _collect_carry(bid, _RESUME_BATCHES.pop(bid), time.time())

    # 2. Fresh requests for everything not drafted and not waiting on a carry.
    covered = {c for rec in waiting.values() for c in (rec.get("cids") or [])}
    fresh = [p for p in pending if int(p["cid"]) not in drafts and int(p["cid"]) not in covered]
    if fresh:
        reqs = [batch.from_body(batch_key("summarize", p["cid"]),
                                summarize_request(p["court_id"], p["name"], p["docket"],
                                                  p["date_filed"], p["text"], p["note"],
                                                  cl_status=p["cl_status"]))
                for p in fresh]
        fresh_cids = sorted(int(p["cid"]) for p in fresh)
        # Smell escalations among them: their clusters are already seen, so if this batch is carried
        # the later run that collects it needs these records to finish them (see revive above).
        fresh_smell = {str(int(p["cid"])): _carry_smell_meta(p) for p in fresh if p.get("rej")}
        submitted = []

        def _record(bid):
            submitted.append(bid)
            _PENDING_BATCHES[bid] = {"label": SUMMARIZE_LABEL, "id": bid, "at": time.time(),
                                     "n": len(reqs), "cids": fresh_cids}
            if fresh_smell:
                _PENDING_BATCHES[bid]["smell"] = fresh_smell
        try:
            got = batch.run(reqs, deadline=deadline, label=SUMMARIZE_LABEL, on_submit=_record,
                            cancel_unfinished=False)
        except (batch.BatchTimeout, batch.BatchError) as e:
            bid = getattr(e, "batch_id", None) or (submitted[-1] if submitted else None)
            carried = bool(bid and bid in _PENDING_BATCHES)
            print("  ! tier-3 summarize batch deferred (%s); %d draft(s) %s"
                  % (e, len(fresh), "carried to the next run as %s" % bid if carried
                     else "roll to the next run"))
            for c in fresh_cids:
                why[c] = ("summarize batch %s carried to the next run" % bid) if carried \
                    else ("summarize batch failed: %s" % str(e)[:80])
        else:
            for bid in submitted:
                _PENDING_BATCHES.pop(bid, None)
            for c in fresh_cids:
                why[c] = "summarize batch returned no result line for it"
            _take(got, "summarize batch")

    # 3. A carry that was still running gets whatever is left of the deadline. One that was
    #    unreachable is not retried in this run: _send already spent its retries on it.
    for bid, rec in list(waiting.items()):
        if bid not in unreachable:
            _collect_carry(bid, rec, deadline)

    drafted = set()
    for p in pending:
        cid = int(p["cid"])
        v = drafts.get(cid)
        if v is None:
            print("  ! undrafted: %s %s (%s)" % (cid, p["name"][:60], why.get(cid, "no result line returned")))
            continue
        drafted.add(p["cid"])
        finish_fn(v, p)
    for cid, item in revived.items():
        print("  ~ smell: finishing the carried escalation draft for %s %s" % (cid, item["name"][:50]))
        drafted.add(item["cid"])
        finish_fn(drafts[cid], item)
    return drafted


def _step_output(key, value):
    """Append key=value to $GITHUB_OUTPUT for a later workflow step to read. A no-op anywhere
    but Actions. Best-effort, like safeio.step_summary: a failed write must not fail the run,
    and opinions.yml fails open on a missing value (it stamps scanned_at as it always has)."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s=%s\n" % (key, value))
    except OSError as e:
        print("  . step-output write skipped: %s" % e)


# Console log prefixes, so a raw job log reads at a glance: "+" an opinion added
# or a routing override, "~" an adverse-treatment flag on an existing card or a duplicate skip,
# "!" a warning or error, "." a minor or best-effort step that was skipped. The
# same run also writes a rendered summary to the Actions run page (safeio.step_summary).
def main():
    if not KEY:
        print("ERROR: ANTHROPIC_API_KEY is not set."); sys.exit(1)
    if not CL_TOKEN:
        print("  ! warning: COURTLISTENER_TOKEN not set; the feeds still work, but CourtListener refuses "
              "anonymous REST calls (HTTP 401), so the first one stops the run.")

    # PR_PATH holds the combined run body (DRY_RUN log / human-readable record); the two
    # lanes write their own bodies (AUTO_PR_PATH, REVIEW_PR_PATH). Guarantee the file exists
    # on every exit path, including the no-candidates early return, so nothing fails on it.
    # It is gitignored and not in the PR add-paths, so a no-op run writes it and opens no PR.
    os.makedirs(os.path.dirname(PR_PATH), exist_ok=True)
    open(PR_PATH, "w", encoding="utf-8").write("No update this run.\n")

    # Anthropic status preflight. Log the current status every run; on a confirmed
    # API outage, skip cleanly without fetching, screening, or marking anything, so
    # the next scheduled run retries in a few hours instead of the day's work being
    # lost. Fail-open: an unknown/unreachable status never blocks the run.
    #
    # Both early returns below still exit 0, but they report scanned=false so the scan-status
    # step does not stamp a fresh scanned_at: a run that read no feed is not evidence the funnel
    # is alive, and stamping it would keep the MCP's trust_silence true and the heartbeat's stall
    # check quiet through an outage of any length.
    slevel, sdesc = anthropic_status()
    print("Anthropic status: %s%s" % (sdesc, "" if slevel in ("operational", "unknown") else " [%s]" % slevel))
    if slevel == "outage" and STATUS_MODE == "on":
        print("  ! Anthropic API is in a reported outage; skipping this run. "
              "Nothing was fetched or marked seen, so the next scheduled run will retry.")
        _step_output("scanned", "false")
        return

    entries = json.load(open(JSON_PATH, encoding="utf-8")) if os.path.exists(JSON_PATH) else []
    have = {int(e["cluster_id"]) for e in entries if e.get("cluster_id")}
    by_id = {int(e["cluster_id"]): e for e in entries if e.get("cluster_id")}
    # Pre-treatment snapshot for the AUTO lane. The forward-escalation path below mutates
    # existing cards in place (treatment_core.flag_caution). Those changes modify an
    # already-published card, so they belong to the REVIEW lane; the auto lane writes from
    # this pristine copy so a held treatment change is never baked into an auto-published page.
    clean_entries = copy.deepcopy(entries)
    # Feed index for the triage adverse-treatment check: id and name of each live
    # card (superseded ones excluded). Small next to an opinion; grows slowly.
    feed_index = "\n".join("%d: %s" % (int(e["cluster_id"]), e.get("name", ""))
                           for e in entries
                           if e.get("cluster_id") and (e.get("treatment") or "ok") != "superseded")

    # Alert-out: extend the triage watch-list to the bedrock authorities the qpwb skills
    # rely on. Most are older controlling cases not in the feed, so they ride beside the feed
    # cards with an "sa:" id the treats loop routes separately. Fail-open: a missing or empty
    # manifest leaves the feed-card path untouched.
    sa_manifest = skill_alert.load_manifest(SA_MANIFEST_PATH)
    sa_items = skill_alert.watch_items(sa_manifest)
    sa_state = skill_alert.load_state(SA_STATE_PATH)
    sa_events = []
    if sa_items:
        _sa_lines = skill_alert.feed_index_lines(sa_items)
        feed_index = (feed_index + "\n" + _sa_lines) if feed_index else _sa_lines

    state = {}
    if os.path.exists(STATE_PATH):
        state = json.load(open(STATE_PATH, encoding="utf-8"))
    seen = set(int(x) for x in state.get("seen_clusters", []))
    # Summarize batches an earlier run paid for but never collected. Loaded before any phase runs:
    # each stays outstanding (written back to state) until the summarize phase collects it, so a
    # run that never reaches that phase keeps it. An expired carry's clusters are made eligible
    # again (un-seen), so the draft it held is redone rather than lost.
    expired_carry_cids = adopt_pending_batches(state)
    if expired_carry_cids & seen:
        seen -= expired_carry_cids
    if _RESUME_BATCHES:
        print("  . carrying over %d uncollected summarize batch(es): %s"
              % (len(_RESUME_BATCHES), "; ".join(
                  "%s (%s)" % (bid, ", ".join(str(c) for c in (rec.get("cids") or [])) or "clusters not recorded")
                  for bid, rec in sorted(_RESUME_BATCHES.items()))), flush=True)
    # Cases already staged in an open review PR: skip them so the funnel does not re-summarize
    # (and re-stage) a case every four hours while it is awaiting a human decision. A veto
    # clears the case from this ledger, so it is rediscovered and redrafted on a later run.
    pending_review = review_store.load_pending()
    last = state.get("last_filed")
    today = _today_eastern()
    if last:
        since = (datetime.date.fromisoformat(last) - datetime.timedelta(days=2)).isoformat()
    else:
        since = (datetime.date.fromisoformat(today) - datetime.timedelta(days=LOOKBACK)).isoformat()
    # Never search from later than today: recovers gracefully if last_filed was ever
    # poisoned by a future-dated filing, so `since` can't filter out every real opinion.
    since = min(since, today)

    run_start = time.time()
    search_deadline = run_start + SEARCH_BUDGET
    results = []
    for court in COURTS:
        if time.time() > search_deadline:
            print("  ! feed budget reached (%ds); skipping remaining courts" % SEARCH_BUDGET)
            break
        try:
            results += feed_court(court, search_deadline)
        except Exception as e:
            print("  ! courtlistener feed failed for %s: %s" % (court, e))
    if not results:
        print("no candidates returned from the courtlistener feeds "
              "(feed unreachable or empty); nothing written this run.")
        safeio.step_summary("## Georgia Appellate Watch \u00b7 funnel\n\n"
                            "**No candidates returned from the feeds this run.**")
        _step_output("scanned", "false")
        return
    _step_output("scanned", "true")
    # Cases a human vetoed were left un-seen and logged for redraft, on the promise that a later
    # run rediscovers and redrafts them. But a newer auto card advances last_filed past an older
    # vetoed case, so the `since` floor would silently drop it every run and the redraft never
    # happens. Exempt the still-unresolved redraft ids from the since floor so they are re-carded
    # while the feed still carries them. Self-clearing: once one is re-carded it enters have/seen
    # (or is re-held into pending_review), so it falls out of this set on the next run.
    redraft_pending = review_store.load_redraft_ids() - seen - have - pending_review
    # Supreme Court of Georgia: list every cluster above the high-water mark by cluster id (free
    # search feed), since CourtListener's stuck date_filed hides them from the dated court feed and
    # the since floor. See the GA intake helpers above _drop_counts.
    known = have | seen | pending_review
    ga_mark, ga_found, ga_cov, ga_complete, ga_admitted, ga_remain = None, {}, None, False, [], []
    ga_stats = {"dated": 0, "guessed": 0, "dups": 0, "unresolved": 0}
    ga_retry, ga_not_ga = [], set()     # abandoned GA clusters re-admitted this run; redraft ids known not GA
    ga_retry_tried = set()              # ...of those, the ones actually attempted (answered by a lookup, or carried)
    ga_absent_once = {}                 # redraft id -> date the GA feed first answered it with nothing
    ga_stall = {}                       # {"mark", "runs", "blocker"}: consecutive runs the mark held with backlog left
    ga_state_keys = ("ga_high_water", "ga_backlog_tries", "ga_abandoned", "ga_redraft_not_ga",
                     "ga_redraft_absent_once", "ga_mark_stall")
    ga_state_before = json.dumps({k: state.get(k) for k in ga_state_keys}, sort_keys=True)
    if GA_CL in COURTS:
        try:
            ga_mark = int(state["ga_high_water"]) if state.get("ga_high_water") else None
        except (TypeError, ValueError):
            ga_mark = None
        if ga_mark is None:
            ga_mark = _ga_seed_mark(entries, REJECT_PATH)
            print("  . ga high-water mark initialized at cluster %d" % ga_mark)
        ga_deadline = time.time() + int(_sc("GA_ENUM_BUDGET_SEC", 90))
        ceiling = max([cluster_id_of(r) or 0 for r in results] + [ga_mark])
        ga_found, ga_cov, ga_complete, ga_q = ga_enumerate(ga_mark, ceiling, deadline=ga_deadline)
        feed_ga = {cluster_id_of(r): r for r in results if r.get("court_id") == GA_CL and cluster_id_of(r)}
        for c, it in list(ga_found.items()):
            if c in feed_ga:
                ga_found[c] = feed_ga[c]    # the court-feed copy carries the PDF enclosure
            else:
                results.append(it)
        # The court feed is a second witness: a never-seen GA cluster it carries above the mark joins the
        # backlog even if the enumeration missed it (a feed hiccup, the query cap), so discovery never
        # rests on the enumeration alone. Loud when the walk claimed to have covered it.
        for c in sorted(feed_ga):
            if c > ga_mark and c not in ga_found and c not in known:
                ga_found[c] = feed_ga[c]
                if ga_complete or c <= (ga_cov or 0):
                    print("  ! ga discovery: /feed/court/ga/ carries never-seen cluster %d above the mark, but the "
                          "cluster-id enumeration did not list it; adding it from the court feed" % c)
                else:
                    print("  . ga discovery: cluster %d (beyond the walk's reach this run) added from the court feed"
                          % c)
        ga_admitted, ga_remain = _ga_backlog(ga_found, ga_mark, since, known,
                                             int(_sc("GA_BACKLOG_PER_RUN", 8)))
        print("  . ga discovery: %d cluster(s) above mark %d, %d never seen (%d feed quer%s%s)"
              % (len(ga_found), ga_mark, sum(1 for c in ga_found if c not in known), ga_q,
                 "y" if ga_q == 1 else "ies", "" if ga_complete else "; incomplete, listed to %s" % ga_cov),
              flush=True)
        print("  . ga backlog: %d admitted, %d remain" % (len(ga_admitted), len(ga_remain)), flush=True)
        # Below the mark the walk no longer looks, so two kinds of GA cluster are fetched by id: an
        # abandoned backlog cluster due a retry (see _ga_next_mark), and a vetoed card awaiting its
        # redraft, which the 20-entry court feed may never carry again. Free single-id feed queries.
        in_results = {cluster_id_of(r) for r in results}
        ga_retry = _ga_abandoned_due(state.get("ga_abandoned") or [], known, today,
                                     _sc("GA_ABANDONED_RETRY_DAYS", 7), _sc("GA_ABANDONED_RETRY_PER_RUN", 2))
        try:
            ga_not_ga = {int(c) for c in (state.get("ga_redraft_not_ga") or [])}
        except (TypeError, ValueError):
            ga_not_ga = set()
        try:
            ga_absent_once = {int(c): str(d) for c, d in (state.get("ga_redraft_absent_once") or {}).items()
                              if int(c) in redraft_pending}
        except (TypeError, ValueError, AttributeError):
            ga_absent_once = {}
        redraft_look = sorted(redraft_pending - in_results - ga_not_ga - set(ga_found) - set(ga_retry),
                              reverse=True)[:int(_sc("GA_REDRAFT_MAX_QUERIES", 10))]
        ga_retry_tried = set(ga_retry) & in_results     # carried by a feed: admitted without a lookup
        look = [c for c in ga_retry if c not in in_results] + redraft_look
        if look:
            got, absent, lq = ga_lookup_ids(look, deadline=ga_deadline)
            results.extend(got.values())
            # An abandoned retry the feed answered (either way) was attempted: its last_try is stamped
            # below, so one that never resolves cannot hold a GA_ABANDONED_RETRY_PER_RUN slot forever.
            ga_retry_tried |= (set(got) | absent) & set(ga_retry)
            # A redraft id is declared "not GA" only after the GA feed answered it with nothing on two
            # separate runs: a single empty answer (a feed hiccup, an index lag) must not strand a veto.
            for c in sorted(set(got) & set(redraft_look)):
                ga_absent_once.pop(c, None)
            for c in sorted(absent & set(redraft_look)):
                first = ga_absent_once.get(c)
                if first and first != today:
                    ga_not_ga.add(c)
                    ga_absent_once.pop(c, None)
                    print("  ! ga redraft: cluster %d is not on the Supreme Court of Georgia search feed (empty "
                          "answers on %s and %s); remembered in ga_redraft_not_ga, no longer looked up" % (c, first, today))
                elif not first:
                    ga_absent_once[c] = today
                    print("  . ga redraft: cluster %d: the GA search feed returned nothing (first time, %s); "
                          "asking again on a later run before treating it as not GA" % (c, today))
            print("  . ga lookups: %d abandoned retr%s, %d redraft id(s) checked: %d GA cluster(s) re-entered "
                  "(%d feed quer%s)" % (len(ga_retry), "y" if len(ga_retry) == 1 else "ies", len(redraft_look),
                                        len(got), lq, "y" if lq == 1 else "ies"), flush=True)
    cand, floor_dropped = _select_candidates(results, since, today, have, seen, pending_review, redraft_pending,
                                             exempt=set(ga_admitted) | set(ga_retry), held_back=set(ga_remain))
    # Date every GA candidate from the court's release page (or its PDF's "Decided:" line) BEFORE the
    # sort and the OPINIONS_MAX cut, and set aside re-scrapes of a docket already seen or carded.
    ga_ctx, ga_dups = None, []
    if GA_CL in COURTS and any(r.get("court_id") == GA_CL for r in cand):
        _GA_INDEX_WARNED.clear()       # one warning per run (a test process runs main() repeatedly)
        years = {(r.get("dateFiled") or "")[:4] for r in cand if r.get("court_id") == GA_CL} | {today[:4]}
        ga_ctx = {"idx": _ga_release_index(years), "known": known, "today": today, "stats": ga_stats,
                  "deadline": time.time() + int(_sc("GA_ENUM_BUDGET_SEC", 90))}
        kept = []
        for r in cand:
            if r.get("court_id") == GA_CL:
                st = _ga_resolve(r, ga_ctx)
                if st == "dup":
                    ga_dups.append(r)
                    continue
            kept.append(r)
        cand = kept
    cand.sort(key=lambda r: (r.get("dateFiled") or "", cluster_id_of(r)), reverse=True)
    cand = cand[:MAX_RUN]
    print("since %s | candidates: %d | tiers: screen=%s pretriage=%s triage=%s summarize=%s%s"
          % (since, len(cand), SCREEN_MODEL or "off", PRETRIAGE_MODEL or "off", TRIAGE_MODEL or "off", MODEL,
             rss_note()), flush=True)
    if floor_dropped:
        print("  ! since floor dropped %d never-seen item(s): %s"
              % (sum(floor_dropped.values()), ", ".join("%s=%d" % kv for kv in floor_dropped.items())),
              flush=True)

    added, flagged, skipped = [], [], []
    rejections = []                            # screen/triage drops this run, logged to REJECT_PATH for recall review
    run_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    crosschecks = {}   # cluster_id -> {"verdict", "reason"} from the fidelity guard; surfaced in the PR, not written to opinions.json
    completeness = {}  # cluster_id -> {"verdict", "reason"} from the completeness guard; surfaced in the PR, not written to opinions.json
    texts = {}         # cluster_id -> opinion text, kept so the Fable held-case review can verify a flag without re-fetching
    guard_pending = []  # {cid, name, text, entry} per drafted card, guarded as ONE post-draft batch (OPINIONS_GUARD_BATCH)
    treat_flags, audit_notes = [], []          # adverse treatment of existing cards (forward escalation)
    treat_events = []      # every new-citer treatment change, staged to the REVIEW lane (existing-card change)
    overruling_cids = set()  # candidates whose opinion caused a treatment change; held with that change if they card
    evaluated, n_screen, n_triage, n_opus, n_audit = set(), 0, 0, 0, 0
    n_pretriage = 0
    cl_deferred = 0                                # candidates deferred this run on the CourtListener budget
    consec = 0
    cfg_error = False                              # set on a ConfigError (auth/model/credit); forces a non-zero exit
    ga_failed = {}   # GA cluster -> why: actually evaluated this run and failed (spends a backlog try)

    def ga_fail(cid, court_id, why, exc=None):
        """Charge a GA cluster's failed evaluation (no text after a real fetch, or a model answer that
        cannot be used). A cluster the run never reached is not charged (see _ga_next_mark), and
        neither is one stopped by infrastructure: the time budget, the CourtListener REST budget, a
        transport error, or the Anthropic API overloaded / rate-limited / 5xx (_ga_infra_error)."""
        if court_id != GA_CL or not cid:
            return
        if exc is not None and _ga_infra_error(exc):
            print("  . ga backlog: cluster %s not charged a try (infrastructure, not the opinion: %s: %s)"
                  % (cid, type(exc).__name__, str(exc)[:120]))
            return
        if time.time() > run_start + BUDGET_SEC:
            print("  . ga backlog: cluster %s not charged a try (the run's time budget expired mid-candidate)" % cid)
            return
        ga_failed[cid] = why

    def ga_dup_skip(r):
        """A GA re-scrape: a second CourtListener cluster for a docket a seen or carded cluster already
        carries (Rease 10975744 of 10875591). Skip it, mark it seen, and say so."""
        cid, name = cluster_id_of(r), r.get("caseName") or ""
        skipped.append((name, "duplicate of cluster %s (same Supreme Court of Georgia docket %s; cluster %s "
                              "is a CourtListener re-scrape)" % (r.get("_ga_twin"), r.get("docketNumber"), cid)))
        print("  ~ ga re-scrape duplicate: %s (cluster %s) == cluster %s, docket %s; marked seen"
              % (name[:50], cid, r.get("_ga_twin"), r.get("docketNumber")))
        evaluated.add(cid)

    for r in ga_dups:
        ga_dup_skip(r)
    # Party tokens of every carded case, for the screen override below. Cards with
    # fewer than two distinctive tokens can never reach the two-token threshold, so
    # drop them here.
    card_token_sets = [s for s in (party_tokens(e.get("name", "")) for e in entries) if len(s) >= 2]
    # Signatures of every carded case for the docket-aware duplicate guard in the loop;
    # each card added this run is appended as it is carded, so an in-run twin is caught too.
    dedup_index = [(_dup_sig(e.get("court"), e.get("date"), e.get("dockets"), e.get("name")),
                    e.get("name", "?")) for e in entries]
    pending = []   # tier-3 drafts deferred to the post-loop summarize batch (OPINIONS_BATCH on)
    smell_pending = []   # triage drops held for the tier-2.5 drop-reason audit (OPINIONS_SMELL_MODEL)

    def finish_card(v, r, cid, name, court_id, docket, date_filed, url, text, cl_deadline):
        """Tier-3 downstream: turn a summarize verdict into a published-card entry and append it (or
        skip it), running the fidelity/completeness guards and the official-link enrichment. Extracted
        verbatim from the loop so the synchronous path and the post-loop summarize batch share exactly
        the same finishing logic. cl_deadline is the live loop budget in sync mode, and a fresh window
        after the batch wait in batch mode, so the CourtListener official-link fetches are not pre-
        expired. Mutates the run's collections (added/flagged/skipped/crosschecks/completeness/texts/
        dedup_index) in place, the same side effects the inline code had."""
        if not v.get("relevant"):
            skipped.append((name, "summarizer: not relevant")); return
        if (v.get("significance") or "").lower() == "low":
            skipped.append((name, "summarizer: low significance")); return
        areas = [a for a in (v.get("areas") or []) if a in VALID_AREAS]
        if not areas:
            skipped.append((name, "no recognized practice area")); return
        court = COURT_MAP.get(court_id) or (v.get("court") if v.get("court") in VALID_KEYS else None)
        if not court:
            skipped.append((name, "unrecognized court id %s" % court_id)); return
        entry = assemble_entry(v, cid, name, court, areas, docket, date_filed, url,
                               _today_eastern())
        if r.get("cl_dateFiled") and r["cl_dateFiled"] != entry["date"]:
            entry["cl_date_filed"] = r["cl_dateFiled"]   # CourtListener's date, kept for audit (GA re-dating)
        synopsis = entry["synopsis"]; why = entry["why"]; disp = entry["disposition"]
        additional_holdings = entry.get("additional_holdings", [])
        if entry["court"] == "scotga":
            try:
                _ou = official_ga.official_url_for(entry)
                if _ou:
                    entry["official_url"] = _ou
            except Exception as _oe:
                _dbg("official_url lookup failed (%s)" % _oe)
        elif entry["court"] in ("ca11", "scotus"):
            try:
                _ou = enriched(r, since, deadline=cl_deadline).get("download_url") \
                    or official_download_url(r, deadline=cl_deadline)
                if _ou:
                    entry["official_url"] = _ou
            except ConfigError:
                raise
            except Exception as _oe:
                _dbg("official_url lookup failed (%s)" % _oe)
        reasons = []
        if (v.get("confidence") or "").lower() == "low":
            reasons.append("low confidence")
        if (CITE_RE.search(synopsis) or CITE_RE.search(why)
                or any(CITE_RE.search(h["synopsis"]) or CITE_RE.search(h["why"]) for h in additional_holdings)):
            reasons.append("contains a reporter-style citation")
        if not disp:
            reasons.append("no disposition")
        if not synopsis or not why:
            reasons.append("empty synopsis or reason")
        if r.get("_ga_unverified"):
            reasons.append("official release date unverified: CourtListener dates every Supreme Court of "
                           "Georgia release since 2026-06-30 as %s, and neither gasupreme.gov nor the "
                           "opinion's Decided: line gave a date" % entry["date"])
        if reasons:
            flagged.append((entry["name"], reasons))
        # Fidelity guards: defer to the one post-draft batch (OPINIONS_GUARD_BATCH), or run the
        # synchronous consensus guards inline. Same crosschecks/completeness dicts either way.
        if GUARD_BATCH:
            guard_pending.append({"cid": cid, "name": entry["name"], "text": text, "entry": entry})
        else:
            cc = crosscheck(entry["name"], text, entry)
            if cc:
                crosschecks[cid] = cc
            cp = completeness_check(entry["name"], text, entry)
            if cp:
                completeness[cid] = cp
        added.append(entry)
        texts[cid] = text
        dedup_index.append((_dup_sig(entry["court"], entry["date"], entry["dockets"], entry["name"]),
                            entry["name"]))
        hold_note = (", %d holdings" % (1 + len(additional_holdings))) if additional_holdings else ""
        print("  + %s [%s] %s (sig=%s%s)" % (entry["name"], ",".join(areas), disp, v.get("significance"), hold_note))

    # PASS 1 -- the cheap Haiku gates + the one text fetch each + the docket dedup, per candidate.
    # Triage (the Sonnet gate) is batched as ONE job AFTER this pass (OPINIONS_TRIAGE_BATCH), so it is
    # no longer a synchronous call per candidate; survivors that reach triage are collected here.
    triage_pending = []   # {r, cid, name, court_id, docket, date_filed, url, text, csig}
    for r in cand:
        if time.time() - run_start > BUDGET_SEC:
            print("  ! time budget reached (%ds) after %d evaluated; finalizing with what is collected"
                  % (BUDGET_SEC, len(evaluated)))
            break
        cid = cluster_id_of(r)
        name = r.get("caseName") or r.get("caseNameFull") or ""
        court_id = r.get("court_id") or (COURTS[0])
        docket = r.get("docketNumber") or ""
        date_filed = (r.get("dateFiled") or "")[:10]
        url = "https://www.courtlistener.com" + (r.get("absolute_url") or "")
        # Docket-aware duplicate guard: a new cluster id that is the same case as one
        # already carded, or already added this run, is a CourtListener twin or a corrected
        # republish. Skip it, mark it seen so it does not return, and surface the skip for the
        # editor to reconcile by hand. Costs no model or CourtListener calls.
        csig = _dup_sig(COURT_MAP.get(court_id) or court_id, date_filed, docket, name)
        dup = next((nm for sig, nm in dedup_index if _same_case(csig, sig)), None)
        if dup:
            skipped.append((name, "duplicate of carded case %r (same court and shared docket or "
                                  "same-day parties; cluster %s is a twin or a corrected republish)"
                                  % (dup[:60], cid)))
            print("  ~ duplicate skip: %s  ==  %s  (cluster %s)" % (name[:50], dup[:50], cid))
            evaluated.add(cid); consec = 0
            continue
        try:
            # Tier 1: cheap excerpt screen -- skipped entirely for the courts in
            # SCREEN_EXEMPT_COURTS, whose volume never justified it (see the constant).
            if SCREEN_MODEL and court_id not in SCREEN_EXEMPT_COURTS:
                n_screen += 1
                snip = snippet_of(r)
                s = screen(name, docket, snip)
                if not s.get("pass"):
                    # A repeat appearance of a carded case (same parties, e.g. the
                    # Supreme Court reviewing a decision we carded from the Court of
                    # Appeals) must not be screened out, or we would miss flagging the
                    # earlier card if this opinion reverses it. When the parties match
                    # an existing card, skip the screen drop and let triage run the
                    # forward treatment escalation.
                    if party_match(name, card_token_sets):
                        print("  + screen override: %s shares parties with a carded case; routing to triage to check treatment"
                              % (name[:60]))
                    else:
                        skipped.append((name, "screen: %s" % (s.get("reason") or "not a fit")))
                        # `evidence` is the screen's whole ephemeral input (see EVIDENCE_CAP). Written
                        # even when empty -- an empty excerpt beside a confident subject-matter reason
                        # is itself the finding, and an absent key would be indistinguishable from a
                        # record logged before capture existed.
                        rejections.append({"ts": run_ts, "stage": "screen", "cluster_id": cid, "name": name,
                                           "court": COURT_MAP.get(court_id) or court_id, "docket": docket,
                                           "date": date_filed, "url": url, "reason": (s.get("reason") or "").strip(),
                                           "category": (s.get("category") or "").strip(),
                                           "evidence": (snip or "")[:EVIDENCE_CAP]})
                        consec = 0; evaluated.add(cid); continue
                time.sleep(0.4)
            # Full text, fetched once and reused by tiers 2 and 3.
            # Phase 2: read the PDF enclosure first (static file on storage.courtlistener.com,
            # no REST quota, fast). Fall back to the REST API only when extraction is empty,
            # too short, or unusable, so the worst case degrades to the prior REST behavior.
            text = r.pop("_text", "") or pdf_text(r.get("pdf_url"), deadline=run_start + BUDGET_SEC)
            deferred = False
            if _pdf_ok(text):
                _dbg("text via pdf for %s (%d chars)" % (name, len(text)))
            else:
                # The PDF gave nothing usable (empty, image-only, or header junk below the
                # quality gate). Blank it so junk can never reach triage: a triage verdict
                # on garbage marks the cluster evaluated and silently drops a possibly
                # relevant case for good. Then fall back to REST, with the same gate.
                text = ""
                if cl_rate.remaining() > 0:
                    # REST fallback only while the shared CourtListener budget has room.
                    # The calls pace and deadline themselves through cl_get; if the budget
                    # runs out mid-fetch, defer this candidate to the next run.
                    dl = run_start + BUDGET_SEC
                    try:
                        rest = opinion_text_full(r, deadline=dl)
                        if _pdf_ok(rest):
                            text = rest
                            _dbg("text via rest for %s (%d chars)" % (name, len(text)))
                    except cl_rate.RateBudgetExceeded:
                        cl_deferred += 1
                        deferred = True
                        _dbg("courtlistener budget reached; deferring %s to next run" % name)
                else:
                    cl_deferred += 1
                    deferred = True
                    _dbg("courtlistener budget reached; deferring %s to next run" % name)
            if deferred and not text:
                # A budget deferral is not a drop: it is already counted in cl_deferred and
                # reported in the CL line, and the cluster stays unevaluated so the next run
                # retries it. Listing it under "dropped" would poison the recall review.
                continue
            if not text:
                skipped.append((name, "no opinion text available")); consec = 0
                ga_fail(cid, court_id, "no opinion text available (%s run)" % today)
                continue
            if ga_ctx is not None and court_id == GA_CL and r.get("_ga_pending"):
                # A GA candidate the pre-pass could not date (no PDF enclosure and no caption match):
                # read its docket and "Decided:" line from the text just fetched.
                ga_ctx["deadline"] = run_start + BUDGET_SEC
                if _ga_resolve(r, ga_ctx, text=text) == "dup":
                    ga_dup_skip(r); consec = 0; continue
                date_filed = (r.get("dateFiled") or "")[:10]
                docket = r.get("docketNumber") or ""
                csig = _dup_sig(COURT_MAP.get(court_id) or court_id, date_filed, docket, name)
                dup = next((nm for sig, nm in dedup_index if _same_case(csig, sig)), None)
                if dup:
                    skipped.append((name, "duplicate of carded case %r (same court and shared docket; "
                                          "cluster %s is a twin or a corrected republish)" % (dup[:60], cid)))
                    print("  ~ duplicate skip: %s  ==  %s  (cluster %s)" % (name[:50], dup[:50], cid))
                    evaluated.add(cid); consec = 0
                    continue
            time.sleep(0.4)
            # Tier 1.5: cheap full-read screen (Haiku) before the costly Sonnet triage. Drops
            # opinions whose full text shows they cannot belong, so the Sonnet read only ever
            # lands on plausible keepers. High-recall: escalate anything in doubt. Same
            # party-match guard as the excerpt screen, so a repeat appearance of a carded case
            # still reaches triage and runs the forward treatment escalation.
            if PRETRIAGE_MODEL:
                n_pretriage += 1
                ps = pretriage(name, docket, text)
                if not ps.get("pass"):
                    if party_match(name, card_token_sets):
                        print("  + pretriage override: %s shares parties with a carded case; routing to triage"
                              % (name[:60]))
                    else:
                        skipped.append((name, "pretriage: %s" % (ps.get("reason") or "not a fit")))
                        rejections.append({"ts": run_ts, "stage": "pretriage", "cluster_id": cid, "name": name,
                                           "court": COURT_MAP.get(court_id) or court_id, "docket": docket,
                                           "date": date_filed, "url": url, "reason": (ps.get("reason") or "").strip(),
                                           "category": (ps.get("category") or "").strip()})
                        consec = 0; evaluated.add(cid); continue
                time.sleep(0.4)
            # Survivor: collect for the tier-2 triage gate (pass 2 applies each verdict).
            triage_pending.append({"r": r, "cid": cid, "name": name, "court_id": court_id, "docket": docket,
                                   "date_filed": date_filed, "url": url, "text": text, "csig": csig})
            consec = 0
        except ConfigError as e:
            print("  ! configuration error, stopping this run so it surfaces (nothing committed): %s" % e)
            cfg_error = True
            break
        except Exception as e:
            print("  ! error on cluster %s (%s): %s" % (cid, name, e))
            ga_fail(cid, court_id, "error while evaluating (%s run): %s" % (today, str(e)[:160]), exc=e)
            consec += 1
            if consec >= BREAKER:
                print("  ! %d consecutive failures; stopping early (API likely rate-limited). "
                      "Unevaluated candidates roll to the next run." % consec)
                break
            continue  # leave unseen so it is retried next run

    # Tier 2, batched: triage every pass-1 survivor as ONE 50%-priced job (OPINIONS_TRIAGE_BATCH), or
    # synchronously per candidate. _triage_batch returns the SAME verdict a synchronous triage() would,
    # falling back to a sync call for any line the batch does not return, so the gate never silently
    # changes. A candidate left without a verdict (triage genuinely unavailable) is DEFERRED in pass 2
    # -- left unevaluated to retry next run -- exactly as a synchronous triage error already was.
    triage_verdicts = {}
    if TRIAGE_MODEL and triage_pending and not cfg_error:
        n_triage += len(triage_pending)
        try:
            if TRIAGE_BATCH:
                triage_verdicts = _triage_batch(triage_pending, feed_index, time.time() + TRIAGE_BATCH_SEC)
            else:
                for p in triage_pending:
                    try:
                        triage_verdicts[p["cid"]] = triage(p["name"], p["docket"], p["text"], feed_index)
                    except Exception as te:
                        print("  ! triage unavailable for %s (%s); rolls to next run" % (p["name"][:50], te))
        except ConfigError as e:
            print("  ! configuration error triaging (nothing committed): %s" % e)
            cfg_error = True

    # PASS 2 -- apply each triage verdict: the forward treatment escalation, the relevance gate, and
    # the tier-3 summarize collect. Byte-identical to the old inline code, just reading the batched
    # verdict instead of calling triage() here.
    for p in triage_pending:
        if cfg_error:
            break
        if time.time() - run_start > BUDGET_SEC:
            print("  ! time budget reached (%ds) after %d evaluated; finalizing with what is collected"
                  % (BUDGET_SEC, len(evaluated)))
            break
        r, cid, name = p["r"], p["cid"], p["name"]
        court_id, docket, date_filed = p["court_id"], p["docket"], p["date_filed"]
        url, text, csig = p["url"], p["text"], p["csig"]
        # In-run duplicate recheck: pass 1 deduped against CARDED cases; catch here an in-run twin --
        # a survivor of the same new case added earlier in THIS pass -- before any further work, so its
        # treatment audit and summary never run, exactly as the old loop-top dedup guaranteed.
        dup = next((nm for sig, nm in dedup_index if _same_case(csig, sig)), None)
        if dup:
            skipped.append((name, "duplicate of carded case %r (same court and shared docket or "
                                  "same-day parties; cluster %s is a twin or a corrected republish)"
                                  % (dup[:60], cid)))
            print("  ~ duplicate skip: %s  ==  %s  (cluster %s)" % (name[:50], dup[:50], cid))
            evaluated.add(cid); consec = 0
            continue
        t = triage_verdicts.get(cid)
        if TRIAGE_MODEL and t is None:
            continue  # triage genuinely unavailable this run -> leave unevaluated, retry next run
        try:
            # Tier 2: full-read relevance gate (verdict from the batch above)
            note = ""
            if TRIAGE_MODEL:
                # Forward escalation: if this opinion appears to treat a carded case
                # negatively, that is a high-risk event for the feed. Confirm each
                # with an Opus audit (which also re-checks the existing card), whether
                # or not this opinion itself earns a place in the feed.
                for tr in (t.get("treats") or []):
                    if not isinstance(tr, dict):
                        continue          # a malformed list element must not drop the whole candidate
                    tid = tr.get("id")
                    if skill_alert.is_authority_id(tid):
                        # Skill-authority hit: not a feed card, so a dedicated general audit
                        # (no published proposition) and a separate record + routing to skills.
                        aname = skill_alert.authority_for_id(sa_items, tid)
                        if not aname or skill_alert.already_seen(sa_state, aname, cid):
                            continue
                        try:
                            n_audit += 1
                            a = authority_audit(name, text, aname)
                        except ConfigError:
                            raise
                        except Exception as ae:
                            print("  ! authority audit failed for %s citing %s: %s" % (aname, name, ae))
                            continue
                        akind = (a.get("kind") or "").lower().strip() or None
                        if (a.get("treatment") or "").lower() == "negative" and akind in treatment_core.NEGATIVE_KINDS:
                            citer = {"cluster_id": cid, "name": name, "court": COURT_MAP.get(court_id),
                                     "date": date_filed, "kind": akind, "note": (a.get("note") or "").strip()}
                            newrec, sk = skill_alert.record(sa_state, sa_manifest, aname, citer)
                            if newrec:
                                sa_events.append((aname, citer, sk))
                                print("  ~ skill-authority adverse: %s treated by %s (%s) -> %s"
                                      % (aname[:40], name[:40], akind, ", ".join(x.replace("qpwb-", "") for x in sk)))
                        continue
                    try:
                        card = by_id.get(int(tr.get("id")))
                    except (TypeError, ValueError):
                        card = None
                    if not card or (card.get("treatment") or "ok") == "superseded":
                        continue
                    try:
                        n_audit += 1
                        a = treatment_audit(name, text, card)
                    except ConfigError:
                        raise
                    except Exception as ae:
                        print("  ! treatment audit failed for card %s citing %s: %s"
                              % (card.get("cluster_id"), name, ae))
                        continue
                    akind = (a.get("kind") or "").lower().strip() or None
                    if (a.get("treatment") or "").lower() == "negative" and a.get("affects_proposition") \
                            and akind in treatment_core.NEGATIVE_KINDS:
                        citer = {"cluster_id": cid, "name": name, "court": COURT_MAP.get(court_id),
                                 "date": date_filed, "kind": akind, "note": (a.get("note") or "").strip()}
                        # A new adverse citer is a change to an already-published card, so it is
                        # routed to the REVIEW lane and applied to the live card only when the
                        # review PR merges. Stage every genuinely new citer (not one already
                        # recorded); flag_caution here is called on the in-memory card only to
                        # decide "already recorded?" and to build the PR-body display -- the auto
                        # lane writes from clean_entries, so this mutation never reaches main
                        # except through review_apply re-running flag_caution on merge.
                        already = any(x.get("cluster_id") == cid for x in (card.get("treated_by") or []))
                        raised = treatment_core.flag_caution(card, citer)
                        if not already:
                            overruling_cids.add(cid)
                            treat_events.append({"card_cid": int(card["cluster_id"]), "citer": citer})
                            if raised:
                                treat_flags.append((card.get("name", ""), name, akind))
                            print("  ~ adverse (held for review): %s treated by %s (%s)"
                                  % (card.get("name", "")[:40], name[:40], akind))
                    if a.get("card_review"):
                        audit_notes.append((card.get("name", ""), name, (a.get("card_review_note") or "").strip()))
                if not t.get("relevant") or (t.get("significance") or "").lower() == "low":
                    skipped.append((name, "triage: %s" % (t.get("reason") or "not relevant")))
                    rejections.append({"ts": run_ts, "stage": "triage", "cluster_id": cid, "name": name,
                                       "court": COURT_MAP.get(court_id) or court_id, "docket": docket,
                                       "date": date_filed, "url": url, "reason": (t.get("reason") or "").strip()})
                    if SMELL_MODEL:  # hold for the tier-2.5 reason audit; the drop itself is final as-is
                        smell_pending.append({"rej": rejections[-1], "p": p, "note": t.get("note") or "",
                                              "skip_i": len(skipped) - 1})
                    consec = 0; evaluated.add(cid); continue
                note = t.get("note") or ""
                time.sleep(0.4)
            # Tier 3: high-effort public summary
            n_opus += 1
            # Publication status and (for federal cards, below) the official PDF
            # URL both come from one bulk search call per court rather than a
            # per-card cluster and opinion fetch. Fall back to the per-card fetch
            # for anything the search window did not return, so fidelity is intact.
            cl_status = enriched(r, since, deadline=run_start + BUDGET_SEC).get("status") \
                or cluster_precedential_status(r, deadline=run_start + BUDGET_SEC)
            if FUNNEL_BATCH:
                # Defer the Opus draft to one 50%-priced batch after the loop. Seed the dedup index
                # with this candidate NOW: in batch mode nothing is carded mid-loop, so an in-run twin
                # (a later candidate that is the same case) must still be caught here -- exactly what
                # the synchronous path gets from the card finish_card appends. Not marked evaluated
                # yet: the batch (or its deferral) decides that, so a deferred draft retries next run.
                pending.append({"r": r, "cid": cid, "name": name, "court_id": court_id, "docket": docket,
                                "date_filed": date_filed, "url": url, "text": text, "note": note,
                                "cl_status": cl_status})
                dedup_index.append((csig, name))
                consec = 0
                continue
            v = summarize(court_id, name, docket, date_filed, text, note, cl_status=cl_status)
            consec = 0
            evaluated.add(cid)
        except ConfigError as e:
            print("  ! configuration error, stopping this run so it surfaces (nothing committed): %s" % e)
            cfg_error = True
            break
        except Exception as e:
            print("  ! error on cluster %s (%s): %s" % (cid, name, e))
            ga_fail(cid, court_id, "error while evaluating (%s run): %s" % (today, str(e)[:160]), exc=e)
            consec += 1
            if consec >= BREAKER:
                print("  ! %d consecutive failures; stopping early (API likely rate-limited). "
                      "Unevaluated candidates roll to the next run." % consec)
                break
            continue  # leave unseen so it is retried next run

        # Synchronous path only (batch mode 'continue'd above and finishes post-loop). Same call,
        # same collections, live loop budget for the official-link fetches.
        finish_card(v, r, cid, name, court_id, docket, date_filed, url, text, run_start + BUDGET_SEC)

    # Tier 2.5: audit this run's triage-drop REASONS with the smell model. The reason string is
    # the only trace a drop leaves, so a stated reason that names no recognized disqualifier is
    # itself a defect worth one more look. Suspect drops get the same second opinion the queue's
    # "!" force flag buys -- a full read by the tier-3 summarizer, which may card or decline -- in
    # THIS run: they join the summarize batch below (or run synchronously when OPINIONS_BATCH is
    # off). Fail-open, in BOTH senses. First, nothing here aborts the run or changes a drop: even
    # a ConfigError (a mistyped siteconfig.SMELL_MODEL) only skips the pass, loudly --
    # this is bonus recall, and a broken bonus pass must not cost the funnel a publish (the
    # fable_review_pass discipline, not the load-bearing-tier one). Second, a drop the model
    # never actually judged is left UN-stamped, so the weekly retro audit (smell_check.py) still
    # sees it; a verdict is recorded on the rejection log ("smell", "smell_note",
    # "smell_outcome") only when one was actually produced.
    n_smell = n_smell_suspect = smell_recovered = 0
    smell_escalated = []            # escalated pending-shaped items; outcomes resolved post-draft
    drafted_cids = set()            # what the tier-3 batch actually drafted (outcome resolution)
    if SMELL_MODEL and smell_pending and not cfg_error:
        verdicts = {}
        if any((d["rej"].get("reason") or "").strip() for d in smell_pending):
            print("  . smelling %d triage-drop reason(s)%s"
                  % (len(smell_pending), rss_note()), flush=True)
            try:
                items = [{"cid": d["rej"]["cluster_id"], "name": d["rej"]["name"], "court": d["rej"]["court"],
                          "date": d["rej"]["date"], "reason": d["rej"]["reason"]}
                         for d in smell_pending]
                verdicts = smell_reasons(items, deadline=time.time() + SMELL_BATCH_SEC)
            except ConfigError as e:
                print("  ! smell model misconfigured (%s); skipping the smell pass. Fix "
                      "OPINIONS_SMELL_MODEL (or set it to 'off'); the un-stamped drops stay "
                      "covered by the weekly retro audit meanwhile." % e)
            except Exception as e:
                print("  . smell pass unavailable (%s); drops stand as triaged" % e)
        escalate, annot = smell_select([d["rej"] for d in smell_pending], verdicts)
        n_smell = len(annot)
        n_smell_suspect = sum(1 for a in annot.values() if a["verdict"] == "suspect")
        for i, a in annot.items():
            d = smell_pending[i]
            d["rej"]["smell"] = a["verdict"]
            if a["note"]:
                d["rej"]["smell_note"] = a["note"]
            if a["verdict"] == "suspect":
                d["rej"]["smell_outcome"] = "escalated" if i in escalate else "capped"
        for i in escalate:
            d = smell_pending[i]; sp = d["p"]
            # The same in-run twin recheck every other route to the summarizer passes through:
            # a case already carded or queued for drafting THIS run under a twin cluster id
            # must not be drafted again from here.
            dup = next((nm for sig, nm in dedup_index if _same_case(sp["csig"], sig)), None)
            if dup:
                d["rej"]["smell_outcome"] = "in-run twin of %s; not escalated" % dup[:60]
                print("  ~ smell: NOT escalating %s (in-run twin of %s)"
                      % (sp["name"][:40], dup[:40]))
                continue
            print("  ~ smell: escalating %s (%s)"
                  % (sp["name"][:50], annot[i]["note"] or "suspect reason"), flush=True)
            try:
                sp_status = enriched(sp["r"], since, deadline=time.time() + 60).get("status") \
                    or cluster_precedential_status(sp["r"], deadline=time.time() + 60)
            except Exception:
                sp_status = ""   # publication status is a hint; never let it block the escalation
            item = {"r": sp["r"], "cid": sp["cid"], "name": sp["name"], "court_id": sp["court_id"],
                    "docket": sp["docket"], "date_filed": sp["date_filed"], "url": sp["url"],
                    "text": sp["text"], "note": d["note"], "cl_status": sp_status,
                    "rej": d["rej"], "skip_i": d.get("skip_i")}
            n_opus += 1
            if FUNNEL_BATCH:
                pending.append(item)
                dedup_index.append((sp["csig"], sp["name"]))
            else:
                try:
                    v = summarize(sp["court_id"], sp["name"], sp["docket"], sp["date_filed"],
                                  sp["text"], d["note"], cl_status=sp_status)
                    finish_card(v, sp["r"], sp["cid"], sp["name"], sp["court_id"], sp["docket"],
                                sp["date_filed"], sp["url"], sp["text"], time.time() + 120)
                    item["read_done"] = True   # the summarizer actually read it (card or decline)
                except ConfigError as e:
                    print("  ! configuration error escalating a smelled drop; smell escalations "
                          "stop here, the run continues: %s" % e)
                    smell_escalated.append(item)
                    break
                except Exception as e:
                    print("  . smell escalation failed for %s (%s); the drop stands" % (sp["name"][:40], e))
            smell_escalated.append(item)

    # Tier 3, batched: draft every candidate that passed triage as ONE 50%-priced job, then finish
    # each exactly as the synchronous path would (finish_card). A carried summarize batch from an
    # earlier run is settled first and applied by custom_id (see _draft_pending). A batch that does
    # not end within the budget is carried to the next run; every candidate left undrafted is logged
    # and stays unevaluated, so it retries next run -- the same recovery a synchronous summarize
    # error already gets. finish_card runs
    # with a FRESH CourtListener deadline, since the loop's run_start+BUDGET_SEC is spent by now and
    # its official-link fetches must not start pre-expired. A run with nothing pending still settles
    # a carried batch: its drafts may be smell escalations or clusters a later run will want.
    smell_revived = []   # carried smell-escalation drafts finished this run (drop logged by an earlier run)
    if FUNNEL_BATCH and (pending or _RESUME_BATCHES) and not cfg_error:
        cl_deadline = time.time() + BUDGET_SEC   # fresh CL window for the official-link enrichment

        def _revive(cid, meta):
            item = revive_smell_escalation(cid, meta, dedup_index, cl_deadline)
            if item:
                smell_revived.append(item)
            return item

        def _finish(v, p):
            try:
                finish_card(v, p["r"], p["cid"], p["name"], p["court_id"], p["docket"],
                            p["date_filed"], p["url"], p["text"], cl_deadline)
            except ConfigError:
                raise                 # abort the run; nothing is committed
            except Exception as fe:   # a bad card must not sink the rest of the batch
                print("  ! finishing card failed for %s: %s" % (p["name"][:50], fe))

        try:
            drafted_cids = _draft_pending(pending, time.time() + SUMMARIZE_BATCH_SEC, _finish,
                                          carded=have | pending_review, closed=seen | evaluated,
                                          revive=_revive)
            evaluated |= drafted_cids
        except ConfigError as ce:
            print("  ! configuration error finishing a batched draft (nothing committed): %s" % ce)
            cfg_error = True

    # Post-draft: run the fidelity guards for every drafted card as ONE 50%-priced batch job
    # (OPINIONS_GUARD_BATCH). On a batch timeout/failure, fall back to the synchronous consensus
    # guards so no card ships un-guarded. Populates the same crosschecks/completeness the PR body reads.
    if GUARD_BATCH and guard_pending:
        # The 2026-08-03 daily run died about 1m45s into this line's batch (exit 143,
        # runner shutdown) with no memory number anywhere in the log. Now there is one on
        # the way in, and batch.poll adds one per wait, so the next death is measurable.
        print("  . guarding %d drafted card(s) as one batch (fidelity + completeness)%s"
              % (len(guard_pending), rss_note()), flush=True)
        guard_sync(guard_cards_batch(guard_pending, crosschecks, completeness,
                                     deadline=time.time() + GUARD_BATCH_SEC),
                   crosschecks, completeness)

    # Resolve each smell escalation's outcome now that drafting is done, on the rejection record:
    #   carded      -- the summarizer read it and carded it (recall recovered); the case's stale
    #                  "triage: ..." drop row is retired from the run accounting below.
    #   drop-stands -- the summarizer actually read it and declined; the drop is settled.
    #   deferred    -- the promised read never happened (the batch deferred, or the call failed).
    #                  The drop is still final this run, but the weekly retro audit re-audits
    #                  records marked deferred, so the second opinion is only postponed, not lost.
    if smell_escalated:
        carded_cids = {int(e.get("cluster_id") or 0) for e in added}
        for it in smell_escalated:
            read_done = it.pop("read_done", False) or (FUNNEL_BATCH and it["cid"] in drafted_cids)
            if it["cid"] in carded_cids:
                smell_recovered += 1
                it["rej"]["smell_outcome"] = "carded"
                if it.get("skip_i") is not None:
                    skipped[it["skip_i"]] = None   # drop row retired: the case is on the site now
            elif read_done:
                it["rej"]["smell_outcome"] = "drop-stands"
            else:
                it["rej"]["smell_outcome"] = "deferred"
        skipped = [s for s in skipped if s is not None]
    # A carried escalation draft finished this run settles the drop an earlier run logged (and marked
    # "deferred" when its batch was carried). The summarizer read it, so it is carded or the drop stands.
    smell_settled = []
    if smell_revived:
        carded_cids = {int(e.get("cluster_id") or 0) for e in added}
        for it in smell_revived:
            outcome = "carded" if it["cid"] in carded_cids else "drop-stands"
            smell_recovered += outcome == "carded"
            smell_settled.append((it["cid"], it["rej_ts"], outcome))
            print("  ~ smell: carried escalation %s %s -> %s" % (it["cid"], it["name"][:40], outcome))
    if n_smell or smell_pending:
        print("  . smell: %d of %d drop reason(s) audited, %d suspect, %d escalated, %d recovered"
              % (n_smell, len(smell_pending), n_smell_suspect, len(smell_escalated), smell_recovered))

    pr_body = _funnel_pr_body(added, flagged, crosschecks, completeness, treat_flags, audit_notes, sa_events, skipped)
    funnel = "screened %d, pretriaged %d, triaged %d, summarized %d, audited %d" % (n_screen, n_pretriage, n_triage, n_opus, n_audit)

    cl_line = "CourtListener REST calls: %d%s" % (
        cl_rate.PACER.calls,
        ("; %d candidate(s) deferred to the next run (%s)" % (cl_deferred, cl_rate.PACER.defer_note()))
        if cl_deferred else "")

    def _summary(headline, extra=""):
        # Rendered run summary for the Actions page, so "what did this run do" is
        # legible from a phone without opening the diff or scrolling the log.
        safeio.step_summary(
            "## Georgia Appellate Watch \u00b7 funnel\n\n%s\n\n"
            "| screened | pretriaged | triaged | summarized | audited | dropped |\n"
            "| ---: | ---: | ---: | ---: | ---: | ---: |\n"
            "| %d | %d | %d | %d | %d | %d |\n\n%s"
            % (headline, n_screen, n_pretriage, n_triage, n_opus, n_audit, len(skipped), extra))

    if cfg_error:
        _summary("**Stopped on a configuration error; nothing was committed.**", cl_line)
        print("Stopped on a configuration error; nothing was committed. "
              "Exiting non-zero so the failure is visible (e.g. emailed) rather than silently deferred.")
        print(cl_line)
        sys.exit(1)

    if DRY_RUN:
        print("\n--- DRY RUN, nothing written (%s) ---\n%s" % (funnel, pr_body))
        print(cl_line); return

    os.makedirs(os.path.dirname(PR_PATH), exist_ok=True)
    open(PR_PATH, "w", encoding="utf-8").write(pr_body)

    # Supreme Court of Georgia high-water mark: rise past every listed cluster this run settled, but
    # stop below the lowest one still waiting or outstanding (see _ga_next_mark), so nothing above the
    # mark is ever skipped. Written with the state in route_and_publish.
    ga_rec, ga_state_changed = None, False
    if ga_mark is not None:
        resolved = known | evaluated | {int(e["cluster_id"]) for e in added if e.get("cluster_id")}
        old_tries = {int(k): int(v) for k, v in (state.get("ga_backlog_tries") or {}).items()}
        max_tries = int(_sc("GA_BACKLOG_MAX_TRIES", 3))
        new_mark, new_tries, gave_up = _ga_next_mark(
            ga_mark, ga_found, ga_cov, ga_complete, resolved, set(ga_remain), old_tries, max_tries,
            failed=set(ga_failed))
        names = {c: (it.get("caseName") or "") for c, it in ga_found.items()}
        abandoned, newly = _ga_abandon_update(state.get("ga_abandoned") or [], gave_up,
                                              ga_retry_tried | (set(ga_retry) & set(ga_failed)), resolved, ga_failed, names,
                                              today, max_tries)
        for a in newly:
            print("  ! ga backlog: ABANDONED cluster %d (%s): failed in %d run(s), last: %s. The mark passes it; "
                  "it is recorded in opinions_state.json ga_abandoned and re-admitted every %s day(s). To "
                  "force it now, add the line %d to queue.txt"
                  % (a["cluster_id"], a["name"][:50] or "?", max_tries, a["reason"],
                     _sc("GA_ABANDONED_RETRY_DAYS", 7), a["cluster_id"]))
        if abandoned:
            state["ga_abandoned"] = abandoned
            print("  ! ga backlog: %d abandoned cluster(s) outstanding: %s"
                  % (len(abandoned), ", ".join(str(a["cluster_id"]) for a in abandoned[:20])))
        else:
            state.pop("ga_abandoned", None)
        if ga_not_ga:
            state["ga_redraft_not_ga"] = sorted(ga_not_ga)[-1000:]
        if ga_absent_once:
            state["ga_redraft_absent_once"] = {str(c): d for c, d in sorted(ga_absent_once.items())[-1000:]}
        else:
            state.pop("ga_redraft_absent_once", None)
        # A mark that holds run after run while backlog remains means one cluster is blocking the
        # intake (never reached, never resolving): name it loudly so it is looked at, not waited out.
        outstanding = sorted(c for c in ga_found if c > new_mark and c not in resolved and c not in gave_up)
        blocker = outstanding[0] if outstanding else None
        stall_runs = int(_sc("GA_MARK_STALL_RUNS", 6))
        ga_stall, stall_loud = _ga_stall_update(state.get("ga_mark_stall"), ga_mark, new_mark, blocker, stall_runs)
        if stall_loud:
            why = ("waiting in the backlog (GA_BACKLOG_PER_RUN)" if blocker in set(ga_remain)
                   else ga_failed.get(blocker) or ("%d failed evaluation(s) so far" % new_tries[blocker]
                                                   if new_tries.get(blocker) else
                                                   "not reached (OPINIONS_MAX cut, time budget, or REST-budget deferral)"))
            print("  ! ga high-water mark STALLED at %d for %d consecutive run(s) with %d cluster(s) outstanding; "
                  "blocking cluster %d (%s): %s"
                  % (new_mark, ga_stall["runs"], len(outstanding), blocker,
                     (ga_found.get(blocker, {}).get("caseName") or "?")[:60], why))
        if ga_stall:
            state["ga_mark_stall"] = ga_stall
        else:
            state.pop("ga_mark_stall", None)
        state["ga_high_water"] = new_mark
        if new_tries:
            state["ga_backlog_tries"] = {str(c): n for c, n in sorted(new_tries.items())}
        else:
            state.pop("ga_backlog_tries", None)
        ga_state_changed = json.dumps({k: state.get(k) for k in ga_state_keys}, sort_keys=True) != ga_state_before
        print("  . ga high-water mark: %d -> %d" % (ga_mark, new_mark))
        ga_rec = {"found": len(ga_found), "admitted": len(ga_admitted), "remain": len(ga_remain),
                  "dated": ga_stats["dated"], "guessed": ga_stats["guessed"], "dups": ga_stats["dups"],
                  "unresolved": ga_stats["unresolved"], "gave_up": len(gave_up), "abandoned": len(abandoned),
                  "retried": len(ga_retry), "failed": len(ga_failed), "mark": new_mark}

    # Per-run health record (every non-dry run, no-op or not), so the funnel's activity
    # and how much each tier discards are visible without reading raw logs.
    _settle_logged_smell(smell_settled)
    _log_rejections(rejections)
    _log_run({
        "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "screened": n_screen, "pretriaged": n_pretriage, "triaged": n_triage, "summarized": n_opus, "audited": n_audit,
        "evaluated": len(evaluated), "carded": len(added), "flagged": len(flagged),
        "treatment": len(treat_flags), "dropped": len(skipped), "drops": _drop_counts(skipped),
        "smelled": n_smell, "smell_suspect": n_smell_suspect, "smell_recovered": smell_recovered,
        "cl_calls": cl_rate.PACER.calls,
        "crosscheck_flags": sum(1 for c in crosschecks.values() if c["verdict"] == "flag"),
        "completeness_flags": sum(1 for c in completeness.values() if c["verdict"] == "flag"),
        "floor_dropped": floor_dropped,
        **({"ga": ga_rec} if ga_rec else {}),
    })

    if sa_events:
        skill_alert.save_state(SA_STATE_PATH, sa_state)

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # ---- Two-lane routing (see route_and_publish) --------------------------------------
    # Each carded opinion is AUTO (additive, unflagged, touches no existing card) -> written and
    # rendered for a straight-to-main publish -- or HELD (guard-flagged, or it overrules/modifies
    # an existing card) -> staged under review/ for a bundled review PR a person accepts by merging
    # or vetoes case by case with `/veto <cluster_id>`. Every treatment change is held.
    # Senior Fable review of the held cases (network) BEFORE routing, so routing stays pure: it
    # adjudicates every held card, and in OPINIONS_FABLE_REVIEW=clear moves a confident false
    # positive back to the auto lane. Off (empty) unless the mode is advisory or clear.
    fable_cleared, fable_verdicts = fable_review_pass(added, flagged, crosschecks, completeness,
                                                      overruling_cids, texts)
    routed = route_and_publish(added, treat_events, clean_entries, flagged, crosschecks,
                               completeness, overruling_cids, pending_review, state, seen,
                               evaluated, have, now_iso, treat_flags,
                               fable_cleared=fable_cleared, fable_verdicts=fable_verdicts,
                               state_changed=ga_state_changed)
    print(cl_line)
    if routed["noop"]:
        _summary("No new opinions this run.", "%s \u00b7 since %s" % (cl_line, since))
        print("no new opinions (%s, dropped %d)" % (funnel, len(skipped)))
    else:
        _summary("**%d auto-published \u00b7 %d held for review**"
                 % (routed["auto"], routed["held"] + routed["treatments"]),
                 "auto cards: %d \u00b7 held cards: %d \u00b7 treatment changes: %d \u00b7 %s \u00b7 since %s"
                 % (routed["auto"], routed["held"], routed["treatments"], cl_line, since))
        print("auto %d \u00b7 held %d \u00b7 treatment %d (%s, dropped %d)"
              % (routed["auto"], routed["held"], routed["treatments"], funnel, len(skipped)))


if __name__ == "__main__":
    main()
