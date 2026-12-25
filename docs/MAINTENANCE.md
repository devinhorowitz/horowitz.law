# Maintaining horowitz.law

How the site is kept current: what to edit by hand, what is generated and should be
left alone, and how a change reaches production. For the pipeline's internals and
tuning, see [PIPELINE.md](./PIPELINE.md); for what is planned, [ROADMAP.md](./ROADMAP.md).

## The one rule

The site is half hand-written and half machine-generated. Every generated file is
built from a source by `scripts/render.py`. Editing a generated file directly is wasted
work: the next render overwrites it, or it drifts out of sync with its source and CI
flags the drift. So edit the source, never the output.

A file is generated if either is true:

- it carries `<!-- name:start -->` / `<!-- name:end -->` markers (the region between
  them is injected from a source), or
- it appears in the generated list under "What to edit, and what to leave alone" below.

## The deploy loop

Almost every change follows one loop:

1. Edit the source file, in a clone or in the GitHub web editor.
2. Get it onto `main`: push it, merge a pull request, or commit in the web UI. Cloudflare deploys
   the site from every push to `main` that carries no skip token.
3. If the source feeds a generated file, run the **render-sync** workflow from the
   Actions tab. It re-renders from the committed source and, only if the pages drifted,
   opens one review PR.
4. Review and merge that PR.

Two things to expect:

- A source-only change with no rendered output (a script, a workflow, `base.css`,
  `.gitignore`) needs no render-sync. CI runs on the push and that is enough.
- After a source PR that changes rendered output, the CI render-idempotency check goes
  red until render-sync catches up. That red is expected, not a failure: the source is
  ahead of the pages, which is exactly what render-sync exists to reconcile.

render-sync also runs once a day on its own, so a forgotten render heals within 24 hours.
If you upload regenerated pages alongside the source (the pre-rendered path), CI stays
green and no render-sync PR is needed.

Uploading by hand: drag a whole folder rather than selecting files one by one, which
silently strands some. The web UI drops dotfiles (anything starting with `.`) on a
folder drag, so upload `.gitignore`, `.well-known/`, and `.github/` files individually.

## What to edit, and what to leave alone

> **Layout.** The deployed site lives in `public/` (Cloudflare's `pages_build_output_dir`).
> Where this section names a served file by basename, it means the file under `public/` --
> e.g. `base.css` is `public/base.css`, `_headers` is `public/_headers`, `o/*.html` is
> `public/o/*.html`. Pipeline data and state (`opinions.json`, `opinions_state.json`, the
> logs, `queue.txt`) plus all tooling (`scripts/`, `functions/`, the workflows, `README.md`,
> config) stay at the repo root; these docs live in `docs/`. `functions/` must stay at the
> root, **not** inside `public/`, per Cloudflare's Pages Functions requirement.

### Hand-edit (the sources)

- `opinions.json`: the Georgia Appellate Watch data, and the source of truth for every
  opinion page, feed, and permalink. The pipeline writes it, but you hand-edit it to fix
  or remove a card.
- `../resume.md`: résumé content, rendered to `resume.html`.
- `../README.md`: the readme, and the source of the colophon's shared prose.
- `../AGENTS.md`, `PIPELINE.md`, `ROADMAP.md`, `MAINTENANCE.md`, `LEGISLATION.md`, `MCP.md`:
  standalone docs, rendered into nothing. (`HANDOFF.md` is a development scratchpad, not part of the
  published site.)
- `siteconfig.py`: site identity, the `COVERAGE` coverage line, page descriptions, the practice-area
  labels, the pipeline's switches and limits, and `PAGES`, the registry of top-level pages that
  drives the `/404` link list and the sitemap's static URLs. One place for the copy and the page
  list that appear across pages.
- `scripts/*.py`: the pipeline, the renderer, and the helpers.
- `app.js`, `opinions.js`, `subscribe.js`, `base.css`, `service-worker.js`, `functions/*`:
  front end, the service worker, and the subscribe serverless function. Pages load the first
  four from their content-hashed copies under `a/` (see "Asset versioning" below), so after
  editing one run `python scripts/check_site.py --fix` or render. `sw.js` is a
  byte-identical copy of `service-worker.js`, never edited on its own.
- Config and assets: `_headers`, `_redirects`, `wrangler.toml`, `robots.txt`, both
  manifests, `ruff.toml`, `lighthouserc.json`, `.gitignore`, `.lycheeignore`, the
  workflows, `.github/dependabot.yml`, `.well-known/mta-sts.txt`, `humans.txt`,
  the fonts, icons, `og-card.jpg`, the portraits, and `contact.vcf`. The home page loads the
  portraits (`devin-dark` and `devin-light`, `.avif` and `.webp`) from their content-hashed copies
  under `a/`, like the scripts (see "Asset versioning" below).
  (The QR contact card `devin-horowitz.vcf` is *generated* from `siteconfig.py`, not
  hand-edited — see the generated list below.)
- Page layout and heads: `index.html`, `404.html`, and `subscribe.html` are hand-edited
  shells. render stamps them and fills any marker regions they carry: the `/404` link list
  comes from `siteconfig.PAGES`, and `subscribe.html`'s area and jurisdiction choices from
  the registries. The heads of the generated pages are hand-edited the same way.

### Generated, never hand-edit (render writes these; run render-sync after editing the source)

- From `opinions.json`: `opinions.html`, `archive.html`, `opinions.xml`, `changes.html`,
  `changes.xml`, `stats.html`, `digests.html`, `o/*.html` (the permalinks), and
  `areas/*.json` (the per-area slices). Also `sitemap.xml`'s permalink entries; its static
  URLs come from `siteconfig.PAGES` (below).
- From `../resume.md`: `resume.html` (the four `resume-*` marker regions).
- From `../README.md`: `colophon.html` (the five `col-*` marker regions). Colophon-only text
  outside those regions is edited in `colophon.html` directly.
- From `siteconfig.py`: the meta, Open Graph, and Twitter descriptions and identity fields
  on the pages (the `data-cfg` hooks); the `/404` link list and `sitemap.xml`'s static URLs
  (both from `PAGES`); `.well-known/security.txt`; and `devin-horowitz.vcf`, the QR contact
  card, whose fields render stamps from the `siteconfig.py` identity.
- From `siteconfig.py` `DORMANT` (see "Dormant mode" below): `health.txt`, the `dormant` marker
  regions on `opinions.html`, `legislation.html`, `subscribe.html`, `follow.html` and `index.html`,
  a sentence in `opinions.xml`'s description, and the `dormant` flag in `api/feed.json`.
- From `base.css`, `app.js`, `opinions.js`, `subscribe.js` and the four portraits
  (`devin-dark.avif`, `devin-dark.webp`, `devin-light.avif`, `devin-light.webp`): their
  content-hashed copies `a/<stem>.<hash>.<ext>` (see "Asset versioning" below). render writes the
  current copies, deletes stale ones, and points every page at the current names.
- render also stamps the footer year on every page.

### Auto-written state, never hand-edit (committed on purpose, for transparency)

- The funnel and its audits: `opinions_state.json`, `opinions_pending_review.json`,
  `opinions_rejections.jsonl`, `opinions_redraft.jsonl`, `opinions_pipeline_log.jsonl`,
  `opinions_fable_review.jsonl`, `status.json`, `treatment_state.json`, `skill-authorities.json`,
  `skill_alert_state.json`, `scripts/golden_set.json`.
- The Legislative & Regulatory Watch: each watch's `*_state.json` and `*_log.jsonl`
  (`legislation`, `regulations`, `courtrules`, `ethics`), `legislation_rejections.jsonl`,
  `regulations_rejections.jsonl`, and `watch_batches.json` (its carried batches; see
  LEGISLATION.md). The cards themselves (`legislation.json` and its three siblings) are edited on
  the review PR, like `opinions.json`.
- Upkeep: `model_watch_state.json`, `maintain_state.json` (maintenance's remembered golden verdicts;
  created by the first real run), `link_suspects.json`, and `.github/keepalive.txt`.

### Not in the repo (gitignored, written at runtime)

The dry-run previews (`digest_preview.html`, `digest_legislation_preview.html`,
`alert_preview.html`), and the pull-request, issue and report bodies the scripts write under
`scripts/` for a workflow to post. `.gitignore` is the full list; none of them is ever committed.

## Common tasks

- **Change résumé content.** Edit `../resume.md`, run render-sync. `resume.html` regenerates.
- **Fix or remove an opinion card.** Edit the card object in `opinions.json`, run
  render-sync. It regenerates the page, archive, feed, sitemap, and area slices, and
  prunes the permalink. The pipeline will not re-add a removed card, because its cluster
  stays in `opinions_state.json` seen_clusters.
- **Edit the colophon's shared prose** (stack, hosting, under the hood, what isn't here,
  source). Edit `../README.md`, run render-sync. The five `col-*` regions regenerate.
