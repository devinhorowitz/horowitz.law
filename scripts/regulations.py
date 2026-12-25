#!/usr/bin/env python3
"""Federal regulatory watch: FMCSA (and kin) rulemaking, filtered for a civil practice.

The legislative watch reads statutes; this reads *agency regulations*. Statutes come from a
legislature; regulations come from an agency and live in the Federal Register, not in any bill
tracker -- which is why they are a separate source from legislation.py. For a Georgia
trucking / personal-injury / insurance-defense practice the agency that matters most is the
**FMCSA** (Federal Motor Carrier Safety Administration), whose rules live in 49 CFR 350-399:
hours of service, driver qualification and CDL, vehicle inspection and maintenance, drug and
alcohol testing, carrier/broker liability, and financial-responsibility (insurance) minimums.
A new safety standard can anchor a negligence-per-se theory; a financial-responsibility change
moves the available coverage. Those are the rules worth a card.

The source is the **Federal Register API** (federalregister.gov/developers/documentation/api/v1):
public, keyless, JSON. We query the documents endpoint filtered to the agency and to FINAL RULES
(the regulatory analog of a statute that became law), read the abstract + CFR references the
endpoint already returns (so a run is a single paginated fetch, no per-document call), and run the
same cheapest-first funnel as the other watches. A Federal Register document is IMMUTABLE once
published -- its document_number never changes content -- so 'seen' is just a set of processed
document_numbers, no change_hash needed.

Design mirrors legislation.py: standard library only, the network and model calls are injectable
seams (`fetch=`, `ai=`) so the whole funnel is unit-testable with no network, and everything FAILS
OPEN -- a Federal Register outage or a model error yields an empty run and a logged note, never a
crash and never a false card. Like legislation, there is NO auto-publish: every card is held for a
human. Cards render on the /legislation page under a "Federal regulations" section (see render.py).

Congress's FMCSA-*authorizing statutes* ride the legislation watch (state US); this watches the
regulations the FMCSA actually issues. The two are complementary halves of "federal trucking law
that moved."

Run locally (dry; the Federal Register API needs no key, but this sandbox's egress may block it):
    ANTHROPIC_API_KEY=... python scripts/regulations.py            # prints drafted cards
    python scripts/regulations.py --json                           # cards as JSON
    python scripts/regulations.py --apply                          # persist + write the PR body

Environment:
  ANTHROPIC_API_KEY        required for the relevance screen and the writer
  REGULATION_AGENCIES      comma list of Federal Register agency slugs
                           (default "federal-motor-carrier-safety-administration")
  REGULATION_TYPES         comma list of FR document types: RULE (final), PRORULE (proposed)
                           (default "RULE")
  REGULATION_LOOKBACK_DAYS how many days back to scan on each run (default 45)
  REGULATION_SCREEN_MODEL  relevance screen model (default claude-haiku-4-5)
  REGULATION_MODEL         card writer model (default claude-opus-5)
  REGULATION_MAX           cap on CARDS drafted per run (default 40); a run stops once this many
                           rules have been carded (FMCSA's low volume needs no separate screen cap)
  REGULATION_BATCH         batch the Opus card-write pass via the 50%-priced Message Batches API
                           (default on; set 0 for the synchronous rollback). REGULATION_BATCH_SEC
                           bounds the in-run wait (default 1800), further capped by the workflow
                           step's budget; an unfinished batch is carried to the next run
                           (scripts/watchbatch.py).
  REGULATION_PAGES_MAX     safety cap on result pages fetched per query (default 10)
  REGULATION_DEBUG         if 1, log each step
"""
import os
import re
import sys
import json
import datetime
import urllib.request
import urllib.parse

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import siteconfig  # shared practice-area taxonomy  # noqa: E402
import watchbatch  # run budget + carried batches  # noqa: E402

JSON_PATH  = os.path.join(REPO, "regulations.json")
STATE_PATH = os.path.join(REPO, "regulations_state.json")
LOG_PATH   = os.path.join(REPO, "regulations_log.jsonl")
REG_DROPS_PATH = os.path.join(REPO, "regulations_rejections.jsonl")

FR_API     = "https://www.federalregister.gov/api/v1/documents.json"
FR_AGENCIES_API = "https://www.federalregister.gov/api/v1/agencies.json"
UA         = "horowitz.law Federal Regulatory Watch (contact: via horowitz.law)"
TIMEOUT    = 45
MAX_BYTES  = 25 * 1024 * 1024

