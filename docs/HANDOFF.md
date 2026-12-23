# HANDOFF.md

Updated 2026-12-23. The session-to-session working reference: where the site stands, what is
open, and the external loose ends. The durable how-to lives in the docs below; shipped history
lives in ROADMAP.md.

To brief a new session: "Fetch and read the codeload tarball of main,
<https://codeload.github.com/devinhorowitz/horowitz.law/tar.gz/refs/heads/main>, read ../AGENTS.md,
then <task>." Use codeload, not raw.githubusercontent, which lags by minutes.

## The docs

Read these before changing anything:

- ../AGENTS.md: how to operate the repo, verifying state, deploying, validating, the session
  protocol, and the landmines.
- MAINTENANCE.md: what to edit and what is generated, the workflow catalog, the common tasks, and
  dormant mode with its resume checklist.
- PIPELINE.md: how the opinions pipeline works and how to tune it, the opinions.json card schema,
  and what it costs.
- LEGISLATION.md and MCP.md: the legislative watch and the MCP server.
- ../README.md: what the site is.
- ROADMAP.md: what has shipped and what is planned.

This file carries the current working state; those carry the durable how-to.

## Where the site stands (verified 2026-12-23)

**Paused since 2026-10-01.** The Anthropic Console ran out of credit on 2026-10-01, the third
time since July (after 2026-07-26 and 2026-09-10). Until the switch below landed, every job that
calls Claude failed on every run and reported it: 771 rejected calls by 2026-12-09, and several
hundred bot comments on the failure-tracking issues.
Since PR #381 (merged 2026-12-10), `DORMANT = "2026-10-01"` in `scripts/siteconfig.py` skips every
paid job before it starts, and the site says it is paused: a notice on `/opinions`,
`/legislation`, `/subscribe` and `/follow`, `/health.txt` reading `paused since 2026-10-01`, and
the MCP server reporting `health: "paused"`. MAINTENANCE.md, "Dormant mode", has the mechanics and
the resume checklist.

