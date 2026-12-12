#!/usr/bin/env python3
"""Fake vendored gemini.py for offline tests (same surface the adapter uses)."""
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
    print(f"FAKE GEMINI ANSWER (model={model}): {prompt}")
    return 0