AGENCIES = [s.strip() for s in os.environ.get(
    "REGULATION_AGENCIES", "federal-motor-carrier-safety-administration").split(",") if s.strip()]
TYPES = [s.strip().upper() for s in os.environ.get("REGULATION_TYPES", "RULE").split(",") if s.strip()]
LOOKBACK_DAYS = int(os.environ.get("REGULATION_LOOKBACK_DAYS", "45"))
SCREEN_MODEL  = os.environ.get("REGULATION_SCREEN_MODEL", "claude-haiku-4-5")
WRITE_MODEL   = os.environ.get("REGULATION_MODEL", "claude-opus-5")
MAX_RUN       = int(os.environ.get("REGULATION_MAX", "40"))
DEBUG         = os.environ.get("REGULATION_DEBUG", "") == "1"
PAGES_MAX     = int(os.environ.get("REGULATION_PAGES_MAX", "10"))  # safety cap on pagination
# Batch the (Opus) card-WRITE pass through the 50%-priced Message Batches API, like legislation.
# Default ON: FMCSA's final-rule volume is small, but the 50% discount is unconditional (even a
# one-rule batch bills at half price) and latency does not matter for this weekly watch, so there is
# no reason to pay full price. Set REGULATION_BATCH=0 for the synchronous rollback. BATCH_SEC bounds
# the in-run wait before an unfinished batch defers to the next run.
REGULATION_BATCH = os.environ.get("REGULATION_BATCH", "on").strip().lower() in ("1", "true", "yes", "on")
BATCH_SEC     = int(os.environ.get("REGULATION_BATCH_SEC", "1800"))

# The Federal Register returns type "Rule" for a final rule and "Proposed Rule" for an NPRM; the
# query FILTER uses RULE / PRORULE. Normalize the returned value to a display label.
_TYPE_LABEL = {"Rule": "Final Rule", "Proposed Rule": "Proposed Rule",
               "Notice": "Notice", "Presidential Document": "Presidential Document"}
# Short agency labels for the card badge; an unknown slug falls back to the raw agency name.
_AGENCY_LABEL = {
    "federal-motor-carrier-safety-administration": "FMCSA",
    "national-highway-traffic-safety-administration": "NHTSA",
    "pipeline-and-hazardous-materials-safety-administration": "PHMSA",
}
# The endpoint fields we need; requesting only these keeps the payload small.
_FIELDS = ["document_number", "title", "type", "abstract", "action", "publication_date",
           "effective_on", "html_url", "pdf_url", "cfr_references", "agencies", "agency_names",
           "regulation_id_numbers"]

AREA_CODES_STR = ", ".join(siteconfig.AREA_CODES)


def _dbg(msg):
    if DEBUG:
        print("  . " + msg)