- **Change a page description, the site identity, or the coverage line.** Edit
  `siteconfig.py` (`IDENTITY`, `COVERAGE`), run render-sync. The pages pick it up through
  the `data-cfg` hooks.
- **Add or change a top-level page.** Edit the `PAGES` registry in `siteconfig.py`, run
  render-sync. One tuple `(path, label, changefreq, priority, lastmod)` adds the page to
  both the `/404` link list and the sitemap's static URLs. An empty label keeps it out of
  the `/404` list (home is sitemap-only); an empty lastmod lets render date it from the
  feed. Never hand-edit `404.html`'s link list or `sitemap.xml`'s URLs.
- **Add a monitored court or jurisdiction.** Edit one `JURISDICTIONS` entry in
  `scripts/jurisdictions.py`. If it joins the curated core, also update `COVERAGE` in
  `siteconfig.py` so the descriptions name it.
- **Add a case by hand.** Commit its CourtListener URL or cluster id to `queue.txt`; the
  queue workflow picks it up.
- **Bump a dependency (GitHub Action or Python).** Dependabot opens the PR; read the changelog and
  merge (or close) it by hand. Nothing merges it for you. On a major bump, `dep-review` posts an AI
  second opinion first (while the site is live; it is paused with the other paid jobs).
- **Delete the merged branches.** Only when the owner asks, and re-check right before deleting,
  because a branch can gain commits. Work in a full clone with push access and `gh` signed in:

  1. List the candidates with their commit ids, and keep the list. Any of them can be restored from it
     with `git push origin <id>:refs/heads/<name>`.

     ```
     git fetch --prune origin
     git branch -r --merged origin/main --format='%(refname:lstrip=3) %(objectname)' | grep -Ev '^(HEAD|main|bot/|dependabot/)'
     ```

     `bot/*` stays because the workflows push to those names, and Dependabot removes its own
     branches. A squash-merged branch does not show here, because its commits are not in `main`: leave
     it unless the owner names it.
  2. Drop any name that an open pull request uses, as its head or as its base (deleting a base closes
     the pull request): `gh pr list --state open --json number,headRefName,baseRefName`.
  3. Delete by name, with every name written out: `git push origin --delete <name> <name> ...`.
  4. Confirm with `git ls-remote --heads origin`, and give the owner the list from step 1.

  If the delete is refused with HTTP 403, that session's access cannot delete branches (a cloud session
  got this on 2026-12-25). Do not look for another route: hand the owner the command from step 3.
- **Tune the pipeline.** Model ids live in the scripts (PIPELINE.md, "Changing a model"); switches,
  limits and effort levels live in `scripts/siteconfig.py`. A few budgets can also be overridden by
  a repository Variable (PIPELINE.md, "Tuning").
- **Edit the stylesheet or a script, or replace a portrait** (`base.css`, `app.js`,
  `opinions.js`, `subscribe.js`, `devin-dark.avif`, `devin-dark.webp`, `devin-light.avif`,
  `devin-light.webp`). Edit or replace the source at `public/<name>`, keeping its name, then run
  `python scripts/check_site.py --fix` (or `python scripts/render.py`), then commit the
  source, the new `a/` copy, every page it restamped, and the deletion of the old `a/` copy
  together. A web-UI upload cannot delete a file, and `check_site` fails while the old copy
  remains, so from the web UI upload the source alone and let render-sync open the PR instead.
  Never rename or edit a file in `a/` by hand.
- **Change the service worker.** Edit `public/service-worker.js`, bump its `CACHE` constant
  if the strategy changed, run `python scripts/check_site.py --fix` (it copies the file
  over `sw.js`), and commit both.

## Asset versioning

The stylesheet, the three page scripts and the home page's four portraits are served from
content-hashed filenames. Each keeps its editable source at `public/<name>` (for example
`public/app.js` or `public/devin-dark.webp`). A byte-identical copy is served from
`public/a/<stem>.<hash>.<ext>` (for example `/a/app.d5bc2e1d4f.js` or
`/a/devin-dark.713262b3ad.webp`), where `<hash>` is the first 10 hex characters of the source's
sha256. Every page references the copy and never the source, in an `href`, a `src`, or each
candidate URL of a `srcset` (its `1x`/`640w` descriptors kept as they are). `_headers` makes
`/a/*` immutable for a year. It is the only immutable rule, and no other rule may set a header it
sets on `/a/*`. Everything else, the sources and the service worker included, keeps Pages'
default revalidating cache.

render hashes every `.css`, `.js`, `.avif` and `.webp` file at the top of `public/` except the
service worker, so a new stylesheet, script or image in those formats is picked up without
editing render; `check_site.ASSETS` must then list it too, and CI fails until it does. `.png`,
`.jpg` and `.svg` files are not hashed: the icons, the favicons and `og-card.jpg` are named by
URLs no page stamp reaches (the manifests, `og:image`) or are requested at their bare URLs by
browsers and crawlers directly (`/favicon.ico`, `/apple-touch-icon.png`), so they keep stable
bare URLs.

