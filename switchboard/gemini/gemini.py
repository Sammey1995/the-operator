#!/usr/bin/env python3
"""Gemini API helper for the custom.gemini connector.

The API key never appears in this file or in any argument: the registered
connection's surrogate credential is swapped for the real key by Muse's
credential layer on requests to the registered host only.

Commands:
  models                List the models this key can use (GET /v1beta/models).
  ask "prompt"          One-shot generateContent; prints the reply text.
  ask --model M "prompt"  Same, with an explicit model (default gemini-3.5-flash-lite).
  ask -- "prompt"       Same, when the prompt itself starts with "-".

Run "gemini.py --help" for this text, or "gemini.py <command> --help" for
command help. Exit codes: 0 success or help, 1 API/network failure,
2 usage error.

Credentials: on Muse's runtime the registered connection's surrogate
credential is used (Muse's credential layer swaps it for the real key on
requests to the registered host only). On any other machine, where that
credential layer does not exist, the script falls back in order to:
  1. the GEMINI_API_KEY environment variable (then GOOGLE_API_KEY), or
  2. a key file the script reads itself at runtime:
     ~/.config/custom-gemini/api_key (the file's whole contents, trimmed,
     are the key — keep it readable only by you, e.g. chmod 600).
With no credential configured, "models" and "ask" fail with one clean
error line naming what is missing and where to put it.
"""
import http.client
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# Muse's credential layer is OPTIONAL: it exists only on Muse's runtime.
# When it is present it is used exactly as before; when it is absent the
# script falls back to a locally configured key (see _fallback_api_key).
try:
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import (
        DynamicCredentialError,
        add_surrogate_to_request,
        read_json_response,
    )

    _HAVE_CREDENTIAL_LAYER = True
except Exception:  # ImportError or anything else: layer not available here
    _HAVE_CREDENTIAL_LAYER = False

    class DynamicCredentialError(RuntimeError):
        """Stand-in so error handling works without the credential layer."""

    add_surrogate_to_request = None
    read_json_response = None


class NoCredentialError(DynamicCredentialError):
    """No credential is configured on this machine."""


KEY_FILE = Path.home() / ".config" / "custom-gemini" / "api_key"


def _fallback_api_key():
    """Return a locally configured API key, or None. Read by the script
    only, at runtime; the value is never printed or logged."""
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(var, "").strip()
        if value:
            return value
    try:
        value = KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None

HOST = "generativelanguage.googleapis.com"
BASE = f"https://{HOST}/v1beta"
DEFAULT_MODEL = "gemini-3.5-flash-lite"

SHORT_USAGE = """Usage: gemini.py <command> [options]

Commands:
  models                List the models this key can use.
  ask [--model M] [--] "prompt"  Send one prompt and print the reply.

Run "gemini.py --help" for full help."""

ASK_USAGE = """Usage: gemini.py ask [--model MODEL] [--] "prompt"

Send one prompt to a Gemini model and print the reply text.

Options:
  --model MODEL  Model name (default gemini-3.5-flash-lite).
  --             Stop option parsing; everything after it is the prompt,
                 even if it starts with "-".
  -h, --help     Show this help and exit.

Exit codes: 0 success, 1 API/network failure, 2 usage error."""

MODELS_USAGE = """Usage: gemini.py models

List the models this key can use (GET /v1beta/models); prints JSON.

Options:
  -h, --help     Show this help and exit.

Exit codes: 0 success, 1 API/network failure, 2 usage error."""