# --------------------------------------------------------------------------- #
# Network seam: the Federal Register documents endpoint.                       #
# --------------------------------------------------------------------------- #
def _http_get(url):
    """Default fetch seam: GET a URL, return decoded text. Byte-capped. Tests inject their own."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read(MAX_BYTES + 1)[:MAX_BYTES].decode("utf-8", "replace")


def _query_url(agencies, types, since, page=1, per_page=100):
    """Build one Federal Register documents.json query URL. Repeated bracketed params
    (conditions[agencies][], conditions[type][], fields[]) are encoded as a tuple list."""
    pairs = []
    for a in agencies:
        pairs.append(("conditions[agencies][]", a))
    for t in types:
        pairs.append(("conditions[type][]", t))
    if since:
        pairs.append(("conditions[publication_date][gte]", since))
    for f in _FIELDS:
        pairs.append(("fields[]", f))
    pairs += [("order", "newest"), ("per_page", str(per_page)), ("page", str(page))]
    return FR_API + "?" + urllib.parse.urlencode(pairs)


def fetch_documents(agencies=None, types=None, since=None, fetch=None, pages_max=None):
    """Return the Federal Register result documents for the agencies/types since a date, following
    pagination up to pages_max. Fail-open: returns whatever was gathered before an error (or [] on
    the first-page error), so a mid-pagination failure degrades rather than crashing the run."""
    agencies = agencies or AGENCIES
    types = types or TYPES
    fetch = fetch or _http_get
    pages_max = PAGES_MAX if pages_max is None else pages_max
    out = []
    for page in range(1, pages_max + 1):
        url = _query_url(agencies, types, since, page=page)
        try:
            data = json.loads(fetch(url))
        except Exception as e:
            _dbg("fetch page %d failed: %s" % (page, e))
            break
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            break
        out.extend(r for r in results if isinstance(r, dict) and r.get("document_number"))
        # Stop when the API says there is no next page, or we have caught the last page.
        try:
            total_pages = int(data.get("total_pages") or 1)
        except (TypeError, ValueError):
            total_pages = 1
        if page >= total_pages or not data.get("next_page_url"):
            break
    return out


def new_documents(docs, seen):
    """Documents not yet processed. `seen` maps document_number -> publication_date (any truthy
    membership counts). A Federal Register document is immutable, so once seen it never returns."""
    return [d for d in docs if str(d.get("document_number")) not in seen]


def known_agency_slugs(fetch=None):
    """The set of agency slugs the Federal Register currently publishes (its /agencies catalog).
    Empty set on any error -- fail-open: an unreachable catalog must never itself raise an alarm."""
    fetch = fetch or _http_get
    try:
        data = json.loads(fetch(FR_AGENCIES_API))
    except Exception as e:  # network, decode, anything
        _dbg("agencies catalog fetch failed: %s" % e)
        return set()
    return {str(a["slug"]) for a in (data if isinstance(data, list) else [])
            if isinstance(a, dict) and a.get("slug")}


def unknown_agency_slugs(agencies=None, fetch=None):
    """Configured agency slugs the Federal Register does NOT list -- a renamed or mistyped slug, which
    the server-side filter silently matches zero documents for, forever. Empty when all are recognized
    OR the catalog could not be read (fail-open: verify only when we actually have a catalog)."""
    agencies = AGENCIES if agencies is None else agencies
    known = known_agency_slugs(fetch=fetch)
    if not known:
        return []  # couldn't verify -> don't cry wolf
    return [a for a in agencies if a not in known]


# --------------------------------------------------------------------------- #
# Formatting helpers.                                                          #
# --------------------------------------------------------------------------- #
def cfr_label(doc):
    """A compact '49 CFR 395, 396' from the cfr_references array ([{title, part}, ...]).
    Deduped, title-then-part ordered. Returns '' if none."""
    refs = doc.get("cfr_references") or []
    seen, parts = set(), []
    for r in refs:
        if not isinstance(r, dict):
            continue
        title, part = r.get("title"), r.get("part")
        key = (title, part)
        if title is None or key in seen:
            continue
        seen.add(key)
        parts.append((title, part))
    parts.sort(key=lambda tp: (tp[0] or 0, tp[1] or 0))
    # Group by CFR title: "49 CFR 387, 395".
    by_title = {}
    for title, part in parts:
        by_title.setdefault(title, [])
        if part is not None:
            by_title[title].append(str(part))
    chunks = []
    for title in sorted(by_title):
        ps = ", ".join(by_title[title])
        chunks.append(("%s CFR %s" % (title, ps)) if ps else ("%s CFR" % title))
    return "; ".join(chunks)


def agency_label(doc):
    """Short badge label for the issuing agency (FMCSA, NHTSA, ...), from the agency slug when
    known, else the first agency's name, else ''."""
    for a in (doc.get("agencies") or []):
        if isinstance(a, dict):
            slug = a.get("slug") or ""
            if slug in _AGENCY_LABEL:
                return _AGENCY_LABEL[slug]
    names = doc.get("agency_names") or []
    if names:
        return str(names[0])
    for a in (doc.get("agencies") or []):
        if isinstance(a, dict) and a.get("name"):
            return str(a["name"])
    return ""


def _type_label(doc):
    return _TYPE_LABEL.get((doc.get("type") or "").strip(), (doc.get("type") or "").strip() or "Rule")


def _first_rin(doc):
    rins = doc.get("regulation_id_numbers") or []
    for r in rins:
        if isinstance(r, str) and r.strip():
            return r.strip()
    return ""


