#!/usr/bin/env python3
"""Message Batches transport for the opinions pipeline.

The Batch API bills every input and output token at 50% of the standard rate, so
at scale each tier's model calls cost half as much as the synchronous path in
update.anthropic_json. That is the lever that keeps the funnel cheap as coverage
grows past Georgia to more courts and states.

A batch is asynchronous by construction: you submit many Messages API requests as
one job, it runs server-side (usually minutes, up to 24h), then you collect the
results keyed by your own `custom_id`. This module gives the shapes a caller
needs:

  * blocking -- `run(requests, deadline=...)` submits, polls until the batch ends
    (never past the deadline), and returns {custom_id: result}. On timeout it
    raises BatchTimeout carrying the batch id. By default it first CANCELS the
    unfinished batch (best effort, logged): a caller that falls back to synchronous
    calls would otherwise pay for the batch on top of the fallback. A caller that
    carries the id to a later run passes cancel_unfinished=False;
  * carried  -- `fetch(batch_id, deadline=...)` polls and collects a batch an earlier
    run submitted. It returns that batch's results and nothing else: the caller maps
    each result back to its own work by custom_id, so a carried batch can never be
    mistaken for the current requests; and
  * async    -- `submit()` returns the id now, `status()`/`collect()` finish it on
    a subsequent run once it has ended; `cancel()` stops one.

Pure standard library at import time (dormant and update are imported lazily, inside
the functions that use them), so any script can depend on it without a cycle. Auth
mirrors update.anthropic_json: ANTHROPIC_API_KEY plus anthropic-version, and a retry on
429/5xx. Batches is GA, so no beta header. Every network call funnels through the
single `_send` seam, which the tests stub, so the submit/poll/collect logic runs with
no network.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

API = "https://api.anthropic.com/v1/messages/batches"
# Poll-progress cadence. First wait always, then every Nth, so a long batch leaves a trail
# without burying the run's real output.
POLL_LOG_EVERY = int(os.environ.get("BATCH_POLL_LOG_EVERY", "5"))


def _poll_log(waits, every=None):
    """Whether wait number `waits` should print. First always -- the point is to mark that
    the batch started waiting, which is what four dead runs could not tell us."""
    n = POLL_LOG_EVERY if every is None else every
    return waits == 1 or (n > 0 and waits % n == 0)


def _rss_note():
    """RSS fragment, via update. Imported lazily and defensively: batch.py is transport and
    must not acquire a hard dependency on the funnel, nor break a run if the helper moves."""
    try:
        import update
        return update.rss_note()
    except Exception:
        return ""


KEY = os.environ.get("ANTHROPIC_API_KEY", "")
VERSION = os.environ.get("ANTHROPIC_VERSION", "2023-06-01")
RETRY_STATUS = {429, 500, 502, 503, 529}   # same set update.anthropic_json retries
CUSTOM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")   # the Batch API's custom_id constraint (a colon 400s)


class BatchError(RuntimeError):
    """A batch API call failed (non-retryable HTTP, or retries exhausted). `status` is the HTTP
    status of a non-retryable error response, or None for a transport failure (connection, timeout,
    retries exhausted) or a malformed batch object. See gone()."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# HTTP statuses that say a batch id is definitively gone: unknown to the API, or its results have
# been deleted. Anything else -- a transport failure, a 5xx after retries, an auth error -- says
# nothing about the batch itself, so a caller carrying the id should keep it and try again later.
GONE_STATUS = {404, 410}


def gone(exc):
    """Whether `exc` is a definitive "this batch no longer exists" answer (HTTP 404/410), as
    opposed to a transient failure that leaves the batch running and billable."""
    return isinstance(exc, BatchError) and exc.status in GONE_STATUS


class BatchTimeout(RuntimeError):
    """The batch had not ended by the caller's deadline. Carries `batch_id` so a caller
    that carries work across runs can record it and fetch() the results later."""

    def __init__(self, batch_id, message):
        super().__init__(message)
        self.batch_id = batch_id
        self.cancelled = False    # set by run() when it cancelled the batch on the way out


