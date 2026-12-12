"""Gemini engine adapter: in-process import of the vendored gemini.py.

The vendored script (switchboard/gemini/gemini.py, the custom.gemini connector's
CLI) already implements credential resolution (Muse surrogate on Muse's VM,
GEMINI_API_KEY / GOOGLE_API_KEY env, ~/.config/custom-gemini/api_key file)
and clean exit-code semantics. This adapter calls its cmd_ask()/cmd_models()
directly and captures what they print.

One addition (Dec 1, 2026): credentials.conf's GeminiAPIKey. When the
Panel sets `api_key_override` to a non-empty value, that key takes
precedence over the vendored script's own sources. The vendored script
checks the GEMINI_API_KEY environment variable FIRST, so the adapter
places the override there for the duration of each call and restores
the environment afterwards — precedence becomes: config GeminiAPIKey,
then env, then the key file, exactly the existing order below the new
first source. The vendored file itself is untouched (hash-pinned), and
the key value is never logged.
"""

import contextlib
import importlib.util
import io
import json
import os
import sys
import threading
import time
import urllib.error

from .common import looks_like_refusal, response

ENGINE = "gemini"

# Markers that mean the API *credential* was the problem (missing key, key
# rejected) — as opposed to quota/rate limits or a refused prompt. The
# panel uses exactly this test to decide whether ask_gemini may fall back
# to the browser route (Sammey1995's GeminiUseAPI rule, Dec 1, 2026): fallback
# happens on authentication failure ONLY, never on quota.
_AUTH_MARKERS = (
    "no gemini api key",
    "api_key_invalid",
    "api key not valid",
    "invalid api key",
    "api key expired",
    "unauthenticated",
    "invalid authentication",
    "401",
    "403",
)


def is_auth_failure(result):
    """True when an ask result (or a status entry) shows the Gemini API
    failed to AUTHENTICATE. Accepts both shapes: ask responses carry the
    text in 'error', status entries in 'detail'."""
    if not result:
        return False
    if result.get("status") == "ok" or result.get("state") == "ready":
        return False
    text = (result.get("error") or result.get("detail") or "").lower()
    if not text:
        return False
    if "quota" in text or "429" in text or "rate limit" in text or "rate_limit" in text:
        return False
    return any(marker in text for marker in _AUTH_MARKERS)


def _describe_api_exception(exc):
    """One-line detail for an exception escaping the vendored script.

    The vendored cmd_ask/cmd_models RAISE operational errors — only the
    script's CLI wrappers (run_ask/run_models) convert them into printed
    'error: ...' lines — so this adapter, which calls cmd_* directly,
    must do that conversion itself. For an HTTPError, mirror the CLI's
    report_error: the provider's own message is read out of the response
    body, because that is where 'API key not valid' lives. str(HTTPError)
    alone is just 'HTTP Error 400: Bad Request', which hides the
    authentication failure from is_auth_failure() and silently defeats
    the browser fallback — the body read is what makes a rejected key
    fall back exactly like a missing one."""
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
        text = f"HTTP {exc.code} {exc.reason}"
        return f"{text}: {detail}" if detail else text
    return str(exc)


# Serializes calls that run under a GeminiAPIKey override: the override
# travels through the process environment, which is process-wide.
_KEY_OVERRIDE_LOCK = threading.Lock()


class GeminiEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.script = cfg.get("script")
        self.default_model = cfg.get("model")
        self._module = None
        # credentials.conf's GeminiAPIKey (set by the Panel; '' = use the
        # vendored script's own env/file sources, unchanged).
        self.api_key_override = ""

    @contextlib.contextmanager
    def _key_override(self):
        """Run the wrapped call with GEMINI_API_KEY set to the config's
        GeminiAPIKey when one is configured; a no-op otherwise. The
        previous environment is restored exactly, set or unset."""
        key = (self.api_key_override or "").strip()
        if not key:
            yield
            return
        with _KEY_OVERRIDE_LOCK:
            old = os.environ.get("GEMINI_API_KEY")
            os.environ["GEMINI_API_KEY"] = key
            try:
                yield
            finally:
                if old is None:
                    os.environ.pop("GEMINI_API_KEY", None)
                else:
                    os.environ["GEMINI_API_KEY"] = old

    def _load(self):
        if self._module is not None:
            return self._module
        path = os.path.expandvars(os.path.expanduser(self.script or ""))
        if not path or not os.path.isfile(path):
            return None
        # Loaded by path under a private module name: the vendored
        # script is not an installed package, and a plain "gemini"
        # name could collide with (or be shadowed by) an unrelated
        # module already in sys.modules.
        spec = importlib.util.spec_from_file_location("panel_vendored_gemini", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._module = module
        return module

    def status(self):
        started = time.time()
        module = self._load()
        if module is None:
            return {
                "engine": ENGINE,
                "state": "unavailable",
                "detail": f"gemini script not found: {self.script}",
                "elapsed_s": round(time.time() - started, 2),
            }
        out, err = io.StringIO(), io.StringIO()
        try:
            with self._key_override(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = module.cmd_models()
        except Exception as exc:  # cmd_models raises operational errors; describe like the CLI does
            code, err = 1, io.StringIO(_describe_api_exception(exc))
        if code == 0:
            return {
                "engine": ENGINE,
                "state": "ready",
                "detail": "API reachable, credential accepted",
                "elapsed_s": round(time.time() - started, 2),
            }
        # The vendored CLI prints any progress chatter before the
        # failure; the LAST line is the operative error (the same
        # convention ask() uses), and it is the line is_auth_failure()
        # must see for the fallback decision to be correct.
        detail = (err.getvalue() or "models call failed").strip().splitlines()
        detail = detail[-1] if detail else "models call failed"
        # Only a missing key or a quota hit is 'unavailable' (nothing is
        # broken — there is simply nothing usable to call with right
        # now); every other failure is an 'error', so status readers do
        # not mistake a broken install for a routine absence of service.
        state = "unavailable" if "no gemini api key" in detail.lower() or "429" in detail else "error"
        return {
            "engine": ENGINE,
            "state": state,
            "detail": detail,
            "elapsed_s": round(time.time() - started, 2),
        }

    def ask(self, prompt, model=None, timeout_s=300):
        started = time.time()
        module = self._load()
        if module is None:
            return response(ENGINE, "unavailable", error=f"gemini script not found: {self.script}", started=started)
        use_model = model or self.default_model or getattr(module, "DEFAULT_MODEL", "gemini-3.5-flash-lite")
        out, err = io.StringIO(), io.StringIO()
        raised = None
        try:
            with self._key_override(), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = module.cmd_ask(use_model, prompt)
        except Exception as exc:
            # cmd_ask raises operational errors (see _describe_api_exception);
            # describe the failure and let the classification below see it,
            # so a rejected key is classified — and falls back — exactly
            # like a printed error line.
            code, raised = 1, _describe_api_exception(exc)
        answer = out.getvalue().strip()
        if code == 0 and answer:
            status = "refused" if looks_like_refusal(answer) else "ok"
            return response(ENGINE, status, answer=answer, started=started)
        if raised is not None:
            detail = raised
        else:
            detail = (err.getvalue() or "").strip().splitlines()
            detail = detail[-1] if detail else f"gemini exited {code} with no answer"
        low = detail.lower()
        # Classification order matters: a provider block is checked first
        # because its text can also mention limits, and calling a blocked
        # prompt 'unavailable' would invite pointless retries of a prompt
        # that will never be answered.
        if "blocked the prompt" in low or "blockreason" in low:
            return response(ENGINE, "refused", error=detail, started=started)
        if "429" in detail or "quota" in low or "rate" in low:
            return response(ENGINE, "unavailable", error=f"Gemini quota/rate limit: {detail}", started=started)
        if "no gemini api key" in low:
            return response(ENGINE, "unavailable", error=detail, started=started)
        return response(ENGINE, "error", error=detail, started=started)


def _unused():  # keep linters quiet about sys import used for path safety
    return sys.version