# --------------------------------------------------------------------------- #
# The funnel: relevance screen (cheap) then the card writer (expensive).       #
# --------------------------------------------------------------------------- #
SCREEN_SYSTEM = (
    "You are a triage filter for a Georgia civil-litigation and insurance-defense practice with a "
    "focus on trucking and motor-carrier cases. You are shown a FEDERAL AGENCY RULE (usually an "
    "FMCSA final rule) from the Federal Register. Decide whether it changes something such a "
    "practice would actually rely on: motor-carrier safety standards (hours of service, driver "
    "qualification / CDL, vehicle inspection and maintenance, drug and alcohol testing), carrier or "
    "broker liability, financial-responsibility / insurance minimums (49 CFR 387), hazardous-"
    "materials transport, or crash-data / recordkeeping standards that bear on negligence or "
    "spoliation. Be moderately strict: DROP purely administrative or technical rules -- registration "
    "and filing fees, civil-penalty inflation adjustments, ELD device technical specifications, "
    "information-collection notices, technical corrections, and agency IT/registry mechanics -- "
    "UNLESS they change a substantive duty or standard. Reply with ONLY a JSON object: "
    "{\"relevant\": true|false, \"areas\": [codes], \"reason\": \"<=15 words\"}. Valid area codes: "
    + AREA_CODES_STR + "."
)

WRITE_SYSTEM = (
    "You write for a Georgia civil-litigation and insurance-defense (trucking) audience of "
    "practicing lawyers. Given a federal agency rule from the Federal Register, write a tight, "
    "neutral, plain-English card: what duty or standard in the Code of Federal Regulations it "
    "changes, its effective date, and why a trucking or injury litigator should care -- for example, "
    "a new safety standard can anchor a negligence-per-se theory, or a financial-responsibility "
    "change moves the coverage available. If the document is a PROPOSED rule, say plainly that it is "
    "not yet binding. No hype, no editorializing. Ground every statement in the provided title, "
    "action, CFR references, and abstract -- do not invent CFR sections, effective dates, or dollar "
    "figures that are not present. Reply with ONLY a JSON object: {\"keep\": true|false, "
    "\"areas\": [codes], \"synopsis\": \"2-4 sentences\", \"impact\": \"one sentence, <=30 words\", "
    "\"effective_date\": \"YYYY-MM-DD or empty if not stated\"}. Set keep=false if, on a full read, "
    "the rule does not in fact affect the practice. Valid area codes: " + AREA_CODES_STR + "."
)


def _doc_brief(doc):
    """The compact text block both model tiers read: identity + CFR + dates + abstract."""
    parts = [
        "Agency: %s" % (agency_label(doc) or "?"),
        "Document type: %s" % _type_label(doc),
        "Title: %s" % (doc.get("title") or ""),
        "Action: %s" % (doc.get("action") or ""),
        "CFR: %s" % (cfr_label(doc) or "(none listed)"),
        "Published: %s" % (doc.get("publication_date") or ""),
        "Effective: %s" % (doc.get("effective_on") or "(not stated)"),
        "Abstract: %s" % (doc.get("abstract") or ""),
    ]
    return "\n".join(p for p in parts if p)


def screen_doc(doc, ai, model=None):
    """Cheap relevance gate. Returns (keep, areas, reason). Fail-open on a model/parse error:
    keep the rule (route it to the writer) rather than silently dropping a real regulation."""
    model = model or SCREEN_MODEL
    try:
        v = ai(_with_effort("reg_screen", {"model": model, "max_tokens": siteconfig.SCREEN_MAX_TOKENS,
                                           "system": SCREEN_SYSTEM,
                                           "messages": [{"role": "user", "content": _doc_brief(doc)}]}),
               "reg-screen")
    except Exception as e:
        _dbg("screen failed, keeping: %s" % e)
        return True, [], "screen-error-kept"
    keep = v.get("relevant") is True
    areas = [a for a in (v.get("areas") or []) if a in siteconfig.AREA_CODES]
    return keep, areas, str(v.get("reason") or "")[:120]


# Sentinel: a TRANSIENT writer failure (retry next run, do not record seen) vs a DEFINITIVE decline
# (the model read it and said no -- record seen so we never re-screen it). Same discipline as
# legislation.py: a bare None conflates the two.
WRITER_ERROR = object()


