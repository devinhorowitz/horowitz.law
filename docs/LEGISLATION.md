# Legislative Watch

The appellate watch reads decisions. This reads **statutes** — it watches the Georgia General
Assembly for bills that *became law* (signed by the Governor, or allowed to become law without
signature) and vetoes, and drafts a plain-language card for the ones that touch a
personal-injury / insurance-defense / civil-litigation practice. It is a sibling pipeline to the
opinion funnel, deliberately built to reuse its shape rather than duplicate it.

## Why statutes are a different beast (and a different source)

Case law, regulations, and statutes are three different watches, not one:

- **Statutes** — the General Assembly (and, rarely for this practice, Congress). The trigger is
  *enactment*: signed, or became law without signature. This is what v1 covers, for Georgia.
- **Agency regulations** — e.g. **FMCSA** rulemaking, which lives in the **Federal Register**
  (49 CFR 350–399), not in any legislature. A different source (the Federal Register API), a
  different cadence — **now shipped** as a sibling watch (`scripts/regulations.py`), rendered in
  its own "Federal regulations" section of the /legislation page. See below.
- **Court rules** — the **FRCP / FRE / FRAP**, which change through the Rules Enabling Act on a slow
  annual cycle (amendments take effect December 1) and are published by uscourts.gov, not enacted as
  ordinary statutes. **Now shipped** as the lightest-touch watch (`scripts/courtrules.py`), by
  resilient AI *extraction* over the page text rather than fragile scraping. See below.

Congress matters to this practice mainly through a handful of statutes — the **FAAAA**
preemption that governs motor-carrier claims, the statutes that authorize FMCSA, the federal
jurisdiction statutes (diversity, removal, CAFA) — and those ride the *same* funnel as Georgia
with `LEGISLATION_STATES=GA,US`. Georgia is the curated core, screened permissively; the federal
overlay is screened **strictly** (default DROP), because almost all enacted federal law
(appropriations, the NDAA, foreign affairs) is irrelevant and only a narrow set reaches a state
civil practice. This is exactly the core-plus-federal shape the opinion feed already has. Note the
federal *legislative* surface relevant here is genuinely thin — the federal *regulatory* surface
(FMCSA) is the part that actually moves, and that is a Federal Register job (above), not this one.

## The data-source unlock: LegiScan

There is no clean, free, machine-readable "enacted Georgia statutes" feed from the state;
legis.ga.gov sits behind the same class of WAF that already blocks the Court of Appeals docket
(see `official_ga.py`). **LegiScan** (legiscan.com) is the unlock: it normalizes all 50 states'
and Congress's legislation into one JSON API with a **normalized status enum**, so Georgia's
"signed" and "became law without signature" both collapse onto a single value we can filter on —
we do not have to parse each bill's constitutional timing ourselves.

```
LegiScan bill.status:
  1 Introduced   2 Engrossed   3 Enrolled   4 Passed/enacted   5 Vetoed   6 Failed/dead
```

We card **4 (became law)** and **5 (vetoed)** — a vetoed tort bill is news to this audience too —
and skip everything below. `status_date` is the enactment/veto date. Each bill carries a
`change_hash`, so a run only re-fetches a bill's detail when it actually moved: a scan that finds
nothing new costs a **single master-list call**.

The API is RPC-style: `https://api.legiscan.com/?key=KEY&op=OP&...`. We use `getSessionList`
(find the live Georgia biennium), `getMasterList` (per-session bill summaries with status +
change_hash), and `getBill` (full detail for a survivor). A free key enables all three.

## The funnel (mirrors the opinion pipeline)

`scripts/legislation.py`, standard library only, with the same discipline as `update.py`:
**network and model calls are injectable seams** (`fetch=`, `ai=`) so the whole thing is
unit-testable with no network and no key, and everything **fails open** — no key, a LegiScan
outage, or a model error yields an empty run and a logged note, never a crash and never a false
card.

1. **Discover** — `getSessionList` → the sessions covering the live two-year term; `getMasterList`
   per session → the enacted/vetoed bills whose `change_hash` moved since `legislation_state.json`
   last recorded them.
