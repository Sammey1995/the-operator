#!/usr/bin/env python3
"""Fake vendored gemini.py that fails the way the REAL one does: its
cmd_ask/cmd_models RAISE urllib.error.HTTPError (the real script's cmd_*
functions raise operational errors; only its CLI wrappers convert them
to printed error lines). The HTTPError body carries the provider's own
message as JSON, exactly as the real API returns it.

Behavior: cmd_models always raises the invalid-key error; cmd_ask
raises the invalid-key error too, except a prompt containing RATEME
raises a 429 quota error instead. All values here are fake.

CONTRACT — impersonates the same vendored module
(switchboard/gemini/gemini.py) as fake_gemini.py, but at the
IN-PROCESS layer: the real cmd_models/cmd_ask raise operational
errors (urllib.error.HTTPError among them) and only the run_*
wrappers convert them to printed lines. Tests that drive the
adapter in-process therefore need a fake that raises, with the
real failure's shape: an HTTPError whose body stream carries the
provider's JSON error object ({"error": {"code", "message",
"status"}}), because the real error-reporting path reads the
provider's message OUT of that body (gemini.py:report_error calls
exc.read() and parses error.message).

LIFECYCLE / STATE: stateless; every call raises, nothing returns
normally, nothing is printed. NOT simulated: non-HTTP operational
errors (URLError, timeouts, redirect refusals), a malformed or
empty error body, and any success path at all.
"""
import io
import json
import urllib.error

DEFAULT_MODEL = "fake-model-1"


def _http_error(code, reason, message):
    body = json.dumps(
        {"error": {"code": code, "message": message, "status": "FAKE"}}
    ).encode()
    # fp=io.BytesIO(body) is the load-bearing detail: HTTPError is
    # also a file-like, and the adapter's error path reads the
    # provider's message from this body stream (the real
    # gemini.py:report_error does exc.read() on exactly this). A
    # bare HTTPError without the stream would exercise a different,
    # emptier adapter path than the real failure — the fake would
    # pass while the real error text never reached the classifier.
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
    # Raises UNCONDITIONALLY (no trigger token): models is the
    # adapter's first probe of the module, so key validation
    # surfaces here before any ask — an invalid key must fail this
    # call, or the adapter would proceed as if the module were
    # usable and the failure would surface later, misattributed.
    raise _invalid_key()


def cmd_ask(model, prompt):
    if "RATEME" in prompt:
        raise _http_error(
            429, "Too Many Requests", "Quota exceeded for this API key."
        )
    raise _invalid_key()


# Structured surface (FIX-069): same raised operational errors as cmd_*.
def api_models(timeout_s=60, api_key=None):
    raise _invalid_key()


def api_ask(model, prompt, timeout_s=60, api_key=None):
    return cmd_ask(model, prompt)
