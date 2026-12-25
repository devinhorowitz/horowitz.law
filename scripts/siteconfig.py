"""siteconfig.py -- single source of truth for site-wide values.

render.py (and update.py) read from here at render time, so the things most
likely to change as the site ages -- the domain, the author identity (a title
change like a promotion), the rolling display window, and the practice-area
taxonomy -- live in ONE file instead of being hunted down across pages. This
mirrors the jurisdictions.py registry pattern: edit a value here, re-render, and
it propagates everywhere it is used.

How identity reaches the static pages: render._stamp_identity fills any element
carrying a data-cfg hook from IDENTITY below --
    data-cfg-text="KEY"      rewrites the element's inner text
    data-cfg-content="KEY"   rewrites the element's content="" attribute
The hooks are plain HTML5 data-* attributes: invisible, valid, and persistent,
so a render fills them again next time. Changing ROLE/ROLE_LINE here updates the
title, the Open Graph and Twitter cards, the page descriptions, the hero byline,
and the resume role entries in one move.
"""

# ---- Site ---------------------------------------------------------------
SITE_URL    = "https://horowitz.law"          # canonical origin, no trailing slash
ARCHIVE_URL = SITE_URL + "/archive"

# ---- Author / identity (a promotion, or a hand-off to a new owner, is an edit here) ----
# Name kept as parts so a re-user changes three obvious fields, not a full string, and so
# the granular forms (givenName/familyName, the app title, the monogram) derive from one
# place. Composed NAME adds the period after the middle initial.
NAME_FIRST  = "Devin"
NAME_MIDDLE = "R"          # middle initial, no period; composed forms add the dot
NAME_LAST   = "Horowitz"
NAME        = f"{NAME_FIRST} {NAME_MIDDLE}. {NAME_LAST}"
INITIALS    = NAME_FIRST[:1] + NAME_LAST[:1]           # "DH" -- QR monogram
ROLE       = "Partner"                                 # current title
ROLE_LINE  = "Partner, Civil Litigation Attorney"      # title-tag / OG card form
ROLE_SHORT = "Partner \u00b7 Civil Litigation"         # hero-byline form (middle dot)
EMAIL      = "devin@horowitz.law"                      # personal / site
EMAIL_FIRM = "devin.horowitz@qpwblaw.com"              # firm
# Phone kept as parts so the three surface forms (E.164 for JSON-LD, the tel: href with the
# DTMF extension, and the human display) stay in lockstep from one edit. Ext "" if none.
_PH_AREA = "770"; _PH_PRE = "650"; _PH_LINE = "8737"; _PH_EXT = "1983"
PHONE_E164    = f"+1-{_PH_AREA}-{_PH_PRE}-{_PH_LINE}"
PHONE_TEL     = f"+1{_PH_AREA}{_PH_PRE}{_PH_LINE}" + (f",{_PH_EXT}" if _PH_EXT else "")
PHONE_DISPLAY = f"({_PH_AREA}) {_PH_PRE}-{_PH_LINE}" + (f" ext. {_PH_EXT}" if _PH_EXT else "")
FIRM       = "Quintairos, Prieto, Wood & Boyer, P.A."  # raw &; render escapes on inject
FIRM_URL   = "https://qpwblaw.com/"
FIRM_PROFILE_URL = "https://qpwblaw.com/attorney/devin-r-horowitz/"
LINKEDIN_URL     = "https://www.linkedin.com/in/devinhorowitz/"

_DASH = "\u2014"  # em dash used as the title separator, kept to match existing copy

# The curated core named in every Georgia Appellate Watch description: the Georgia appellate
# courts plus the federal courts that reach a Georgia civil practice. Defined once so the meta
# descriptions, the RSS feed, and the email preheader cannot drift apart again. Supplementary
# Florida and Alabama are deliberately not listed here; they are an "also pulled" mention in the
# colophon and the page subtitle, not a promise in the feed descriptions.
COVERAGE = "Georgia appellate, Eleventh Circuit, and U.S. Supreme Court"

