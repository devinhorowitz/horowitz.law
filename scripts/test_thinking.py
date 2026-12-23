#!/usr/bin/env python3
"""Hermetic tests for models that THINK before they answer (no network, no API key, no model call).

Opus 5 and Sonnet 5 -- today's pins for every Opus and Sonnet role -- already run adaptive thinking
by default, and Fable always thinks; Haiku 5.5, the Haiku tier's successor, thinks by default too,
and Opus 5.5 and 5.6 and Sonnet 5.6 cannot turn it off. Three things in this repo have to hold
for that, and each fails quietly (an empty verdict, a truncated one, or a paid golden check that
comes back inconclusive), so each is pinned here against canned responses:

  1. READING. A response can begin with one or more `thinking` blocks (empty text by default) before
     the `text` block that carries the JSON answer. Both transports -- update.anthropic_json (sync)
     and batch.collect (the Batch API results every batched caller reads) -- must pick the answer by
     block type, never by position, and a response that thought but never answered must fail loudly.
  2. ROOM. Thinking counts against max_tokens. The small classification calls -- the four Haiku
     screens, the legislation recall audit and the treatment classifier -- read their budgets from
     siteconfig (SCREEN_MAX_TOKENS, LEG_RECALL_MAX_TOKENS, TREATMENT_MAX_TOKENS), sized for thinking
     plus the answer, never again the answer-only 256 / 200 / 400.
  3. SHAPE. No request builder sends what the newer models or API version 2026-10-21 reject:
     temperature/top_p/top_k, a thinking config (disabled, or budget_tokens), a forced tool_choice,
     or an assistant prefill as the last message. The scan bans the `thinking` and `tool_choice`
     keys outright, not only their rejected forms (see REJECTED_KEYS).

  python scripts/test_thinking.py
"""
import ast
import glob
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import siteconfig  # noqa: E402
import update  # noqa: E402
import batch  # noqa: E402
import legislation  # noqa: E402
import regulations  # noqa: E402
import treatment  # noqa: E402

# Hermetic against the committed dormant switch: these tests drive the paid-call transports through
# stubbed seams and assert how the LIVE pipeline reads a response, so they run as if the site were
# running (the dormant refusal itself is scripts/test_dormant.py's).
siteconfig.DORMANT = ""
# No test may reach the Models API either, even with a key in the environment.
update.fetch_capabilities = lambda model: None

FAILS = []
CHECKS = [0]


