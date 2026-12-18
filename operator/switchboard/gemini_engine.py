"""Gemini engine adapter: in-process import of the vendored gemini.py.

The vendored script (switchboard/gemini/gemini.py, the custom.gemini connector's
CLI) already implements credential resolution (Muse surrogate on Muse's VM,
GEMINI_API_KEY / GOOGLE_API_KEY env, ~/.config/custom-gemini/api_key file).

FIX-069 (Dec 17, 2026) rebuilt the seam between this adapter and that
script. Before, the adapter called the print-based cmd_ask()/cmd_models()
under contextlib.redirect_stdout/redirect_stderr — process-wide stream
swaps inside a threaded stdio MCP server, so a ping or another seat's
reply written during a Gemini ask never reached the wire and came back
inside the Gemini answer. It also smuggled credentials.conf's
GeminiAPIKey through os.environ (visible to concurrent calls, inherited
by subprocesses, and in fact ignored wherever the credential layer
exists, because the vendored call() checked the layer first), never
passed timeout_s on (a hardcoded 60 s socket inactivity ceiling under a
300 s default), and classified errors by bare substrings ("rate" in
"generated" made every SAFETY/MAX_TOKENS finish a quota hit; "401"
fired on 1401 tokens).

Now the vendored layer RETURNS structured values (api_ask/api_models:
text, finishReason, truncated, typed failure kind, credential source),
the override key travels as a parameter and wins first, timeout_s is a
total deadline, and classification runs on structured fields (failure
kind, HTTP code) with word-bounded text checks only as a fallback for
raised operational errors. Nothing here redirects a process stream.
"""

import importlib.util
import json
import os
import re
import threading
import time
import urllib.error

from ..answer_guards import guard_seat_answer
from .common import looks_like_refusal, response

ENGINE = "gemini"

# Markers that mean the API *credential* was the problem (missing key, key
# rejected) — as opposed to quota/rate limits or a refused prompt. The
# panel uses exactly this test to decide whether ask_gemini may fall back
# to the browser route (Sammey1995's GeminiUseAPI rule, Dec 1, 2026): fallback
# happens on authentication failure ONLY, never on quota. FIX-069: no bare
# "401"/"403" here — token counts (1401, 4032) and backend ids contain
# them; the HTTP code is checked structurally / as "HTTP 401" below.
_AUTH_MARKERS = (
    "no gemini api key",
    "api_key_invalid",
    "api key not valid",
    "invalid api key",
    "api key expired",
    "unauthenticated",
    "invalid authentication",
)

# Word-bounded fallbacks for raised-error TEXT (structured kinds/codes are
# checked first and usually decide). "rate" alone is deliberately absent:
# it lives inside "generated" and "separate".
_QUOTA_RE = re.compile(r"\bquota\b|rate[ _-]?limit|resource_exhausted|\bhttp 429\b", re.I)
_AUTH_HTTP_RE = re.compile(r"\bhttp 40[13]\b", re.I)

# Diagnostic bounds (FIX-069): an error body/message must not ride whole
# into results and logs (2 MB proven).
_MAX_ERROR_BODY = 16384
_MAX_ERROR_MESSAGE = 500


def _is_quota(text, http_code=None):
    return http_code == 429 or bool(_QUOTA_RE.search(text or ""))


def is_auth_failure(result):
    """True when an ask result (or a status entry) shows the Gemini API
    failed to AUTHENTICATE. Accepts both shapes: ask responses carry the
    text in 'error', status entries in 'detail'. A structured http_code,
    when the adapter recorded one, outranks text; quota wording always
    suppresses auth (a 403 quota is not a bad key)."""
    if not result:
        return False
    if result.get("status") == "ok" or result.get("state") == "ready":
        return False
    text = (result.get("error") or result.get("detail") or "")
    code = result.get("http_code")
    if _is_quota(text, code if isinstance(code, int) else None):
        return False
    if isinstance(code, int) and code in (401, 403):
        return True
    low = text.lower()
    if not low:
        return False
    return bool(_AUTH_HTTP_RE.search(text)) or any(marker in low for marker in _AUTH_MARKERS)