# Keys the page data-cfg hooks resolve against. Composed strings interpolate the
# fields above so a single ROLE/ROLE_LINE edit ripples through all of them.
IDENTITY = {
    "name":           NAME,
    "role":           ROLE,
    "role_line":      ROLE_LINE,
    "role_short":     ROLE_SHORT,
    "email":          EMAIL,
    "name_first":     NAME_FIRST,
    "name_last":      NAME_LAST,
    "initials":       INITIALS,
    "email_firm":     EMAIL_FIRM,
    "phone_display":  PHONE_DISPLAY,
    "phone_e164":     PHONE_E164,
    "href_email":        "mailto:" + EMAIL,
    "href_email_firm":   "mailto:" + EMAIL_FIRM,
    "href_tel":          "tel:" + PHONE_TEL,
    "href_firm_profile": FIRM_PROFILE_URL,
    "href_linkedin":     LINKEDIN_URL,
    "qr_label":          f"Scan to save {NAME} contact card",
    "name_role_line": f"{NAME} {_DASH} {ROLE_LINE}",
    "desc_index":     (f"{NAME} {_DASH} {ROLE} and civil litigation attorney with Georgia trial "
                       "experience since 2017. Personal injury, complex liability. Based in metro Atlanta."),
    "og_desc_index":  (f"{ROLE} and civil litigation attorney with Georgia trial experience "
                       "since 2017. Personal injury and complex liability matters."),
    "desc_opinions":    (f"Curated, AI-assisted synopses of recent {COVERAGE} opinions, filtered "
                         "for civil litigation and insurance practice."),
    "og_desc_opinions": (f"Curated, AI-assisted synopses of recent {COVERAGE} opinions for civil "
                         "litigation and insurance practice."),
    "desc_archive":     (f"The complete Georgia Appellate Watch record, organized by year. AI-assisted "
                         f"synopses of {COVERAGE} opinions for civil litigation and insurance practice."),
    "desc_subscribe":   (f"Subscribe to the Georgia Appellate Watch weekly email: new {COVERAGE} "
                         "decisions for civil litigation and insurance practice."),
    "og_desc_resume":   "Civil litigation attorney with Georgia trial experience since 2017.",
    "firm":             FIRM,
    "og_image_alt":     f"{NAME}, Civil Litigation Attorney, Georgia state and federal courts.",
}

# Metadata used by render.py for the generated feeds and permalinks (JSON-LD).
AUTHOR_NAME      = NAME
AUTHOR_URL       = SITE_URL + "/"
PUBLISHER_NAME   = NAME

# ---- Email (weekly digest + instant alerts) ------------------------------
# MIRRORED in wrangler.toml [vars]: the four values below (DIGEST_FROM, RESEND_SEGMENT_ID,
# RESEND_TOPIC_ID, and SITE_URL above) are also read by the Cloudflare Functions at request time,
# which cannot import this module. check_site.py asserts the two copies agree, so a change here
# without the matching wrangler.toml edit fails CI rather than silently splitting the subscribe
# flow from the digest send.
# The repo is the master of its own configuration: these lived as GitHub repository Variables,
# which nothing in the repo could read, review, or change by PR. Only true secrets stay in
# Actions secrets (RESEND_API_KEY and friends). The matching env vars still win when set, so a
# repo Variable remains available as a break-glass override -- but the committed value here is
# the source of truth. The Resend ids are not secrets: they are inert without RESEND_API_KEY
# and already ride in every sent email's unsubscribe plumbing.
DIGEST_DAYS   = 7     # lookback window, in days; matches the weekly cron
DIGEST_FROM   = "Georgia Appellate Watch <digest@horowitz.law>"
# CAN-SPAM postal line for the email footer; the same address the home page's JSON-LD publishes.
DIGEST_POSTAL = f"{NAME}, 365 Northridge Road, Suite 230, Atlanta, GA 30350"
# Not-legal-advice / advertising footer line (compliance copy -- edit deliberately).
DIGEST_DISCLAIMER = "NOT Legal Advice - You are advised to retain your own counsel."
RESEND_SEGMENT_ID = "1ae517f5-5981-4f7b-bed1-606cfa5649ab"   # confirmed subscribers Segment
RESEND_TOPIC_ID   = "52b81509-0230-4d3d-b5ff-393409df3b2c"   # send scope + per-topic unsubscribe