127 cards, the newest filed 2026-09-29: Court of Appeals of Georgia 48, Eleventh Circuit 31,
Supreme Court of Georgia 21, Florida District Courts of Appeal 17, SCOTUS 6, Supreme Court of
Florida 2, Supreme Court of Alabama 2. The Court of Civil Appeals of Alabama has not carded.
Production equals `main`: the last deploying commit is 053d7ca (PR #388, 2026-12-12), and every
commit since is keepalive or link-checker state, which deploys nothing. Every scheduled run since
2026-12-10 is green.

The model pins have not moved since the pause: claude-opus-5 (the summarizer and the watch
writers), claude-sonnet-5 (triage, the two guards, treatment), claude-haiku-4-5 (the screens) and
claude-fable-5 (held-card review, diagnose, dep-review).

**What still runs while paused**, all free:

- the keepalive (maintain.yml's own job, daily). It is the only thing stopping GitHub from
  disabling every scheduled workflow after 60 days.
- render-sync (daily). It refreshes its PR (#391) every day, and nobody merges it (see Open pull
  requests).
- links (a weekly crawl and a daily re-check of suspects). It keeps issue #382 open on the 9 dead
  gasupreme.us links.
- lighthouse (Mondays).
- heartbeat (daily): the keepalive-age check, and the skill-manifest age check, which comments on
  issue #343 every day.
- model-watch's free check (daily; a GET of the Models API, no credit). It lists claude-opus-5-6,
  claude-sonnet-5-6 and claude-haiku-5-5 as newer than the pins (claude-fable-5-2 is reported,
  never proposed), and its daily success suggests the API key is still valid.
- CI, ruff, CodeQL, Dependabot, automerge (which merges nothing), and reclaim-probe (an expired
  experiment, being deleted).

GitHub fires only about 2 of the 6 four-hourly opinions slots a day (64 runs in the last 30 days,
against 5.4 a day in August). No external monitor exists: `HEARTBEAT_PING_URL` is unset, so nothing
outside GitHub notices if every cron dies.

## Fixed in December (PRs #379-#388)

- #379: the CSP console errors that broke the service worker and the speculation rules; tighter
  CSP guards in `check_site`; the service worker no longer pins pages; LF line endings everywhere.
- #380: a fresh `app.js` token to escape a poisoned edge cache (superseded by #383).
- #381: dormant mode: one switch in siteconfig, every Claude job gated on it, a refusal in code
  as the backstop, and the paused wording on the site.
- #383: CSS and JS served from content-hashed filenames under `/a/`; the service worker moved to
  `/service-worker.js` (`/sw.js` stays as a byte-identical copy).
- #384 and #366: setup-python 7.1.0 and pypdf 6.21.2.
- #385: the coverage page (`/ga-alert-coverage`) drops its pass-through Trusted Types default
  policy; `check_site` now rejects any `default` policy.
- #386: the home-page portraits hashed under `/a/`; no `?v=` token anywhere.
- #387: the resume's ProfilePage JSON-LD uses `mainEntity` (a Search Console flag).
- #388: Pages Functions run only on `/api/subscribe` and `/mcp` (`_routes.json`), so static
  requests stop counting against the Functions cap; pages.dev answers with noindex instead of a
  redirect.

## Open pull requests and issues

automerge merges none of these: its author checks compare `github-actions[bot]` and
`dependabot[bot]`, and `gh` reports `app/github-actions` and `app/dependabot`. Each needs a person.
The Dependabot PRs are green on smoke and the Cloudflare preview; #391's preview built, and its CI
has not run: each run waits for a person to approve it (a bot PR).

- #395, pypdf 6.21.2 to 7.4.0. Security: it clears the 16 open high-severity pypdf alerts. Merge it
  before anything parses a court PDF again. #397 (pypdf 7.2.0) duplicates it: close it.
- #389 (setup-node 7.2.0), #393 (pyyaml 6.0.5), #394 (create-pull-request 8.1.4) and #396
  (create-issue-from-file 6.1.0): merge.
- #392, lighthouse-ci-action 13.8.0, a major bump: merge, then check the next Monday Lighthouse run.
- #391, render-sync: a faithful re-render that drops two cards aged out of the two-year window
  (both stay in `/archive` and `/o/`). Merge it on or after 2027-01-01, once it has refreshed, so
  the same merge carries the 2027 footer year.

Open issues: #343 (the skill manifest dates from 2026-06-20, past its 90-day limit), #356 (the
model-watch verdict of 2026-10-01, now stale: none of today's candidates is judged), and #382 (the
gasupreme.us links).

## Being built (2026-12-23)

Five branches, each from `main` at 67ac7bb, built to merge in any order:

- `claude/gasupreme-gov`: the Supreme Court of Georgia moved its site from gasupreme.us to
  gasupreme.gov. The branch moves `GASUPREME_HOST`, the fallback in `official_ga.py` and the
  opinions.yml allowlist, and rewrites the 9 official links in opinions.json with a re-render.
  Without it, the Georgia intake loses its release dating and official PDFs on resume.
- `claude/model-readiness`: makes the newer models safe to judge. It adds them to
  `EFFORT_DOCUMENTED` (so a candidate runs at the same effort as its incumbent), sets effort for
  the Haiku roles, raises `max_tokens` on the Haiku screens so thinking fits, makes response
  parsing tolerate thinking blocks, and corrects the comment on the undated Haiku alias.
- `claude/maintain-cost`: memoizes maintain's daily golden check with a weekly canary, and moves
  `MAINTAIN_BATCH` into siteconfig. The golden check is the largest line of a normal month.
- `claude/dormant-hygiene`: moves the CourtListener limits into siteconfig and drops the
  `vars.CL_PER_*` wiring; fixes the `cl_rate.py` docstring and the "optional token" wording;
  deletes reclaim-probe.yml; makes heartbeat's skill-manifest check dormant-aware.
- `claude/docs-refresh`: this file, the AGENTS.md landmines, the resume checklist, PIPELINE's cost
  and treatment wording, and the requirements comments.

## Cost

No token usage was ever logged, so every figure here is a reconstruction good to about ±50%. The
Console's Usage & Cost export for June-October 2026 would calibrate it. The basis is in
PIPELINE.md, "Cost".

- **Catch-up** (the gap since 2026-10-01, the model evals, the legislation backlog): about $80 as
  built. About $41 at the same quality, with Batches and a Haiku pretriage tier in the backfill
  sweep and the request-shape fixes in before the evals. A dry run over the whole backfill window
  adds about $55, because a dry run still pays for every model call.
- **Normal month**: about $51 as built. The largest line is maintain's daily golden check (about
  $23), then the funnel (about $13), maintain's re-validation (about $6) and one model-watch eval
  (about $4). About $23 after the golden-check memo and batching (maintain's re-validation, the
  carried triage and guard work, the model-watch evals). About $18 once the newer Haiku and Opus
  pass the golden set.
