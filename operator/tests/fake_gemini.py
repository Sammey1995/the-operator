#!/usr/bin/env python3
"""Fake vendored gemini.py for offline tests (same surface the adapter uses).

CONTRACT — impersonates the vendored Gemini CLI module,
switchboard/gemini/gemini.py, at the surface the adapter
(operator/switchboard/gemini_engine.py) consumes: DEFAULT_MODEL plus
api_models()/api_ask() returning structured dicts (FIX-069 — the
adapter consumes return values, never captured prints), plus the
cmd_* printing shells the CLI surface keeps.

Defining choice: failures here are PRINTED "error: ..." lines on
stderr with return 1 — the behavior of the real script's CLI
wrappers (switchboard/gemini/gemini.py:run_models/run_ask via
report_error), which is the path the adapter's subprocess invocation
actually sees. That is the exact opposite of fake_gemini_raises.py,
whose cmd_* raise like the real cmd_* functions do in-process; the
pair exists so both adapter paths are testable, and merging them
would delete one path's coverage.

LIFECYCLE / STATE: stateless — no key resolution, no I/O beyond
printing; every call is decided by the prompt's trigger tokens alone
(see cmd_ask). Never raises: every failure is a printed line + 1.

NOT simulated: key resolution (fake_gemini_keys.py's job), the real
reply JSON shapes beyond cmd_models' parsed {"count", "models"}
keys, network/API latency, and any prompt without a trigger token
getting anything but the echo.
"""
import sys

DEFAULT_MODEL = "fake-model-1"


def api_models(timeout_s=60, api_key=None):
    return {"ok": True, "models": ["models/fake-model-1"], "source": "fake"}


def cmd_models():
    print('{"count": 1, "models": ["models/fake-model-1"]}')
    return 0


def api_ask(model, prompt, timeout_s=60, api_key=None):
    # Trigger tokens, one per classification branch the adapter must
    # exercise: BLOCKME = provider block (refused), RATEME = quota
    # (unavailable), NOKEY = missing key (unavailable, auth failure),
    # BADKEY = rejected key (error text the panel's auth-failure test
    # must recognize). Anything else is the happy path below.
    if "BLOCKME" in prompt:
        return {"ok": False, "kind": "blocked", "finish_reason": "SAFETY",
                "error": "the provider blocked the prompt (SAFETY)"}
    if "RATEME" in prompt:
        return {"ok": False, "http_code": 429,
                "error": "HTTP 429 Too Many Requests: quota exceeded"}
    if "NOKEY" in prompt:
        return {"ok": False, "error": "no gemini api key configured for this account"}
    if "BADKEY" in prompt:
        return {"ok": False, "http_code": 403,
                "error": "HTTP 403 PERMISSION_DENIED: API key not valid"}
    # Judge tokens (Option A advisory seat judge, Dec 11, 2026): the
    # judge prompt is recognizable by its fixed ruling header, which
    # the prompt's instructions quote — so any prompt carrying it gets
    # a canned ruling instead of the echo below. That matters beyond
    # convenience: the echo would hand the parser the whole record
    # (cross-talk VERDICT lines included), which is the one input the
    # fail-closed parser must never be able to mistake for a ruling.
    # JUDGEGARBAGE = a reply with no ruling block at all (the parser
    # must return None); JUDGESELF = a ruling whose SUPPORT names only
    # the judge's own seat (favored_own_answer must come out True).
    if "JUDGE RULING" in prompt:
        if "JUDGEGARBAGE" in prompt:
            return {"ok": True, "text": "The panel makes several interesting points and I have thoughts about all of them, but no structured ruling follows.", "finish_reason": "STOP", "truncated": False}
        if "JUDGESELF" in prompt:
            return {"ok": True, "text": "JUDGE RULING" + "\n" + "CONCLUSION: The conclusion the panel reached is the right one." + "\n" + "SUPPORT: gemini" + "\n" + "COUNTERARGUMENT: The strongest counter is that only one seat's final answer was weighed." + "\n" + "VERDICT: AGREE", "finish_reason": "STOP", "truncated": False}
        return {"ok": True, "text": "JUDGE RULING" + "\n" + "CONCLUSION: The panel's answers converge on the recorded conclusion." + "\n" + "SUPPORT: chatgpt, perplexity" + "\n" + "COUNTERARGUMENT: The strongest counter is that the record behind the conclusion is thin." + "\n" + "VERDICT: AGREE", "finish_reason": "STOP", "truncated": False}
    # Happy path: the answer EMBEDS the prompt (and the model)
    # because adapter tests assert on answer content and on the
    # classifier's reading of it, not merely on success — a constant
    # "ok" answer would pass a success check while proving nothing
    # about which prompt was answered or which model was used.
    return {"ok": True, "text": f"FAKE GEMINI ANSWER (model={model}): {prompt}",
            "finish_reason": "STOP", "truncated": False}


def cmd_ask(model, prompt):
    result = api_ask(model, prompt)
    if not result["ok"]:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    print(result["text"])
    return 0