# ---- Legislative & Regulatory Watch opt-in email -------------------------
# These three belong here for the same reason as the four above, and were missed. The watch
# email landed 2026-07-18 (f268fef) reading them from GitHub repo Variables; the migration
# that made the repo master of its own configuration landed a week later (eed31af,
# 2026-07-25) and moved the opinions values only. When the repo Variables were later purged
# these had no remaining home, and the send went quietly dormant -- the run stayed green
# because an unset audience returns early.
#
# So empty here does NOT mean "off". LEGISLATION_DIGEST is what says whether the email is
# meant to send; when it is on and the audience is unset, digest.py says so loudly on every
# run instead of skipping in silence. The audience was rebuilt in Resend on 2026-08-14 and
# the two ids are wired below, so the send is live again -- if either is ever emptied, that
# is a fault to fix, not a way to turn the email off.
#
# The Topic mirrors the opinions Topic above (default subscription opt_out). Note what gates
# the send: the broadcast is addressed to the SEGMENT, so only contacts in that Segment get
# the email; the Topic scopes the per-topic unsubscribe link. The Segment fills from the
# /subscribe flow: its "legislation & regulations" checkbox is handled by confirm.js directly
# (it adds the contact to this Segment), not through RESEND_AREA_TOPICS below.
LEGISLATION_DIGEST = True    # this email is supposed to send; empty ids below are a fault, not a setting
RESEND_LEGISLATION_SEGMENT_ID = "96550305-4a0b-4b3b-8a3d-0ed29b0dbabf"   # Segment "Legislative & Regulatory Watch"
RESEND_LEGISLATION_TOPIC_ID   = "1144774b-0574-4e25-9160-4fe148e18c5c"   # Topic, same name: send scope + unsubscribe
# Practice-area code -> Resend Topic id, for the per-area opinion broadcasts. Empty means no
# per-area sends, which is the pre-feature behaviour and a legitimate setting.
RESEND_AREA_TOPICS = {}

# ---- Pipeline behaviour --------------------------------------------------
# Operational switches whose value must be visible, diffable and reviewable. The repo is the
# master of its own configuration: a setting that lives only as a repo Variable in the GitHub
# UI is invisible in review, absent from history, and lost if the repo is cloned or moved. So
# the value lives here and the matching env var is an OVERRIDE for a one-off run, never the
# place the real value is kept. Secrets are the only exception, and none of these are secret.

# DORMANT MODE: the one switch that pauses every job that spends Anthropic credit.
#   ""            running: every workflow does its normal work.
#   "YYYY-MM-DD"  dormant: coverage ends on that date. Every workflow that can call Claude skips its
#                 work job (.github/workflows/dormant-gate.yml); update.anthropic_json and
#                 batch.submit refuse with no network call (scripts/dormant.py) as the backstop; and
#                 the site, /health.txt and the MCP say "paused since <date>" instead of "up to date"
#                 or "stale". The keepalive, render-sync, CI and the free checks keep running.
# One value is both the switch and the date the site shows, so the two cannot disagree. A one-off
# paid run while dormant is a per-dispatch choice (the run_while_dormant input, which sets
# RUN_WHILE_DORMANT=1 for that job), never a setting kept here or in a repo Variable.
# How to pause and how to resume, in order: docs/MAINTENANCE.md, "Dormant mode".
# The Anthropic credit ran out on 2026-10-01; no Claude call has succeeded since.
DORMANT = "2026-10-01"