def _write_body(doc, model=None):
    """The Messages body for one card write. Shared by the synchronous write_card() and the batch
    path (batch.from_body), so both build byte-identical requests."""
    return _with_effort("reg_write", {"model": model or WRITE_MODEL, "max_tokens": 900, "system": WRITE_SYSTEM,
                                      "messages": [{"role": "user", "content": _doc_brief(doc)}]})


def _write_verdict(v):
    """Parse a writer response into a verdict: the dict on a keep, None on a DEFINITIVE decline (read
    it and said no, or an empty synopsis). Shared by the sync and batch paths."""
    if v.get("keep") is not True:
        return None
    if not str(v.get("synopsis") or "").strip():
        return None
    return v


def write_card(doc, ai, model=None):
    """The card writer. Returns a verdict dict on a keep, None on a DEFINITIVE decline, or the
    WRITER_ERROR sentinel on a transient model/parse error. Never a partial card."""
    try:
        v = ai(_write_body(doc, model), "reg-write")
    except Exception as e:
        _dbg("write failed: %s" % e)
        return WRITER_ERROR
    return _write_verdict(v)


def build_card(doc, verdict, today=None):
    """Assemble a regulation card from a Federal Register document and the writer verdict.
    Keyed on the immutable document_number."""
    today = (today or datetime.date.today()).isoformat()
    areas = [a for a in (verdict.get("areas") or []) if a in siteconfig.AREA_CODES]
    eff = str(verdict.get("effective_date") or "").strip()
    if not (len(eff) == 10 and eff[4] == "-" and eff[7] == "-"):
        # Fall back to the endpoint's own effective_on when the writer did not surface one.
        eff = str(doc.get("effective_on") or "").strip()
        if not (len(eff) == 10 and eff[4] == "-" and eff[7] == "-"):
            eff = ""
    return {
        "document_number": str(doc.get("document_number")),
        "agency": agency_label(doc),
        "type": _type_label(doc),
        "title": (doc.get("title") or "").strip(),
        "cfr": cfr_label(doc),
        "rin": _first_rin(doc),
        "action": (doc.get("action") or "").strip(),
        "publication_date": (doc.get("publication_date") or "").strip(),
        "effective_date": eff,
        "areas": areas,
        "synopsis": str(verdict.get("synopsis") or "").strip(),
        "impact": str(verdict.get("impact") or "").strip(),
        "url": (doc.get("html_url") or "").strip(),
        "first_seen": today,
    }


def drop_record(doc, stage, reason, ts):
    """One drop-log line for a rule the screen dropped or the writer declined. `brief` is the exact
    text that tier read, stored (as legislation.py's drop log stores it) so an audit judges the
    reason against the same evidence the model saw."""
    return {"ts": ts, "document_number": str(doc.get("document_number")),
            "title": (doc.get("title") or "")[:300], "agency": agency_label(doc),
            "stage": stage, "reason": reason, "brief": _doc_brief(doc)}


# --------------------------------------------------------------------------- #
# Orchestration.                                                              #
# --------------------------------------------------------------------------- #
def _since(today=None, lookback=None):
    today = today or datetime.date.today()
    lookback = LOOKBACK_DAYS if lookback is None else lookback
    return (today - datetime.timedelta(days=lookback)).isoformat()


def _with_effort(role, body):
    """`body` with `role`'s effort (siteconfig.MODEL_EFFORT) attached by update.with_effort, the
    one gate every Anthropic request goes through (no effort for Haiku 4.5 or an unconfirmed model).
    Imported lazily, like _default_ai, so importing this module stays cheap."""
    import update
    return update.with_effort(role, body)


def _default_ai(body, label="call"):
    """Default model seam: delegate to update.anthropic_json (same JSON contract). Imported lazily
    so this module imports cleanly with no ANTHROPIC_API_KEY and tests never pull update.py in."""
    import update
    return update.anthropic_json(body, label)


def _carry_cid(dn):
    """The batch custom_id for one rule: its document_number, which the Federal Register never
    reuses, restricted to the Batch API's ^[a-zA-Z0-9_-]{1,64}$."""
    return re.sub(r"[^A-Za-z0-9_-]", "", str(dn))[:64] or "x"


def _batch_verdict(res):
    """One batch result line -> write_card's verdict space (dict / None / WRITER_ERROR)."""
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