def check(name, cond, detail=""):
    CHECKS[0] += 1
    print(("  ok   " if cond else "  FAIL ") + name + (("  -- " + detail) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


# A thinking block as the API returns it under the default display ("omitted"): empty text, a
# signature. A redacted_thinking block carries only opaque data.
THINKING = {"type": "thinking", "thinking": "", "signature": "EqQBCkYIBxgCKkB0c2lnbmF0dXJl"}
THINKING_SUMMARY = {"type": "thinking", "thinking": "The caption names an insurer; the excerpt is a "
                    "coverage dispute. {\"relevant\": false} would be wrong here.", "signature": "sig2"}
REDACTED = {"type": "redacted_thinking", "data": "b3BhcXVl"}
ANSWER = '{"relevant": true, "areas": ["coverage"], "reason": "UM coverage dispute"}'


def message(content, stop="end_turn"):
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": content, "stop_reason": stop,
            "usage": {"input_tokens": 900, "output_tokens": 180}}


class _Resp:
    def __init__(self, obj):
        self._b = json.dumps(obj).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._b


def sync_call(msg, label="screen"):
    """update.anthropic_json against one canned Messages response (stubbed urlopen). Returns
    ("ok", parsed) or ("exc", exception)."""
    orig = urllib.request.urlopen
    urllib.request.urlopen = lambda req, timeout=0: _Resp(msg)
    try:
        body = {"model": "claude-haiku-5-5", "max_tokens": siteconfig.SCREEN_MAX_TOKENS, "system": "s",
                "messages": [{"role": "user", "content": "u"}]}
        return "ok", update.anthropic_json(body, label)
    except Exception as e:  # noqa: BLE001 -- the test inspects whatever was raised
        return "exc", e
    finally:
        urllib.request.urlopen = orig


def test_sync_reads_text_after_thinking():
    print("update.anthropic_json (synchronous) reads the answer by block type")
    want = json.loads(ANSWER)
    for name, content in (
            ("one empty thinking block first", [THINKING, {"type": "text", "text": ANSWER}]),
            ("a summarized thinking block first (its JSON-looking text is not the answer)",
             [THINKING_SUMMARY, {"type": "text", "text": ANSWER}]),
            ("redacted_thinking then thinking first", [REDACTED, THINKING, {"type": "text", "text": ANSWER}]),
            ("thinking between two text blocks", [{"type": "text", "text": ANSWER[:20]}, THINKING,
                                                   {"type": "text", "text": ANSWER[20:]}]),
            ("no thinking at all (Haiku 4.5)", [{"type": "text", "text": ANSWER}])):
        kind, val = sync_call(message(content))
        check(name + ": returns the JSON answer", kind == "ok" and val == want, repr((kind, val)))


def test_sync_fails_loudly_without_an_answer():
    print("update.anthropic_json: thinking that never reached an answer is an error, not a verdict")
    kind, val = sync_call(message([THINKING], stop="max_tokens"))
    check("thinking used the whole budget (max_tokens, no text) raises",
          kind == "exc" and isinstance(val, RuntimeError) and "hit max_tokens" in str(val), repr(val))
    check("...and the error names the budget to raise",
          kind == "exc" and str(siteconfig.SCREEN_MAX_TOKENS) in str(val), repr(val))
    kind, val = sync_call(message([THINKING, {"type": "text", "text": '{"relevant": tr'}], stop="max_tokens"))
    check("an answer cut off after thinking raises (never half a verdict)",
          kind == "exc" and isinstance(val, RuntimeError) and "hit max_tokens" in str(val), repr(val))
    kind, val = sync_call(message([THINKING], stop="end_turn"))
    check("thinking and no text at all raises (never an empty verdict)",
          kind == "exc" and isinstance(val, RuntimeError), repr(val))
    kind, val = sync_call(message([THINKING_SUMMARY], stop="refusal"))
    check("a refusal after thinking raises; the summary's JSON-looking text is never parsed",
          kind == "exc" and isinstance(val, RuntimeError), repr(val))


def _line(cid, content, stop="end_turn"):
    return {"custom_id": cid, "result": {"type": "succeeded", "message": message(content, stop)}}


def test_batch_reads_text_after_thinking():
    print("batch.collect (Message Batches results) reads the answer by block type")
    ended = {"id": "batch_t", "processing_status": "ended", "results_url": batch.API + "/batch_t/results"}
    jsonl = "\n".join(json.dumps(x) for x in (
        _line("a", [THINKING, {"type": "text", "text": ANSWER}]),
        _line("b", [THINKING_SUMMARY, REDACTED, {"type": "text", "text": ANSWER}]),
        _line("c", [THINKING], stop="max_tokens"),
        _line("d", [{"type": "text", "text": ANSWER}]),
    ))
    orig = batch._send
    batch._send = lambda method, url, body=None, label="batch": jsonl
    try:
        out = batch.collect(ended)
    finally:
        batch._send = orig
    want = json.loads(ANSWER)
    for cid, what in (("a", "an empty thinking block first"), ("b", "summarized + redacted thinking first"),
                      ("d", "no thinking (Haiku 4.5)")):
        r = out.get(cid) or {}
        check("%s: the text is the answer alone" % what, r.get("ok") and r.get("text") == ANSWER, repr(r))
        try:
            parsed = update.parse_json(r.get("text") or "")
        except Exception as e:  # noqa: BLE001 -- reported as a failure, not a crash
            parsed = e
        check("%s: it parses to the verdict" % what, parsed == want, repr(parsed))
    c = out.get("c") or {}
    check("thinking that used the whole budget: no text, and the stop reason is kept for the caller",
          c.get("ok") and c.get("text") == "" and c.get("stop_reason") == "max_tokens", repr(c))
    try:
        update.parse_json(c.get("text") or "")
        check("...so every batched caller's parse_json fails and it falls back or retries", False, "parsed")
    except Exception:  # noqa: BLE001
        check("...so every batched caller's parse_json fails and it falls back or retries", True)


def _captured(fn):
    """Run a builder whose model seam is an `ai` callable; return the body it would have sent."""
    sent = []

    def ai(body, label="call"):
        sent.append(body)
        return {"relevant": False, "suspect": False}
    fn(ai)
    return sent[-1]


def _small_bodies():
    """{role: body} for the six small classification calls, each built by its real builder."""
    return {
        "screen":     update.screen_request("A v. B", "S1", "text"),
        "pretriage":  update.pretriage_request("A v. B", "S1", "text"),
        "leg_screen": _captured(lambda ai: legislation.screen_bill({"number": "HB 1", "title": "t"}, ai,
                                                                   model="claude-haiku-4-5")),
        "reg_screen": _captured(lambda ai: regulations.screen_doc({"title": "t"}, ai, model="claude-haiku-4-5")),
        "leg_recall": _captured(lambda ai: legislation.recall_drop({"brief": "b", "reason": "r"}, ai,
                                                                   model="claude-opus-5")),
        "treatment":  treatment.classify_request({"name": "A v. B"}, "C v. D", "text"),
    }


def test_output_budgets():
    print("the small classification calls leave room for thinking")
    want = {"screen": siteconfig.SCREEN_MAX_TOKENS, "pretriage": siteconfig.SCREEN_MAX_TOKENS,
            "leg_screen": siteconfig.SCREEN_MAX_TOKENS, "reg_screen": siteconfig.SCREEN_MAX_TOKENS,
            "leg_recall": siteconfig.LEG_RECALL_MAX_TOKENS, "treatment": siteconfig.TREATMENT_MAX_TOKENS}
    old = {"screen": 256, "pretriage": 256, "leg_screen": 256, "reg_screen": 256, "leg_recall": 200,
           "treatment": 400}
    bodies = _small_bodies()
    for role, body in sorted(bodies.items()):
        got = body.get("max_tokens")
        check("%s reads its budget from siteconfig (%s)" % (role, want[role]), got == want[role], repr(got))
        check("%s is not the answer-only %d that thinking would truncate" % (role, old[role]),
              got != old[role] and got > old[role], repr(got))
    # Floors: room for thinking at each role's effort ("low" for the screens, "high" for the other
    # two) plus a ~50-150 token JSON answer. A revert toward the old values fails here.
    check("the screens keep at least 2048", siteconfig.SCREEN_MAX_TOKENS >= 2048, str(siteconfig.SCREEN_MAX_TOKENS))
    check("the recall audit keeps at least 4096", siteconfig.LEG_RECALL_MAX_TOKENS >= 4096,
          str(siteconfig.LEG_RECALL_MAX_TOKENS))
    check("the treatment classifier keeps at least 4096", siteconfig.TREATMENT_MAX_TOKENS >= 4096,
          str(siteconfig.TREATMENT_MAX_TOKENS))
    for name in ("SCREEN_MAX_TOKENS", "LEG_RECALL_MAX_TOKENS", "TREATMENT_MAX_TOKENS"):
        v = getattr(siteconfig, name)
        check("siteconfig.%s is a plain int under the 128K output ceiling" % name,
              isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 128000, repr(v))
    # A Haiku 5.5 repin keeps the budget and adds effort low (it would otherwise default to medium).
    saved = (update.SCREEN_MODEL, update.PRETRIAGE_MODEL)
    try:
        update.SCREEN_MODEL = update.PRETRIAGE_MODEL = "claude-haiku-5-5"
        for role, body in (("screen", update.screen_request("A", "S", "t")),
                           ("pretriage", update.pretriage_request("A", "S", "t"))):
            check("%s on Haiku 5.5: same budget, effort low" % role,
                  body.get("max_tokens") == siteconfig.SCREEN_MAX_TOKENS
                  and body.get("output_config") == {"effort": "low"}, repr(body.get("output_config")))
    finally:
        update.SCREEN_MODEL, update.PRETRIAGE_MODEL = saved


# Request fields the newer models (Opus 5.5+/5.6, Sonnet 5.5/5.6, Haiku 5.5, Fable 5.x) or API version
# 2026-10-21 reject with a 400: sampling parameters on every model under 2026-10-21; a thinking
# config of disabled or budget_tokens; a forced tool_choice. None is sent today; this keeps it so.
# The scan is stricter than those rules: it bans the `thinking` and `tool_choice` keys in any form,
# because no builder needs either (the models that think do so by default, and every call wants a
# plain JSON answer, not a tool call). Adding one is a decision to check against every pinned
# model's rules, so it should fail here and be made on purpose, not slip in.
REJECTED_KEYS = {"temperature", "top_p", "top_k", "thinking", "budget_tokens", "tool_choice"}


def test_request_shapes():
    print("no request builder sends a shape the newer models reject")
    here = os.path.dirname(os.path.abspath(__file__))
    found, prefill = [], []
    for path in sorted(glob.glob(os.path.join(here, "*.py"))):
        name = os.path.basename(path)
        if name.startswith(("test_", "stress_")):
            continue
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                hit = keys & REJECTED_KEYS
                if hit:
                    found.append("%s:%d %s" % (name, node.lineno, sorted(hit)))
                # A messages list whose LAST entry is an assistant turn is a prefill (400 on the
                # newer models). Only literal lists are checkable; every builder writes one.
                for k, v in zip(node.keys, node.values, strict=True):
                    if isinstance(k, ast.Constant) and k.value == "messages" and isinstance(v, ast.List) and v.elts:
                        last = v.elts[-1]
                        if isinstance(last, ast.Dict):
                            role = {kk.value: vv for kk, vv in zip(last.keys, last.values, strict=True)
                                    if isinstance(kk, ast.Constant)}.get("role")
                            if isinstance(role, ast.Constant) and role.value == "assistant":
                                prefill.append("%s:%d" % (name, node.lineno))
    check("no temperature/top_p/top_k/thinking/budget_tokens/tool_choice in any request", not found,
          "; ".join(found))
    check("no request ends on an assistant prefill", not prefill, "; ".join(prefill))
    for role, body in sorted(_small_bodies().items()):
        msgs = body.get("messages") or []
        check("%s ends on a user turn" % role, bool(msgs) and msgs[-1].get("role") == "user",
              repr(msgs[-1:] if msgs else msgs))
        check("%s sends no rejected field" % role, not (REJECTED_KEYS & set(body)), str(sorted(body)))


def main():
    print("thinking:")
    for t in (test_sync_reads_text_after_thinking, test_sync_fails_loudly_without_an_answer,
              test_batch_reads_text_after_thinking, test_output_budgets, test_request_shapes):
        t()
    if FAILS:
        print("\nFAILED: %s" % ", ".join(FAILS))
        return 1
    print("\nALL TESTS PASSED (%d checks)" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