class RedirectRefused(Exception):
    """The provider tried to redirect the request; redirects are refused."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RedirectRefused("redirect refused, verify the endpoint")


# FIX-069 (Dec 17, 2026) bounds: an error body/message is diagnostic
# text, not a document (a 2 MB provider message rode whole into results
# and logs), and a success body past this size is not an answer this
# helper can usefully carry.
MAX_ERROR_BODY = 16384
MAX_ERROR_MESSAGE = 500
MAX_RESPONSE_BYTES = 16 * 1024 * 1024

# Samuel's call, Dec 17, 2026, 19:13 CST: a Gemini API ask that fails
# with HTTP 500 or 503 is retried ONCE after a short backoff. Those two
# codes are the provider saying "our side hiccuped" -- the one failure
# family where the identical ask a few seconds later is a sane bet.
# Everything else keeps its old meaning and is NEVER retried here:
# 400 (the ask itself is wrong), 401/403 (the key), 429 (quota -- a
# retry would spend against a limit that just said no), any other
# status, timeouts/deadline expiry (the budget is already gone), and
# truncated-but-successful answers (an answer exists; re-asking could
# silently swap it for a different one). One retry maximum, ever: this
# is a hiccup absorber, not a retry loop, so there is deliberately no
# attempt counter to raise.
RETRY_HTTP_CODES = (500, 503)
# Backoff is bounded and jittered: long enough for a transient 503 to
# clear, short enough to be invisible inside a 60 s CLI / 300 s panel
# budget, and jittered so several installs that hiccuped together do
# not all knock again in the same instant.
RETRY_BACKOFF_MIN_S = 3.0
RETRY_BACKOFF_MAX_S = 5.0
# "Cannot fit" rule: after the backoff, at least this much of the
# caller's TOTAL deadline must remain, or the original error is
# reported unretried. A retry handed a second or two is not a real
# second chance -- it would almost certainly die on the deadline and
# replace a clear "HTTP 503" with a misleading timeout. 10 s is a
# meaningful floor for one generateContent call without eating the
# retry on ordinary budgets (60 s CLI, 300 s panel).
RETRY_MIN_BUDGET_S = 10.0


def _retry_backoff_s():
    """The one backoff draw, as a function so tests can pin it.

    Tests must never actually sleep seconds (a suite that pays real
    backoff per case trains people to skip it), so both the draw and
    the sleep below are module-level seams a fake can replace."""
    return random.uniform(RETRY_BACKOFF_MIN_S, RETRY_BACKOFF_MAX_S)


def _retry_sleep(seconds):
    time.sleep(seconds)


def valid_model_name(model):
    """The one model-name gate, used by CLI and in-process callers alike.

    The model is interpolated into a key-bearing request path, so it
    must not be able to leave /models/<model>:generateContent: no
    separators, query/fragment, colon (a ":countTokens" suffix would
    change the method), percent-escapes, whitespace, or leading dash.
    FIX-069: this lived only in run_ask, so the panel adapter calling
    cmd_ask directly bypassed it entirely."""
    return (isinstance(model, str) and bool(model) and not model.startswith("-")
            and not any(c in model for c in "/\\?#:%")
            and not any(c.isspace() or ord(c) < 32 for c in model))


def _read_bounded(response, deadline):
    """Read a success body under a TOTAL deadline and a size cap.

    A socket timeout alone is inactivity: a trickling response resets
    it per recv and outlives any caller timeout (FIX-069). Checking one
    monotonic deadline between chunks makes timeout_s mean what callers
    think it means."""
    chunks, total = [], 0
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("Gemini API call exceeded its total timeout")
        chunk = response.read(65536)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise DynamicCredentialError("provider response exceeded the size bound")
        chunks.append(chunk)


def _call(method, path, body=None, timeout_s=60, api_key=None):
    """One API call; returns (parsed JSON, credential source name).

    Precedence (FIX-069): an EXPLICIT api_key parameter wins first —
    that is credentials.conf's GeminiAPIKey, which the old env-smuggling
    adapter could never actually deliver because this function checked
    the credential layer before the environment. Passing it as a
    parameter also deletes a leak class: the key never enters
    os.environ, so concurrent calls and subprocesses spawned mid-ask
    cannot see or inherit it. Next the Muse surrogate when its layer
    exists; if the surrogate itself fails (import present is not
    registration present) and a local key is configured, fall through
    to that key instead of dying on an unclassifiable error. HTTP and
    network failures do NOT fall through: the request reached (or may
    have reached) the provider, and replaying it under another key
    would double-send."""
    timeout_s = float(timeout_s) if timeout_s else 60.0
    deadline = time.monotonic() + timeout_s
    data = json.dumps(body).encode() if body is not None else None

    def _request():
        request = urllib.request.Request(BASE + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        return request

    def _remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Gemini API call exceeded its total timeout")
        return left

    def _with_key(key, source):
        request = _request()
        request.add_header("x-goog-api-key", key)
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=_remaining()) as response:
            raw = _read_bounded(response, deadline)
        try:
            return json.loads(raw.decode("utf-8")), source
        except (ValueError, UnicodeDecodeError) as exc:
            raise DynamicCredentialError("provider response was not valid JSON") from exc

    if api_key:
        return _with_key(api_key, "configured GeminiAPIKey")
    if _HAVE_CREDENTIAL_LAYER:
        try:
            request = _request()
            add_surrogate_to_request(request, "custom.gemini", allowed_hosts=[HOST])
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=_remaining()) as response:
                result = read_json_response(response)
            if time.monotonic() >= deadline:
                raise TimeoutError("Gemini API call exceeded its total timeout")
            return result, "Muse credential layer"
        except DynamicCredentialError:
            local = _fallback_api_key()
            if not local:
                raise
            return _with_key(local, "local key (credential layer failed)")
    key = _fallback_api_key()
    if not key:
        raise NoCredentialError(
            "no Gemini API key configured on this device: set the "
            "GEMINI_API_KEY environment variable (or GOOGLE_API_KEY), or "
            f"put a key in {KEY_FILE}"
        )
    return _with_key(key, "local key")


def call(method, path, body=None, timeout_s=60, api_key=None):
    return _call(method, path, body, timeout_s=timeout_s, api_key=api_key)[0]

def _http_error_text(exc):
    """One bounded line for an HTTPError: "HTTP 503 X: provider message".

    Shared by the CLI printer and the retry result, so a failed retry
    names both statuses in exactly the words a single failure would
    have used -- two formatters would drift. Reading the body consumes
    it, which is fine: every caller is done with the exception after
    describing it. Bounds are FIX-069's: diagnostic, not a document."""
    detail = ""
    try:
        body = exc.read(MAX_ERROR_BODY).decode("utf-8", "replace")
    except Exception:
        body = ""
    try:
        message = json.loads(body).get("error", {}).get("message", "")
        detail = message[:MAX_ERROR_MESSAGE] if isinstance(message, str) else ""
    except Exception:
        detail = ""
    if not detail and body:
        detail = body[:200]
    suffix = f": {detail}" if detail else ""
    return f"HTTP {exc.code} {exc.reason}{suffix}"