def _draft_cards(pending, deadline=None, book=None):
    """Write the cards for the screened-relevant rules in `pending` as ONE 50%-priced Message Batches
    job (REGULATION_BATCH), mirroring legislation._draft_cards. `pending` is a list of dicts each with
    `dn` (str document_number) and `doc`. Returns {dn: verdict|None|WRITER_ERROR}, the SAME verdict
    space write_card produces, so run()'s downstream (seen / card) logic does not branch. A batch
    still running at the deadline defers ALL (un-seen) and is CARRIED in `book`, so the next run
    collects it rather than paying again; a transport failure before submit defers ALL; a
    per-request error or unparseable body is that one rule's WRITER_ERROR."""
    import batch
    book = book if book is not None else watchbatch.CarryBook("regulations")
    reqs, items = [], {}
    for p in pending:
        cid = _carry_cid(p["dn"])
        items[cid] = {"dn": p["dn"], "pub": p["pub"], "doc": p["doc"], "areas": p.get("areas") or [],
                      "reason": p.get("reason") or ""}
        reqs.append(batch.from_body(cid, _write_body(p["doc"])))
    results = book.run(reqs, items, deadline, "regulation-write")
    if results is None:
        print("  ! regulation write batch deferred; %d draft(s) roll to next run" % len(pending),
              flush=True)
        return {p["dn"]: WRITER_ERROR for p in pending}
    return {p["dn"]: _batch_verdict(results.get(_carry_cid(p["dn"]))) for p in pending}


def _carried_writes(book, seen):
    """Collect the write batches earlier runs carried. Returns (carried, inflight, tally, ready):
    `carried` maps dn -> {"item", "verdict", "rec"} for each usable result on a rule still unseen;
    `inflight` is the set of dns in a batch still running; `tally` is {batch id: [applied,
    re-queued]}. A document_number is immutable, so the only checks are that the result is usable
    and that nothing has settled the rule since; anything else is re-queued (processed normally)."""
    ready, inflight_items = book.collect("regulation-write")
    inflight = {str(it.get("dn")) for it in inflight_items.values()}
    carried, tally = {}, {}
    for rec in ready:
        tally[rec["id"]] = [0, 0]
        for cid, item in rec["items"].items():
            dn = str(item.get("dn"))
            verdict = _batch_verdict(rec["results"].get(cid))
            if (verdict is WRITER_ERROR or cid != _carry_cid(dn) or dn in seen
                    or not isinstance(item.get("doc"), dict)):
                tally[rec["id"]][1] += 1
                continue
            carried[dn] = {"item": item, "verdict": verdict, "rec": rec["id"]}
    return carried, inflight, tally, ready