- **Recommended top-up: $300**, in a Console workspace for this key with a spend limit: about $150
  for the catch-up month, then about $75 a month as built, or about $40 after the golden-check
  memo. $300 covers the catch-up plus about three months as built, with about $67 to spare, or
  about nine months at $23. Read the Console Usage page after two weeks and recalibrate before
  buying more. Do not buy a year up front until the Billing terms say whether prepaid credits
  expire.

## Operating doctrine

The general doctrine now lives in ../AGENTS.md (state verification, the render-sync deploy flow, the
validation bar, the request-shape landmines, the CourtListener constraints) and MAINTENANCE.md (the
source-to-generated map, the CSP-hash invariant, the Cloudflare settings). A few rules specific to
the editorial content, not repeated there:

- Treatment is human-gated. The machine may only set "caution"; "negative" and "superseded"
  require a human Shepard's read. editor_note is human-only everywhere. Assistant drafts are
  ratified by upload, never self-applied.
- Golden set: append-mostly; anchors must be unambiguous keepers; fix-on-arrival applies only to
  never-validated entries.
- The funnel's feed window anchors to the last state date minus two days, so a late-ingested
  cluster (SCOTUS slip opinions especially) can pass unseen. The remedy is a backfill seed
  (`OPINIONS_SEED`, for example `10858760:scotus`, dry_run first).

## Open work

The ranked queue, short form. Steps 1-4 need no credit.

1. Merge the Dependabot PRs (above): #395 first, close #397.
2. Land the five branches above.
3. CourtListener: the account is on the free tier (5 requests a minute, 50 an hour, 125 a day, no
   membership), shared with interactive research. Until the limits live in siteconfig, set the
   `CL_PER_*` Variables to 5/50/125 or delete them. Confirm the `COURTLISTENER_TOKEN` secret:
   anonymous REST requests now get a 401.
4. The backfill plan (MAINTENANCE.md, resume step 6): a narrow dry run only, windows sized to one
   dispatch, dispatches scheduled against the daily quota. Optional first: add Batches and the
   Haiku pretriage tier to backfill's sweep mode (size M), which brings the backfill from about $55
   to about $26.