2. **Screen (cheap, Haiku)** — reads number + title + description and drops the bulk
   (appropriations, licensing boards, local/special acts, criminal-only, elections). **Fails
   open**: a model error keeps the bill for the writer rather than dropping a real law.
2b. **Recall-check the drops (stronger model)** — every screen drop is recorded and re-read against
   the screen's own bar; a suspect drop is escalated to the writer in the same run. See
   [The recall check](#the-recall-check-over-screen-drops) — this is the one place a single cheap
   roll used to be both final and permanent.
3. **Detail** — `getBill` for each survivor (title, description, progress, `state_link`).
4. **Write (Opus)** — a tight, neutral, plain-English card: what the law changes and why a civil
   litigator should care, grounded in the provided text (no invented code sections or dollar
   figures). **Fails closed**: a decline or an error yields no card, never a partial one. This
   Opus pass is **batched** through the 50%-priced Message Batches API (`LEGISLATION_BATCH`, default
   on) — one job per run, mirroring the opinion funnel's `OPINIONS_BATCH`; the cheap Haiku screen
   stays synchronous. A whole-batch timeout or transport failure defers the writes to the next run
   (the survivors stay un-seen); `LEGISLATION_BATCH=0` is the instant synchronous rollback. The
   regulations watch batches its writes the same way (`REGULATION_BATCH`) and the court-rules watch
   batches its page extraction (`COURTRULES_BATCH`) — all default on, since the 50% discount is
   unconditional and this weekly subsystem is latency-tolerant.
5. **Card** — assembled and keyed on LegiScan `bill_id` (unique, stable, the permalink slug).

Practice areas reuse `siteconfig.AREA_CODES` (the opinion taxonomy transfers cleanly: tort reform →
`damages`/`procedure`, trucking → `auto`, and so on), so the same filters and RSS categories serve
both watches.

## The recall check over screen drops

The screen is one Haiku roll per bill, and its verdict used to be **final and permanent**. A dropped
bill was written to `seen` with its `change_hash`, and `enacted_candidates` never re-screens a bill
whose hash has not moved — which an enacted bill's never does. The reason went to `_dbg`, printed
only under `LEGISLATION_DEBUG=1`. So one bad roll removed a law from the feed forever, leaving no
trace anywhere.

### The miss that produced this

HB945 (2026) amends Title 7 to authorise holds on eligible adults' accounts for suspected financial
exploitation **and** adds cease-and-desist procedures against unregistered litigation financiers, a
judicial-review path for Department decisions, and registrant disclosure duties.

| Run | Verdict |
|---|---|
| 2026-09-13 | carded |
| 2026-09-17 | **dropped** |

Same bill, same `change_hash` `1ea86c7e5c71103ba59778b541e8bb45`, opposite verdicts. The second is
the one that would have stood, and it contradicts the Georgia screen's own instruction — *"Be
PERMISSIVE … DROP only what is clearly unrelated"* — for a bill whose caption says "litigation
finance". It surfaced only because a stale review branch forced two passes over the same bill and
the two could be compared; nothing in the watch would have noticed, then or later.

### What it does

- **Records every drop** — `legislation_rejections.jsonl`, one append-only record per screened-out
  bill: identity, the screen's `reason`, and `brief`, the exact text the screen read. Storing the
  brief is deliberate: the opinions funnel learned that auditing a reason against a *narrower*
  haystack than the model saw produces findings nobody can check (46 of them, all unverifiable).
- **Audits the decision, not the bill** — `_recall_system` asks only whether the stated reason
  clears the bar the screen was given. Re-asking "is this bill relevant" with a bigger model would
  inherit the same coin flip. For Georgia that bar is one-sided, so the burden sits on the drop: a
  reason that merely fails to establish relevance is not enough. The federal overlay keeps its own
  stricter bar, where the default really is drop.
- **Escalates a suspect to the writer, in the same run** — not to a report, not to next week. The
  writer is the final editor, reads the full detail, and can still decline. That is what makes a
  suspect *terminate*: it gets a definitive verdict this run either way, so a bill is never both
  dropped and locked out. Escalations respect `LEGISLATION_MAX`, and anything over the cap is left
  un-seen so it returns next run rather than vanishing.
- **Treats a failed audit as no audit** — a model or parse error (or a reply with no boolean
  verdict) is logged `recall: "error"` with the cause in `recall_error`, counted as failed, and left
  un-seen so the bill is re-screened next run; it used to be logged `ok` and locked in `seen`. It is
  not escalated, since a broken auditor must not manufacture writer calls, but after
  `RECALL_MAX_FAILS` (3) failed audits of the same `bill_id` + `change_hash`, counted off this log,
  the writer decides it. A `ConfigError` (bad key, no credit, retired model) stops the pass and
  leaves every remaining drop un-seen.

`LEGISLATION_RECALL=0` disables it and restores the prior behaviour exactly;
`LEGISLATION_RECALL_MODEL` overrides the auditor (default: the write model).

### Why this log may ride the review PR when the opinions one may not

`log_drops` **appends**. The opinions rejection log is rewritten wholesale so a later pass can
annotate a record in place, and in September 2026 that put a point-in-time snapshot on a review
branch which the 4-hourly funnel then conflicted with (#336, fixed in #339 by pushing it straight to
main). Here the audit runs in the same run as the drop, so each record is written once already
carrying its verdict and nothing ever rewrites it. An append merges; a wholesale rewrite does not.

### What it is not

It does not cover bills the screen never reached. `LEGISLATION_SCREEN_MAX` bounds screens per run,
so a backlog drains over successive Sundays and an unscreened bill stays un-seen — correctly, since
nothing has judged it. The recall check answers for decisions that were *made*, which is where the
silent, permanent loss lived.

## Trust model: no auto-publish

The opinion pipeline has a machine-verified auto lane. **Legislation does not.** Enactments are
low-volume (a few dozen relevant Georgia bills a year, trickling in near session end) and
high-consequence — a wrong statute card is worse than a late one — so v1 routes **every** relevant
bill to a human to confirm before publish. There is no path by which a legislation card reaches the
public page without a person merging it. That is deliberate and matches the appellate trust model's
spirit: auto-publish only what is both high-volume and cheaply machine-verifiable, which enacted
statutes are not.

## Card schema (`legislation.json`)

Keyed on `bill_id`. One object per bill:

| field | meaning |
|---|---|
| `bill_id` | LegiScan bill id — unique key and permalink slug. Never changes. |
| `state` | `GA` (or `US` for the optional federal watch). |
| `number` | `SB 68`, `HB 900`, … |
| `title` | the bill's official title. |
| `status` | normalized: `enacted` or `vetoed`. |
| `status_date` | enactment / veto date (`YYYY-MM-DD`). |
| `effective_date` | when it takes effect, if the text states it; else empty. |
| `areas` | practice-area codes from `siteconfig.AREA_CODES`. |
| `synopsis` | 2–4 sentence plain-English summary of what changed. |
| `impact` | one-line relevance to a civil practice. |
| `url` | LegiScan bill page. `state_link` | the state's own page. |
| `change_hash` | LegiScan change_hash at card time — drives cheap re-scan. |
| `first_seen` | discovery date; preserved across later amendments. |

`merge_cards` keys on `bill_id`: a re-carded bill (its `change_hash` moved — an amendment, a
correction) replaces its card but keeps the original `first_seen`.

### Respecting LegiScan's cache (the timing guard)

LegiScan's API manual publishes a **minimum data-change resolution** per operation — the fastest
rate at which that operation's data can actually change: `getSessionList` **daily**, `getMasterList`
**hourly**, `getBill` **every 3 hours**. Poll faster than that and LegiScan serves the same cached
JSON but **still debits a query** against the 30,000/month quota (it flags these on the API-status
page as "cache hits"). The weekly cadence never trips this, but a manual re-trigger or a tightened
schedule could — so the watch is defensively compliant rather than merely usually-compliant.

`legislation_state.json` therefore records, alongside `seen`, a **`polls`** map (`session:<STATE>`
and `master:<session_id>` → last-poll timestamp) and a small **`sessioncache`** (the raw session
list per state). Before each call `discover` checks the window: inside it, `getSessionList` is
skipped and the cached session list reused, and `getMasterList` is skipped for that session (nothing
can have changed), so a re-run inside the window makes **zero** LegiScan calls. `getBill` needs no
timer — `change_hash` already stops it re-fetching an unmoved bill. The guard **fails open**: a
missing or unparseable timestamp (or a future one, from clock skew) reads as stale and polls, so the
worst case is the old always-poll behavior, never a missed update. The windows are tunable via
`LEGISCAN_SESSIONLIST_MIN` and `LEGISCAN_MASTERLIST_MIN` (seconds).

## The FMCSA regulatory watch (a sibling source)

`scripts/regulations.py` watches **agency rulemaking**, not statutes: FMCSA (and, by config, kindred
agencies like NHTSA/PHMSA) **final rules** in the Federal Register — the regulatory analog of a
statute that became law. The source is the **Federal Register API** (federalregister.gov), which is
**public and keyless** — no secret to add. It filters to the agency and to final rules, reads the
abstract + CFR references the endpoint already returns (so a run is a single paginated fetch, no
per-document call), and runs the same cheapest-first funnel. A Federal Register document is
**immutable** once published, so `seen` is just a set of processed `document_number`s (no
change_hash). The relevance screen is moderately strict: it keeps substantive safety, liability, and
financial-responsibility (insurance) rules and drops fee/technical/administrative ones. Every screen
drop and writer decline is recorded in `regulations_rejections.jsonl` — append-only, one record each:
document number, title, agency, `stage` (`screen` or `writer`), `reason`, and `brief`, the exact text
the model read — written on `--apply` beside the seen mark it explains, so a dropped rule can be
audited after the fact.

Regulation cards render in a **"Federal regulations"** section of the same /legislation page (with
their own `regulations.xml` feed), because statutes and regulations are the two halves of "law that
moved" for this practice. The card schema keys on `document_number` and carries the agency, rule
type (Final/Proposed), CFR references, RIN, and effective date.

## The court-rules watch (the lightest-touch source)

`scripts/courtrules.py` watches amendments to the **Federal Rules** — Civil Procedure, Evidence,
Appellate Procedure, Bankruptcy — which are neither statutes nor agency regulations: they change
through the Rules Enabling Act (28 U.S.C. § 2072), adopted by the Supreme Court by about May 1 and
effective the following **December 1**. The source is **uscourts.gov** (keyless), a web page rather
than an API, so the design trades cleverness for resilience:

- It reads each page as **text** and hands it to the model to **extract** the amendments (rule,
  summary, status, effective date), rather than scraping a CSS structure that breaks on a redesign.
- It **content-hashes** each page; an unchanged page skips the model call entirely, so a run costs
  one cheap fetch until the rules actually move.
- It **fails open** and holds every card for a human, like the others.

Cards render in a **"Court rules"** section of the /legislation page. There is deliberately **no
separate feed** here — at a handful of items a year, the page section is the right surface. The card
keys on a stable synthetic id (`rule_set|rule|effective_date`) and carries the rule set, rule number,
status (pending/effective), and effective date.

## The email digest (opt-in, separate from opinions)

Beyond the RSS feeds and the page, subscribers can get a **weekly "Legislative & Regulatory Watch"
email** — a *separate* Resend broadcast from the Georgia Appellate Watch opinions digest, with its
own audience, Topic, and unsubscribe. It is sent **only in weeks with new
cards** (a quiet week sends nothing), built by `scripts/digest.py` (`send_legislation_digest`) from
the four card files (`legislation.json`, `regulations.json`, `courtrules.json`, `ethics.json`),
folding every stream into one email.

The `/subscribe` page carries a **"legislation & regulations"** checkbox. It rides the existing
`area` field, but `confirm.js` handles it apart from the practice areas: ticking it adds the contact
to the watch's own Segment and opts them into its Topic, on top of whatever else they chose. The two
ids live in `scripts/siteconfig.py` (for the send) and `wrangler.toml` (for the subscribe Function),
and `check_site.py` fails if the copies differ. `siteconfig.LEGISLATION_DIGEST` says whether the
email is meant to send; an empty id while it is on is a fault the digest run warns about, not an off
switch. MAINTENANCE.md, "The Legislative & Regulatory Watch email", has the history.

## The workflow

`.github/workflows/legislation.yml` — one **Legislative & Regulatory Watch** job — runs weekly
(Sundays) under Harden-Runner block mode with `api.legiscan.com`, `www.federalregister.gov`,
`www.uscourts.gov`, `www.gabar.org`, `api.anthropic.com`, and the install/GitHub hosts on its
allowlist. It runs all four watches, renders once, and mirrors the opinion pipeline's commit model:

- **New/updated cards in any watch** → re-render the shared page + both feeds and open (or update)
  the one `bot/legislation-review` PR (a combined body) for a person to confirm. Merge to publish;
  edit `legislation.json` / `regulations.json` / `courtrules.json` / `ethics.json` on the branch
  to correct.
- **Nothing new** → commit only the advanced seen-state and run logs straight to `main` with
  `[skip ci]`.

### Time budget and carried batches

Each watch's Opus pass is one Anthropic Message Batch. Batch latency runs from minutes to over an
hour. On 2026-09-27 (run 36318024609) two slow batches together ran past the old 60-minute job
timeout. The run was killed before anything was saved, and the paid statutes batch was recorded
nowhere. The run is now organized so that no watch can cost the others their work:

- **One step per watch.** Each watch has its own step and its own `timeout-minutes`, set from
  `siteconfig.WATCH_STEP_MIN` (statutes 40, regulations 10, court rules 15, ethics 12).
  - The job timeout is 90 minutes (`WATCH_JOB_TIMEOUT_MIN`). It covers all four watch steps, plus
    setup, plus a reserve for saving the run.
  - Every later step runs `if: !cancelled()`. If a watch fails or times out, the later watches, the
    bookkeeping, render and the review PR still run, and the failure report still fires.
  - Those steps also require the setup gate (`steps.setup.outputs.ok`, set by a marker step after
    checkout, setup-python and the pip install). If setup fails, nothing after it runs except the
    failure report.
  - Render and the review PR run only if the bookkeeping step succeeded. If its push fails twice,
    its commit exists only on the runner, and `create-pull-request` would otherwise carry that
    unpushed commit into the review branch.
  - **Save carried batches** runs `if: always()` on every non-dry run that got through setup, so it
    runs even when the job timeout cancels the run and every `!cancelled()` step is skipped. It
    commits `watch_batches.json` alone onto the freshly fetched tip of the branch (`main` on a
    scheduled run) with git plumbing, never any other file or local commit. It merges rather than
    overwrites: it starts from the remote file and adds only the local carries whose batch id the
    remote lacks (the batches submitted this run), and never removes a remote carry. The local
    file has already dropped the ended carries this run consumed, and their outputs reach `main`
    only with the bookkeeping or the review PR; if the run was cancelled or the bookkeeping failed,
    removing them would lose paid results. When nothing is new (the normal case, after the
    bookkeeping) it does nothing.
  - `scripts/test_watchbatch.py` checks the YAML against these numbers. It also evaluates the `if:`
    conditions against a failed watch.
- **Batch waits fit the step's budget** (`scripts/watchbatch.py`, `Budget`). A watch waits on its
  batch until its own `*_BATCH_SEC` runs out or until 150 seconds before its step limit, whichever
  comes first. The synchronous screen and recall loops also stop starting model calls when the step
  is nearly out of time. Anything they leave is unseen and retried next run.
- **Carrying a deferred batch.** A batch still running at its deadline is not abandoned. Its id goes
  to `watch_batches.json` at submit time, before the wait begins, so the record survives a killed
  step. The record also holds the time and exactly which item each `custom_id` stands for:
  - statutes: the bill at one `change_hash`;
  - regulations: the Federal Register document number;
  - court rules and ethics: the page URL and the hash of the text sent. These used to be list
    indexes (`cr-0`).

  The covered items stay unseen. The next run collects the carry before it does anything else.
  A carry is dropped only when the API says the batch is gone (HTTP 404, or a 400 naming the batch
  id invalid). A 401/403/429, any other 4xx, a 5xx or a network error keeps it for the next run;
  the age limit below still bounds it.
- **Applying collected results.** A result is applied only to the exact item its id recorded, only
  when this run has read that item at the same version (a bill's current `change_hash`, a page's
  current text hash), and only while nothing has settled that item since. A result is never
  substituted for different current work.
  - The carried results are matched before the in-flight check. A result for an older version is
    discarded with a log line (`discarding carried result for bill …`) even when a newer write for
    the same bill is still running in another carried batch.
  - A result whose item this run could not read (a bill discovery did not list, a page that did not
    fetch or failed its marker check) is neither applied nor discarded: it **stays carried** under
    its original batch id and timestamp, and the next run tries it again.
  - Past the card or screen cap, statutes discovery goes on to the remaining jurisdictions only to
    match carried results (a master list costs no model call). Past the step's time budget it
    stops: the remaining jurisdictions are not fetched, and their carried results stay carried.
  - A bill listed more than once in one run (it can appear in more than one watched session) is
    handled once, at its newest listing (latest last-action and status date). A carried result
    applies only if it was written at that listing's hash, so one run never yields both a fresh
    card and a carried card for the same bill.
  - Any other result is **re-queued**, meaning the item goes through the normal pass again. This
    covers an expired, errored or unparseable result, a bill that moved after the batch was sent,
    and a page whose text changed.
  - A batch that is still running keeps its items out of this run.
  - A carry older than 25 days (`WATCH_CARRY_MAX_AGE_DAYS`) is dropped with a log line, because
    Anthropic keeps batch results for 29 days.
  - The log shows `. carrying N batch(es) to next run: …` and
    `. collected carried batch … (k results applied, j re-queued[, m kept carried])`.
- **`watch_batches.json` always goes to `main`,** even on a run that opens the review PR. The next
  run starts from `main`, and a carry left on the unmerged review branch would be paid for again. A
  carry never publishes anything by itself: the cards it produces go to review like any others.

A manual dispatch defaults to `dry_run` (prints the drafted cards, writes nothing). The other three
watches need no source key, so they work without `LEGISCAN_API_KEY`.

## Running it

The watch is live (paused with everything else while `siteconfig.DORMANT` is set). The statute half
needs the `LEGISCAN_API_KEY` secret (Settings → Secrets and variables → Actions; a free key from
legiscan.com/legiscan); without it that half is a clean no-op. The `ANTHROPIC_API_KEY` secret the
opinion pipeline uses is reused here.

Preview it by hand (needs both keys):

```
LEGISCAN_API_KEY=... ANTHROPIC_API_KEY=... python scripts/legislation.py --json
```

Optional repo Variables tune it without editing code: `LEGISLATION_STATES` (default `GA,US` — a
comma list of LegiScan jurisdictions; set to `GA` to drop the federal overlay), `LEGISLATION_MAX`,
`REGULATION_AGENCIES`, `COURTRULES_URLS` and `ETHICS_URLS`. The models are pinned in the scripts;
`LEGISLATION_MODEL`, `LEGISLATION_SCREEN_MODEL` and the LegiScan cache-window guards
`LEGISCAN_SESSIONLIST_MIN` / `LEGISCAN_MASTERLIST_MIN` (seconds; default 86400 / 3600) are
environment overrides for a local run.

## Status

- **Shipped:** the core funnel (`scripts/legislation.py`) and its hermetic tests
  (`scripts/test_legislation.py`); the public `/legislation` page and `legislation.xml` feed
  (rendered by `scripts/render.py`, registered in `siteconfig.PAGES` and `check_site.py`, covered
  by the CI idempotency and CSP/hashed-asset guards); and the weekly `legislation.yml` workflow with its
  review-PR wiring; and the **federal statute overlay** (`LEGISLATION_STATES=GA,US`) — the FAAAA /
  motor-carrier and federal-jurisdiction statutes that reach a Georgia practice, screened strictly,
  rendered with a `U.S.` jurisdiction label beside the Georgia core on the same page.
- **Shipped (regulations):** the **FMCSA regulatory watch** (`scripts/regulations.py` +
  `test_regulations.py`) — Federal Register final rules in 49 CFR, keyless, rendered in the
  "Federal regulations" section with its own `regulations.xml` feed, run by the same weekly workflow.
- **Shipped (court rules):** the **FRCP/FRE court-rules watch** (`scripts/courtrules.py` +
  `test_courtrules.py`) — Federal Rules amendments extracted from uscourts.gov, rendered in the
  "Court rules" section, run by the same weekly workflow.
- **Shipped (ethics):** the **Formal Advisory Opinion watch** (`scripts/ethics.py` +
  `test_ethics.py`) — State Bar of Georgia FAOs on the Rules of Professional Conduct, extracted
  from gabar.org, rendered in the "Ethics opinions" section, run by the same weekly workflow.
  It exists because these reach the practice through no other channel: they are **not indexed on
  CourtListener** (searched 2025–2026, Georgia court and then all courts — no Georgia FAO), and
  the opinions funnel excludes "attorney discipline or bar admission" at all three gates, which
  is right for a disbarment and wrong for an opinion about a duty every litigator owes. FAO 24-1
  (supervising vendors that obtain medical records, Rule 5.3) was filed with the Court
  2025-09-05, acted on around 2026-08-12, and invisible to this repo throughout.

  Two design points differ from the sibling watches, both deliberate. **Identity is the parsed
  opinion number**, not a hash of the extractor's wording — court rules shipped the opposite and
  FRE 707 reached three cards on the public page. And **a card updates**: an FAO's life is
  proposed → pending with the Court → approved, so a known opinion is re-carded and merged, with
  a change counted only when a meaningful field actually differs (a moved source URL is not news).

- **Later:** additional regulatory agencies (NHTSA vehicle-safety, PHMSA hazmat) — one entry in the
  `REGULATION_AGENCIES` Variable each; and additional court-rule source pages via `COURTRULES_URLS`.

## The writer never sees the bill

`_bill_brief` is explicit that it does not fetch bill text: the writer gets a **title** and
**LegiScan's description**, and that is all. Everything downstream has to be read in that light.

HB625 is what happens when it is not. The card said the bill *"does not identify the appointing
authority, the length of the initial term, or the specific compensation figure."* The Act names two
of the three — appointment by the Governor, terms expiring 2026-12-31 — and it adds **two**
judgeships where the singular caption (*"provide additional judge"*) implied one.

Two failures, and the second is the worse one:

- **A count taken from a caption.** Captions are abbreviated and frequently singular where the act
  is plural. The prompt now forbids taking a number from the title alone, and extends the
  don't-invent list from code sections, dates and dollar figures to **counts and quantities**.
- **A gap attributed to a document the writer never read.** This is the dangerous shape, and it is
  the same one the opinion screen had: asserting something about an unread source. It is worse here
  because a reported gap *reads as candour* — the summary appears to be disclosing its own limits,
  so it leaves the reader more confident rather than less.

The prompt now states plainly what the writer is shown, forbids characterizing what the bill does or
does not contain, and says a detail it was not given is one to **omit**, not to report as missing.
The old wording invited the failure: it said *"if the text does not make a detail clear, say so"* —
conflating the provided description with the statute — and promised a `keep=false` decision made
*"on a full read"* that never happens. Both are gone.

### The lint, and what calibrating it showed

`unsourced_silence_claim` flags a synopsis that reports the **bill** as silent. Calibrated against
the live cards, which turned out to split cleanly and supply the discriminator:

| Attribution | Cards | Verdict |
|---|---|---|
| *"the provided title and description do not specify"*, *"The text supplied does not identify"* | HB295, HB185, HB94, HB179, HB268 | **Honest** — that is what it read. Kept. |
| *"**The bill text** does not specify"* | HB339, HB114 | **Flagged** — a claim about an unread document |

So the flag turns on *what the silence is pinned to*, not on the silence itself. Substantive
negation — *"the act does not apply to ride share drivers"* — is the point of many of these cards
and is never flagged.

The flag surfaces in the review PR body, above the sign-off line, because a gap reported as a gap is
the least likely thing to catch the eye unaided. Two cards already published (HB339, HB114) carry
the shape and are worth a look on their own schedule; the lint is advisory and changes nothing about
what the pipeline publishes.
