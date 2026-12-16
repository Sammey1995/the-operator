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
import sys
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


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if _HAVE_CREDENTIAL_LAYER:
        add_surrogate_to_request(request, "custom.gemini", allowed_hosts=[HOST])
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
            return read_json_response(response)
    key = _fallback_api_key()
    if not key:
        raise NoCredentialError(
            "no Gemini API key configured on this device: set the "
            "GEMINI_API_KEY environment variable (or GOOGLE_API_KEY), or "
            f"put a key in {KEY_FILE}"
        )
    request.add_header("x-goog-api-key", key)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as response:
        raw = response.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise DynamicCredentialError("provider response was not valid JSON") from exc


def report_error(exc):
    """Print a clean one-line error for an operational failure; return 1."""
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        try:
            detail = json.loads(body).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        if not detail and body:
            detail = body[:200]
        suffix = f": {detail}" if detail else ""
        print(f"error: HTTP {exc.code} {exc.reason}{suffix}", file=sys.stderr)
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


def cmd_models():
    result = call("GET", "/models")
    if not isinstance(result, dict):
        print("error: unexpected response shape from the provider", file=sys.stderr)
        return 1
    entries = result.get("models", [])
    names = [m.get("name", "?") if isinstance(m, dict) else "?" for m in entries]
    print(json.dumps({"count": len(names), "models": names}, indent=1))
    return 0


def cmd_ask(model, prompt):
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    result = call("POST", f"/models/{model}:generateContent", body)
    if not isinstance(result, dict):
        print("error: unexpected response shape from the provider", file=sys.stderr)
        return 1
    candidates = result.get("candidates") or []
    if not candidates:
        feedback = result.get("promptFeedback")
        block = feedback.get("blockReason") if isinstance(feedback, dict) else None
        if block:
            print(f"error: the provider blocked the prompt ({block})", file=sys.stderr)
        else:
            print("error: the provider returned no candidates", file=sys.stderr)
        return 1
    candidate = candidates[0] if isinstance(candidates[0], dict) else {}
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    text = "".join(
        p.get("text", "") for p in (parts or []) if isinstance(p, dict)
    )
    if not text:
        finish = candidate.get("finishReason")
        if finish:
            print(f"error: no text generated (finishReason: {finish})", file=sys.stderr)
        else:
            print("error: the provider returned no text", file=sys.stderr)
        return 1
    print(text)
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
        if (
            not model
            or model.startswith("-")
            or any(c in model for c in "/?#")
            or any(c.isspace() for c in model)
        ):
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
