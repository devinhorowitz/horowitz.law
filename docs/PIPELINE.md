# Georgia Appellate Watch: self-publishing pipeline

A GitHub Actions job runs every four hours, checks CourtListener for new appellate
opinions across eight courts, filters them for an insurance-defense and civil-litigation
audience, drafts a short synopsis in the house style, and publishes. It runs in two lanes.
A clean, additive card -- a new opinion that touches no existing card and trips no guard --
is machine-verified and published straight to `main` with no human step. A card that would
overrule or modify an existing card, or that a guard flags (low confidence, a check that
could not run, a citation that should not be there), is held in a single bundled review PR
for a person to merge or veto. Cloudflare Pages deploys on every push to `main`.

Read the trust model below before assuming a card on the site was seen by a human. Most
were not.

> **Layout.** The deployed site lives in `public/` (Cloudflare's `pages_build_output_dir`).
> Where this doc names a rendered/served file by basename -- `opinions.html`, `archive.html`,
> `sitemap.xml`, the `/o/` permalinks -- it means the file under `public/`. Pipeline data
> (`opinions.json`, `opinions_state.json`, the logs), the scripts, and `functions/` stay at
> the repo root; `functions/` must NOT move into `public/` (Cloudflare requirement).

## Trust model

This is the single most important fact about the system, and it changed with the two-lane
design: **a card published in the auto lane may never have passed human eyes.** The site once
had one gate -- every card was human-verified before publish. Now the auto lane is
*machine*-verified before publish, and only a flagged or unverifiable card reaches a person.

What "machine-verified" means for an auto card: it cleared the Tier 1 screen, the Tier 2
full-read triage, the Opus summarizer, and the post-summary guards (self-citation, a
disposition it could actually state, a cross-check against the opinion text, completeness).
Those guards **fail closed** -- anything they cannot verify (a check that errored, opinion
text that would not load) is treated as a failure and routed to the review lane, not
published -- and anything that would overrule or modify an existing card is held the same
way. That is deliberate and correct.

The residual exposure is narrow and specific: a fluent, confident, *wrong* card that clears
both the screen and the guards and publishes with no human. For a tool consulted at drafting
time, a card that looks right and is not is the worst failure mode -- worse than a late card
or a missing one. Three things make it tolerable for a solo curator, and none removes it: the
changes ledger (`/changes`) records every later correction, so a bad card leaves a trail; the
daily maintenance job re-validates a rotating slice of already-published cards against their
opinion text; and every card is hand-editable in `opinions.json` (see "Editing content by
hand"). Every card also carries the prototype banner and the per-card "verify against the
opinion before relying" line; keep both in place while these are AI-drafted summaries on a public
page under your name.

### The Fable senior review of held cases

There is a second machine layer, and it can *reduce* the human queue. When a card is held, the
most capable model -- **Claude Fable 5** -- adjudicates the flag against the actual opinion text
(`scripts/fable_review.py`). It runs in one of three modes (`OPINIONS_FABLE_REVIEW`):

- `off` -- no Fable step.
- `advisory` -- Fable assesses every held case and its verdict + recommendation (accept/veto/
  decline) is attached to the review PR, but it clears nothing; every held card still waits for you.
- `clear` (current default) -- in addition, Fable **auto-publishes** a held card it is highly
  confident is a false positive, moving it from the review lane to the auto lane.

This is a deliberate extension of the trust model: in `clear` mode, **a card that a guard held can
be published without human eyes if Fable clears it.** It is fail-closed and narrow. A clear
requires the full triple -- `is_false_positive` AND `high` confidence AND an `accept`
recommendation -- on adequate opinion text; any error, thin text, lesser confidence, or a
`veto`/`decline` recommendation leaves the card held. Fable can only ever *reduce* holds, never add
a publish on doubt. Overrule/modify holds are effectively never cleared, because Fable is told not
to clear one unless the text makes plain it does not change existing law -- a bar it rarely clears.

Every Fable verdict is logged to `opinions_fable_review.jsonl` (bounded), and an auto-cleared card's
publish PR records that it was Fable-cleared and why, so nothing clears invisibly. To watch Fable's
judgment before trusting it, set the `OPINIONS_FABLE_REVIEW` repository Variable to `advisory`; to
turn it off, `off`. `opinions.yml` passes the Variable through and defaults it to `clear`; run
anywhere else, `update.py` defaults to `off`.

If you maintain this: do not assume a card on the site was reviewed by a person -- most were not,
and in `clear` mode even some *held* cards were resolved by Fable, not you. Raise the bar -- route
everything to a human -- by setting `OPINIONS_FABLE_REVIEW=advisory` (Fable still advises, clears
nothing) or `off`, by making the guards stricter, or by treating more cases as "held" in
`scripts/review_store.py`.

## Coverage

Eight courts across three jurisdictions, in three postures:

- Georgia is the curated core: the Supreme Court of Georgia and the Court of Appeals of
  Georgia, read to the full editorial bar.
- A federal overlay rides alongside Georgia: the U.S. Court of Appeals for the Eleventh
  Circuit and the U.S. Supreme Court, for the decisions that reach a Georgia civil practice.
- Florida and Alabama are supplementary, "also pulled" rather than curated: the Supreme
  Court of Florida and the District Court of Appeal of Florida, and the Supreme Court of
  Alabama and the Court of Civil Appeals of Alabama. Same relevance areas, lighter touch,
  and the site keeps the Georgia Appellate Watch name.

The court set, labels, and citation suffixes are defined once in `scripts/jurisdictions.py`;
`OPINIONS_JURISDICTION` selects the active jurisdiction and `OPINIONS_COURTS` narrows the
active court set, both without editing code.

### Supreme Court of Georgia intake

Every court is read from its CourtListener court feed, filtered by the since floor
(`last_filed` minus 2 days). The Supreme Court of Georgia needs more than that. Since the
2026-06-30 release, the court's site prints release dates inside an `<h3>`, and juriscraper still
reads the first `<p>`, so CourtListener stamps every new release `date_filed` 2026-06-16. The
floor dropped those opinions, and the 20 tied-date slots in `/feed/court/ga/` hid most of
them, so the intake was dead from 06-30 until this fix. For `ga`, `update.py` now does four
more things. Discovery and dating cost no CourtListener REST call: they read the free feeds,
storage PDFs, and the court's site, which is why `opinions.yml` allows `www.gasupreme.gov:443`
through harden-runner. The court moved its site from www.gasupreme.us to www.gasupreme.gov in
December 2026 (the old pages and PDFs 404), so `GASUPREME_HOST` in `scripts/siteconfig.py`, the
fallback in `official_ga.py`, and that allowlist entry all name the `.gov` host and move together
(`scripts/test_ga_intake.py` fails if they drift apart).
Text is fetched as for any other court, so a candidate with no PDF from the feed or the release
page falls back to the REST text path.

- **Discovery by cluster id.** Each run lists every GA cluster above a high-water mark
  (`ga_high_water` in `opinions_state.json`) with the free search feed
  (`/feed/search/?type=o&court=ga&q=cluster_id:[A TO B]`). That feed caps a page at 20 and
  ignores paging, so a full page is split in half until each range fits. The first mark is
  the newest scotga card or rejection, which brings in the post-06-30 backlog. A full page
  whose entries fall outside the queried range means the feed ignored the filter: the walk
  stops there (`! ga discovery: ... feed malfunction`) and the mark does not pass it. The
  court feed is a second witness: a never-seen GA cluster it carries above the mark is added
  even when the walk missed it (`! ga discovery: /feed/court/ga/ carries never-seen cluster`).
- **Official dates.** Each GA candidate is re-dated from the court's release page
  (`official_ga.release_index`, which parses both the `<p>` and `<h3>` layouts). The docket
  comes from the opinion PDF's caption, or from a caption match on the page confirmed by a
  `docketNumber` search-feed query. When the page does not list the docket, the date comes
  from the PDF's `Decided:` line instead. CourtListener's date is kept on the card as
  `cl_date_filed`. A card still on the stuck date with neither source is held for review,
  never auto-published. When the release index is empty or a year page fails, the run says
  so once: `! ga: release index unavailable (<reason>); dating falls back to PDF Decided: lines`.
- **Paced backlog.** Never-seen clusters above the mark that the floor would drop are
  admitted `siteconfig.GA_BACKLOG_PER_RUN` at a time (8), oldest first. The rest wait, and
  are not counted as floor drops. The mark stops just below the lowest cluster still waiting
  or unsettled, so nothing above it is skipped. A cluster spends a try (`ga_backlog_tries`)
  only in a run that actually evaluated it and failed: no text after a real fetch, or a
  model answer that cannot be used. A run that never reached it (cut by `OPINIONS_MAX`,
  stopped by the time budget, deferred on the CourtListener REST budget) costs nothing, and
  neither does a run stopped by infrastructure (the time budget expiring mid-candidate, the
  REST budget, a transport error, the Anthropic API still 429/overloaded/5xx after its
  retries; the run prints `. ga backlog: cluster N not charged a try`), so a quota-starved or
  outage-hit stretch only holds the mark. When the mark has not moved for
  `GA_MARK_STALL_RUNS` (6) consecutive runs while backlog remains, the run prints
  `! ga high-water mark STALLED at M ...; blocking cluster N (name): why`
  (`ga_mark_stall` in the state counts the runs). After `GA_BACKLOG_MAX_TRIES` failures the mark passes the cluster, but it
  is not dropped: it is recorded in `opinions_state.json` `ga_abandoned` (id, name, reason,
  dates), the run prints `! ga backlog: ABANDONED cluster N`, and every run lists the ones
  outstanding. An abandoned cluster is looked up by id and re-admitted past the floor every
  `GA_ABANDONED_RETRY_DAYS` (7), `GA_ABANDONED_RETRY_PER_RUN` (2) at a time (its `last_try` is
  stamped whenever a retry is attempted, so a never-resolving one rotates out), so a fix for
  what stopped it reaches it on its own; to force one now, add its bare cluster id as a line
  in `queue.txt`. The log reads `. ga backlog: N admitted, M remain`, and the run log
  carries a `ga` record.
- **Redrafts below the mark.** A vetoed card is redrafted only when a feed carries its
  cluster again, and the 20-entry court feed may never carry an older GA release. So each
  run looks up, by `cluster_id:[x TO x]` on the search feed, the still-pending redraft ids
  (`review_store.load_redraft_ids`) that no feed carried, up to `GA_REDRAFT_MAX_QUERIES` (10),
  newest first. An id the GA search feed answers with nothing on two separate runs is another
  court's and is remembered in `ga_redraft_not_ga`, so it is not queried again; the first empty
  answer is only noted (`ga_redraft_absent_once`), since one empty answer may be a feed hiccup.
  A search-feed page carrying any cluster outside the queried range, full or partial, is a feed
  malfunction: the walk (or the lookups) stops loudly and nothing from that page is used.
- **Re-scrapes.** When a docket also belongs to a cluster already seen or carded, and that
  cluster carries the same date, the new cluster is skipped and marked seen
  (`~ ga re-scrape duplicate`). Rease 10975744 is one, a re-scrape of 10875591.

The knobs are in the Supreme Court of Georgia section of `scripts/siteconfig.py`. About 35
releases since 06-30 are on the court's site but not in CourtListener at all, and this intake does
not card them (render keys every card on a cluster id).

## The funnel

Candidates pass through four model tiers, cheapest first, so the expensive model only ever
touches confirmed keepers:

- Tier 1, screen (Haiku): reads the case name and opening excerpt only and drops the obvious
  non-matches.
- Tier 1.5, pretriage (Haiku): reads the full opinion at the same permissive bar and drops
  only what the full text shows cannot belong, so the costly Sonnet read lands only on
  plausible keepers. High-recall: anything in scope or in doubt passes. On by default in the
  workflow (the `python scripts/golden_check.py recall` gate passed before it went live);
  `OPINIONS_PRETRIAGE_MODEL` in the run's environment is a break-glass override, `""` disables.
- Tier 2, triage (Sonnet): reads the full opinion and decides, against a narrow bar, whether
  it belongs in the feed.
- Tier 3, summarize (Opus): reads the full opinion plus the triage note and writes the
  published synopsis, or still declines.

Each drafted card is then checked twice more: a fidelity crosscheck (does the card match the
opinion) and a completeness check (does the card omit a material holding in a covered area).
Both default to the Sonnet triage model, so the summarizer is not grading its own work. Both are
hardened against a false flag: each must quote the verbatim text it faults (the crosscheck the card
span it says is wrong, the completeness check the opinion span it says was omitted), so a flag whose
quote is not present is dismissed, and on a flag each re-asks and stands only on a majority of
attempts (`OPINIONS_CROSSCHECK_TRIES`, `OPINIONS_COMPLETENESS_TRIES`). Screen
and triage drops are appended to `opinions_rejections.jsonl` for periodic recall review.

That recall review is itself automated (tier 2.5, the "smell test"), and it runs in TWO passes
that cover different stages. Keep them apart, because which drops get a same-run second opinion
and which wait a week is not obvious from the config:

- **In-run**, inside `update.py`: **triage drops only**, held as they are dropped and audited
  before the run ends, so a suspect one can be escalated to the summarizer in the same run and
  still be carded. This is hardcoded at the triage drop site; `SMELL_STAGES` does not reach it.
- **Weekly**, `smell.yml` running `scripts/smell_check.py` (Mondays 13:43 UTC): the retro pass
  over the logged backlog, and the ONLY pass that audits **screen** drops. It reads
  `siteconfig.SMELL_STAGES`, and a suspect it finds is surfaced on a tracking issue with
  ready-to-paste `queue.txt` force lines rather than escalated automatically.

So a screen drop's recall check is weekly and editor-mediated, not same-run and automatic. That
is the deliberate trade: screen runs on every candidate, so auditing it in-run would put the
audit in the funnel's hot path for the cheapest, highest-volume gate.

`siteconfig.SMELL_STAGES` is today `["triage", "screen"]`. Screen was added on 2026-08-16 after an
audit of the log found 12 adversarial `In re: A v. B` captions discarded on the prefix alone, two
of them Supreme Court of Alabama insurance decisions that belonged in the feed: of 1,502 logged
drops, the 1,163 screen drops had never had a reason checked, because screen is the blindest gate
and was the only unwatched one. Pretriage is deliberately still absent -- its drops are unaudited
too, but it reads the full opinion, so its reasons are not caption guesses; it goes in when there
is evidence it needs watching, not on symmetry. `SMELL_STAGES=triage,screen,pretriage` overrides
for one run.

The audit model is `siteconfig.SMELL_MODEL`. Empty (the default) means INHERIT: it resolves to the
treatment-audit model, which inherits the tier-3 summarizer pin, so repinning the summarizer once
carries the whole chain. Set an id there to pin the audit independently, or `"off"` to disable the
pass; `OPINIONS_SMELL_MODEL` is a one-run override only. It is written that way because the
inheritance had been severed in practice -- two workflows set `OPINIONS_SMELL_MODEL` to a
hardcoded id, which always won over the fallback, so a repin of the summarizer would have left the
audit on the old model silently and forever.

Both passes judge the same way. The one-line drop reason is the only trace a drop leaves, so the
smell model reads those reasons on their face -- no opinion text -- and marks any that state no disqualifier
the triage standard recognizes (a keep-shaped topic label, a ground like "unpublished" that the
standard does not use, a missing reason). It is also shown the case NAME, which is what makes the
pass work on screen drops specifically: a reason of juvenile, dependency or probate for a case
captioned against a named insurer, company or government body is a guess from the caption rather
than a disqualifier, and `In re` / `Ex parte` carry no subject at all. In the in-run pass a
suspect drop is escalated to the tier-3 summarizer for one full read in the same run, which cards
it or confirms the drop -- the same second
opinion the queue's `!` force flag buys, automated, capped at
`OPINIONS_SMELL_MAX_ESCALATIONS` per run (default 5) and twin-checked against the run's dedup
index like every other route to the summarizer. The pass is fail-open in both senses: nothing
in it -- including a misconfigured smell model -- ever aborts the run or changes a drop, and a
drop the model never actually judged is left un-stamped rather than marked clean, so it stays
visible downstream. Each genuinely audited rejection record is stamped with the verdict
(`smell`, `smell_note`, `smell_outcome`; an escalation whose read never happened is stamped
`deferred`), and the weekly `smell.yml` job (`scripts/smell_check.py`) closes the loop: it
audits the logged backlog plus anything un-stamped or deferred, persisting progress after
every chunk, and surfaces suspects on a tracking issue with ready-to-paste `queue.txt` force
lines for editor review.

### Message Batches: what happens when a batch misses its deadline

Triage, smell, summarize and the finish guards each run as one 50%-priced Message Batches job
(`scripts/batch.py`) under a wall-clock budget (`OPINIONS_*_BATCH_SEC`). Every request's
`custom_id` names its phase and its case (`triage-<cid>`, `summarize-<cid>`,
`guards-<cid>-<kind>`; a smell chunk audits many drops, so its id is `smell-<k>-<digest>` over the
chunk's exact cluster ids and reasons), and results are applied strictly by `custom_id`. A result
can never land on a different case.

- **Triage, smell, guards** have a synchronous fallback, so they never carry a batch to a later
  run. On the deadline the batch is cancelled (best effort, logged, so it is not paid for on top of
  the fallback) and the same work runs synchronously. A guard verdict the batch did not return
  (an errored, missing or unparseable line) is also run synchronously; a card is never reported
  guarded while a verdict is unavailable.
- **Summarize** has no fallback, so a late batch is carried: `opinions_state.json`
  `pending_batches` records its id, submit time and the exact cluster ids it covers. The next run
  that reaches the summarize phase (even with nothing new pending) checks the carry first and
  applies each draft only to its own cluster. Every pending candidate the carry does not cover gets
  a fresh request in the same run. Every candidate that ends the run undrafted is logged as
  `! undrafted: <cid> <name> (reason)` and stays un-seen, so it is retried.
- A carried draft is a finished, paid read, so one whose cluster is not pending in the collecting
  run is not thrown away lightly:
  - a **smell escalation** (its cluster was marked seen at the triage drop, so it is never pending
    again) is recorded in the carry's `smell` map with what it takes to finish it. The collecting
    run refetches the opinion text and finishes it the way an in-run escalation draft is finished:
    the guards, then publish or hold. It then stamps `smell_outcome` (`carded` or `drop-stands`) on
    the drop record the earlier run logged. If the text cannot be fetched, the draft is kept for a
    later run. An escalation whose case is already carded or staged is dropped;
  - any **other** draft is dropped only when its cluster is already carded or staged, or seen
    (permanently rejected). Otherwise (a cluster the run never reached because of the CourtListener
    budget, the breaker or a feed cut) the carry is kept, narrowed to those clusters, for a later
    run that has them pending.
- A carry stays in `pending_batches` until it is collected, including through runs that never
  reach the summarize phase. A transport failure while collecting it (after `_send`'s retries)
  keeps it and its clusters wait for it, so the batch is never paid for twice. Only a definitive
  answer drops it: HTTP 404/410 (the id is unknown or its results are gone), after which its
  clusters are drafted fresh. Requests that expired or were canceled come back as per-line results
  and are re-requested. A carry expires after `OPINIONS_BATCH_CARRY_MAX_AGE_SEC` (default 25
  days; Anthropic keeps batch results for 29). On expiry a log line names the clusters it covered,
  and those clusters are made eligible again.
- Older code also carried triage, smell and guard batches. A run that finds one of those in state
  logs it as cleared and does not resume it.

This applies only to deferrals. A run reclaimed mid-batch (exit 143) never writes state, so its
batch is lost. Before 2026-10 a carried batch's results were returned in place of the current
requests: smell verdicts landed on the wrong drops, and current summarize candidates went undrafted
with no log line. `scripts/test_batch_resume.py` pins the fixed behaviour against a fake Batch API.

### Standing decision: the recall audit runs to 2026-11-30

**Decided 2026-08-29 by the owner of the feed. Revisit on or after 2026-11-30.**

Two audits read **37 drops through the full opinions and recovered nothing** (#283, then #293).
That is the entire recorded history of the model-driven recall audit finding a lost case: zero. The
question it was built to answer — *is the funnel throwing away cases that belong?* — now has an
answer for every drop anyone has actually checked, and the answer is no.

The call is to **keep it in rotation for one more quarter, then take it out**, and the reason is not
sentiment about the recall question. It is that three signals shipped in August have no history yet:

| Signal | Reading on 2026-08-29 | What to look for |
|---|---|---|
| `category_invalid` | 0 (contract is new; 1,800 records predate it) | Any sustained non-zero rate means a gate is emitting tokens off its own closed list |
| unsupported quotes, **firm** | 1 firm (an echo) / 46 unverifiable | Firm findings only accrue on records carrying `evidence`; a rising firm rate is fabricated evidence, live. Watch `echoed_quote` separately: a non-zero rate after the prompt fix means the rule did not take |
| `hedge` | 55 of 1,634 (3.4%) | A jump follows a prompt edit that loosened the commit rule |

None of those can be read yet, because all three depend on drops logged *after* the contract
existed. A quarter is roughly how long it takes the log to fill with records that carry evidence and
a token. Pulling the audit now would remove the weekly job that surfaces them before anyone has seen
a single quarter of data.

**At review, the question is not "did it find recoveries."** It is whether the three deterministic
signals above have made the model pass redundant. If they have, retire it: set `siteconfig.SMELL_MODEL`
to `"off"` and drop the Monday cron, leaving the lints and `audit_log.py` in place. If a firm
unsupported-quote or invalid-category rate is doing real work by then, the model pass was never the
thing carrying the load and retiring it costs nothing either way.

Recorded here rather than in an issue comment on purpose. A decision that lives only in a thread is
the same failure the `audit` block exists to end — see the section above.

### The hedge lint, and why it does not gate anything

Two audits of the same log (#283, then #293) read **36 drops through the full opinions and
recovered nothing**. The screen is not losing in-scope cases; it is writing reasons that do not
support the drop it made. Those are different defects, and only the second one is still open.

So a second, deterministic pass runs beside the model: `update.hedged_reason` flags any logged
reason that hedges its category (`likely`, `appears to be`, `suggests`). It is stamped onto the
rejection record as `hedge` at the single choke point in `_log_rejections`, costs nothing, needs no
model, and reports as a **separate section** of `scripts/smell_suspects.md` with **no queue lines**.

The separation is the design, not tidiness. Every hedged drop read so far was the *right* drop, so
routing them to the queue would spend an Opus read and an editor's attention re-confirming a
correct answer. A hedge is evidence about the REASON; a smell suspect is a claim about the CASE.
Mixing them would turn a reason-quality report into false recall alarms.

`indicates` is in the prompt's ban list but deliberately **not** in the lint: across 1,495 logged
screen reasons it fires 137 times and is explanatory in nearly all of them -- `Criminal case -
State v. defendant format indicates prosecution` commits to a category and then cites the docket
marker that settles it, which is the best reason shape in the log. Linting it would bury 55 real
hedges under 137 good reasons. `SCREEN_SYSTEM` now draws that line explicitly (a hedge qualifies
the *category*; naming the marker for a category you already committed to does not), so the prompt
and the lint agree in meaning even though their word lists differ.

### What a drop record has to carry

The rejection log is the only trace a drop leaves, and for 1,939 records it carried nine fields:
`ts stage cluster_id name court docket date url reason`. Two things were missing, and between them
they cost the #293 audit 37 full-opinion reads.

**The evidence.** The screen is shown a caption, a docket, and up to 1,500 characters of
CourtListener search snippet. The log kept the first two and threw the snippet away. So when a
reason asserted `'In the Interest of' caption indicates juvenile dependency` for a case captioned
*A. P. v. Department of Children and Families*, nothing in the repo could tell you whether the
model invented the phrase, whether it was in the excerpt, or whether the excerpt was empty.

That snippet is **ephemeral** in a way the opinion is not: a full opinion is refetchable from the
cluster id forever, but a query-dependent search highlight is not stored anywhere and cannot be
reconstructed. So the screen drop now records it, bounded by `EVIDENCE_CAP` (240 characters — enough
to check a quoted marker, not a second copy of the corpus). Written even when blank, because an
empty excerpt beside a confident subject-matter reason is itself the finding, and an absent key
would be indistinguishable from a record logged before capture existed.

**What anyone later established.** `update.record_audit` writes an `audit` block —
`{verdict, depth, by, ts, note}` — and `scripts/audit_log.py` is the CLI that applies it, one
cluster or a TSV batch at a time. `depth` is the load-bearing field: `reason_only` is what the smell
model does and can only ever find a bad *reason*; `full_opinion` means someone read the case, and
that is the claim that retires a drop. A weaker finding never overwrites a stronger one, and
`smell_check` skips anything already audited at `full_opinion`.

This exists because the #283 and #293 findings lived in GitHub issue comments. The log did not know
them, so the next tool — a better citator, a cheaper model, whatever comes next — would have re-read
the same 37 opinions and still been unable to tell *never checked* from *checked hard, confirmed
correct*. The 37 are backfilled; `python scripts/audit_log.py --summary` and `--list-unaudited`
report the standing state.

### The closed list, as a token

Both screens have always said *"your reason must name one of the categories above"*, and nothing
ever verified that it did. That is how *Altamira* — an Alabama **workers' compensation** case — was
dropped as `Probate/estate matter` while workers' comp sat on the same closed list, and went
unnoticed for a month. Free text cannot be validated, counted, grouped or trended; a token can.

A FAIL now returns `category` alongside the prose reason, from a per-stage enum, and the record
carries it. Membership is checked at log time and a bad token is stamped `category_invalid` —
**recorded, never enforced**. Rerouting a case because a token was misspelled would let a formatting
slip start flipping correct verdicts, the same fail-open rule the reason lints follow.

`python scripts/audit_log.py --categories` reports drop counts per token, so *"how many probate
drops last month, and from which court"* becomes answerable — and a category whose rate jumps is how
a prompt regression announces itself before anyone reads a reason.

**The two stages carry different lists on purpose, and merging them would be a bug.** `SCREEN_SYSTEM`
deliberately routes landlord-tenant and bankruptcy to the full-text gate, because *"neither can be
told apart from an in-scope claim by a caption and an opening excerpt"* — a slip-and-fall at an
apartment complex is a premises case, and a debtor's schedules often sit inside a personal-injury
claim. Giving the screen those tokens would invite exactly the drops that reasoning forbids, so the
screen list is a strict subset of pretriage's and a test pins it.

### Lint the reason against its evidence

Once the evidence is on the record, a second zero-cost check falls out beside the hedge lint.
`update.unsupported_quotes` takes every marker a reason puts in quotes and tests it against the
caption, the docket, and the stored excerpt. A hedge says a reason **will not commit**; an
unsupported quote says it **cites evidence that does not exist**, which is worse and wholly
invisible from the outcome.

Calibrated on all 1,939 logged reasons: 451 quote something and 388 of those quotes (86%) really are
in the caption, so a flag means something. The two dominant misses are opposite cases:

- **`'v. The State'` (22x)** — caption actually reads *Dobbs v. State*. The model quotes the
  canonical Georgia form that `SCREEN_SYSTEM` itself uses; the claim is true and the caption
  supports it. Normalised away by dropping the article, because flagging 22 correct reasons would
  bury the class below — the same trap `indicat*` set for the hedge lint.
- **`'In the Interest of'` (27x)** — caption actually reads *J.S., a Child v. State of Florida* or
  *C.M. v. Mobile County Department of Human Resources*. The marker is not there. These are mostly
  still **correct drops**, reached through evidence the model made up.

#### The second class had a name: the prompt, read back as observation

Re-calibrating at 2,020 reasons found the pattern behind it. Of 53 unsupported quotes, **33 (62%)
are phrases `SCREEN_SYSTEM` itself puts in quotation marks** — and `'In the Interest of'`, which the
prompt names *twice* as the marker of a dependency case, is 27 of those alone.

The model was not misreading captions. It was reciting its own instructions as though they were the
case in front of it. The prompt asked for exactly that shape — *"naming the marker that settles a
category … shows its work"* — while handing over a quoted list of markers to name. The live instance:

```
caption   Z.H., Mother of S.R., a Child v. Department of Children and Families
docket    LT Case No. 05-2024-DP-001765
reason    juvenile/dependency matter (caption shows 'In the Interest of' … docket prefix 'DP' …)
```

The `DP` docket and the initials were real, sufficient, and named in the same sentence. The quoted
phrase appears nowhere in the case. A correct drop became one no auditor can confirm.

Two halves fix it. `SCREEN_SYSTEM` carries **QUOTE ONLY WHAT YOU WERE SHOWN** — the markers in the
instructions are a vocabulary of what to look for, not a record of what was seen — and
`update.echoed_quotes` separates the subset, because **an echo is repaired by writing and a misread
is not**. `PROMPT_MARKERS` is *derived* from the prompt rather than listed beside it, so adding a
quoted exemplar teaches the lint automatically; `test_echoed_quote_prompt_drift` pins both halves.

#### The other 20 were not a defect at all

The remaining unsupported quotes looked like a second class — docket-code guesses (`'DR'`, `'FC'`,
`'CF'`, `'LT Case No.'`) asserted of a docket that does not show them. They are not. Every one
predates evidence capture, and **three checked against the opinions themselves came back true**:

| Quote | What the opinion says | What the record kept |
|---|---|---|
| `'DR'` | `LT Case No. 27-2020-DR-2233` | `5D2025-2554` — the appellate number only |
| `'FC'` | `Lower Tribunal No. 24-16088-FC-04` | `24-16088` — the same number, `-FC-04` truncated |
| `'Executor'` | caption *… v. Cynthia Noles Johnson, **EXECUTOR*** | `… v. Cynthia Noles Johnson` |

Florida DCA opinions print the lower-tribunal number in the header and CourtListener's `case_name`
drops party designations, so on a record whose excerpt was discarded the lint compares the quote
against a **strictly narrower haystack than the model was shown** — and flags markers that are
really there. That is a lint limitation, not a model defect, and it is already fixed forward: every
drop logged since evidence capture carries its excerpt.

The report therefore headlines the **firm** count and files the rest as a coverage gap. Leading with
firm+provisional announced 47 defects where one was demonstrable, which is how a lint teaches its
reader to ignore it.

The haystack includes the docket because `'DR'`, `'FC'` and `'LT Case No.'` are real markers that
live in the docket number rather than the caption. On records predating evidence capture a finding
is **provisional** — the marker may have been in the discarded excerpt — so the report counts those
separately and lists only the firm ones.

### A bare affirmance has no subject

Four of #293's eleven suspects were per curiam affirmances -- `PER CURIAM. Affirmed.` and a panel
line, nothing else. The screen sees only a caption and an opening excerpt, and its reason "must
name one of the categories", so for an opinion with no discoverable subject it had no truthful
output available and invented one: a Florida PCA became "prisoner civil rights", another became
"landlord-tenant". The PCA gate lives in `pretriage`, which reads full text, but a case dropped at
screen never reaches it.

The fix is a truthful ground rather than a new gate. `SCREEN_SYSTEM`'s no-merits clause now covers
a bare per curiam disposition alongside the one-line order, and says that when the excerpt shows
one, that IS the ground -- do not reach past it for a subject, because a bare affirmance has none
to find. `pretriage` keeps its own no-merits ground, so both gates independently refuse one.

### A log line that reassured while the finding stood (fixed 2026-09-12)

The guards were right and the log was wrong, in the direction that costs the most.

`_guard_consensus` confirms a flag on a majority of the attempts **budgeted** (`tries`, default 3),
so two flags out of three stands. Both guards then reported the outcome through a branch that read
`elif flags:` -- true whenever any attempt flagged, including when the flag had just won its
majority. So a confirmed finding printed, immediately above itself:

```
  . cross-check flag NOT CONFIRMED for SMG Construction (2 of 2 attempts flagged); clearing as noise
  FLAG (fidelity) SMG Construction Services, LLC v. Cook: ...
```

Both lines came from the same run, one line apart, and only the second was true. The verdict logic
never wavered -- `MAINTENANCE_FINDING=1` was set, the issue comment was filed, the flag was in the
returned dict -- but every reader who scanned the log saw the dismissal and stopped. Six standing
findings on published cards sat in issue #302 for two weeks under that sentence: four fabrications
(a nonexistent "Mejia panel", a red-tape sequence the opinion reverses, an SB 68 framing the opinion
never mentions, a geographic claim it never makes) and two omitted holdings.

The fix separates the three outcomes so they cannot be read as one another: a confirmed flag prints
`CONFIRMED ... (n of m attempts flagged, k budgeted); it stands`, a cleared minority keeps
`NOT CONFIRMED ... clearing as noise`, and an undecided guard prints neither. Naming the budget lets
the reader check the majority arithmetic instead of trusting the label.

This is the silent-green class running in reverse. Usually the danger is a green signal over a real
failure; here it was a *dismissal* over a real finding -- same mechanism, same cost. A signal that is
false in the reassuring direction is worse than no signal, because it does not merely fail to alert,
it actively stops the reader who would otherwise have looked. `scripts/test_update.py`'s
`test_guard_log_distinguishes_a_standing_flag` asserts on the guards' **stdout**, not their return
value, because every existing test checked the verdict and all of them passed throughout.

### What the six findings turned out to be (2026-09-12)

Reading the sources behind #302's six findings settled them 3-3, and the split is the useful part.

**Three were real, and one was worse than the flag said.**

| Card | Defect |
|---|---|
| Mejia v. SK Battery | The card had the decedent watching a coworker fall through "the same red-taped" louvers. The opinion places the red-taped "Danger" X's AFTER that fall — the defendants added them in response to it, having refused to reinforce the louvers. Their addition is one of the facts the court weighed in rejecting the argument that conditions had changed, so the card's version erased the evidence the court relied on. The coworker also fell through one of 25 louvers, not the identical panel. |
| Cannon v. Safeco | Covered Division 1 only. Division 2 reversed dismissal of the breach-of-contract and implied-good-faith claims for failure to provide an **adequate** defense — on which the court said it found no Georgia case — plus the appeal-bond-premium claim; Division 3 reinstated the derivative fee and punitive claims. |
| SFR Services / Wild Oak Bay | Disposition read "affirmed in part" and the card never said which part. The affirmed part is the striking of SFR's acceptance of a § 627.7152(9)(b) presuit settlement offer fifteen days after rendition of summary judgment. |

**Three were the guard flagging the editor's own relevance line.** `SMG Constr. Servs. v. Cook`'s "the
decision the Mejia panel applied" is true — Mejia says Cook "is particularly applicable to this case"
and cites S25G0389; the October 2025 opinion simply cannot mention a panel that had not yet sat.
`Giles v. Greenhouse Apartments`' SB 68 / O.C.G.A. §§ 51-3-50–57 era note is true and is this repo's
own doctrine, and the `Richardson v. Thunder` card states the same proposition sourced to a court
that said it. `Monsanto v. Durnell`'s impact note rested on a real citation (Carson v. Monsanto, 92
F.4th 980 (CA11 2024)) but limited a nationwide holding to one circuit, so only its wording changed.

`CROSSCHECK_SYSTEM` caused that. Its scope sentence says to decide **only** whether the summary states
the court's holding and disposition, and then its flag list adds "asserts a fact the opinion does not
support" — which sweeps in a line whose entire job is to supply context the opinion does not contain.
The guard was obeying its instructions.

The dividing line is **whose claim it is**, not whether the opinion contains it. Forward-looking and
jurisdictional context in "Why it matters" is the editor's and is exempt; anything the summary asserts
about *this case* — its facts, its sequence of events, who prevailed — must be in the opinion wherever
it appears. That limit is what keeps the carve-out from swallowing the Mejia defect, which is a fact
about the case imported from a later moment in the same case.

Why bother, when the flags reach a human anyway: a FLAG that is usually a false positive teaches the
editor to skip FLAG lines. That is the same failure the `NOT CONFIRMED` bug above produced, arriving
from the opposite direction — one dismissed real findings, the other buries them in noise. Both end
with a reader who has learned that this signal is not worth reading.

## Catching law that moves

A published card can be overtaken by a later decision. Two processes watch for it, and both
only ever raise a card to "caution"; declaring a case bad law stays human work, done on a
citator and applied by editing `opinions.json`.

- Forward escalation (inside the funnel): while triage reads a new opinion, it is also handed
  the cases already carded and asked to flag any the new opinion treats adversely. Each flag is
  confirmed by an Opus audit before the cited card is raised to caution, whether or not the new
  opinion itself earns a place in the feed.
- The reverse sweep (`scripts/treatment.py`, short resumable runs, dispatched by hand): walks
  every card's citation graph on CourtListener, reads each new citing passage, and judges adverse
  treatment. It is the thorough backstop to the forward pass and reaches citers, including
  criminal and out-of-scope ones, that the daily screen drops before triage ever sees them.

Both record a finding through `scripts/treatment_core.py`, so a card carries one consistent
shape no matter which path flagged it, and a flag a human has cleared is never re-raised.
Confirmed corrections surface in the weekly digest and the `/changes` ledger.

## The authority watch

The forward-escalation tripwire also guards the authorities the practice's drafting skills rely
on, not only the published cards. `scripts/skill_authorities.py` extracts, from those skills, the
statutes and controlling cases each depends on into `skill-authorities.json`. `scripts/skill_alert.py`
adds the case authorities to the triage watch-list, most of them older controlling cases that are
not in the feed at all; when a new opinion is confirmed to treat one adversely, the finding is
recorded in `skill_alert_state.json` and routed back to the skills that rely on it. This is the
alert-out half of a feed-to-drafting integration.

One thing to know about that manifest: it is generated from the skill tree at `/mnt/skills/user`,
which no workflow has, so it cannot regenerate in CI. It is regenerated by hand and committed, and
between those commits it is frozen against a skill tree that keeps moving -- while `skill_alert.py`
fails open on a manifest it cannot read, so a stale one looks exactly like a working watch. The
daily heartbeat therefore checks its `generated_at` as a separate signal
(`python scripts/heartbeat.py --skill-manifest`, exit 5) and files its own tracking issue past
`siteconfig.SKILL_MANIFEST_MAX_AGE_DAYS` (90). A freshly dated but empty manifest (zero skills, or
nothing in `by_authority`) fails the same check, and the generator refuses to write one: finding no
`qpwb-*` skills under `--skills` (default `QPWB_SKILLS`, else `/mnt/skills/user`) exits nonzero and
leaves the existing manifest alone. Regenerate with `python scripts/skill_authorities.py`
where the tree is mounted; curated edits survive. Set the threshold to `0` to retire the check if
the skill tree is no longer maintained -- deliberately, rather than by ignoring the issue. While
`siteconfig.DORMANT` is set the check is skipped (exit 6, nothing posted): only the funnel reads the
manifest, and it is paused.

Its per-area drip-in half now has a source:
`scripts/render.py` publishes `/areas/<area>.json` per practice area, a deterministic extract of
`opinions.json` carrying each opinion's synopsis and treatment state. What remains is wiring a
drafting skill to read its area slice at draft time.

## How the pieces fit

- `opinions.json` is the single source of truth: a list of opinion entries.
- `scripts/update.py` is the pipeline: it fetches candidates, drops any that duplicate a carded
  case (a CourtListener twin or corrected republish, matched on court and a shared docket or
  same-day parties), runs the funnel and the per-card
  checks, appends keepers to `opinions.json`, updates `opinions_state.json`, runs the forward
  escalation and the authority watch, calls the renderer, logs the run to
  `opinions_pipeline_log.jsonl` and drops to `opinions_rejections.jsonl`, and writes the run summary
  to `scripts/pr_body.md` and the held cases' review text to `scripts/pr_body_review.md`.
- `scripts/render.py` renders `opinions.json` into the cards in `opinions.html` (between the
  `opinions:start` / `opinions:end` markers), `archive.html`, the per-opinion permalink pages
  under `/o/`, the `opinions.xml` and `changes.xml` feeds, the `/changes`, `/stats`, and
  `/digests` pages, the `sitemap.xml` permalink entries (its static URLs come from
  `siteconfig.PAGES`), and the per-area slices under `/areas` (the drip-in source, see The
  authority watch). It changes nothing outside its markers and stamps the footer year in
  place on the static pages.
- `scripts/jurisdictions.py` is the single source of truth for the court set, labels, and the
  citation and docket patterns; `update.py`, `render.py`, and `treatment.py` all read it.
- `scripts/cl_rate.py` is the rate governor: it paces every CourtListener REST call inside the
  account's rolling per-minute, per-hour, and per-day windows (`CL_PER_*` in
  `scripts/siteconfig.py`; the free tier, 5/50/125, as of December 2026), waiting for a window to
  refill rather than overrunning it.
- `scripts/golden_check.py` re-runs a set of known cases against the live prompts so a quiet model
  change cannot silently move the editorial line.
- `scripts/digest.py` and `scripts/alert.py` build the weekly and ad-hoc emails (Resend).
- `scripts/backfill.py` and `scripts/queue_cases.py` fill historical gaps and resolve specific
  cases on demand.
- `scripts/safeio.py` is crash-safe atomic writes; `scripts/check_refs.py`,
  `scripts/check_site.py`, and the hermetic `scripts/test_*.py` and `test_*.mjs` suites are the CI
  guards. The `scripts/stress_*.py` files are fault-injection harnesses, also hermetic; CI only
  imports them, so run them by hand after changing the code each one names.
- The state files (`opinions_state.json`, `treatment_state.json`, `skill_alert_state.json`) record
  what has already been processed so nothing is redone; each is capped to bound growth.

## The workflows

The main workflows under `.github/workflows/` (MAINTENANCE.md, "The workflows", lists every one):

- `opinions.yml` runs the funnel every four hours: clean cards publish straight to `main`, and held
  cases go to the one bundled review PR.
- `treatment.yml` runs the reverse sweep in short resumable runs. Its schedule is commented out,
  so it runs only when dispatched by hand; the file's header says what must hold before the cron
  comes back.
- `golden-check.yml` runs the golden set; `backfill.yml` and `queue.yml` are the historical and
  on-demand fetchers.
- `digest.yml` and `alert.yml` send the email.
- `render-sync.yml` regenerates derived HTML when a source edit changes it (see "Editing content
  by hand").
- `ci.yml`, `ruff.yml`, `links.yml`, and `lighthouse.yml` are the guards: a compile-and-import
  smoke test with a render-idempotency check, the linter, link-rot, and a performance budget.
- `maintain.yml` is the daily housekeeping: a keepalive commit, court-registry validation, the
  golden regression check (memoized: a recent pass is reused, and the set runs for real at least
  every `siteconfig.GOLDEN_CANARY_DAYS` days), and a budget-gated re-validation of a rotating slice
  of published cards that re-runs both per-card guards (fidelity and completeness) against each
  card's own opinion, batched at half price (`siteconfig.MAINTAIN_BATCH`).

Every workflow that touches the network runs under Harden-Runner in block mode: each job declares
the exact hosts it may reach and the runner blocks the rest, so a compromised dependency cannot
exfiltrate. The two jobs that fetch unbounded external URLs, link-checking and the performance
audit, run in audit mode by necessity. Dependency bumps come through Dependabot.

## Editorial and commit model

What a funnel run commits, and where (`opinions.yml`, with the file selection in
`scripts/publish.py`):

- **New clean cards** go straight to `main` with the re-rendered pages and the run's bookkeeping, in
  one commit without a skip token, so Cloudflare deploys it.
- **Held cases** (a guard flag, or a change to a published card) are staged under `review/` on the
  `bot/opinions-review` branch. Nothing about them reaches a public page until a person merges that
  PR, and then `review-apply.yml` applies them. See "Reviewing and publishing".
- **A run that carded nothing** commits only bookkeeping, the seen-state and run logs, straight to
  `main` with `[skip ci]`.
- **Every scan** also stamps `public/status.json` with `[skip actions]`, which Cloudflare still
  deploys, so the freshness marker reaches production (MCP.md says why that token).

Backfill, queue and the treatment sweep open their own PRs and never publish by themselves.

## One-time setup

1. Add repository secrets (Settings > Secrets and variables > Actions > New repository secret):
   - `ANTHROPIC_API_KEY` (required).
   - `COURTLISTENER_TOKEN` (required). The court feeds and the storage PDFs need no token, but
     the REST calls the pipeline relies on (search, clusters, opinions, dockets) do: CourtListener
     answers an anonymous one with HTTP 401, which the funnel reports as "CourtListener
     AUTHENTICATION failed" and stops on. (The courts endpoint that `courts.py` reads is an
     exception and answers anonymously.) The rate limits belong to the account behind the token
     (`siteconfig.CL_PER_*`). Create a free account at courtlistener.com and copy the token from
     your profile's API page.
   - `RESEND_API_KEY` (only if you send the email digest).
2. Allow Actions to open pull requests (Settings > Actions > General > Workflow permissions):
   - Select "Read and write permissions".
   - Check "Allow GitHub Actions to create and approve pull requests".

## Changing a model

The model ids live **in the code**, not in repository Variables. Every funnel tier is pinned in
`scripts/update.py` (`MODEL`, `TRIAGE_MODEL`, `SCREEN_MODEL`, and the audit/crosscheck models that
inherit from them), and each watch pins its own in its own script. Changing one is a commit, which
is the point: the pin is reviewable, it is what the golden set runs against, and `model_watch.py`
can find and rewrite every occurrence of it (its `PIN_FILES`).

It used to work the other way. Each funnel workflow restated its tier's pin as
`${{ vars.OPINIONS_X_MODEL || 'claude-...' }}`, 25 restatements in six files. Two things were wrong
with that. A repository Variable set once in the GitHub UI silently outranked the repo forever, so
the id the code said it used and the id it actually used could differ with nothing erroring. And
the duplicated literal severed the inheritances the scripts had deliberately built -- the smell
model inherits the treatment-audit model, which inherits the tier-3 summarizer -- so repinning the
summarizer moved only the summarizer. All 25 were removed on 2026-08-18, and
`test_model_watch.py` now fails if a workflow ever restates a pin again.

The corresponding environment variables (`OPINIONS_MODEL`, `OPINIONS_TRIAGE_MODEL`,
`OPINIONS_SCREEN_MODEL`, `OPINIONS_SMELL_MODEL`, ...) still exist and still win when set. They are
**one-run overrides** for a local experiment or a `workflow_dispatch` you edit by hand -- not the
place a model id lives.

### Effort, and how model-watch judges a candidate

Every Anthropic request the repo makes sends an explicit reasoning effort,
`output_config: {"effort": ...}`, taken from `siteconfig.MODEL_EFFORT`. That table is keyed by
**role** (what the call is for), never by model id, and every request builder attaches its role's
level through one function, `update.with_effort`:

| Role(s) | Where | Model today | Effort |
|---|---|---|---|
| `summarize` (also the redraft of a vetoed case), `triage` | the funnel; `backfill`, `queue_cases`, `golden_check` | Opus 5, Sonnet 5 | `high` |
| `screen`, `pretriage` | the funnel's Haiku tiers | Haiku 4.5 | `low` (sent as none to Haiku 4.5) |
| `guard_fidelity`, `guard_completeness` | the finish-time guards, sync and batched; `maintain` re-validation | Sonnet 5 | `high` |
| `smell`, `treatment_audit`, `authority_audit` | the drop-reason audit (`smell_check` too), the escalated audits | Opus 5 | `high` |
| `fable_review` | Fable review of held cards and of published cards (`maintain`) | Fable 5 | `high` |
| `treatment` | the treatment watch's classifier | Sonnet 5 | `high` |
| `courtrules_extract`, `ethics_extract`, `leg_recall`, `leg_write`, `reg_write` | the rule, ethics, legislation and regulation watches | Opus 5 | `high` |
| `leg_screen`, `reg_screen` | the legislation and regulation screens | Haiku 4.5 | `low` (sent as none to Haiku 4.5) |
| `diagnose`, `dep_review` | repository maintenance | Fable 5 | `high` |

Every `high` is the documented API default of the model that role uses today, and sending a model
its default is the same as omitting it, so the requests behave exactly as they did before the
setting existed. The Haiku roles ask for `low` but still send nothing, as before: Haiku 4.5 rejects
the parameter, and `update.EFFORT_DOCUMENTED` lists it with no levels, so `with_effort` never sends
it one (`test_effort` pins this). The `low` is staged for a repin to Haiku 5.5, which thinks by
default and would otherwise run at its `medium` default; these are short classification calls.
Every role's level is explicit because a default belongs to the model: the next Opus generation
defaults to `medium`, and model-watch spent September 2026 judging it at `medium` against an
incumbent at `high` and calling the gap a regression. The funnel tiers were pinned first; until the
rest were, an Opus or Sonnet bump would have quietly moved the fidelity guards, the audits and the
watch writers to the new model's default too.

`update.with_effort` merges the level into any `output_config` a body already carries (so a future
`format` or `task_budget` survives), returns the body unchanged when nothing is sent, and the batch
path carries the field as is (`batch.from_body` passes every extra key through). `test_effort.py`
drives every builder, checks each reads its own role, and scans `scripts/` so a request body written
anywhere without `with_effort` fails CI. Raising a level is not free: `max_tokens` caps thinking plus
the answer together, and a thinking model stopped by the cap returns no answer, which
`anthropic_json` raises on. The small classification calls take their budgets from `siteconfig`,
sized for thinking plus a short JSON answer: `SCREEN_MAX_TOKENS` (2048) for the four Haiku screens,
`LEG_RECALL_MAX_TOKENS` and `TREATMENT_MAX_TOKENS` (4096) for the recall audit and the treatment
classifier, which run at `high` on models that already think by default. They were 256, 200 and
400, sized for the answer alone. A cap never reached costs nothing; re-check these before raising
any of those roles. `test_thinking.py` pins the budgets, the reading of `text` blocks after
`thinking` blocks on both transports, and the absence of request fields the newer models reject.

`update.effort_supported` sends it only where support is confirmed. `update.EFFORT_DOCUMENTED` lists
the models the bundled docs cover, with the levels each accepts (Opus 4.5 through 5.6, Sonnet 4.6,
5, 5.5 and 5.6, Haiku 4.5 and 5.5, Fable 5 through 5.2; `xhigh` from Opus 4.7 and Sonnet 5, none on
Haiku 4.5, the full ladder on every model since). A model it does not
cover, such as a newer Sonnet candidate, is never extrapolated to: it gets an effort only if the
Models API's `capabilities.effort` for that id confirms the level (looked up once per process). If
the API reports no capabilities either, no effort is sent and the run logs that the comparison may
be unmatched.

`model-watch` (daily) bumps the pins on the runner and runs `golden_check.py check|summarize --memo`
through the same request builders, so the candidate runs at the same effort as the incumbent.
Before that it checks the documented rule against the Models API's `capabilities.effort` for every
pin and candidate it covers, at the level of every role that tier serves (`model_watch.TIER_ROLES`:
the funnel tiers, the guards and audits, and the watches, since a bump moves them all), and stops as
a broken run if they disagree. The verdict is remembered in
`model_watch_state.json` under a hash of the request bodies (models, prompts, max_tokens, effort)
and the golden set, so an unchanged candidate is judged once, not daily; any change to those
inputs buys one fresh evaluation. Each verdict is posted once to the **Model watch: candidate model
evaluation** issue. Only a new regression turns the run red; a remembered one stays green and quiet.
Only clean model answers judged against the labels are remembered: if any call ended in an API or
transport error, a refusal, a max_tokens truncation or unparseable output, `golden_check` exits 4
(inconclusive), stores nothing, and the workflow files it as an infrastructure failure, not a
regression. The memo commit is pushed with the default token, so it triggers no CI run.

`maintain` (daily) runs the same `check` on the production pins through the same memo, kept in its
own `maintain_state.json`, with a canary: only a pass is reused, and only while it is younger than
`siteconfig.GOLDEN_CANARY_DAYS` (7) days. A remembered regression is checked again on the next run,
and a pass is re-earned weekly, because the key fingerprints what is sent, not what the API returns
for it.

## Test it before trusting the schedule

- From GitHub: open the Actions tab, select "Georgia Appellate Watch", and use "Run workflow" (the
  `workflow_dispatch` trigger). Watch the log; clean cards publish to `main`, and a held case opens
  the review PR.
- Locally, without writing anything:
  ```
  ANTHROPIC_API_KEY=sk-... COURTLISTENER_TOKEN=... DRY_RUN=1 python scripts/update.py
  ```
  It prints the candidates, the keep/drop decision for each, and the PR summary, but touches no
  files.

## Reviewing and publishing

Only the review lane opens a pull request; the auto lane publishes straight to `main` (see the
trust model above). When a run holds one or more cases, it opens or updates a single bundled
review PR on the `bot/opinions-review` branch. The description lists every held case with its
court, date, disposition, areas, and a link to the opinion, and says why it was held (low model
confidence, a disposition it could not state, a citation that should not be there, a cross-check
or completeness flag, an overrule/modify of an existing card, a treatment flag, or an
authority-watch hit). Read the diff, fix anything off in `opinions.json` on the branch if needed,
and **merge to accept the batch** -- or drop a single case by commenting on the PR. Two commands
drop a case (both apply only the remaining cases on merge), differing in what happens to the
dropped case:

- **`/veto <cluster_id>`** -- the draft was bad; leave the case un-seen and redraft-log it, so a
  later run rediscovers and redrafts it. Not permanent.
- **`/decline <cluster_id>`** -- the case is not worth carding (a thin jurisdictional order, out
  of scope); mark it **seen** so the funnel never redrafts it. Permanent, and it costs nothing on
  later scans -- the paper cut a bare veto leaves (the case returns, at Opus cost, every scan it is
  still in the feed window) is exactly what `/decline` closes. Recorded in `review/declined.json`
  on the branch and read by `review_apply` at merge.

How the review branch is built, and why the push step looks the way it does -- do not
"simplify" it. Every run **rebuilds** `bot/opinions-review` from current `main` and re-adds the
staged `review/` files, so the branch's only diff from `main` is those data files. That is the
load-bearing invariant: merging the PR can never revert an auto card that landed on `main`
meanwhile, which is what fixed the old stuck-PR failure. Because the branch is rebuilt each run,
the funnel force-pushes it -- but with `--force-with-lease`, not `-f`, so a `/veto` that landed
since the run's fetch makes the lease stale and the push is **rejected** rather than silently
clobbering the veto (the run then alerts, and the next scan rebuilds with the veto intact). The
`/veto` workflow correspondingly retries against a moved branch and shouts "do not merge until
confirmation posts" if it cannot converge.

That branch-level lease is not the only line of defense. A `/veto` or `/decline` also records the
cluster id in `review/vetoed.json` / `review/declined.json` on the branch, and `review_apply`
treats those markers as **authoritative**: it refuses to publish a case a human dropped even if a
racing scan restored its staged file (the apply-side backstop). So the veto guarantee is enforced
in tested Python (`scripts/test_review.py`), not only in the workflow shell -- the shell rebuild is
an optimization, the marker is the guarantee. Still, treat the reconciliation as correctness-
critical and do not "simplify" the lease.

## Editing content by hand

`opinions.json` is the source of truth. To add, correct, or remove an entry by hand, edit
`opinions.json` and then rebuild:
```
python scripts/render.py
```
Do not edit the cards between the markers in `opinions.html`, the archive, the permalink pages, or
the feeds directly; the renderer overwrites them. A source edit that changes derived HTML rides a
branch and PR, where CI flags render-idempotency (expected), and `render-sync.yml` then regenerates
and commits the HTML. An edit that touches no derived output, a workflow, a config, a doc, or a
state file, goes straight to main.

Each entry is one JSON object. The fields:

- `cluster_id` (integer): the CourtListener cluster id. It is the unique key and the
  permalink slug (`/o/<cluster_id>`), so it must be unique and must never change.
- `name`, `court`, `division`, `date` (`YYYY-MM-DD`), `dockets` (list), `disposition`, and
  `precedential` (`published` or `unpublished`): the case identity. `division` may be empty
  for a court without one.
- `areas` (list): practice-area codes from `siteconfig.AREA_CODES`; they drive the filters,
  the `data-areas` attribute, and the RSS categories.
- `url`: the CourtListener opinion link. `official_url` (optional): the court's own PDF.
- `synopsis`: the summary shown on the card and in the feed. `why`: the one-line relevance.
- Optional enrichment: `law_applied`, `additional_holdings` (list), `first_impression`,
  `tort_reform`, and `editor_note`.
- Pipeline-managed, leave them alone: `first_seen`, and the `treatment*` and `treated_by`
  fields the authority watch sets.

When adding an entry by hand, copy an existing one for shape.

## Tuning

These are environment variables. Export them for a local run, or set them as `env:` on the funnel
step. Only a few are also read from a repository Variable, because `opinions.yml` passes those
through: `OPINIONS_MAX`, `OPINIONS_FABLE_REVIEW` and the four `OPINIONS_*_BATCH_SEC` budgets. A model
id is never one of them (see "Changing a model").

- `OPINIONS_MODEL` (default `claude-opus-5`): the Tier 3 summarizer.
- `OPINIONS_TRIAGE_MODEL` (default `claude-sonnet-5`): the Tier 2 full-read gate. `""` disables it.
- `OPINIONS_SCREEN_MODEL` (default `claude-haiku-4-5`): the Tier 1 excerpt screen. `""`
  disables it.
- `OPINIONS_PRETRIAGE_MODEL` (default `claude-haiku-4-5`): the Tier 1.5 Haiku full-read screen, on by
  default. `""` disables it. Run the golden set's `recall` mode after changing it.
- `OPINIONS_CROSSCHECK_MODEL`, `OPINIONS_COMPLETENESS_MODEL` (default: the triage model): the
  per-card fidelity and completeness checks. `""` disables either.
- `OPINIONS_CROSSCHECK_TRIES` (default `3`): how many times the fidelity crosscheck re-asks on a
  flag, standing only on a majority, so a one-roll false flag is damped. `1` keeps the
  verbatim-quote grounding but disables the re-ask.
- `OPINIONS_COMPLETENESS_TRIES` (default `3`): the same re-ask consensus for the completeness check.
  `1` keeps the grounding but disables the re-ask.
- `OPINIONS_AUDIT_MODEL` (default: the summarizer model): confirms a flagged adverse-treatment event,
  for both a carded case and a watched authority, before anything is flagged. Not disablable.

The three derived checks track a primary model by default: cross-check and completeness follow
`OPINIONS_TRIAGE_MODEL`, and the audit follows `OPINIONS_MODEL`. So a full model-generation upgrade is
a few pin edits in `scripts/update.py`, and the derived checks move with them.

- `OPINIONS_JURISDICTION` (default `ga`): the active jurisdiction key in `scripts/jurisdictions.py`.
- `OPINIONS_COURTS` (default: the active jurisdiction's full court set, currently the eight courts
  listed under Coverage): CourtListener court ids, comma-separated, to narrow the active set.
- `OPINIONS_LOOKBACK` (default `21`): days to look back on the first run, before state exists.
- `OPINIONS_MAX` (code default `25`; the workflow raises it to `80` for heavy filing days): cap on
  opinions evaluated per run.
- `OPINIONS_MAXCHARS` (default `60000`): characters of opinion text sent to triage and the summarizer.
- `OPINIONS_MAX_TOKENS` (default `4096`): summarizer output token cap.
- `OPINIONS_DEBUG=1`: log every model call and full API error bodies.
- Schedule: edit the `cron` line in the workflow (`17 */4 * * *`, every four hours). It is in UTC.

A handful of other guards (`OPINIONS_BUDGET_SEC`, `OPINIONS_BREAKER`, `OPINIONS_SEARCH_BUDGET_SEC`,
`OPINIONS_SEEN_CAP`, `OPINIONS_FEED_MAX_BYTES`, `OPINIONS_PDF_MAX_BYTES`, `DRY_RUN`) are documented at
the top of `scripts/update.py`. The CourtListener rate limits are set in `scripts/siteconfig.py`
(`CL_PER_MINUTE`, `CL_PER_HOUR`, `CL_PER_DAY`, `CL_RATE_MARGIN`; not repository Variables) and
explained at the top of `scripts/cl_rate.py`; the reverse-sweep budget (including
`TREATMENT_PENDING_TRIES`, the per-citer re-sweep giveup) is documented at the top of
`scripts/treatment.py`.

## Cost

The funnel keeps the cost of each opinion low: Haiku screens everything, Sonnet reads only the
survivors, and Opus only drafts confirmed keepers, through the 50%-priced Batch API. The month is
not pennies, though. Modeled in December 2026, a normal month cost about $51 on the API as the code
stood. No token usage was ever logged, so that is a reconstruction good to about ±50%: August and
September 2026 volumes from `opinions_pipeline_log.jsonl` (about 870 opinions screened, 74 triaged
and 41 drafted a month), prompt sizes measured from the code, output and thinking tokens estimated,
and list prices. The Console's Usage & Cost export is the way to calibrate it.

The largest line is not the funnel but `maintain`'s daily golden check: about $23 a month (30 runs
at about $0.76, re-run every day whether or not anything changed). Then come the funnel itself
(about $13), maintain's synchronous re-validation (about $6), one model-watch eval (about $4),
legislation (about $2.50), queue (about $1.30), and under $1 between court rules, ethics,
regulations, the weekly drop-reason audit and dep-review. Memoizing the golden check, so that it
re-runs only when a model, a prompt, an effort or the golden set changes, plus a weekly canary, was
the first and cheapest lever, worth about $20 a month; it has been in place since 2026-12-23 (PR
#400), as has batching maintain's re-validation. With maintain's re-validation, the carried
triage and guard work and the model-watch evals also going through Batches, a month comes to about
$23, and to about $18 once the newer Haiku and Opus pass the golden set.

A restart after a long pause costs extra. The gap from 2026-10-01 to late December was modeled at
about $80, most of it the backfill sweep, which triages and drafts synchronously
(docs/MAINTENANCE.md, "How to resume"). The only fixed bill is the yearly .law renewal; the CDN,
the runners, and the repository are free.
