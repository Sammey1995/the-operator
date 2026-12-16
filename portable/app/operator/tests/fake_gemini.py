#!/usr/bin/env python3
"""Fake vendored gemini.py for offline tests (same surface the adapter uses).

CONTRACT — impersonates the vendored Gemini CLI module,
switchboard/gemini/gemini.py, at the surface the adapter
(operator/switchboard/gemini_engine.py) consumes: DEFAULT_MODEL plus
cmd_models() -> int and cmd_ask(model, prompt) -> int, where the int
is the process-style exit code and all output goes to stdout/stderr
as printed lines.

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


def cmd_models():
    print('{"count": 1, "models": ["models/fake-model-1"]}')
    return 0


def cmd_ask(model, prompt):
    # Trigger tokens, one per classification branch the adapter must
    # exercise: BLOCKME = provider block (refused), RATEME = quota
    # (unavailable), NOKEY = missing key (unavailable, auth failure),
    # BADKEY = rejected key (error text the panel's auth-failure test
    # must recognize). Anything else is the happy path below.
    if "BLOCKME" in prompt:
        print("error: the provider blocked the prompt (SAFETY)", file=sys.stderr)
        return 1
    if "RATEME" in prompt:
        print("error: HTTP 429 Too Many Requests: quota exceeded", file=sys.stderr)
        return 1
    if "NOKEY" in prompt:
        print("error: no gemini api key configured for this account", file=sys.stderr)
        return 1
    if "BADKEY" in prompt:
        print("error: HTTP 403 PERMISSION_DENIED: API key not valid", file=sys.stderr)
        return 1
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
            print("The panel makes several interesting points and I have thoughts about all of them, but no structured ruling follows.")
            return 0
        if "JUDGESELF" in prompt:
            print("JUDGE RULING")
            print("CONCLUSION: The conclusion the panel reached is the right one.")
            print("SUPPORT: gemini")
            print("COUNTERARGUMENT: The strongest counter is that only one seat's final answer was weighed.")
            print("VERDICT: AGREE")
            return 0
        print("JUDGE RULING")
        print("CONCLUSION: The panel's answers converge on the recorded conclusion.")
        print("SUPPORT: chatgpt, perplexity")
        print("COUNTERARGUMENT: The strongest counter is that the record behind the conclusion is thin.")
        print("VERDICT: AGREE")
        return 0
    # Happy path: the answer EMBEDS the prompt (and the model)
    # because adapter tests assert on answer content and on the
    # classifier's reading of it, not merely on success — a constant
    # "ok" answer would pass a success check while proving nothing
    # about which prompt was answered or which model was used.
    print(f"FAKE GEMINI ANSWER (model={model}): {prompt}")
    return 0