5. Fund the Console: $300 with a spend limit.
6. Resume in the MAINTENANCE.md order: the free model-watch check; the paid eval of the new
   candidates (about $7-10 once model-readiness has landed; close #356); maintain with
   `run_while_dormant` (about $1); legislation before 2027-01-29; the backfill (about $55 as built);
   regenerate `skill-authorities.json`; clear `DORMANT` (the funnel then walks about 105 Supreme
   Court of Georgia items, 8 a run); a digest dry run.
7. Date-forced, funded or not: merge render-sync on or after 2027-01-01 and again before
   2027-05-30 (`security.txt`).
8. The legislation backlog: about six weekly runs. Start by mid-February 2027; the General Assembly
   convenes 2027-01-11.
9. Treatment catch-up by hand, after the backfill (they share the CourtListener quota): 10 cards
   never swept, about 30-35 citers, $0.2-1.2.
10. Further cost levers, saving about $8-10 a month: carry triage and guard batches to the next
    run, run the golden evals through Batches, repin to Haiku 5.5 and Opus 5.6 if they pass, retire
    the model smell pass (the owner's call: 0 recoveries in 37 reads), move the Fable pins to
    claude-fable-5-2 (20% cheaper).
11. Hygiene: delete the 24 merged or stale branches and turn on "Automatically delete head
    branches"; decide whether automerge should accept the `app/...` logins, which turns on
    unattended merges (the owner's call).
12. Cloudflare: turn off Web Analytics auto-injection (its beacon is blocked by the CSP and costs a
    Lighthouse console error); keep hunting the zone-wide ACAO header (below).
13. Monitoring: set `HEARTBEAT_PING_URL` and add its host to heartbeat's allowlist; find out why
    GitHub fires so few opinions slots; fix or remove diagnose.yml, which never triggers.
14. Optional recoveries: the 311 unpublished Eleventh Circuit opinions in the gap (about 3 cards)
    by a separate sweep; FMCSA rule 2026-20325, already past the 45-day regulations lookback, by a
    one-off longer lookback; pin the `/opinions` window to the `DORMANT` date if the pause goes on.

Carried from June, still open:

- Periodic log digest. `opinions_pipeline_log.jsonl` accumulates one record per run but nothing
  summarizes it. A small reader plus a weekly job could post rolling stats to the run summary or
  a digest issue.
- Late-ingestion recall. CourtListener can publish a cluster weeks after its dateFiled and the
  since-window then skips it. The remaining piece is a detector for feed items whose dateFiled
  sits well behind the window, routing them to the seed.

Feature candidates:

- Professional-image set: a professional-responsibility footer line on /opinions, /archive, and
  the permalinks (index and subscribe already carry it); a curator byline on the Watch intro
  linking the resume; a first-impressions quick-filter chip.
- Annotated landmarks: editor notes on the flagship cards (Phillips, Quynn, Martin, and Toyo are
  carded and noteless; Montgomery is the prime candidate).
- Florida in full: the composite `RESEND_TOPIC_MAP` keys, the HMAC v2 confirm token with a grace
  window, per-state digests by membership, and the overlay-to-full mode flip that springs the
  dormant subscribe checkboxes.
- Web Push for the installed app: a VAPID keypair, a subscribe endpoint (Pages Function plus KV),
  and a sender step on the alert workflow.

## Open questions for Devin

- Actual spend. The Console Usage & Cost export and the Billing purchase history would replace the
  ±50% reconstruction.
- Repository Variables and secrets could not be read from a session (`CL_PER_*`, `MAINTAIN_BATCH`,
  `OPINIONS_*_BATCH_SEC`, `OPINIONS_FABLE_REVIEW`, `LEGISLATION_*`). Check them in Settings; by
  the standing rule, any that is not a secret belongs in `scripts/siteconfig.py`.
- Do prepaid Console credits expire? Do you want auto-reload?
- Is the organization under zero data retention? Opus 5.6 needs 30-day retention (a ZDR
  organization gets a 400), which would leave Opus 5.5, which regressed on the golden set.
- Backfilled cards skip the fidelity and completeness guards and rely on the backfill PR's review.
  Accept that, or pay for the guards in the sweep?
- Per-call latency at high effort was never measured. It sets how much of a court one 3,000 s
  backfill dispatch covers.
- Why does GitHub fire only about 2 of the 6 opinions slots a day?
- Where will `skill-authorities.json` be regenerated? It needs `/mnt/skills/user`, which neither CI
  nor a cloud session mounts.
- Recover the 311 unpublished Eleventh Circuit opinions from the gap?
- The 2027 Georgia session: the first gated legislation run will show whether LegiScan lists the
  2027-2028 session. The US overlay's backlog is unknown.
- Has a Haiku 4.5 deprecation notice reached the Console account email? It retires no sooner than
  60 days after a notice: 2027-02-21 for a notice sent on 2026-12-23.

## External, non-repo

- Cloudflare: a zone-wide `Access-Control-Allow-Origin: *` header is injected and the font
  Cache-Control is duplicated. The origin (_headers and the middleware) is exonerated, and the
  pages.dev differential localized it to the horowitz.law zone layer. Hunt order: Rules >
  Overview; Zero Trust > Access > Applications (the CORS panel); Rules > Snippets; the zone's
  Workers Routes; legacy Page Rules. Enumerate first, change nothing. Still present 2026-12-23.
- Cloudflare: Web Analytics is still auto-injected into HTML served to browsers. The CSP blocks
  its beacon by design (the site has no analytics), which logs a console error. Turn it off in
  the dashboard (Workers & Pages > horowitz-law > Metrics > Web Analytics); do not widen the CSP.
- Cloudflare: the edge still holds the old `/sw.js` (`gaw-v3`) immutable, from the retired
  `/*.js` rule. The worker now lives at `/service-worker.js` and `/sw.js` is a byte-identical
  copy, so nothing is broken. Delete `public/sw.js` once that entry has aged out (December 2027),
  or sooner after a purge of `/sw.js`. MAINTENANCE.md, "Asset versioning", lists the companion
  edits.
- Ko-fi: the one-line colophon sponsor swap, once the URL exists.
- devin@horowitz.law via Cloudflare Email Routing: still an open question.
- LinkedIn cadence from the Monday digest: a habit, not code; permalinks already unfurl with
  proper cards.
