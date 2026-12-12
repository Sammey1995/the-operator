#!/usr/bin/env python3
"""Fake vendored gemini.py that resolves an API key exactly like the real
one — env GEMINI_API_KEY, then env GOOGLE_API_KEY, then a key file — so
tests can observe WHICH source won. The key-file path comes from the
FAKE_GEMINI_KEY_FILE env var (test-only stand-in for
~/.config/custom-gemini/api_key) to keep the suite hermetic. All key
values in tests are fake; the resolved value is echoed in the answer so
the test can assert precedence.
"""
import os
import sys

DEFAULT_MODEL = "fake-model-1"


def _resolve_key():
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    path = os.environ.get("FAKE_GEMINI_KEY_FILE", "")
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            return None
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