def run(fetch=None, ai=None, today=None, max_run=None, lookback=None, batch_enabled=False,
        drops=None, carry=None, budget=None):
    """Full funnel: fetch recent agency rules, screen, write. Returns (cards, notes, seen_updates).
    `seen_updates` maps document_number -> publication_date for every rule that reached a DEFINITIVE
    outcome (carded, or read and declined). A transient error leaves it absent so it retries next
    run. `drops`, if a list, receives a drop_record for each screen drop and writer decline, for
    main() to persist. Writes nothing itself. Fail-open throughout. No API key needed for the
    Federal Register.

    `carry` (watchbatch.CarryBook) and `budget` (watchbatch.Budget) work as in legislation.run: a
    carried write result is applied to exactly the rule it was written for, a rule still in a running
    batch is left alone, and the screen loop and batch wait stop before the step's limit."""
    book = carry if carry is not None else watchbatch.CarryBook("regulations")
    budget = budget if budget is not None else watchbatch.Budget()
    ai = ai or _default_ai
    max_run = MAX_RUN if max_run is None else max_run
    notes = []
    seen_updates = {}
    cards = []
    # A drop is seen for good (a document_number never returns), and its reason used to go only to
    # _dbg, which production never turns on: two FMCSA rules inside the screen's own keep categories
    # were dropped with no trace of why. Every drop is now collected here for REG_DROPS_PATH.
    drops = [] if drops is None else drops
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    seen = _load_seen()
    # Carried write batches first, so a rule whose card is already written is not screened again.
    carried, inflight, tally, ready = _carried_writes(book, seen)
    docs = fetch_documents(since=_since(today, lookback), fetch=fetch)
    fresh = new_documents(docs, seen)
    notes.append("REGULATION: %d document(s) in window, %d new." % (len(docs), len(fresh)))
    if not docs:
        # An empty window is USUALLY a genuinely quiet stretch -- but it is also exactly how a renamed
        # agency slug looks: the server-side filter matches nothing, indefinitely, with a green run.
        # Distinguish the two only when the window is empty (no extra call on a normal run): verify the
        # configured slugs against the Federal Register's own /agencies catalog and, if one has
        # drifted, surface a loud, specific note instead of a silent zero. Fail-open otherwise.
        bad = unknown_agency_slugs(fetch=fetch)
        if bad:
            notes.append("REGULATION: WARNING -- configured agency slug(s) not in the Federal "
                         "Register catalog: %s. A renamed/mistyped slug silently matches zero rules; "
                         "verify at %s" % (", ".join(bad), FR_AGENCIES_API))
    # Screened-relevant rules awaiting a card write, in window order. The write pass runs after the
    # screen loop -- one batch (batch_enabled) or a synchronous loop -- so both share the exact
    # downstream seen/card logic. max_run bounds the rules queued for a write.
    pending = []
    held = 0
    for d in fresh:
        dn, pub = str(d.get("document_number")), (d.get("publication_date") or "")
        # The carried result is checked before the in-flight one, as in legislation.run. A document
        # number names one immutable document, so a carried result for it is never stale: it is
        # applied below even when another carried batch for the same rule is still running.
        if dn in carried:
            continue                        # applied below, from the carried result
        if dn in inflight:
            held += 1                       # its write is still running in a carried batch
            continue
        if len(pending) >= max_run:
            notes.append("REGULATION: hit REGULATION_MAX=%d; remaining rules retry next run." % max_run)
            break
        if budget.low():
            notes.append("REGULATION: step time is running low; remaining rules retry next run.")
            break
        keep, areas, reason = screen_doc(d, ai)
        if not keep:
            _dbg("screen dropped %s: %s" % (dn, reason))
            drops.append(drop_record(d, "screen", reason, ts))
            seen_updates[dn] = pub
            continue
        pending.append({"dn": dn, "pub": pub, "doc": d, "areas": areas, "reason": reason})

    resumed = []
    for dn, c in carried.items():
        it = c["item"]
        tally[c["rec"]][0] += 1
        resumed.append(({"dn": dn, "pub": it.get("pub") or "", "doc": it["doc"],
                         "areas": it.get("areas") or [], "reason": it.get("reason") or ""}, c["verdict"]))
    for rec in ready:
        book.report(rec, *tally[rec["id"]])
    if held:
        notes.append("REGULATION: %d rule(s) still in a carried write batch; collected next run." % held)

    if batch_enabled and pending:
        notes.append("REGULATION: batching %d card write(s) (REGULATION_BATCH)." % len(pending))
        verdicts = _draft_cards(pending, deadline=budget.deadline(BATCH_SEC), book=book)
    else:
        verdicts = {}
        for p in pending:
            # Out of step time: un-seen, retry next run.
            verdicts[p["dn"]] = WRITER_ERROR if budget.low() else write_card(p["doc"], ai)

    for p, verdict in resumed + [(p, verdicts.get(p["dn"], WRITER_ERROR)) for p in pending]:
        dn, pub, d, areas = p["dn"], p["pub"], p["doc"], p["areas"]
        if verdict is WRITER_ERROR:
            continue
        if verdict is None:
            # The writer's schema has no reason field, so record the screen's reason for keeping
            # it: the disagreement between the tiers is what an audit needs to see.
            why = "writer declined; screen kept it: %s" % p["reason"]
            drops.append(drop_record(d, "writer", why, ts))
            seen_updates[dn] = pub
            continue
        if not verdict.get("areas") and areas:
            verdict["areas"] = areas
        cards.append(build_card(d, verdict, today=today))
        seen_updates[dn] = pub
    notes.append("REGULATION: drafted %d card(s)." % len(cards))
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


def save_seen(seen, today=None):
    import safeio
    today = (today or datetime.date.today()).isoformat()
    safeio.atomic_write_text(
        STATE_PATH,
        json.dumps({"seen": seen, "updated": today, "count": len(seen)},
                   ensure_ascii=False, indent=2) + "\n")


def append_log(rec, cap=2000):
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