def report_error(exc):
    """Print a clean one-line error for an operational failure; return 1."""
    if isinstance(exc, urllib.error.HTTPError):
        print(f"error: {_http_error_text(exc)}", file=sys.stderr)
    else:
        print(f"error: {exc}", file=sys.stderr)
    return 1


# Errors that mean "the operation failed" (exit 1), never a traceback.
OPERATIONAL_ERRORS = (
    urllib.error.URLError,  # includes HTTPError, handled first above
    http.client.HTTPException,
    DynamicCredentialError,
    RedirectRefused,
    OSError,  # includes timeouts and other socket failures
)


def api_models(timeout_s=60, api_key=None):
    """Structured models call (FIX-069): RETURNS values, prints nothing.

    The panel adapter used to capture this CLI's prints with
    process-wide redirect_stdout inside a threaded stdio MCP server,
    which swallowed concurrent JSON-RPC replies into Gemini answers.
    Return values are the fix; cmd_models below is now only the CLI
    printing shell over this."""
    result, source = _call("GET", "/models", timeout_s=timeout_s, api_key=api_key)
    entries = result.get("models") if isinstance(result, dict) else None
    if not isinstance(entries, list):
        # models: "abc" used to count 3 invented models.
        return {"ok": False, "kind": "shape", "source": source,
                "error": "unexpected response shape from the provider"}
    names = [m["name"] for m in entries
             if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"]]
    return {"ok": True, "models": names, "source": source}


def _ask_call(model, body, deadline, api_key):
    """One generateContent POST, plus Samuel's single 500/503 retry.

    Returns (result, source, retry_info|None, failure|None). The retry
    lives HERE, in the vendored layer, on purpose: the panel adapter
    loads this file (the custom.gemini connector copy of it, per
    DEFAULT_CONFIG) and the CLI shells call it too, so one
    implementation covers the real panel path and the command line
    without either re-deciding the policy. Asks only -- api_models is
    a status probe, and a probe that quietly takes twice as long and
    reports "ready" off a second knock hides exactly the flakiness a
    status check exists to show.

    The caller's TOTAL deadline governs both attempts and the backoff
    between them (FIX-069 made timeout_s mean the whole call; a retry
    that minted a fresh budget would un-mean it). The same api_key
    argument goes to both attempts, so credential resolution takes the
    same path it took the first time: HTTP/network errors still do not
    replay for key fallback inside _call, and this same-ask 500/503
    retry is the one sanctioned exception to "never send it twice".

    Honesty rules: a retry is never silent. Success after a retry
    carries retry_info; a retry that also fails returns a structured
    failure naming BOTH statuses instead of raising the second error
    alone (the caller must be able to tell "503 then 500" from a plain
    500, and that two calls were spent). A first failure that is not
    retried -- wrong code, timeout, network, or a deadline the retry
    cannot fit -- raises exactly as before, so existing classification
    upstream sees no new shapes for old failures."""
    path = f"/models/{model}:generateContent"
    try:
        result, source = _call("POST", path, body,
                               timeout_s=max(deadline - time.monotonic(), 0.001),
                               api_key=api_key)
        return result, source, None, None
    except urllib.error.HTTPError as first:
        # HTTPError only, and only 500/503: TimeoutError, URLError,
        # credential and shape failures never reach the retry at all.
        if first.code not in RETRY_HTTP_CODES:
            raise
        backoff = _retry_backoff_s()
        if deadline - time.monotonic() - backoff < RETRY_MIN_BUDGET_S:
            raise  # cannot fit: the original error is the honest report
        first_text = _http_error_text(first)
        _retry_sleep(backoff)
        remaining = deadline - time.monotonic()
        if remaining < RETRY_MIN_BUDGET_S:
            # The sleep overshot (a loaded machine can): no second
            # call was made, so the first error still stands alone.
            # Its body is consumed, so re-raise a same-code error
            # carrying the text already read rather than an empty one.
            raise urllib.error.HTTPError(
                first.url, first.code, first_text, first.headers, None) from first
        retry = {"attempted": True, "attempts": 2,
                 "first_http_code": first.code, "backoff_s": round(backoff, 2)}
        try:
            result, source = _call("POST", path, body, timeout_s=remaining,
                                   api_key=api_key)
        except urllib.error.HTTPError as second:
            retry["second_http_code"] = second.code
            return None, None, retry, {
                "ok": False, "kind": "http", "http_code": second.code,
                "retry": retry,
                "error": (f"{_http_error_text(second)} "
                          f"(retried once after {first_text}; both attempts failed)")}
        except Exception as second:
            # Timeout/network/credential on the retry: still both
            # outcomes, never a bare second error pretending to be
            # the whole story. Kind stays generic so the adapter's
            # structured classification treats it as a plain error.
            return None, None, retry, {
                "ok": False, "kind": "retry_failed", "retry": retry,
                "error": (f"{str(second)[:MAX_ERROR_MESSAGE]} "
                          f"(retried once after {first_text}; both attempts failed)")}
        return result, source, retry, None


def api_ask(model, prompt, timeout_s=60, api_key=None):
    """Structured ask (FIX-069): returns text PLUS finishReason, or a
    typed failure — never prints. finishReason is carried even when
    text exists: a MAX_TOKENS/SAFETY/RECITATION partial used to return
    as a complete ok answer a judge could rule on unknowingly."""
    if not valid_model_name(model):
        return {"ok": False, "kind": "invalid_model",
                "error": f"invalid model name: {model!r}"}
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    # One TOTAL deadline for attempt, backoff, and the single 500/503
    # retry (see _ask_call). The falsy-timeout reading matches _call's
    # own (60 s), so a caller passing None/0 gets the same budget it
    # always got, now shared across both attempts instead of per call.
    deadline = time.monotonic() + (float(timeout_s) if timeout_s else 60.0)
    result, source, retry, failure = _ask_call(model, body, deadline, api_key)
    if failure is not None:
        return failure

    def _out(out):
        # Every outcome after a retried call says so, success and
        # shape/empty failure alike: two calls were spent either way,
        # and a result that hides the first 503 makes the provider
        # look steadier than it was.
        if retry:
            out["retry"] = retry
        return out
    if not isinstance(result, dict):
        return _out({"ok": False, "kind": "shape", "source": source,
                "error": "unexpected response shape from the provider"})
    candidates = result.get("candidates")
    if candidates is not None and not isinstance(candidates, list):
        return _out({"ok": False, "kind": "shape", "source": source,
                "error": "unexpected response shape from the provider (candidates)"})
    if not candidates:
        feedback = result.get("promptFeedback")
        block = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if block:
            return _out({"ok": False, "kind": "blocked", "source": source, "finish_reason": str(block),
                    "error": f"the provider blocked the prompt ({block})"})
        return _out({"ok": False, "kind": "empty", "source": source,
                "error": "the provider returned no candidates"})
    candidate = candidates[0] if isinstance(candidates[0], dict) else {}
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    # Type-checked parts (a non-string text used to TypeError), and
    # thought-flagged parts excluded: thoughts are not requested, but
    # if a model sends them they are not the answer.
    text = "".join(p["text"] for p in (parts or []) if isinstance(p, dict)
                   and isinstance(p.get("text"), str) and p.get("thought") is not True)
    finish = candidate.get("finishReason")
    finish = finish if isinstance(finish, str) else None
    if not text:
        return _out({"ok": False, "kind": "empty", "source": source, "finish_reason": finish,
                "error": (f"no text generated (finishReason: {finish})" if finish
                          else "the provider returned no text")})
    return _out({"ok": True, "text": text, "source": source, "finish_reason": finish,
            # Anything but a clean STOP means the text may be partial;
            # the flag, not silence, is what a consensus/judge needs.
            "truncated": finish not in (None, "STOP")})


def cmd_models(timeout_s=60, api_key=None):
    result = api_models(timeout_s=timeout_s, api_key=api_key)
    if not result["ok"]:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    print(json.dumps({"count": len(result["models"]), "models": result["models"]}, indent=1))
    return 0


def cmd_ask(model, prompt, timeout_s=60, api_key=None):
    result = api_ask(model, prompt, timeout_s=timeout_s, api_key=api_key)
    if not result["ok"]:
        print(f"error: {result['error']}", file=sys.stderr)
        return 1
    if result.get("retry"):
        # Never a silent double call, on the CLI either. The note goes
        # to stderr so stdout stays exactly the answer a script reads.
        print(f"note: HTTP {result['retry']['first_http_code']} on the first "
              f"attempt; retried once after {result['retry']['backoff_s']}s "
              "and succeeded", file=sys.stderr)
    print(result["text"])
    return 0

def run_models(args):
    if args[:1] in (["-h"], ["--help"]):
        print(MODELS_USAGE)
        return 0
    if args:
        print(f"models takes no arguments (got: {' '.join(args)})", file=sys.stderr)
        return 2
    try:
        return cmd_models()
    except OPERATIONAL_ERRORS as exc:
        return report_error(exc)


def run_ask(args):
    if args[:1] in (["-h"], ["--help"]):
        print(ASK_USAGE)
        return 0
    model = DEFAULT_MODEL
    if args[:1] == ["--model"]:
        if len(args) < 2:
            print("ask --model needs a value", file=sys.stderr)
            return 2
        model = args[1]
        args = args[2:]
        if not valid_model_name(model):
            print(f"invalid model name: {model!r}", file=sys.stderr)
            return 2
        if args[:1] in (["-h"], ["--help"]):
            print(ASK_USAGE)
            return 0
    if args[:1] == ["--"]:
        args = args[1:]
    elif args and args[0].startswith("--"):
        print(f"unknown option for ask: {args[0]}", file=sys.stderr)
        return 2
    if not args:
        print("ask needs a prompt", file=sys.stderr)
        return 2
    try:
        return cmd_ask(model, " ".join(args))
    except OPERATIONAL_ERRORS as exc:
        return report_error(exc)


def main(argv):
    if len(argv) < 2:
        print(SHORT_USAGE, file=sys.stderr)
        return 2
    if argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if argv[1] == "models":
        return run_models(argv[2:])
    if argv[1] == "ask":
        return run_ask(argv[2:])
    print(f"unknown command: {argv[1]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