def _send(method, url, body=None, label="batch"):
    """One HTTP round trip, returning the response body as text. Retries 429/5xx with
    capped exponential backoff -- the same retry set and backoff shape as
    update.anthropic_json, except it does not read the Retry-After header (it caps at 30s).
    This is the only place the module touches the network; tests stub it."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(
                url, data=data, method=method,
                headers={"content-type": "application/json", "x-api-key": KEY,
                         "anthropic-version": VERSION})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            last = "%s %s -> HTTP %s: %s" % (label, method, e.code, (detail[:400] or e.reason))
            if e.code in RETRY_STATUS and attempt < 4:
                time.sleep(min(2 ** attempt * 2, 30)); continue
            raise BatchError(last, status=e.code)
        except (urllib.error.URLError, TimeoutError) as e:
            # TimeoutError (bare socket.timeout) is a SIBLING of URLError under OSError, not a
            # subclass, and a read timeout on r.read() above raises it unwrapped -- so it must be
            # named explicitly or it escapes uncaught and crashes the maintain/backfill run instead
            # of retrying and deferring. This matches update.anthropic_json, which _send mirrors.
            last = "%s %s -> %s" % (label, method, e)
            if attempt < 4:
                time.sleep(min(2 ** attempt * 2, 30)); continue
            raise BatchError(last)
    raise BatchError(last or "batch http failed")


def request(custom_id, model, system, messages, max_tokens, **extra):
    """Build one batch request line. Applies the same system-prompt cache wrap as
    update.anthropic_json, so a large static system prompt bills at the cache-read
    rate across the batch. `extra` passes through any other Messages params
    (thinking, output_config, tools, ...). Rejects a custom_id the API would 400 on
    (it must match ^[a-zA-Z0-9_-]{1,64}$), so a bad id fails at build time in a test
    rather than as an HTTP 400 on the live job."""
    if not CUSTOM_ID_RE.match(str(custom_id)):
        raise BatchError("invalid custom_id %r: must match %s" % (custom_id, CUSTOM_ID_RE.pattern))
    params = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if isinstance(system, str):
        params["system"] = [{"type": "text", "text": system,
                             "cache_control": {"type": "ephemeral"}}]
    elif system is not None:
        params["system"] = system
    params.update(extra)
    return {"custom_id": custom_id, "params": params}


def from_body(custom_id, body):
    """Adapt a Messages-API body (as update.guard_request / update.anthropic_json build:
    a dict with model/system/messages/max_tokens and optional extras) into a batch request
    line, applying the same system-prompt cache wrap as request()."""
    b = dict(body)
    return request(custom_id, b.pop("model"), b.pop("system", None),
                   b.pop("messages"), b.pop("max_tokens"), **b)


def _refuse_while_dormant(label):
    """The dormant-mode backstop for the one paid call in this module (status, collect, fetch and
    cancel only read or stop a batch that was already paid for). Raises before any network request
    while siteconfig.DORMANT is set, unless RUN_WHILE_DORMANT=1.

    dormant is imported here, not at the top, to keep this module's import-time contract (standard
    library only); it is itself a leaf (siteconfig only). The error is update.DormantError -- a
    ConfigError, so every caller already stops the run on it -- whenever update is loaded, which
    it is in any process that could catch update.ConfigError at all; otherwise dormant.DormantError,
    its base."""
    import sys
    import dormant
    upd = sys.modules.get("update")
    exc = getattr(upd, "DormantError", None) or dormant.DormantError
    dormant.refuse_paid_call("batch submit, %s" % label, exc)


def submit(requests, label="batch"):
    """POST a list of {custom_id, params} request lines. Returns the batch id. Refused, with no
    network request, while the site is dormant (see _refuse_while_dormant)."""
    _refuse_while_dormant(label)
    if not requests:
        raise BatchError("submit: no requests")
    obj = json.loads(_send("POST", API, {"requests": requests}, label))
    return obj["id"]


def status(batch_id, label="batch"):
    """Fetch the batch object (its `processing_status`, `results_url` once ended)."""
    return json.loads(_send("GET", "%s/%s" % (API, batch_id), None, label))


def collect(batch_obj, label="batch"):
    """From an ended batch object, fetch the results and key them by custom_id.

    Each value is {"ok": True, "text", "usage", "stop_reason"} for a succeeded
    request, or {"ok": False, "type", "error"} for an errored/canceled/expired one,
    so a caller sees a per-request failure without one bad line sinking the batch."""
    if batch_obj.get("processing_status") != "ended":
        raise BatchError("collect: batch %s not ended (status=%s)"
                         % (batch_obj.get("id"), batch_obj.get("processing_status")))
    url = batch_obj.get("results_url")
    if not url:
        raise BatchError("collect: ended batch %s has no results_url" % batch_obj.get("id"))
    out = {}
    for line in _send("GET", url, None, label).splitlines():
        line = line.strip()
        if not line:
            continue
        # Skip a malformed line rather than crash the whole collect (and the caller's run). A results
        # download truncated by a mid-stream network cut leaves the final line a partial JSON object;
        # the complete lines before it are still valid results. Dropping the bad line yields those
        # good results and simply omits the affected request(s) -- which the callers already treat as
        # "unavailable, retry next run" -- instead of turning a transient blip into a failed run.
        try:
            rec = json.loads(line)
        except ValueError as e:
            print("  . batch %s: skipping an unparseable results line (%s)" % (batch_obj.get("id"), e))
            continue
        cid = rec.get("custom_id")
        res = rec.get("result") or {}
        if res.get("type") == "succeeded":
            msg = res.get("message") or {}
            txt = "".join(b.get("text", "") for b in (msg.get("content") or [])
                          if b.get("type") == "text")
            out[cid] = {"ok": True, "text": txt, "usage": msg.get("usage") or {},
                        "stop_reason": msg.get("stop_reason")}
        else:
            out[cid] = {"ok": False, "type": res.get("type"), "error": res.get("error")}
    return out


def poll(batch_id, deadline=None, interval=20.0, label="batch"):
    """Block until the batch ends, returning the ended batch object. Sleeps at most
    `interval`, and at most ~1s past `deadline` (a 1s floor avoids a busy-spin as the
    deadline nears); once the deadline has passed it raises BatchTimeout(batch_id) so the
    caller can defer collection to a later run."""
    waits = 0
    while True:
        obj = status(batch_id, label)
        if obj.get("processing_status") == "ended":
            return obj
        # A poll loop is the last thing four dead runs were doing (three treatment sweeps on
        # 2026-08-01, the daily funnel on 2026-08-03 -- all exit 143, runner shutdown). It is
        # also the quietest part of a run: minutes pass with nothing printed, so a death here
        # is indistinguishable from a death anywhere else. One line per wait fixes that, and
        # carries the RSS that decides whether memory is the story.
        waits += 1
        if _poll_log(waits):
            print("  . %s: waiting on batch %s (%s), %d poll(s)%s"
                  % (label, batch_id, obj.get("processing_status") or "?", waits,
                     _rss_note()), flush=True)
        if deadline is not None and time.time() >= deadline:
            raise BatchTimeout(batch_id, "batch %s still %s at deadline"
                               % (batch_id, obj.get("processing_status")))
        nap = interval
        if deadline is not None:
            nap = max(1.0, min(interval, deadline - time.time()))
        time.sleep(nap)


def cancel(batch_id, label="batch"):
    """Ask the API to cancel a batch. Requests already processed are still billed; the rest are
    not. Returns the batch object (processing_status "canceling" while it winds down)."""
    return json.loads(_send("POST", "%s/%s/cancel" % (API, batch_id), None, label))


def cancel_quietly(batch_id, label="batch", why="abandoned"):
    """Best-effort cancel with a log line either way; never raises. Returns True when the API
    accepted the cancel."""
    try:
        cancel(batch_id, label)
        print("  . %s: cancelled batch %s (%s)" % (label, batch_id, why), flush=True)
        return True
    except Exception as e:
        print("  . %s: could not cancel batch %s (%s): %s" % (label, batch_id, why, e), flush=True)
        return False


def fetch(batch_id, deadline=None, interval=20.0, label="batch"):
    """Poll and collect a batch an earlier run submitted (a carry). Returns {custom_id: result}
    for THAT batch only; mapping each line back to current work by custom_id is the caller's job.
    Raises BatchTimeout if it is still running at the deadline (it is not cancelled: the caller
    is carrying it), and BatchError on a failure. gone(e) tells a definitive answer (the id is
    unknown, or its results were deleted: drop the carry) from a transient one (keep it and retry
    on a later run). Requests that expired or were canceled come back as per-line results with
    ok False, not as an exception."""
    return collect(poll(batch_id, deadline=deadline, interval=interval, label=label), label)


def run(requests, deadline=None, interval=20.0, label="batch", on_submit=None, cancel_unfinished=True):
    """Submit, poll to completion, and collect -- the blocking convenience path.
    Returns {custom_id: result}. Raises BatchTimeout (carrying the batch id) if the
    deadline passes first, and BatchError on a transport failure.

    `on_submit` is called with the new batch id the instant submit() returns, BEFORE any
    polling. That ordering matters to a caller that carries the id: a batch is billed from the
    moment it is accepted, so the id has to be recorded before the long wait that might not
    survive.

    `cancel_unfinished` (default True) cancels the batch, best effort, when the deadline passes
    or polling fails, before the exception propagates. Every caller that degrades to synchronous
    calls or defers the work wants that: the batch would otherwise run to completion and be billed
    on top of the fallback, with nobody ever reading it. A caller that carries the id to a later
    run (the funnel's summarize phase) passes False.

    There is deliberately no resume parameter. A carried batch is collected with fetch() and its
    results are applied by custom_id; it is never returned in place of `requests`, which is how a
    previous run's verdicts were once stamped onto this run's cases.
    """
    bid = submit(requests, label)
    if on_submit:
        on_submit(bid)
    try:
        obj = poll(bid, deadline=deadline, interval=interval, label=label)
    except BatchTimeout as e:
        if cancel_unfinished:
            e.cancelled = cancel_quietly(bid, label, "deadline passed")
        raise
    except BatchError:
        if cancel_unfinished:
            cancel_quietly(bid, label, "polling failed")
        raise
    return collect(obj, label)