**Why filenames, not `?v=` tokens.** Until December 2026 the pages loaded `/app.js?v=<hash>`, and
`/*.css` and `/*.js` were immutable. Pages ignores the query string. During a deploy, an edge
still holding the previous deployment (Boston, in the incident) answered `/app.js?v=<new>` with the
**old** file, and the immutable header kept that wrong pairing cached for a year. PR #380 escaped
it only by cutting a fresh token. A hashed filename that the old deployment does not have is a 404,
and Pages serves a 404 with `no-store`. So the same race now costs one uncached miss instead of a
year-long poisoned entry.

**The stuck worker.** The same `/*.js` rule matched `/sw.js`. An edge kept serving the old worker
(`CACHE` `gaw-v3`) immutable, so the `gaw-v4` change in PR #379 never reached visitors, and a
deploy does not evict an edge entry. The worker therefore moved to `/service-worker.js`. That is a
new URL with no cached entry anywhere, and no immutable rule matches it. `app.js` registers it
through the `horowitz-sw` Trusted Types policy, which allows exactly that string. Registering the
new URL replaces an old `/sw.js` registration at the same scope. `public/sw.js` stays as a
byte-identical copy (check_site enforces it), so a browser whose registration still points at
`/sw.js` keeps updating to the current worker. **`sw.js` can be deleted** once the old immutable
edge entry for it has aged out, a year after it was cached, so not before December 2027. It can go
sooner after a Cloudflare cache purge of `/sw.js`. When you delete it, drop `ci.yml`'s
`node --check public/sw.js`, and drop `SW_LEGACY` from
`check_site.py`, `sw.js` from render's `_WORKERS`, and the `sw.js` assertion from
`scripts/test_service_worker.mjs`.

**The portraits.** Until December 2026 the home page loaded `/devin-dark.webp?v=<hash>` and its
three siblings (plus `/favicon.svg?v=<date>` and `/favicon-32.png?v=<date>`), and `_headers`
cached every `.webp`, `.jpg` and `.png` for 30 days. That had the same exposure as the scripts: a
deploy does not evict an edge entry (an edge kept serving the old `/sw.js` from its immutable
cache for hours across deploys), and Pages ignores the query string, so a tokened image could stay
pinned to its old bytes for a month. The portraits are now hashed copies like the
scripts. The JSON-LD `image` keeps the bare absolute URL `https://horowitz.law/devin-dark.webp`
on purpose: crawlers need a stable address, and the source file is still served there. The
favicon tokens are gone, so the home page names its favicons bare like every other page.

**Image caching.** `_headers` has no image rule. The hashed portraits are covered by `/a/*`.
Every other image (the icons, the favicons, `og-card.jpg`, and the portrait sources at their bare
URLs) gets Pages' default revalidating cache, so a replaced file reaches visitors on the next
deploy. The 30-day `/*.webp`, `/*.jpg` and `/*.png` rules were removed: besides keeping a replaced
image stale, `/*.webp` also matched the `/a/` copies and doubled their `Cache-Control`. Do not
reinstate an extension rule. A `Cache-Control` rule for `.webp` or `.avif` doubles the header on the
`/a/` copies, and `check_site` fails on it. One for `.png` or `.jpg` passes the check, because no
`/a/` copy has those extensions, but it still keeps a replaced image stale at the edge for its whole
`max-age`.

**No `?v=` anywhere.** A `?v=` query on a same-origin URL is never the fix: Pages ignores it, so it
versions nothing. `check_site` fails on one in any page under `public/` (bar `/ga-alert-coverage/`,
below), whether in an attribute, an inline style, or a script. Another site's URL (a linked
video's `watch?v=`) is ignored. If a file needs versioning, make it a hashed asset instead.

**What enforces it.** render writes the current copies, prunes `a/` of everything else, and
rewrites every `href`, `src` and `srcset` reference. A bare `/app.js`, a legacy `/app.js?v=...`,
and an older `/a/app.<hash>.js` all become the current name. `public/a` is in
`render.OUTPUT_PATHS` and therefore in every render-committing workflow's add-paths.
`check_site.py` fails when:

- a reference is stale or missing, or is still a `?v=` reference;
- a copy is missing or differs from its source (byte for byte, images included);
- a stale copy remains in `a/`;
- a `?v=` reference to these assets remains anywhere under `public/`;
- a `?v=` query remains on any same-origin URL in a page (outside `/ga-alert-coverage/`);
- the `_headers` rules overlap or put `immutable` anywhere but `/a/*`;
- `sw.js` differs from `service-worker.js`.

`--fix` repairs everything except the `_headers` rules, a `?v=` reference to an asset outside an
`href`, `src` or `srcset` attribute, and a `?v=` query on any other URL; remove those by hand.

`/ga-alert-coverage/` is a separate page with its own `coverage.js?v=...`. It is outside this
scheme, exempt from the no-`?v=` rule, and gets the default revalidating cache.

## The workflows

Most run themselves; a few you trigger by hand from the Actions tab.

Automatic, on a schedule:

| Workflow | When | What it does |
| --- | --- | --- |
| opinions | every 4 hours | the funnel: scans CourtListener, auto-publishes clean cards straight to `main`, and routes held cases to a review PR |
| maintain | daily | budget-gated upkeep: golden check (a recent pass is reused; a real run at least weekly), court check, feed-shape canary; plus the repo keepalive, in its own job that nothing gates |
| render-sync | daily | re-renders pages from `opinions.json`; opens a PR if they drifted |
| model-watch | daily | checks the Models API for a newer Claude model in a pinned tier; judges it once on the golden set at matched effort, posts the verdict to a tracking issue, and opens a bump PR when `MODEL_WATCH_TOKEN` is set |
| heartbeat | daily | dead-man's-switch: opens a tracking issue if the funnel stalls (no scan in 48h) or stops finding cards (30d), or if the keepalive marker is older than 96h; the one alert that fires when runs stop |
| automerge | every 6 hours | **merges nothing, by the owner's choice**: every PR waits for you. It was built to merge the verified-safe self-healing PRs (render-sync, and patch/minor dependabot bumps), and its author checks never match the names `gh` reports (the workflow's own header says how) |
| dep-review | every 6 hours | posts a one-time AI good-to-go/caution note (Fable, via the 50%-priced Batch API) on each major dependabot bump, scoped to how this repo uses the dep |
| legislation | Sundays | the statute, regulation, court-rule and ethics watches; holds every card in one review PR (LEGISLATION.md) |
| digest | Mondays | the weekly email digest, sent last in the cycle |
| smell | Mondays | a free report on logged drop reasons: escalations nobody read, and reasons that hedge or quote what is not there, posted to a tracking issue (PIPELINE.md) |
| lighthouse | Mondays | performance scores of the deployed site |
| links | Mondays, plus a daily re-check | link-rot crawl, gentle on CourtListener; a daily run re-checks only the suspects |
| watchdog | when another workflow finishes | files an issue for a run that died without reporting itself |

On a push or pull request made by a person (ci only when it touches its watched paths:
`scripts/`, `.github/workflows/`, `public/`, `functions/`, the sources `render.py` reads
(`opinions.json`, `legislation.json`, `regulations.json`, `courtrules.json`, `ethics.json`,
`resume.md`, `README.md`), `requirements*.txt`, `.python-version`, `ruff.toml`, `wrangler.toml`;
ruff on a push that touches `scripts/`, or a pull request that touches `scripts/`, `ruff.toml` or
its own workflow):

