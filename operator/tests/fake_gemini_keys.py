#!/usr/bin/env python3
"""Fake vendored gemini.py that resolves an API key exactly like the real
one — env GEMINI_API_KEY, then env GOOGLE_API_KEY, then a key file — so
tests can observe WHICH source won. The key-file path comes from the
FAKE_GEMINI_KEY_FILE env var (test-only stand-in for
~/.config/custom-gemini/api_key) to keep the suite hermetic. All key
values in tests are fake; the resolved value is echoed in the answer so
the test can assert precedence.

CONTRACT — the impersonated target is the real resolver
switchboard/gemini/gemini.py:_fallback_api_key() -> str | None,
with the same source order (GEMINI_API_KEY, then GOOGLE_API_KEY,
then the key file) and the same return contract: the stripped key,
or None when no source yields one. The only deliberate divergence
is the key-file PATH (the FAKE_GEMINI_KEY_FILE env var instead of
~/.config/custom-gemini/api_key), stated above — it is what keeps
the suite hermetic, and it must stay the ONLY divergence: if the
real precedence or stripping changes, this fake changes with it or
the precedence tests prove a resolver that no longer exists.

LIFECYCLE / STATE: stateless; the environment and file are re-read
on every call, like the real resolver. Never raises (see
_resolve_key). NOT simulated: the credential-layer/surrogate key
source the real script prefers when present (gemini.py:call checks
it before _fallback_api_key), malformed key files beyond
unreadable/empty, and any validation of the key against the API.
"""
import os
import sys

DEFAULT_MODEL = "fake-model-1"


def _resolve_key():
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        # Env values are stripped, mirroring the real resolver: an
        # env var set to whitespace alone counts as unset and falls
        # through to the next source, rather than "winning" with an
        # empty key.
        value = os.environ.get(var, "").strip()
        if value:
            return value
    path = os.environ.get("FAKE_GEMINI_KEY_FILE", "")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            # A key-file read failure returns None, NEVER raises:
            # "file unreadable" must be indistinguishable from "no
            # key configured anywhere", because None is the only
            # failure state the real resolver
            # (gemini.py:_fallback_api_key) reports — it catches the
            # same OSError. Raising here would invent a third state
            # the adapter has no branch for.
            return None
        # Stripped (key files end in a newline) and `or None` (an
        # empty/whitespace-only file is "no key", not a key): the
        # echoed KEY= in cmd_ask is what the precedence assertions
        # compare, so an unstripped value would fail them for a
        # formatting reason, not a precedence one.
        return value or None
    return None


def cmd_models():
    if _resolve_key() is None:
        print("error: no gemini api key configured on this device", file=sys.stderr)
        return 1
    print('{"count": 1, "models": ["models/fake-model-1"]}')
    return 0


def cmd_ask(model, prompt):
    key = _resolve_key()
    if key is None:
        print("error: no gemini api key configured on this device", file=sys.stderr)
        return 1
    print(f"FAKE GEMINI ANSWER (model={model}) KEY={key}: {prompt}")
    return 0


# Structured surface (FIX-069): an explicit api_key PARAMETER wins first,
# exactly like the real vendored _call; env/file only when none is passed.
def api_models(timeout_s=60, api_key=None):
    if not (api_key or _resolve_key()):
        return {"ok": False, "error": "no gemini api key configured on this device"}
    return {"ok": True, "models": ["models/fake-model-1"], "source": "fake"}


def api_ask(model, prompt, timeout_s=60, api_key=None):
    key = api_key or _resolve_key()
    if key is None:
        return {"ok": False, "error": "no gemini api key configured on this device"}
    return {"ok": True, "text": f"FAKE GEMINI ANSWER (model={model}) KEY={key}: {prompt}",
            "finish_reason": "STOP", "truncated": False}
