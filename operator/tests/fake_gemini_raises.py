#!/usr/bin/env python3
"""Fake vendored gemini.py that fails the way the REAL one does: its
cmd_ask/cmd_models RAISE urllib.error.HTTPError (the real script's cmd_*
functions raise operational errors; only its CLI wrappers convert them
to printed error lines). The HTTPError body carries the provider's own
message as JSON, exactly as the real API returns it.

Behavior: cmd_models always raises the invalid-key error; cmd_ask
raises the invalid-key error too, except a prompt containing RATEME
raises a 429 quota error instead. All values here are fake.
"""
import io
import json
import urllib.error

DEFAULT_MODEL = "fake-model-1"


def _http_error(code, reason, message):
    body = json.dumps(
        {"error": {"code": code, "message": message, "status": "FAKE"}}
    ).encode()
    return urllib.error.HTTPError(
        "https://generativelanguage.googleapis.com/v1beta/models",
        code,
        reason,
        {},
        io.BytesIO(body),
    )


def _invalid_key():
    return _http_error(
        400, "Bad Request", "API key not valid. Please pass a valid API key."
    )


def cmd_models():
    raise _invalid_key()


def cmd_ask(model, prompt):
    if "RATEME" in prompt:
        raise _http_error(
            429, "Too Many Requests", "Quota exceeded for this API key."
        )
    raise _invalid_key()