| Workflow | What it does |
| --- | --- |
| ci | the test suites, import and reference checks, the site invariants (`check_site.py`) and render idempotency |
| ruff | Python lint |

The workflows' own commits do **not** trigger these. A push made with the default
`GITHUB_TOKEN` starts no workflow (GitHub's anti-recursion rule), so the cards the funnel
auto-publishes straight to `main` are not CI-validated at push time, whatever the commit
message says; CI next runs on the following human push that touches its paths. PRs the
workflows open with that token get no CI run to gate on either (automerge recomputes the
render-sync check itself for this reason). Dependabot PRs do trigger workflows, and ci's path
filter includes `requirements*.txt`, so a Python dependency bump gets the smoke job, including
`test_pypdf_real.py`, which parses a small real PDF with the new pypdf.

Wired to fire when a monitor opens a tracking issue, but in practice never runs:

| Workflow | What it does |
| --- | --- |
| diagnose | meant to post one best-effort AI first-pass diagnosis (Fable, via the 50%-priced Batch API, from the issue text + this runbook) as a comment. It triggers on `issues: opened`, but every monitor opens its issue with `GITHUB_TOKEN`, and an issue opened with that token starts no workflow, so diagnose has never run and no tracking issue has received a diagnosis. It also skips human-filed issues by design |

Automatic, on a review-lane event (the held-case PR the funnel opens):

| Workflow | What it does |
| --- | --- |
| review-veto | on a `/veto <id>` or `/decline <id>` comment on the review PR, drops that case from the bundle before you merge |
| review-apply | when the review PR merges, applies the cases that remained to `main` and re-renders; closing it unmerged discards the batch |

Run by hand, from the Actions tab:

| Workflow | When you run it |
| --- | --- |
| render-sync | after editing any source that feeds a generated page |
| golden-check | after changing a prompt or adding cases to the regression set |
| backfill | a one-off historical fill; leave dry_run checked the first time |
| treatment | the reverse citation sweep for adverse treatment of published cards. Its cron is commented out; the workflow's header says what must hold before it comes back |
| queue | runs when you commit a URL to `queue.txt` |
| alert | an off-cadence email for a decision worth sending the day it lands; also runs when a PR flagged `[instant-alert]` merges |

## Dormant mode

The site runs on Anthropic credit. When the credit stops, every workflow that calls Claude fails on
every run and posts to its tracking issue on every run, the pages go on saying they are current, and
the day a balance reappears everything starts spending again at full rate. That is what happened
from 2026-10-01: 771 rejected calls and 455 bot comments by 2026-12-09, and an `/opinions` masthead
reading "Up to date · last scanned 69 days ago". Dormant mode is the one switch for that state.

**The switch** is `DORMANT` in `scripts/siteconfig.py` ("Pipeline behaviour"): `""` means running;
an ISO date (`"2026-10-01"`) means dormant, and that date is the last day the site covers. It is
validated at import, so a typo fails every script and CI loudly instead of reading as either state.
It is never a repo Variable: the value that runs is the value in review.

### What happens while dormant

- **Every job that can call Claude is skipped, whole.** Each such workflow's first job is
  `.github/workflows/dormant-gate.yml`, which reads the switch with the runner's own `python3`
  (`scripts/dormant.py --gate`); the work job carries `needs: gate` and
  `if: needs.gate.outputs.active == 'true'`. A skipped job ends the run green with a "Skipped: the
  site is dormant" line on the run summary, so no failure is reported and the watchdog stays quiet.
  It is the whole job, not the script, on purpose: the steps after a script that merely exited would
  still stamp `scanned_at`, post "Recovered" on a tracking issue or commit run state. Gated this way:
  opinions, maintain's maintenance job, legislation, queue, golden-check, backfill, treatment,
  diagnose, dep-review, digest (nothing new is being added, so a digest could only
  mislead) and smell (free, but the log does not grow, so it would repeat itself). If the gate itself
  errors (a malformed `DORMANT`), the work is skipped and the run goes red: it never fails open into
  a paid run.
- **model-watch keeps its free half.** The Models API listing (a GET, no credit) runs daily and lists
  newer models and any pinned id the API no longer lists on the run summary; while dormant it never
  fails the run and posts nothing. The pin rewrite, the paid golden eval, the bump PR, the verdict
  issue and the memo commit are skipped step by step.
- **The code refuses too.** `update.anthropic_json` and `batch.submit`, the only two places a paid
  request leaves the repo, raise `update.DormantError` (a `ConfigError`) before any network request
  while `DORMANT` is set. That is the backstop for a workflow nobody wired to the gate;
  `scripts/test_dormant.py` fails CI for any job that references `ANTHROPIC_API_KEY` or runs a
  script that can reach Claude without the gate.
- **A one-off paid run** is a dispatch with the `run_while_dormant` box ticked: the gate passes, and
  the job runs with `RUN_WHILE_DORMANT=1`, the only thing the backstop accepts. Every dispatchable
  gated workflow has the box. diagnose has none (it is not dispatchable).
- **What keeps running**, all free: ci, ruff, CodeQL (GitHub's default setup, not a file here),
  render-sync (the rolling window, the footer year, the `security.txt` renewal), automerge, links,
  lighthouse, the watchdog, review-veto and review-apply, alert (by hand), Dependabot, and:
  - **the keepalive**, maintain.yml's own `keepalive` job, which needs nothing and is gated by
    nothing. While dormant it is the only repository activity, and so the only thing stopping
    GitHub from disabling every scheduled workflow after 60 days.
  - **heartbeat**, made dormant-aware: no stall alert and no stall comment (exit 6; not even
    "Recovered"), and instead an alert if `.github/keepalive.txt` is older than
    `siteconfig.KEEPALIVE_MAX_AGE_HOURS` (96h: daily, plus margin for GitHub's late and dropped
    scheduled runs) on its own "Keepalive marker is stale" issue, which closes itself when the
    marker is fresh. That check runs while live too. A dormant run with a fresh keepalive still
    pings `HEARTBEAT_PING_URL`, but only once that monitor's host is added to heartbeat.yml's
    harden-runner `allowed-endpoints`; it is not there today, so the ping is blocked and the job
    prints "external ping skipped". Until then nothing outside GitHub notices if every cron dies. The
    skill-manifest age check is skipped too (exit 6: no comment on its issue, and no "Recovered"),
    because only the paused funnel reads `skill-authorities.json`; it runs again, and comments
    daily if the manifest is still old, from the first heartbeat after `DORMANT` is cleared.
- **render-sync PRs still need a person.** automerge's author filters compare against
  `github-actions[bot]` and `dependabot[bot]`, and `gh` reports `app/github-actions` and
  `app/dependabot`, so nothing merges itself (`automerge.yml`, its own comment). That is how the
  owner wants it: changing the comparison would turn on unattended merges. Merge the render-sync PR
  by hand now and then, and at least for the January footer year and before `security.txt` expires
  (2027-05-30).
- **A `queue.txt` line pushed while dormant** stays in the file; dispatch queue after resuming.
- **What readers see.** Static text from render, so the CSP is untouched, and all of it goes away
  when the switch is cleared:
  - a "Paused since Oct 1, 2026" notice on `/opinions`, `/legislation`, `/subscribe` (the form stays
    usable) and `/follow`, saying new decisions are not being added and the digests are paused;
  - the home page's "Updated as the courts hand decisions down" becomes the pause and its date;
  - the `/opinions` masthead says "Paused since Oct 1, 2026 · decisions after that date are not
    covered" (`opinions.js` reads the date from the notice). Live or dormant, it never says "Up to
    date" once the last scan is more than 36h old; it says "Updates delayed";
  - `/health.txt` reads `paused since 2026-10-01: ...` instead of `ok` (re-point any external
    keyword monitor on it);
  - the opinions RSS description gains a sentence;
  - the MCP server reports `health: "paused"`, `trust_silence: false`, `paused_since` and
    `covered_through`, with a note that this is an intentional pause, not a breakage. It learns
    that from the `dormant` flag render writes into `/api/feed.json` (a Function cannot import
    Python), and the flag does not move the feed's `generated` stamp.
  - `status.json` is left alone: its frozen `scanned_at` is the honest last scan.

### How to pause

1. Check that no paid batch is waiting to be collected: `watch_batches.json` is `{}` and
   `opinions_state.json` holds no carried summarize batch. A carry older than 25 days is dropped and
   its work paid for again later.
2. Set `DORMANT = "YYYY-MM-DD"` in `scripts/siteconfig.py`, the last day covered.
3. Ship it with the regenerated pages (the two safe ways in AGENTS.md): run `python
   scripts/render.py` and upload `siteconfig.py` together with every file it regenerated (the four
   notice pages, `index.html`, `opinions.xml`, `health.txt`, `api/feed.json`), or upload
   `siteconfig.py` alone and merge the render-sync PR. The gate takes effect from the commit that
   sets the switch, pages or not.
4. Then close the tracking issues the failures filled. Closing one first does nothing: each reporter
   opens a fresh issue when it finds none. As of 2026-12: "Opinions funnel run failures" (#357),
   "Model-watch run failures" (#360), "Drop-reason audit: suspect drops" (#311), "Funnel heartbeat:
   possible stall" (#358, close it as paused, not stalled), the watchdog's false positive (#359), and
   "Opinions maintenance findings" (#302), whose `maintenance-finding` label means only a person
   closes it. Keep the 2026-10-01 golden FAIL in it in mind for the resume.

### How to resume (in this order)

1. **Restore credit, with a spend limit.** Put this key in its own Console workspace with a monthly
   spend limit, so a runaway eval or backfill cannot drain the balance: about $150 for the catch-up
   month, then about $40 a month (docs/PIPELINE.md, "Cost"). Check the other keys while you are
   there. CourtListener is on its free tier (5 requests a minute, 50 an hour, 125 a day, no
   membership) and refuses anonymous REST requests, so the `COURTLISTENER_TOKEN` secret must be set.
   The limits are `siteconfig.CL_PER_*`; no workflow reads a `CL_PER_*` repository Variable any
   more. LegiScan was working in December 2026; Resend and `MODEL_WATCH_TOKEN` had not been
   exercised.
2. **Run model-watch's free check first**: dispatch model-watch without the box and read the run
   summary. It spends no credit, and it lists the newer models and any pin the API no longer serves
   (a retired pin breaks the first paid call). In December 2026 the pins were opus-5, sonnet-5 and
   haiku-4-5 (`scripts/update.py`), and the check listed opus-5-6, sonnet-5-6 and haiku-5-5
   (fable-5-2 is reported, never proposed). The verdict issue (#356) covers only opus-5-5 (a
   summarize regression at matched effort) and sonnet-5-5 (a pass), so every candidate is unjudged.
   haiku-4-5 is the pin at risk: it is past its "not sooner than" date and can retire on 60 days'
   notice.
3. **Judge the candidates on the golden set**: dispatch model-watch with `run_while_dormant`, about
   $7-10. The requests are ready for the December 2026 candidates (PR #399:
   `update.EFFORT_DOCUMENTED` lists them and the Haiku budgets leave room for thinking). If step 2
   lists a newer model than those, add it to that table first; otherwise it can run at its default
   effort against an incumbent at `high`, and the eval is paid for and comes back unmatched. Opus
   5.6 needs 30-day data retention: an organization under zero data retention gets a
   400. The verdict issue closes itself when all pins are current; otherwise close #356 by hand once
   the new verdict is posted.
4. **Run maintain with `run_while_dormant`** (about $1): the golden set on the current pins, the
   court-registry check and the feed-shape canary. It also proves the CourtListener token.
5. **Dispatch legislation with `run_while_dormant` before 2027-01-29.** It runs the statute,
   regulations, court-rules and ethics watches. Regulations look back only 45 days, and two FMCSA
   final rules published 2026-12-15 leave that window on 2027-01-29; FMCSA documents already past
   it are not recovered without a one-off longer lookback. The same run starts the bill backlog
   (step 11) and lets the stalled court-rules and ethics extractions retry.
6. **Backfill the gap BEFORE turning the funnel back on.** Each CourtListener court feed holds only
   20 entries, so a decision that left its feed while dormant never reaches the funnel; by December
   2026 the Court of Appeals of Georgia feed covered about five days. Dispatch backfill in sweep mode
   with `run_while_dormant`: `date_from` two days before the funnel's `last_filed` (2026-09-27),
   `date_to` the day before resuming, every court except `ga`. Leave the Supreme Court of Georgia to
   the funnel, which walks it by cluster id (CourtListener stamps its new opinions with a fixed wrong
   date, so a date window misses them). The sweep is published-only, so unpublished decisions in the
   gap are not recovered; it stamps `first_seen` with the filing date, so the digest does not flood.
   For the 2026 gap (about 3,100 published filings outside Georgia's Supreme Court) it was modeled
   at about $55. Four things to know before paying for it:
   - **A dry run is not free.** `DRY_RUN` only skips the write at the end (`backfill.py`); every
     screen, triage and summarize call is still made and billed. Dry-run one narrow slice (one small
     court, one week) to check the wiring, never the whole window.
   - **Size each window to finish inside one dispatch.** The sweep stops at `BACKFILL_BUDGET_SEC`
     (3,000 s) and opens its PR with what it has. A re-dispatch of the same window skips only
     clusters already carded, so it pays again to screen and triage every earlier drop. Keep windows
     small: a few days at a time for the Florida District Courts of Appeal (about 28 filings a day),
     longer for the quieter courts. Per-call latency at high effort was never measured, so time the
     first real window and size the rest from it.
   - **Schedule the dispatches against CourtListener's 125 requests a day**, which interactive
     research through the MCP connector shares. A throttled sweep stops and asks for a re-dispatch,
     and a re-dispatch re-pays its drops, so keep heavy research off backfill days and run the
     treatment catch-up after the backfill, not alongside it.
   - **Backfilled cards skip the funnel's machine guards.** Sweep mode screens, triages and drafts
     synchronously, with no pretriage tier, no fidelity or completeness check and no Fable review.
     Its cards reach readers only through the backfill PR, so the review of that PR is the guard.
7. **Regenerate `skill-authorities.json` before clearing the switch.** It is built from the skill
   tree at `/mnt/skills/user`, which no workflow has: run `python scripts/skill_authorities.py`
   where the tree is mounted, and commit the result. The December 2026 manifest dated from
   2026-06-20, and `skill_alert.py` fails open on a stale one, so the resumed funnel would watch an
   old authority list without saying so.
8. **Set `DORMANT = ""`** and ship it with the regenerated pages, the same two ways as pausing. Every
   notice, the home-page line, `health.txt` and the MCP flag go back to the live wording
   (`scripts/test_dormant.py` holds the round trip byte for byte). The first funnel run takes the
   newest 80 candidates and moves `last_filed` up, so anything not backfilled by then falls below the
   floor for good. The funnel then walks the Supreme Court of Georgia backlog by cluster id,
   `GA_BACKLOG_PER_RUN` (8) a run: about 105 items in December 2026.
9. **Merge the render-sync PR when the calendar forces it**, resumed or not: on or after 2027-01-01
   for the footer year, and again between 2027-04-30 and 2027-05-30, when render renews
   `security.txt` (it expires 2027-05-30 and is renewed in its last 30 days). automerge does not
   merge it (above).
10. **Dry-run the first digest** (digest, `dry_run` true) before its Monday run: funnel cards are
    stamped `first_seen` = the day they land, and the digest selects by `first_seen`.
11. **Legislation catch-up.** Bills that moved while dormant are queued (308 in December 2026). A
    weekly run screens at most 60 bills (`LEGISLATION_SCREEN_MAX`) and drafts at most 40 cards
    (`LEGISLATION_MAX`), so the screen cap binds: about six weekly runs, plus whatever the US
    overlay adds. The General Assembly convenes 2027-01-11 and most enactments come after sine die,
    so start by mid-February 2027 to clear the backlog before they arrive. The court-rules and
    ethics pages retry on their own.
12. Expect the first runs to spend more than usual: model-watch's paid evals, the backfill, the
    legislation catch-up and the Georgia backlog. The whole catch-up after the 2026 pause was
    modeled at about $80 (docs/PIPELINE.md, "Cost"). Stage the runs with
    `run_while_dormant` dispatches before clearing the switch if you want to watch each one, and
    read the Console Usage page after two weeks.

## Things worth remembering

- render owns every generated page. Never commit a single regenerated page in isolation; it will
  drift from `opinions.json` or be overwritten on the next render. Let render-sync produce them, or
  commit the source and all regenerated files together.
- The `o/*.html` permalinks, the `areas/*.json` slices and the `a/` asset copies are fully
  managed by render, which creates, updates, and deletes them. Do not add or remove them by hand.
- Internal links use extensionless clean URLs (`/archive`, `/o/<cluster_id>`), which
  Cloudflare Pages serves from the matching `.html` file. Link to `/archive`, not
  `/archive.html`.
- The committed state files are written by the pipeline and kept public on purpose. Do not
  hand-edit them.
- The service worker `service-worker.js` (with its copy `sw.js`) is the one script that is never
  hashed, by design: a worker must keep a stable URL. When you change its caching strategy,
  bump its `CACHE` constant by hand. Never give it a Cache-Control rule other than `no-cache`
  in `_headers`; `check_site` enforces this.
- Every page carries one identical inline pre-paint script, kept on `opinions.html` and
  spliced verbatim into the other pages by render, with its `sha256` allow-listed in the
  `_headers` CSP. If you edit that script, regenerate its hash and set it in `_headers` in
  the same commit; the ci `check_site` step fails until they match, and prints the exact
  hash to use. The home page's inline `<script type="speculationrules">` block needs its own
  hash in the same `script-src` for the same reason: Chrome ignores `'inline-speculation-rules'`
  once `script-src` lists any hash. `check_site` requires that hash too.
- The CSP enforces Trusted Types (`require-trusted-types-for 'script'`). Any script-URL or HTML
  sink a page script adds must go through a narrow named policy, the way `app.js` registers the
  service worker through `horowitz-sw` (it returns `/service-worker.js` and throws on anything
  else; `check_site` pins that exact string). A plain
  string is refused, and the feature silently fails. If you ever add a `trusted-types` allow-list
  to the CSP, list every policy the scripts create; `check_site` fails until you do. Never create
  a policy named `default`: browsers apply it to every sink on the page, so a pass-through one
  switches the protection off. Build markup with DOM calls instead, as
  `/ga-alert-coverage/coverage.js` does; `check_site` rejects any `default` policy.
- Cloudflare: Rocket Loader and Email Address Obfuscation must stay off. Both rewrite the
  HTML and inject scripts that break the hash-based Content Security Policy. The apex and
  `www` records stay proxied for certificate issuance, and the CAA record must include
  `pki.goog`.
- Model pins do not drift. From the 4.6 generation on, a Claude model id is a fixed
  snapshot: a newer model ships under a new id (`claude-sonnet-5`), and the pinned id keeps
  serving the same weights. The pins live only as the script defaults in
  `model_watch.PIN_FILES` (`update.py`, `treatment.py` and the four watch scripts); no
  workflow restates one, and `test_model_watch` fails if one ever does. `model-watch` proposes
  upgrades, but a pin only changes when a PR merges.
- The effort every Anthropic request asks for is `siteconfig.MODEL_EFFORT`, keyed by role (the
  funnel tiers, the guards, the audits, Fable review, the treatment classifier, the four watches,
  diagnose and dep_review: `high` everywhere except the Haiku screens, which ask for `low` and send
  none to Haiku 4.5, which rejects the parameter; the `low` takes effect on a Haiku 5.5 repin). Each
  builder attaches it through `update.with_effort`, and `test_effort` fails on a request body that
  does not. It is sent as `output_config.effort`, and only to a model whose support is confirmed: by
  the documented rule (`update.EFFORT_DOCUMENTED`) when it covers the model, else by the Models API's
  `capabilities.effort`. A model neither confirms (a newer generation the docs predate, with no
  capabilities reported) is sent none, and the run logs that its comparison may be unmatched. It is
  explicit so a model bump changes the model and nothing else: a new generation can default to a
  different effort.
- `model-watch` evaluates a candidate once. Its golden verdict is remembered in
  `model_watch_state.json` (committed straight to main by the workflow; that push uses the
  default token, so it starts no workflow and triggers no CI run) under a key over the
  models, prompts, effort and golden set; an unchanged candidate costs no model calls on later
  days. Each verdict, pass or regression with the failing cases, is posted once to the
  **Model watch: candidate model evaluation** issue, which closes itself when all pins are
  current. Delete the state file to force a re-evaluation. Only clean model answers become a
  verdict: a golden run in which any call ended in an API or transport error, a refusal, a
  max_tokens truncation or unparseable output is inconclusive (`golden_check` exit 4), stores
  nothing, and is retried the next day. A broken run (bad key, no credit, an inconclusive golden
  run, an effort rule that disagrees with the Models API) goes to **Model-watch run failures**.
- `maintain`'s daily golden check uses the same memo on the production pins, in its own
  `maintain_state.json` (committed straight to main by the workflow, with a skip token, since it is
  bookkeeping outside `public/`). A remembered **pass** under the same key is reused with no model
  calls; maintenance used to run the whole set every day for the same answer, by the December 2026
  estimate the largest line of a normal month. A real run happens when the key changes (a model,
  prompt, effort or golden-set change), when the last real run regressed (a regression is never
  reused, so it is re-checked daily until fixed), and once the pass is
  `siteconfig.GOLDEN_CANARY_DAYS` old (7): the weekly canary, which catches what the key cannot see,
  the same model id answering differently. `0` runs it every day; `OPINIONS_GOLDEN_CANARY_DAYS`
  overrides one run; delete the file to force a real run. The run summary says whether the check ran
  or was remembered.
- `model-watch` needs a `MODEL_WATCH_TOKEN` secret only to open its PR: a fine-grained PAT
  scoped to this repo with Contents and Pull requests set to write. Workflows scope is no longer
  needed (a bump no longer edits `.github/workflows/`) and should be revoked. Without the token
  the daily check, the golden-set eval and the tracking issue still run; only the PR is skipped.
- `automerge` merges nothing, and that is the owner's choice (2026-12-25): merge every PR by hand.
  It was built so the self-healing PRs would merge themselves, but its author checks compare
  `github-actions[bot]` and `dependabot[bot]`, and `gh` reports `app/github-actions` and
  `app/dependabot`. Do not correct that in passing, because it turns on unattended merges. What it
  would do: merge a **render-sync** PR only after re-verifying it is a faithful re-render (data
  untouched, only `public/` changed, and re-rendering the PR head yields no further diff), and a **dependabot** bump (a GitHub Actions pin or a Python
  dependency) only when its CI checks are all green — but **patch and minor only**. A **major**
  dependabot bump is held for you: CI here is hermetic and never runs the risky runtime paths (pypdf
  on real PDFs), so green CI does not prove a major bump safe. It fails closed: a bump whose major
  it cannot parse as unchanged (an odd title, a grouped update) is held too. **model-watch is
  likewise never auto-merged** — it changes the model that writes the legal cards, and CI never runs
  that model, so you review and merge those by hand.
- `dep-review` gives major dependabot bumps an AI second opinion. It is a scheduled poll that
  posts one comment per major-bump PR — good-to-go, caution, or hold — reasoning over the
  changelog in the PR body against a note of how this repo actually uses that dependency
  (`scripts/dep_review.py`, `DEP_USAGE`). It is advisory and merges nothing; a broken run posts
  nothing. Add a `DEP_USAGE` entry when a new dependency is worth a repo-specific review.
- Latency-tolerant model calls run through the **50%-priced Batch API** (`batch.py`). `diagnose` and
  `dep-review` always do, and so does `maintain`'s daily guard trickle: `siteconfig.MAINTAIN_BATCH`,
  on (it was a repo Variable, off unless set; the workflow no longer passes one). A batched guard is
  one grounded attempt without the synchronous majority re-asks, so a single grounded flag stands
  where the synchronous path would have asked again (it leans toward surfacing a flag, though one
  read can also clear a card a majority would have flagged), and no unread card is stamped clean. A
  rejected key or an empty balance on the batch submit fails the run, as the synchronous path does.
  `MAINTAIN_BATCH=0` in the environment makes a local run synchronous. The trade is latency: the run
  polls for the batch (usually minutes), capped by the matching `*_BATCH_SEC` budget
  (`diagnose`/`dep-review` 480s; `maintain` 1200s as the workflow sets it, 900s locally, which must
  stay under the 30-min job); a slow batch just posts nothing / defers the slice that run
  (best-effort). `backfill` batches too, but stays opt-in (`BACKFILL_BATCH`) since it's a manual
  one-off. The **daily funnel batches its tier-3 Opus summarizer too** (`OPINIONS_BATCH`, on by
  default): the candidates that pass triage are drafted as one job after the loop instead of a
  synchronous Opus call each — the biggest single AI saving here. Screen/pretriage/triage and the
  treatment escalation stay synchronous, so discovery and routing are unchanged; the trade is that a
  new card may publish up to a run later if a draft batch is slow (it defers to the next run, capped
  by `OPINIONS_SUMMARIZE_BATCH_SEC`, 1500s; the late batch is carried in `opinions_state.json`
  `pending_batches` and collected by cluster id, see docs/PIPELINE.md, "Message Batches"). Set
  `OPINIONS_BATCH=0` for the synchronous funnel — the instant rollback if a run ever looks wrong.
  The **`treatment` sweep batches too** by default (`TREATMENT_BATCH`, `=0` for sync): each card's
  citer classifications go through one job, and a failed/slow batch defers that card's citers *and*
  leaves it not-fully-swept, so its history is re-searched next run rather than silently skipped. An
  *individual* citer that fails classification (a bad model read, unparseable output, or a
  per-result batch error — below the breaker, with no global stop) no longer blocks the card: it's
  marked fully-swept, but that one citer is recorded in `treatment_state.json` under the card's
  `pending` list and re-fetched + re-classified next run even on the narrow incremental window, so
  an old citer can't be stranded by the sweep completing. After `TREATMENT_PENDING_TRIES` (default
  4) failed runs it's given up — marked seen so it stops recurring, and surfaced in the sweep PR
  ("CHECK MANUALLY") for a human, never silently dropped. `diagnose` / `dep-review` are pinned to
  Fable in `scripts/diagnose.py` and `scripts/dep_review.py`; change the pin there if you ever want
  to trade quality for a still-lower price (`DIAGNOSE_MODEL` / `DEP_REVIEW_MODEL` in the environment
  override one run). They are deliberately outside `model_watch.PIN_FILES`: Fable is a tier above
  Opus that the watch reports and never auto-proposes, so a funnel bump leaves them alone.
- `heartbeat` also checks, as a **separate** signal with its own issue, how old
  `skill-authorities.json` is (`siteconfig.SKILL_MANIFEST_MAX_AGE_DAYS`, default 90 days). That
  manifest is alert-out's join key and is generated from a skill tree no workflow can see, so it
  cannot regenerate in CI -- it only goes stale, and `skill_alert.py` fails open, so a stale one is
  indistinguishable from a working one. It is deliberately not folded into the stall verdict below:
  a rotting manifest says nothing about whether the funnel is alive, and folding it in would both
  mislabel the issue and suppress the healthy-run external ping, making it look like GitHub's crons
  had died. Regenerate with `python scripts/skill_authorities.py` where the tree is mounted and
  commit; set the threshold to `0` to retire the check on purpose. While dormant the check is
  skipped (only the paused funnel reads the manifest), so regenerate it before resuming.
- `heartbeat` is the backstop for silent stalls. Every other alert is an issue opened by a
  workflow that *failed* — which only helps if that workflow still runs. Heartbeat instead
  reads the committed freshness markers (`public/status.json` `scanned_at`, newest card
  `first_seen`) and opens one tracking issue if the funnel stops scanning (48h) or stops
  finding cards (30d). It cannot catch a *total* 60-day auto-disable (that takes its own cron
  down too); for that, set a `HEARTBEAT_PING_URL` secret to an external cron-monitor ping URL
  (e.g. a free healthchecks.io check) and add its host to the workflow's allowed-endpoints —
  heartbeat pings it on healthy runs, so the monitor alerts you if the pings ever stop.
- The `maintain` **feed-shape canary** is heartbeat's faster, more specific sibling for the
  scariest failure mode: a silent CourtListener feed-format change that zeroes discovery. Heartbeat
  would catch it as content-stale after 30 days; the canary runs the funnel's real feed parser over
  the live feeds daily and files a "Feed-shape drift detected" issue **same-day** when the feeds have
  entries but the parser extracts none. If it fires, compare a live feed
  (`courtlistener.com/feed/court/<id>/`) against `_parse_feed` in `scripts/update.py` and fix the
  parser — the `/opinion/<id>/` link pattern is the usual culprit.
- **When GitHub itself is having a bad day.** The live site is unaffected: Cloudflare Pages
  serves `public/` from its own edge and no workflow deploys it, so an Actions or
  `api.github.com` outage is invisible to readers. What an outage threatens is the automation,
  in two specific places, and both are now bounded rather than instant:
  - *Losing a run's work at the last step.* Every workflow that writes main does it through
    `scripts/push_main.sh`, except legislation.yml's bookkeeping push, which retries once on its
    own. That script now tells a collision (another run landed first — rebase and retry within
    seconds) apart from a sick remote (retry on 15/30/60/120/240s, about eight minutes). A failed
    `git fetch` counts as the sick-remote case, not as a rebase conflict, because during an outage
    the fetch is usually what fails first. If it still gives up, the run log says so explicitly and
    the work needs re-dispatching — nothing is force-pushed and nothing is silently dropped.
  - *Losing the alert about the failure.* Tracking issues are this repo's only notification
    channel, and a degraded `api.github.com` used to make the alert about a broken run the
    thing that broke. Every `gh issue` call now goes through `scripts/gh_retry.sh`, which
    retries the transient failures (5xx, rate limits, resets, DNS) and refuses to retry the
    deterministic ones (404, bad flag, no permission — waiting does not fix those). When the
    budget runs out it emits a `::warning::gh_retry:` annotation naming the undelivered
    alert, so the run log still carries a trace.
  - The remaining hole is a job whose *checkout* failed, which cannot run either script. That
    is caught one layer up: `run_watchdog.py` treats a reporting step that itself failed as a
    job that could not report itself, and files the issue from a separate runner.
  - There is no status-page preflight, deliberately. Every one of these paths already fails
    safe, and a preflight would add a dependency on a second GitHub surface being healthy in
    order to decide whether GitHub is healthy.
- **A flagged published card can arrive with a drafted fix.** The maintenance re-validation
  flags a live card and files an issue carrying the guard's one-line reason — which means
  acting on it starts with pulling the opinion from CourtListener by hand to find the passage
  that settles the question. Set `MAINT_REVIEW = True` in `scripts/siteconfig.py` and each
  flag is escalated to Fable, the same senior-appellate-attorney reviewer the funnel uses on
  held cards, and the issue additionally carries: genuine / false-positive / uncertain with a
  confidence, the passage from the opinion, and a drafted correction to the synopsis and the
  why-it-matters. The opinion text is already fetched and in hand when the flag is raised, so
  this costs one Fable call per flag and no extra CourtListener budget.
  - **Turn it on by editing `MAINT_REVIEW` in `scripts/siteconfig.py`**, not by typing a
    Variable into the Actions UI. The repo is the master of its own configuration: a value
    that lives only in the GitHub UI is invisible in review, absent from git history, and gone
    the moment the repo is cloned or moved. Secrets are the only thing that belongs outside the
    repo, and a boolean switch is not a secret. `OPINIONS_MAINT_REVIEW` still overrides for a
    one-off run, in both directions, so an override is never a one-way door.
  - **Off by default**: a new model call on a production path is a choice someone makes, not
    one that arrives with a merge.
  - **It can only add.** The flag is recorded and printed before the reviewer is consulted,
    and the reviewer is wrapped so nothing it does — disabled, errored, "false positive" —
    changes what the run reports or whether it exits nonzero. It never edits a card; the
    suggestion is text in an issue for a person to apply.
  - **A suggestion is shown only when the quote is real.** The reviewer must quote the passage
    it relied on, and that quote is checked against the opinion with the same grounding rule
    the funnel's guards use. An invented or trivially short quote means the verdict is still
    reported but the drafted correction is withheld — an edit to published legal text resting
    on words the opinion does not contain is worse than no suggestion at all. Confidence is
    reported for you to weigh, deliberately *not* used as a second gate: the quote is what
    prevents harm, and vetoing on confidence too would discard drafts whose basis is verified.
  - Still verify before applying. It shortens the work — it does not replace reading the
    opinion. The 2026-08-09 flag on cluster 10357471 (#241 → #242) is the worked example.
- **The Legislative & Regulatory Watch email, and why it went quiet.** Its Resend audience
  (`RESEND_LEGISLATION_SEGMENT_ID`, `RESEND_LEGISLATION_TOPIC_ID`, `RESEND_AREA_TOPICS`) lived
  only as GitHub repo Variables: the email landed 2026-07-18, a week before `eed31af` moved
  the rest of the email config into `siteconfig.py`, and that migration missed these three.
  When the repo Variables were purged there was no copy left, the audience read empty, and the
  send returned early — with the run still green. Three weeks of digests went unsent and
  nothing said so.
  - They now live in `scripts/siteconfig.py` like every other non-secret setting, and
    `siteconfig.LEGISLATION_DIGEST` declares whether the email is *meant* to send. Empty ids
    with that flag on is a **fault, not a setting**: `digest.py` emits a `::warning::`
    annotation and a run-summary line every week until it is fixed. Deliberately off stays
    quiet. It still never aborts the run — the opinions digest has already sent by then.
  - **To restore it**: fill the two ids in `siteconfig.py` from the Resend dashboard
    (Audiences → Segments, and Topics). They are not secrets — inert without `RESEND_API_KEY`,
    and they already ride in every sent email's unsubscribe plumbing, which is why the
    opinions equivalents sit in that file in plaintext.
  - `scripts/test_digest.py` now fails if any `RESEND_*` / `DIGEST_*` / `LEGISLATION_*` setting
    is read from the environment without a `siteconfig` fallback. `RESEND_API_KEY` is the one
    exemption, because it is a real secret. That check is what would have caught the original
    miss, and it is scoped so a setting can only be vouched for by its own fallback.