def log_drops(records, cap=4000):
    """Append this run's drop records to REG_DROPS_PATH, one JSON line each.

    APPEND-ONLY, like legislation.log_drops, so the file can ride the review branch without
    conflicting the way the wholesale-rewritten opinions log did (#336). Each record is written once
    and never rewritten. Bounded; best-effort, since losing a log line must never fail a run that has
    already done its work. Returns the number of records written."""
    if not records:
        return 0
    import safeio
    try:
        lines = []
        try:
            with open(REG_DROPS_PATH, encoding="utf-8") as f:
                lines = [ln for ln in f.read().splitlines() if ln.strip()]
        except FileNotFoundError:
            pass
        for r in records:
            lines.append(json.dumps(r, ensure_ascii=False))
        safeio.atomic_write_text(REG_DROPS_PATH, "\n".join(lines[-cap:]) + "\n")
        return len(records)
    except Exception as e:
        _dbg("drop log append failed: %s" % e)
        return 0


def merge_cards(existing, new_cards):
    """Merge new cards into the existing list, keyed on document_number, preserving first_seen.
    Returns (merged, added, updated), newest publication_date first."""
    by_id = {}
    for c in existing:
        if isinstance(c, dict) and c.get("document_number"):
            by_id[str(c["document_number"])] = c
    added = updated = 0
    for c in new_cards:
        dn = str(c["document_number"])
        if dn in by_id:
            c = dict(c, first_seen=by_id[dn].get("first_seen") or c.get("first_seen"))
            updated += 1
        else:
            added += 1
        by_id[dn] = c
    merged = sorted(by_id.values(),
                    key=lambda c: (c.get("publication_date") or "", str(c.get("document_number") or "")),
                    reverse=True)
    return merged, added, updated


def _pr_body(added, updated, cards):
    lines = ["## Federal Regulatory Watch: new agency rules", "",
             "The watch found federal agency rules (FMCSA and kin) relevant to a Georgia trucking / "
             "civil-litigation practice. **Every card is held for your review** — nothing publishes "
             "on the machine alone. Read each against the Federal Register document, edit "
             "`regulations.json` on this branch if needed, and merge to publish.", "",
             "| Agency | Type | CFR | Rule |", "|---|---|---|---|"]
    for c in cards:
        lines.append("| %s | %s | %s | [%s](%s) |" % (
            c.get("agency") or "?", c.get("type") or "?", c.get("cfr") or "—",
            (c.get("title") or "")[:80], c.get("url") or ""))
    lines += ["", "%d new, %d updated." % (added, updated), "",
              "_AI-drafted summaries; the Federal Register document is the authority._"]
    return "\n".join(lines) + "\n"


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    apply = "--apply" in argv
    drops = []
    book = watchbatch.CarryBook.load("regulations", persist=apply)
    cards, notes, seen_updates = run(batch_enabled=REGULATION_BATCH, drops=drops, carry=book,
                                     budget=watchbatch.Budget.for_step("regulations"))
    for n in notes:
        print(n)

    if apply:
        existing = load_cards()
        merged, added, updated = merge_cards(existing, cards)
        seen = _load_seen()
        seen.update(seen_updates)
        content_changed = bool(added or updated)
        if content_changed:
            save_cards(merged)
        save_seen(seen)
        book.save()
        # Only beside the seen marks they explain: each drop is then logged exactly once, and a dry
        # run (which saves no seen state and re-screens next time) writes no record either.
        if log_drops(drops):
            _dbg("recorded %d drop(s) to %s" % (len(drops), os.path.basename(REG_DROPS_PATH)))
        append_log({"cards": len(cards), "added": added, "updated": updated,
                    "seen_total": len(seen), "notes": notes})
        if content_changed:
            import safeio
            safeio.atomic_write_text(os.path.join(REPO, "scripts", "pr_body_regulations.md"),
                                     _pr_body(added, updated, cards))
        print("REGULATION_CONTENT_CHANGED=%s" % ("1" if content_changed else "0"))
        print("REGULATION: %d added, %d updated; %d docs tracked." % (added, updated, len(seen)))

    if as_json:
        print(json.dumps(cards, ensure_ascii=False, indent=2))
    elif not apply:
        for c in cards:
            print("  %-8s %-12s %-16s %s" % (c["agency"], c["type"], c["cfr"] or "-",
                                             (c["title"] or "")[:60]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