def check_dormant(value):
    """DORMANT must be "" or a real calendar date written YYYY-MM-DD. Anything else is a typo that
    could read as either state, so it fails at import, loudly, in every script that reads this file
    (and so in CI) rather than quietly meaning "running" or "dormant"."""
    import datetime
    import re
    if value == "":
        return value
    if not (isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
        raise ValueError('siteconfig.DORMANT must be "" (running) or an ISO date YYYY-MM-DD '
                         "(dormant), not %r" % (value,))
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise ValueError("siteconfig.DORMANT %r is not a real calendar date" % (value,)) from None
    return value


check_dormant(DORMANT)

# How old .github/keepalive.txt may get before heartbeat.yml files a tracking issue, in hours. The
# keepalive is a daily commit (maintain.yml's ungated keepalive job) that keeps GitHub from disabling
# every scheduled workflow after 60 days without repository activity. While DORMANT it is the ONLY
# thing doing that, so its death must be caught long before day 60. 96 = the daily cadence plus three
# days of margin: GitHub starts scheduled runs late (a 13:37 run has started at 00:16 the next day)
# and sometimes drops them, and the longest gap between keepalive commits in 2026-10..12 was 48h.
KEEPALIVE_MAX_AGE_HOURS = 96

# Escalate a flagged published card to the Fable senior reviewer during maintenance
# re-validation, so the tracking issue carries a verdict, the passage from the opinion, and a
# drafted correction instead of one line of guard reason. Costs one Fable call per flag; the
# opinion text is already fetched. Off by default: a new model call on a production path is a
# choice someone makes deliberately. Override for one run with OPINIONS_MAINT_REVIEW=on.
MAINT_REVIEW = False

# Route the maintenance re-validation's guard calls (the fidelity cross-check and the completeness
# check on the daily rotating slice, scripts/maintain.py) through the 50%-priced Batch API. It used
# to be a repo Variable that defaulted to off, so the daily slice ran synchronously at full price
# and the real setting was visible only in the Actions UI. On, because the trade suits a check
# whose flags a person reviews: a batched guard is one grounded attempt (a flag must still quote
# the text it faults, update.guard_verdict) without the synchronous majority-of-N re-asks, so a
# single grounded flag stands where the synchronous path would have asked again. It leans toward
# surfacing a flag, though one read can also clear a card a majority would have flagged; the slice
# rotates, so every card is read again later. A batch that misses its wait budget
# (OPINIONS_MAINT_BATCH_SEC) defers the slice to the next run; nothing is stamped clean unread.
# A rejected key or an empty balance on the submit still fails the run, as on the synchronous
# path. Override for one run with MAINTAIN_BATCH=0 (synchronous) or MAINTAIN_BATCH=1.
MAINTAIN_BATCH = True

# How many days maintenance may reuse a remembered PASS of the golden regression check before it
# pays for a real run again (the canary). maintain.yml re-ran the whole golden set every day -- a
# screen, pretriage and triage call for each of its ~30 cases, by the December 2026 estimate the
# largest line of a normal month -- for the same answer, because nothing it depends on had
# changed. It now asks golden_check's memo first: the verdict is keyed by a fingerprint of every
# request body the check sends (model ids, prompts, max_tokens, effort) and the golden set itself,
# so any change there is a different key and is judged on the next run. What the key cannot see is
# drift behind an unchanged model id, a change in how update.py reads an answer, or the API itself;
# this bound is what still catches those, once a week. A remembered regression is never reused:
# the next run judges the set again. 0 turns the memo off (a real run every day, the old
# behaviour). The memo lives in maintain_state.json, committed by the workflow; delete it to force
# a real run. Override for one run with OPINIONS_GOLDEN_CANARY_DAYS.
GOLDEN_CANARY_DAYS = 7

# Which rejection-log stages the weekly drop-reason report (scripts/smell_check.py) lints. The report
# is free: its model pass was retired on 2026-12-25. It once read "triage" only, on the stated
# premise that "screen/pretriage reasons are category labels, already drop-shaped" -- safe by
# construction. They are not. The screen sees a caption
# and an opening excerpt, and on 2026-08-16 an audit of the log found 12 adversarial
# "In re: A v. B" captions discarded on the prefix alone, two of them Supreme Court of Alabama
# insurance decisions (SC-2025-0918, State Farm protective-order sharing; SC-2025-1015, a
# self-insurance fund's duty to defend). Screen is the blindest gate and was the only unwatched
# one: of 1,502 logged drops, the 1,163 screen drops had never had a reason checked.
#
# "pretriage" is deliberately NOT here yet. Its 214 drops are also unaudited, but it reads the
# full opinion, so its reasons are not caption guesses; add it when there is evidence it needs
# watching, not on symmetry. Override for one run with SMELL_STAGES=triage,screen,pretriage.
SMELL_STAGES = ["triage", "screen"]

# Which model runs the funnel's in-run audit of its own triage-drop reasons (update.py tier 2.5). ""
# means INHERIT: update.py resolves the smell model from the treatment-audit model, which in turn
# inherits the tier-3 summarizer pin, so repinning the summarizer once carries the whole chain. That
# inheritance was severed in practice -- two workflows set OPINIONS_SMELL_MODEL to a hardcoded 'claude-opus-5', which always won over the
# fallback, so a repin of the summarizer would have left the audit on the old model silently and
# forever. Set a model id here to pin the audit independently of the summarizer, or "off" to
# disable the in-run audit (the weekly lints need no model and keep running). OPINIONS_SMELL_MODEL
# remains a one-run override.
SMELL_MODEL = ""

# CourtListener REST limits for this project's account, in requests per minute, per hour and per
# day, and the share of each that a run may use. scripts/cl_rate.py reads them; every CourtListener
# REST call in a process goes through its one pacer (the /feed/ endpoints and the storage PDFs cost
# no REST quota and are not paced). The limits belong to the ACCOUNT behind COURTLISTENER_TOKEN and
# are SHARED with interactive use, the CourtListener MCP connector and hand research, and nothing
# coordinates across workflows, so each process aims at CL_RATE_MARGIN of each (4/min, 40/hr and
# 100/day at the numbers below).
#
# 5/50/125 is the free tier. It is what the account reported on 2026-12-23 (no membership); earlier
# in 2026 it read 10/100/250. These used to be repository Variables (vars.CL_PER_*), where a value
# left at an old tier outranked the code without a trace and the pacer would aim above the real
# allowance and run into 429s. To read the account's real limits, call get_api_usage on the
# CourtListener MCP connector (it spends no quota); a 429's message also names the limit it hit, and
# the pacer tightens itself to that for the rest of the run. On a tier change, edit the numbers
# here. CL_PER_MINUTE, CL_PER_HOUR, CL_PER_DAY and CL_RATE_MARGIN in the environment override them
# for one run, such as a local one; no workflow sets them.
CL_PER_MINUTE = 5
CL_PER_HOUR = 50
CL_PER_DAY = 125
CL_RATE_MARGIN = 0.8   # clamped to 0.05..1.0; the rest is headroom for interactive use

# How old skill-authorities.json may get before heartbeat.yml files a tracking issue, in days.
#
# That manifest is the join key for alert-out: skill_alert.py reads its by_authority index to decide
# which adverse treatments matter. It is generated by scripts/skill_authorities.py from the qpwb
# skill tree at /mnt/skills/user -- a path NO workflow has, so it cannot regenerate in CI. It is
# regenerated by hand and committed, and between those commits it is frozen against a skill tree
# that keeps moving. Nothing about that state errors: skill_alert fails open on a missing or
# unreadable manifest, and a merely OUT-OF-DATE one is worse than a missing one, because it looks
# like a working watch while quietly watching last quarter's authorities.
#
# So the age is checked instead. Set to 0 to disable the check (e.g. if you stop maintaining the
# skill tree); HEARTBEAT_SKILL_MANIFEST_DAYS overrides for one run. While DORMANT is set the check
# is skipped, not failed: only the funnel reads the manifest and the funnel is paused, so its age
# costs nothing until the site resumes. Regenerate it before clearing DORMANT.
SKILL_MANIFEST_MAX_AGE_DAYS = 90

# The reasoning effort each Anthropic request asks for, sent as `output_config.effort` (the
# documented request shape; no beta header). Keyed by ROLE -- what the call is for -- never by model
# id: the model pins live in the scripts model_watch rewrites, and a model id here would be left
# behind by a bump. Every request builder attaches its role's level through update.with_effort, and
# test_effort fails if a builder appears that does not (or if a role here has no builder).
#
# WHY THIS IS EXPLICIT. Until 2026-10 no call sent an effort, so each ran at its model's API
# default. That is `high` for the Opus, Sonnet and Fable pins the pipeline has been tuned against --
# but a default belongs to the MODEL, not to the pipeline, and the next Opus generation defaults to
# `medium`. Model-watch then judged that candidate at `medium` against an incumbent at `high`, and
# called the gap a regression (2026-09-23 on). The funnel tiers were pinned first (PR #352); the
# guards, audits, reviews and watches below still rode the default, so an Opus or Sonnet bump would
# have quietly moved the fidelity guards and the watch writers to whatever the new model defaults
# to. Pinning the level here makes a model bump change one thing, the model.
#
# Every "high" reproduces exactly what that call ran at before this existed: it is the documented
# API default of the model the role pins today (Opus 5, Sonnet 5, Fable 5), and sending a model its
# default is the same as omitting it.
#
# The Haiku roles ask for "low", and on today's Haiku 4.5 that sends NOTHING, exactly as before:
# Haiku 4.5 does not accept an effort parameter (it is a 400), and update.with_effort never sends a
# level a model's documented ladder lacks -- update.EFFORT_DOCUMENTED lists Haiku 4.5 with no levels
# at all (test_effort pins both halves). The level is staged for a repin to a Haiku that takes
# effort: Haiku 5.5 thinks by default and defaults to "medium", while these are short classification
# calls, the documented use for "low". So "low" is what that candidate is judged at in the golden
# check and what it runs at once merged. update.with_effort likewise refuses to send an effort to
# any model whose support is not confirmed (by the documented rule, or else by the Models API's
# capabilities), whatever this says -- so a role whose model is overridden to Haiku 4.5 sends
# nothing rather than a 400.
#
# Raising a level is not free: max_tokens caps thinking plus the answer together. The small
# classification calls have their own budgets, sized for thinking at the level set here
# (SCREEN_MAX_TOKENS and the two below it); re-check them before raising any of those roles.
#
# Not separate roles, because they are not separate requests: the redraft of a vetoed case and
# queue_cases.py run the same summarize/triage/treatment_audit requests; maintain.py's
# re-validation runs guard_fidelity, guard_completeness and fable_review; golden_check runs the four
# funnel tiers; ethics has no writer call (build_card is deterministic).
# Allowed values: "", "low", "medium", "high", "xhigh", "max".
MODEL_EFFORT = {
    # The opinions funnel (update.py; also backfill, queue_cases, golden_check).
    "summarize":          "high",   # tier 3, the Opus card writer (and the redraft of a vetoed case)
    "triage":             "high",   # tier 2, the Sonnet full-read gate
    "pretriage":          "low",    # tier 1.5, Haiku: sent only to a Haiku that takes effort (5.5), never 4.5
    "screen":             "low",    # tier 1, Haiku: likewise
    # The finish-time guards, sync and batched (update.guard_request; maintain's re-validation too).
    "guard_fidelity":     "high",   # the Sonnet cross-check of the drafted holding
    "guard_completeness": "high",   # the Sonnet check for an omitted material holding
    # Audits (update.py).
    "smell":              "high",   # the funnel's in-run Opus audit of its triage-drop reasons
    "treatment_audit":    "high",   # the Opus escalated treatment audit of a feed card
    "authority_audit":    "high",   # the Opus adverse-treatment audit of a relied-on authority
    # Fable senior review (fable_review.py: the held-card review and maintain's published-card review).
    "fable_review":       "high",
    # The treatment watch (treatment.py).
    "treatment":          "high",   # the Sonnet citing-opinion classifier
    # The rule, ethics, legislation and regulation watches.
    "courtrules_extract": "high",   # Opus amendment extraction (courtrules.py)
    "ethics_extract":     "high",   # Opus opinion extraction (ethics.py)
    "leg_screen":         "low",    # Haiku bill screen (legislation.py): likewise, never sent to 4.5
    "leg_recall":         "high",   # Opus recall audit of a screened-out bill
    "leg_write":          "high",   # Opus bill card writer
    "reg_screen":         "low",    # Haiku document screen (regulations.py): likewise, never sent to 4.5
    "reg_write":          "high",   # Opus regulation card writer
    # Repository maintenance (Fable).
    "diagnose":           "high",   # failed-run diagnosis (diagnose.py)
    "dep_review":         "high",   # dependency-bump review (dep_review.py)
}

# Output budgets (max_tokens) for the small classification calls: the four Haiku screens, the
# legislation recall audit and the treatment classifier. Each answers with one short JSON object
# (roughly 50-150 tokens), and their caps used to be sized to that answer alone: 256 for the
# screens, 200 for the recall audit, 400 for treatment. That fits a model that writes only the
# answer. It does not fit one that thinks first: max_tokens caps thinking and the answer TOGETHER,
# the thinking comes first, and update.anthropic_json treats a max_tokens stop as a hard failure (it
# never acts on half a verdict). A cap sized for the answer alone turns the call into an error, and
# a paid golden check of such a candidate into an inconclusive one.
#   * Haiku 5.5 runs adaptive thinking by default; Haiku 4.5 does not think unless asked.
#   * Opus 5 and Sonnet 5, today's pins for the recall audit and treatment, already run adaptive
#     thinking by default, and Opus 5.5 and 5.6 and Sonnet 5.6 cannot turn it off at all.
# So each budget leaves room for thinking at its role's MODEL_EFFORT level plus the answer: 2048 for
# the screens (effort "low"), 4096 for the recall audit and treatment (effort "high").
#
# Raising them costs nothing on Haiku 4.5, or on any call that stops short of the cap: max_tokens
# only caps the output, it does not lengthen it, and output is billed on the tokens actually
# written. A tight cap buys only truncations (update.TRIAGE_TOKENS went 1024 -> 2048 -> 8000 that
# way). These sit in the request bodies golden_check fingerprints, so a change here makes the next
# golden check a fresh (paid) evaluation rather than a remembered verdict.
SCREEN_MAX_TOKENS = 2048       # screen + pretriage (update.py), leg_screen (legislation.py), reg_screen (regulations.py)
LEG_RECALL_MAX_TOKENS = 4096   # leg_recall (legislation.py): the Opus recall audit of a screened-out bill
TREATMENT_MAX_TOKENS = 4096    # treatment (treatment.py): the Sonnet citing-opinion classifier

# ---- Supreme Court of Georgia intake --------------------------------------
# Since the 2026-06-30 release the court's site prints each release date inside an <h3>, and
# juriscraper's ga.py still reads the first <p> after the heading, so CourtListener stamps every
# new Supreme Court of Georgia opinion date_filed 2026-06-16. The CourtListener court feed then
# sorts them as old (the since floor drops them) and its 20 tied-date slots fill arbitrarily, so
# most never appear there at all. update.py therefore enumerates GA clusters by cluster id on the
# free /feed/search/ endpoint (no REST quota), above a high-water mark kept in
# opinions_state.json (ga_high_water), and dates each one from the court's own release page.
#
# The court moved its site from www.gasupreme.us to www.gasupreme.gov in December 2026 (the link
# checker first saw the old PDFs fail on 2026-12-07). Checked 2026-12-23: the .us root 301s to
# .gov, while the old /<year>-opinions/ pages and opinion PDFs 404 on .us and serve 200 at the same
# paths on .gov. The year pages link their PDFs by relative href, so this host also builds every
# official_url official_ga.py writes. opinions.yml's harden-runner allowlist must name the same
# host, or the intake fails open: PDF Decided: dating, no official links, and REST text for a
# cluster only the search feed carried.
GASUPREME_HOST = "https://www.gasupreme.gov"  # the court's site; the year index is <host>/<year>-opinions/
GA_BOGUS_DATE_FILED = "2026-06-16"            # CourtListener's stuck date_filed; a card is never auto-published on it unverified
GA_BACKLOG_PER_RUN = 8          # never-seen GA clusters below the since floor admitted per run, oldest cluster id first; the rest wait
GA_BACKLOG_MAX_TRIES = 3        # runs in which an admitted cluster was actually evaluated and failed (no text after a real fetch, an
                                # unusable model answer) before the mark passes it; a run that never reaches it (OPINIONS_MAX cut, time
                                # budget, REST-budget deferral) or is stopped by infrastructure (timeout, transport, API 429/5xx) costs no try. A passed cluster is recorded in ga_abandoned, never dropped
GA_ABANDONED_RETRY_DAYS = 7     # an abandoned GA cluster is re-admitted (floor-exempt) once this many days after its last try
GA_ABANDONED_RETRY_PER_RUN = 2  # abandoned GA clusters re-admitted per run, oldest last-try first
GA_MARK_STALL_RUNS = 6          # consecutive runs the GA high-water mark may hold with backlog left before a loud "!" line names the blocker
GA_REDRAFT_MAX_QUERIES = 10     # per-run cap on single-id search-feed lookups for vetoed (redraft) clusters the feeds did not carry
GA_HIGH_WATER_SEED = 10876000   # first mark when state has none and no scotga card or rejection gives a higher-known GA cluster id
GA_FEED_ITEM_CAP = 20           # /feed/search/ returns at most this many entries and ignores page=; a full page is split in half
GA_ENUM_MAX_QUERIES = 40        # per-run cap on enumeration feed queries (the 2026-09 backlog of 54 clusters took 29)
GA_ENUM_BUDGET_SEC = 90         # per-run wall-clock budget for the enumeration and the docket lookups
GA_NAME_GUESSES = 3             # official-page entries tried per cluster when only the caption is known (each costs one free feed query)

# ---- Top-level page registry --------------------------------------------
# The site's top-level pages, as (path, label, changefreq, priority, lastmod).
# render.py drives both the /404 "ls /" listing and the sitemap's static URLs
# from this, so adding a page is a single edit here. An empty label drops the
# page from the /404 listing (home is sitemap-only). An empty lastmod means
# render fills it from the feed data, for the pages whose content tracks the
# feed (opinions, archive, changes, stats, digests); a date is the hand-set
# value for the rarely-touched pages.
PAGES = [
    ("/",          "",           "monthly", "1.0", "2026-05-30"),
    ("/opinions",  "opinions/",  "weekly",  "0.8", ""),
    ("/legislation", "legislation", "weekly", "0.6", "2026-07-17"),
    ("/archive",   "archive/",   "weekly",  "0.5", ""),
    ("/changes",   "changes",    "weekly",  "0.5", ""),
    ("/stats",     "stats",      "weekly",  "0.3", ""),
    ("/digests",   "digests",    "weekly",  "0.4", ""),
    ("/subscribe", "subscribe",  "monthly", "0.4", "2026-06-10"),
    ("/follow",    "follow",     "monthly", "0.5", "2026-08-30"),
    ("/resume",    "resume",     "monthly", "0.8", "2026-05-30"),
    ("/colophon",  "colophon",   "monthly", "0.5", "2026-05-30"),
]

# ---- Public feed window -------------------------------------------------
WINDOW_YEARS = 2

_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def years_word(n=WINDOW_YEARS):
    """2 -> 'two years', 1 -> 'one year', 13 -> '13 years'. Keeps the prose in the
    RSS description and the feed intros in sync with WINDOW_YEARS automatically."""
    word = _ONES[n] if 0 <= n < len(_ONES) else str(n)
    return word + (" year" if n == 1 else " years")


# ---- Practice-area taxonomy (code -> human label) -----------------------
# render.py reads the labels; update.py builds its classifier code-list from
# AREA_CODES, so the enum is defined once instead of in three places.
AREA_LABELS = {
    "coverage": "coverage", "badfaith": "bad faith", "auto": "auto",
    "premises": "premises", "negsec": "negligent security", "expert": "expert",
    "procedure": "procedure", "damages": "damages",
}
AREA_CODES = list(AREA_LABELS)   # ["coverage", "badfaith", ...] for prompt text

# One-line gloss per code, prompt-injected by update.py so the classifier tags by the
# curated meaning of each code instead of guessing from a bare token. Written to the
# decides-under discipline: a code fits a holding only when the court decides a question
# OF that body of law, not when the facts merely involve its subject (the boundary that
# separated Martin v. Six Flags, a true negligent-security holding, from cases that only
# arise from a crime -- see the golden-set notes for Venetian Hills and the Kinsale retag).
# Keys must exactly match AREA_LABELS; update.py raises at import if they drift.
AREA_GLOSSES = {
    "coverage": ("insurance policy interpretation and scope: exclusions, UM/UIM coverage, duty to "
                 "defend or indemnify, declaratory rulings on coverage"),
    "badfaith": ("insurer bad faith and settlement conduct: O.C.G.A. 33-4-6 / 33-4-7 penalties, "
                 "Holt-type failure-to-settle excess exposure, and equivalent non-Georgia bad-faith law"),
    "auto": ("motor-vehicle tort liability: collisions and rules of the road, plus trucking and "
             "motor-carrier liability (including FAAAA preemption and broker claims); a UM/UIM or "
             "other motor-vehicle insurance dispute carries auto ALONGSIDE coverage"),
    "premises": ("owner/occupier liability for the premises: O.C.G.A. 51-3-1 duties, invitee status "
                 "and superior knowledge, hazards, and the possession boundary with out-of-possession "
                 "landlord liability under O.C.G.A. 44-7-14"),
    "negsec": ("negligent security -- liability for third-party criminal attacks: the duty to protect, "
               "foreseeability of crime (prior similar crimes, totality of the circumstances), and the "
               "adequacy or causal effect of security measures, under the Sturbridge line and O.C.G.A. "
               "51-3-50 et seq.; use only when the court decides such a question, never merely because "
               "the injury came from a crime"),
    "expert": ("expert opinion evidence: admissibility and methodology under O.C.G.A. 24-7-702 / "
               "Daubert, expert qualification, and expert-affidavit requirements"),
    "procedure": ("civil procedure and appellate practice: summary judgment, JNOV, and new-trial "
                  "standards, jury charges, discovery, service and limitations, appellate "
                  "jurisdiction and preservation"),
    "damages": ("measure and recoverability of damages: caps, punitive damages, apportionment of "
                "fault under O.C.G.A. 51-12-33, wrongful-death full value, attorney fees, remittitur"),
}

# ---- Legislative & Regulatory Watch: run budget and batch carry ------------
# legislation.yml runs four watches (statutes, regulations, court rules, ethics opinions), and each
# can wait on an Anthropic Message Batch, whose latency ranges from minutes to over an hour. On
# 2026-09-27 (run 36318024609) the statutes batch waited its full 30 minutes, the court-rules batch
# waited 25 more, and the 60-minute job timeout killed the run: render, the review PR and the
# bookkeeping never ran, nothing was saved, and the paid batch ids were never recorded.
#
# So each watch runs in its OWN workflow step, with `timeout-minutes` from WATCH_STEP_MIN, and the
# steps plus the setup allowance plus WATCH_RESERVE_MIN fit inside WATCH_JOB_TIMEOUT_MIN. A watch
# that overruns fails only its own step; the steps that save state still have time to run.
# test_watchbatch.py holds legislation.yml's numbers to these.
#
# Inside a step the script ends every batch wait, and every synchronous model loop,
# WATCH_STEP_MARGIN_SEC before the step limit (watchbatch.Budget), so in practice a slow batch is
# CARRIED -- its id and the items it covers go to watch_batches.json and the next run collects the
# results -- rather than ever reaching the step limit.
WATCH_JOB_TIMEOUT_MIN = 90
WATCH_STEP_MIN = {"legislation": 40, "regulations": 10, "courtrules": 15, "ethics": 12}
WATCH_SETUP_MIN = 3          # harden-runner, checkout, setup-python, pip install
WATCH_RESERVE_MIN = 10       # results, bookkeeping, render, review PR, carry save, failure report
WATCH_STEP_MARGIN_SEC = 150  # left inside a step after the last wait, for saving cards and state
# A synchronous model loop (a screen, a recall audit) starts no new call once less than this much of
# the step is left: one call can take minutes on a retrying API, and the batch submit and the state
# save still have to run after it.
WATCH_SYNC_FLOOR_SEC = 300
# Anthropic keeps a batch's results for 29 days after creation. An older carry cannot be collected,
# so it is dropped (with a log line) and its items are processed again as usual.
WATCH_CARRY_MAX_AGE_DAYS = 25
