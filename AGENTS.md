# Working on horowitz.law

Operating notes for anyone maintaining this site from a cold start, an AI agent or a
person who has not seen it before. The rest is covered elsewhere: README.md is what the
site is, docs/PIPELINE.md is how the opinions pipeline works and how to tune it (and its **trust
model** -- clean cards auto-publish machine-verified, without human review), docs/MAINTENANCE.md
is what to edit and what is generated, docs/LEGISLATION.md is the legislative watch, docs/MCP.md is
the MCP server, docs/ROADMAP.md is what is planned, and docs/HANDOFF.md is the current working state
and the open tasks. Read docs/HANDOFF.md first; read this before changing anything.

**Layout.** The deployed site lives in `public/` (Cloudflare's `pages_build_output_dir`): every
served page, asset, feed, icon, font, `_headers`/`_redirects`, and the `o/` permalinks and
`areas/` slices are under `public/`. The repo root holds only tooling and pipeline data:
`scripts/`, `functions/` (which Cloudflare requires at the root, **not** in `public/`), the
workflows, `opinions.json` and the other state/log files, `README.md`, and config. These docs
live in `docs/`.

## Seeing the true state of main

`main` on GitHub is the truth, and the bots commit to it several times a day (the keepalive, the
link checker, the funnel when it runs), so start from a fresh copy and update it again before you
push.

- With git: clone, or `git fetch origin main`, and rebase before pushing. Clone in full: CI and
  `render.py` read commit dates, which a shallow clone does not have.
- Without git: the codeload tarball,
  `https://codeload.github.com/devinhorowitz/horowitz.law/tar.gz/refs/heads/main`. It is tokenless
  and current. `raw.githubusercontent.com` lags by minutes and can serve stale files, so do not
  verify against it.
- `api.github.com` without a token is rate-limited (HTTP 403) on shared IPs. To list pull requests
  and branches without it: `git ls-remote https://github.com/devinhorowitz/horowitz.law`. A
  `refs/pull/N/merge` ref exists only for an open PR; `refs/heads/*` are branches. For whether a
  branch is merged, `git branch -r --merged origin/main`.
- Confirm a change landed by fetching again and diffing, not by trusting that the push or upload
  went through.

## How a change reaches production

opinions.json is the source of truth, render.py generates the derived pages, and the
render-sync workflow reconciles them. docs/MAINTENANCE.md has the full source-to-generated map.
The doctrine: a generated page is only ever what render.py writes, never a hand edit.
Two safe ways to ship a change that touches rendered output:

1. Pre-render (`python scripts/render.py`) and commit the source plus every regenerated file
   together. CI stays green and render-sync has nothing to do. This is the normal way from a clone.
2. Commit only the changed source, run render-sync from the Actions tab, and merge the one review PR
   it opens.

Never commit a single regenerated page on its own; it drifts from opinions.json or is overwritten on
the next render. Expect a red CI render-idempotency check on a source-only PR. It means the source is
ahead of the pages until render-sync runs, which is correct, not a failure.

**Every push to `main` deploys the live site** (unless its message carries `[skip ci]`), and no check
runs before the deploy, so run the checks below first. Whether a change goes to `main` directly or
through a pull request is the owner's call for each piece of work; with no word from the owner, open
a pull request.

Uploading through the web UI, when there is no clone: drag whole folders, never select files one by
one (per-file selection silently strands files), and upload dotfiles (`.gitignore`, `.github/`,
`.well-known/`) individually, because a folder drag drops them.

## Validate before shipping

Everything CI runs works offline. Install `requirements-ci.txt` on the Python in `.python-version`,
then:

- `python -m py_compile scripts/*.py`, `ruff check .` and `python scripts/check_refs.py`.
- The tests: each `scripts/test_*.py` run directly, and `node --test scripts/test_*.mjs`.
- `node --check` on the changed JavaScript.
- `python scripts/check_site.py` (`--fix` rewrites the hashed asset copies and the references).
- `python scripts/render.py`, then `git diff`: byte-idempotent against the committed pages, except
  for the source you changed.

## Conventions

What the code already does. Follow the file you are in; where files differ, these are the majority
forms.

- **Python.** `#!/usr/bin/env python3`, then a module docstring that opens on the first line and says
  what the script does, how to run it, and every environment variable it reads. Standard library
  only, except pypdf. `ruff.toml` holds the lint rules. Committed state files are written through
  `safeio`; shared values (the site URL, switches, limits, effort) come from `siteconfig`, and courts
  from `jurisdictions`.
- **Failure.** Say in the docstring or beside the `except` whether a path fails open or closed. No
  bare `except`.
- **Tests.** `scripts/test_<what it covers>.py`, hermetic, run directly, nonzero exit on failure. CI
  finds them by name. A test that counts its checks counts them; it does not print a typed number.
- **Workflows.** Every action pinned to a full SHA with its full version in a comment; Harden-Runner
  first, with a comment naming why each host is allowed; `permissions`, `timeout-minutes` and
  `concurrency` set; `github.token` for the default token; a failure reported on one tracking issue
  through `scripts/gh_retry.sh`; pushes to `main` through `scripts/push_main.sh`.
- **Pages.** Colors and spacing come from the page's `:root` custom properties. A rule every page
  needs goes in `base.css`; a page's own `<style>` holds only what that page uses. Internal links are
  extensionless. No inline handlers or HTML-string sinks (the CSP blocks them).
- **Comments.** Say why, with a date or PR number for history. Do not write a count, schedule, model
  id or list that lives elsewhere in the repo; name the place that holds it.
- **Commits.** `area: what changed` in lower case, one kind of change each.

## If you are an AI agent in a session

- Read docs/HANDOFF.md from `main` first. It carries the current state and the open tasks.
- A probe session is read-only: establish ground truth from the actual code, report the
  findings, change nothing.
- A build session works in a clone when it has git access to the repo. One that has none stages its
  files to `/mnt/user-data/outputs`, mirroring the repo paths, and hands them over for the owner to
  upload.
- The sandbox network is usually allowlisted; a domain outside the list fails, and the user can add
  it in the network settings.
- Recurring chores, deleting merged branches among them, have their steps in docs/MAINTENANCE.md,
  "Common tasks".
- A CourtListener MCP connector is available for retrieval.

## Landmines not covered elsewhere

- Claude request shapes. Every request is a raw POST built in the scripts, on
  `anthropic-version` 2023-06-01 (`update.VERSION`). The newer models reject shapes the older ones
  took, so keep these true whenever a pin moves:
  - Send no `temperature`, `top_p` or `top_k`. API version 2026-10-21 rejects them with HTTP 400
    on every model, and the newer models already reject them (some only at a non-default value).
    None is sent today; the "temperature 1" in some comments only describes the default.
  - Always send the role's effort. On Opus 5.5 and later and Sonnet 5.6, thinking cannot be
    turned off, and on those and Haiku 5.5 effort defaults to `medium`, not `high`. Build every
    request through `update.with_effort` (`siteconfig.MODEL_EFFORT`), and add each new model to
    `update.EFFORT_DOCUMENTED`. A model the table does not cover gets an effort only if the Models
    API reports one; otherwise it runs at its own default and a golden comparison runs unmatched.
    Thinking tokens count against `max_tokens`, and `update.anthropic_json` treats a max_tokens
    stop as a hard failure, so a cap sized for the answer alone truncates once the model thinks.
  - Never force a tool. `tool_choice` `any` or `tool` returns 400 on Opus and Sonnet 5.5 and later
    and on Fable 5.1 and later. Ask for JSON in the prompt, as the code does now.
  - Thinking blocks come before the text block in `content`. Read the answer by block type
    (`type == "text"`, as `update.anthropic_json` and `batch.collect` do), never as `content[0]`.

  A parameter 400 whose message names the model and says "deprecated" can print as "Anthropic
  MODEL problem ... may be retired"; read the HTTP body before repinning. The model ids live in
  the code, not in repository Variables (docs/PIPELINE.md, Changing a model).
- CourtListener feeds carry more than the published-only REST filter: `stat_Published=True`
  drops unpublished orders and dispositions that appear in the `/feed/` output. The account is
  on the free tier: 5 requests a minute, 50 an hour, 125 a day, shared with interactive research
  through the MCP connector, so heavy research on a backfill day starves the run.
  `scripts/cl_rate.py` paces every call inside those windows.
- The CourtListener MCP connector times out when a court filter (`docket__court`) is combined
  with a date range. Use single-dimension filters.
- Cloudflare Pages has its own settings that must not change (Rocket Loader and Email Address
  Obfuscation off, proxied apex and `www`, a CAA record including `pki.goog`). docs/MAINTENANCE.md
  carries them.