def _describe_api_exception(exc):
    """(detail, http_code|None) for an exception escaping the vendored layer.

    Operational errors RAISE (only the CLI wrappers print them), so this
    adapter converts them itself. For an HTTPError the provider's own
    message is read from the body — bounded (FIX-069) — because that is
    where 'API key not valid' lives; str(HTTPError) alone would hide the
    authentication failure from is_auth_failure(). The numeric code is
    returned separately so classification never re-parses it out of prose
    (where token counts impersonate it)."""
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            body = exc.read(_MAX_ERROR_BODY).decode("utf-8", "replace")
        except Exception:
            body = ""
        try:
            message = json.loads(body).get("error", {}).get("message", "")
            detail = message[:_MAX_ERROR_MESSAGE] if isinstance(message, str) else ""
        except Exception:
            detail = ""
        if not detail and body:
            detail = body[:200]
        text = f"HTTP {exc.code} {exc.reason}"
        return (f"{text}: {detail}" if detail else text), exc.code
    return str(exc)[:_MAX_ERROR_MESSAGE], None


class GeminiEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.script = cfg.get("script")
        self.default_model = cfg.get("model")
        self._module = None
        self._load_error = None
        # One loader lock: two first calls used to be able to exec the
        # vendored module twice (benign, but free to prevent).
        self._load_lock = threading.Lock()
        # credentials.conf's GeminiAPIKey (set by the Panel; '' = use the
        # vendored script's own sources). Passed as a PARAMETER, never
        # through os.environ (FIX-069).
        self.api_key_override = ""

    def _override_key(self):
        return (self.api_key_override or "").strip() or None

    def _load(self):
        """The vendored module, or None with self._load_error saying why.

        FIX-069: a syntax-error or non-Python vendored file (hand edit,
        half-finished sync) used to raise SyntaxError/AttributeError out
        of ask() and crash the seat call; a broken install is
        'unavailable' with the reason named, like a missing script."""
        with self._load_lock:
            if self._module is not None:
                return self._module
            path = os.path.expandvars(os.path.expanduser(self.script or ""))
            if not path or not os.path.isfile(path):
                self._load_error = f"gemini script not found: {self.script}"
                return None
            try:
                # Loaded by path under a private module name: the vendored
                # script is not an installed package, and a plain "gemini"
                # name could collide with (or be shadowed by) an unrelated
                # module already in sys.modules.
                spec = importlib.util.spec_from_file_location("panel_vendored_gemini", path)
                if spec is None or spec.loader is None:
                    self._load_error = f"gemini script is not a loadable Python module: {self.script}"
                    return None
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception as exc:
                self._load_error = f"gemini script failed to load ({type(exc).__name__}): {str(exc)[:200]}"
                return None
            if not (hasattr(module, "api_ask") and hasattr(module, "api_models")):
                # A print-only vendored copy predates FIX-069; capturing
                # its prints would reintroduce the stdout hijack, so say
                # so plainly instead of silently regressing.
                self._load_error = "gemini script lacks the structured api_ask/api_models surface (pre-FIX-069 copy?)"
                return None
            self._module = module
            return module

    def status(self, timeout_s=60):
        started = time.time()
        module = self._load()
        if module is None:
            return {"engine": ENGINE, "state": "unavailable",
                    "detail": self._load_error, "elapsed_s": round(time.time() - started, 2)}
        code = None
        try:
            result = module.api_models(timeout_s=timeout_s, api_key=self._override_key())
        except Exception as exc:
            detail, code = _describe_api_exception(exc)
            result = {"ok": False, "error": detail}
        if result.get("ok") and result.get("models"):
            source = result.get("source")
            detail = "API reachable, credential accepted" + (f" (source: {source})" if source else "")
            return {"engine": ENGINE, "state": "ready", "detail": detail,
                    "elapsed_s": round(time.time() - started, 2)}
        if result.get("ok"):
            # Zero models is not ready (FIX-069): a credential that can
            # list nothing cannot serve an ask.
            detail, state = "API reachable but listed no usable models", "error"
        else:
            detail = result.get("error") or "models call failed"
            code = code if code is not None else result.get("http_code")
            # Only a missing key or quota is 'unavailable' (nothing broken,
            # nothing usable right now); other failures are 'error'.
            state = ("unavailable" if "no gemini api key" in detail.lower()
                     or _is_quota(detail, code if isinstance(code, int) else None) else "error")
        entry = {"engine": ENGINE, "state": state, "detail": detail,
                 "elapsed_s": round(time.time() - started, 2)}
        if isinstance(code, int):
            entry["http_code"] = code
        return entry

    def ask(self, prompt, model=None, timeout_s=300):
        started = time.time()
        module = self._load()
        if module is None:
            return response(ENGINE, "unavailable", error=self._load_error, started=started)
        use_model = model or self.default_model or getattr(module, "DEFAULT_MODEL", "gemini-3.5-flash-lite")
        code = None
        try:
            # timeout_s is honored as the vendored call's TOTAL deadline
            # (FIX-069); the designated defaults themselves are unchanged.
            result = module.api_ask(use_model, prompt, timeout_s=timeout_s,
                                    api_key=self._override_key())
        except Exception as exc:
            detail, code = _describe_api_exception(exc)
            result = {"ok": False, "error": detail}
        if not isinstance(result, dict):
            result = {"ok": False, "kind": "shape", "error": "gemini layer returned a non-object result"}
        if result.get("ok") and isinstance(result.get("text"), str) and result["text"].strip():
            answer = result["text"].strip()
            # FIX-055 remainder: defection/stub guards on the API route
            # too (fail-closed, no guard retry -- see guard_seat_answer
            # for why re-asking is the driver's call here). A truncated
            # answer skips the guards: it is already incomplete and
            # uncountable (below), and screening a partial for
            # boilerplate shape could only relabel the same non-vote.
            guarded = ({"action": "ok", "guard": None} if result.get("truncated")
                       else guard_seat_answer(answer, prompt))
            if guarded["action"] in ("defection", "stub"):
                out = response(
                    ENGINE, "error",
                    error=(f"Gemini API returned {'a generic defection' if guarded['action'] == 'defection' else 'a status-label stub'} "
                           f"instead of an answer: {answer!r}"),
                    started=started)
                out["failure"] = ("seat_error_boilerplate"
                                  if guarded["action"] == "defection" else "seat_ui_stub")
                if guarded["action"] == "stub":
                    out["panel_status"] = "no_answer"
                out["guard"] = guarded["guard"]
                if result.get("retry"):
                    out["retry"] = result["retry"]
                return out
            status = ("refused" if guarded["action"] == "refusal"
                      or looks_like_refusal(answer) else "ok")
            out = response(ENGINE, status, answer=answer, started=started)
            if guarded["action"] == "suspicious_short" and status == "ok":
                # Flag only, as on the browser seat: evidence preserved,
                # the driver's substance gate decides about counting it.
                out["substance_gate"] = "suspicious_short"
                out["guard"] = guarded["guard"]
            if guarded.get("warning") and status == "ok":
                # Padded-label warning (FIX-055, Samuel Dec 17, 2026):
                # visible at the top level, answer kept whole and still
                # counted unless the driver refuses it.
                out["suspicious_padded_label"] = True
                out["warning"] = guarded["warning"]
                out["guard"] = guarded["guard"]
            # Partial text is labeled, never passed off as whole (FIX-069),
            # and since Samuel's Dec 17, 2026 gating call it is INCOMPLETE
            # for judge/consensus: status stays in the fixed STATUSES
            # vocabulary ("ok" -- the ask itself succeeded), while
            # panel_status="incomplete" is the round-record word, the
            # same precedent as a UI stub's "no_answer". judge.py holds
            # the enforcement (never a vote, never support).
            if result.get("truncated"):
                out["truncated"] = True
                if status == "ok":
                    out["panel_status"] = "incomplete"
            if result.get("finish_reason"):
                out["finish_reason"] = result["finish_reason"]
            if result.get("retry"):
                # Samuel's 500/503 retry, surfaced -- never a silent
                # double call on the panel path either.
                out["retry"] = result["retry"]
            return out
        detail = result.get("error") or "gemini returned no answer"
        kind, finish = result.get("kind"), result.get("finish_reason")
        code = code if code is not None else result.get("http_code")
        code = code if isinstance(code, int) else None
        # Structured kinds first (FIX-069): a block / safety-empty is a
        # refusal and a MAX_TOKENS-empty is truncation — none of them is
        # a rate limit, whatever substrings their wording contains.
        if kind == "blocked" or (kind == "empty" and finish in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT")):
            out = response(ENGINE, "refused", error=detail, started=started)
        elif kind in ("empty", "shape", "invalid_model"):
            out = response(ENGINE, "error", error=detail, started=started)
        elif _is_quota(detail, code):
            out = response(ENGINE, "unavailable", error=f"Gemini quota/rate limit: {detail}", started=started)
        elif "no gemini api key" in detail.lower():
            out = response(ENGINE, "unavailable", error=detail, started=started)
        else:
            out = response(ENGINE, "error", error=detail, started=started)
        if code is not None:
            out["http_code"] = code
        if finish:
            out["finish_reason"] = finish
        if result.get("retry"):
            # Both attempts are in the error text; the structured copy
            # rides too, so counters never re-parse prose (FIX-069).
            out["retry"] = result["retry"]
        return out
