"""The Operator — operator core: one front door to the switchboard's AIs.

Tools (project decisions, Dec 1 2026): ask_gemini, ask_chatgpt,
ask_perplexity, panel_status. There is deliberately NO panel_consult /
consensus loop — Muse carries panel rounds manually, outside this program.

Front doors on this same core:
  * CLI:    python3 panel.py status | ask <engine> "prompt" [--json]
  * MCP:    python3 panel.py serve     (stdio, newline JSON-RPC)

Debuggability: every run logs timestamped lines to stderr (with -v) and to a
log file (PANEL_LOG_FILE env, default <tempdir>/the-operator.log).
"""

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from the_operator import judge as judge_core  # noqa: E402
from the_operator.credentials import CredentialsError, load_credentials  # noqa: E402
from the_operator.switchboard.chatgpt_engine import ChatGPTEngine  # noqa: E402
from the_operator.switchboard.gemini_browser_engine import GeminiBrowserEngine  # noqa: E402
from the_operator.switchboard.gemini_engine import GeminiEngine, is_auth_failure  # noqa: E402
from the_operator.switchboard.perplexity_engine import PerplexityEngine  # noqa: E402
from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine  # noqa: E402

VERSION = "1.1.0"
ENGINES = ("gemini", "chatgpt", "perplexity")

_log_lock = threading.Lock()
_verbose = os.environ.get("PANEL_VERBOSE", "") not in ("", "0")
_log_file = os.environ.get(
    "PANEL_LOG_FILE", os.path.join(tempfile.gettempdir(), "the-operator.log")
)


def log(msg):
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    with _log_lock:
        if _verbose:
            print(line, file=sys.stderr, flush=True)
        try:
            with open(_log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            # Logging is diagnostic only: a log file that cannot be
            # written (read-only tempdir, odd permissions on a locked-
            # down install) must never take down the panel call it was
            # merely describing.
            pass


def _expand(value):
    # Config files are shared verbatim across machines and users, so
    # paths are written with the portable "{HOME}" token (expanded
    # first, below) instead of a literal home directory; expanduser /
    # expandvars then handle any "~" or $VAR forms written by hand.
    if isinstance(value, str):
        value = value.replace("{HOME}", os.path.expanduser("~"))
        return os.path.expandvars(os.path.expanduser(value))
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


# -- sign-in liveness (persistence measure 3, Samuel, Dec 7 2026) -----------
#
# panel_status annotates every seat with a "liveness" block: the seat's
# sign-in state, per route, plus when each route was last seen ready.
# The records persist in a small state file across calls, so a seat
# that dropped since it was last checked reads as "was ready N ago,
# dropped since" instead of a bare point-in-time state discovered
# mid-panel. The whole mechanism is fail-open, in the same spirit as
# log() above: a liveness file that cannot be read or written degrades
# the history to "unknown" and must never take down the status call it
# merely annotates. No credential VALUE ever enters a record — only
# the state OF a credential (configured / rejected / absent), which is
# the whole point of a readout the owner can safely paste anywhere.


def _liveness_path():
    """The liveness state file: beside the log file by default,
    overridable with PANEL_LIVENESS_FILE. Resolved at call time, not
    import time, so a long-lived MCP server — and the test suite —
    can redirect it without a restart."""
    override = os.environ.get("PANEL_LIVENESS_FILE")
    if override:
        return override
    return os.path.join(
        os.path.dirname(os.path.abspath(_log_file)), "the-operator-liveness.json"
    )


def _ago_text(seconds):
    """Compact age for liveness detail lines ('12 s', '5 min',
    '2.3 h', '3 d'). Ages are diagnostic prose, not data — the epoch
    values ride along in the record itself for anything that needs
    precision."""
    seconds = max(0.0, float(seconds))
    if seconds < 90:
        return f"{int(seconds)} s"
    if seconds < 5400:
        return f"{int(seconds // 60)} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def _route_liveness(route, st, previous, now):
    """Translate one route's status dict, as probed by this call, into
    its liveness record. `previous` is the route's persisted record
    from earlier calls (or None); it contributes only the last-seen-
    ready timestamp, which a fresh 'ready' probe replaces and any
    other state carries forward — that carry-forward is what lets a
    later call say a seat dropped, and when it was last whole.

    Vocabulary: `signed_in` is True/False for browser seats (a session
    exists / the seat itself said it needs sign-in) and None wherever
    the state cannot be told — an engine that is down cannot testify
    about its session, and guessing either way would corrupt exactly
    the readout this feature exists to make honest. The API route has
    no session at all, so its sign-in axis is replaced by `auth`, the
    state of its credential: 'key_configured' (present and accepted —
    the models probe just succeeded with it), 'key_rejected',
    'no_key', or 'unknown'. Browser routes report auth as
    'signed_in' / 'needs_signin' / 'unknown' on the same axis."""
    st = st or {}
    state = st.get("state") or "error"
    detail = st.get("detail") or ""
    if route == "api":
        signed_in = None
        if state == "ready":
            auth = "key_configured"
        elif "no gemini api key" in detail.lower():
            # Absent beats rejected: is_auth_failure() also matches a
            # missing key (it is an authentication failure for the
            # fallback rule), but for liveness the two are different
            # owner steps — enter a key vs replace a bad one.
            auth = "no_key"
        elif is_auth_failure(st):
            auth = "key_rejected"
        else:
            auth = "unknown"
    else:
        if state == "ready":
            signed_in, auth = True, "signed_in"
        elif state == "needs_signin":
            signed_in, auth = False, "needs_signin"
        else:
            signed_in, auth = None, "unknown"
    last_ready = None
    if isinstance(previous, dict):
        prev_lr = previous.get("last_ready_at")
        if isinstance(prev_lr, (int, float)):
            last_ready = prev_lr
    if state == "ready":
        last_ready = now
    return {
        "state": state,
        "signed_in": signed_in,
        "auth": auth,
        "detail": detail,
        "checked_at": now,
        "last_ready_at": last_ready,
        "last_ready_ago_s": round(now - last_ready, 1) if last_ready else None,
    }


DEFAULT_CONFIG = {
    "gemini": {
        "enabled": True,
        "script": "{HOME}/custom-connectors/custom.gemini/bin/gemini.py",
        "model": None,
        # Browser-route settings (used when credentials.conf's GeminiUseAPI
        # is false, or as the automatic fallback when the API fails to
        # authenticate). The route switch itself lives in credentials.conf,
        # NOT here — see operator/credentials.py.
        "browser": {
            "profile_dir": "{HOME}/.config/the-operator/gemini-profile",
            "headless": False,
            "env": {"DISPLAY": ":99"},
            "login_timeout_s": 120,
            # Guarded break-glass re-login fallback (Dec 11, 2026):
            # opt-in per install, OFF unless a config sets it true.
            # When on, a status probe that confirms the Gemini seat
            # signed out may spend one config-driven re-login under
            # the guard's discipline (60-minute persisted cooldown,
            # one attempt per window, stop on any challenge, alert on
            # failure — see switchboard/relogin_fallback.py).
            "relogin_fallback": False,
        },
    },
    "chatgpt": {
        "enabled": True,
        "command": ["{HOME}/chatgpt-automation-mcp/.venv/bin/chatgpt-mcp"],
        "cwd": "{HOME}/chatgpt-automation-mcp",
        "cdp_url": "http://127.0.0.1:9222",
        "env": {},
    },
    "perplexity": {
        "enabled": True,
        "command": [
            "node",
            "{HOME}/perplexity-web-mcp/node_modules/perplexity-web-mcp/dist/index.js",
            "--timeout=120",
        ],
        "cwd": "{HOME}/perplexity-web-mcp",
        "env": {"DISPLAY": ":99"},
        "login_timeout_s": 25,
    },
}


def load_config():
    candidates = [
        os.environ.get("PANEL_CONFIG"),
        os.path.join(_HERE, "config.json"),
        os.path.join(os.path.expanduser("~/.config/the-operator"), "config.json"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    cfg = json.load(fh)
                # JSON round-trip = a deep copy: merging a user config
                # must never mutate the module-level DEFAULT_CONFIG,
                # or one Panel's config would leak into every later
                # Panel in the same process (the MCP server is long-
                # lived and builds Panels repeatedly).
                merged = json.loads(json.dumps(DEFAULT_CONFIG))
                for key, value in cfg.items():
                    if isinstance(value, dict) and isinstance(merged.get(key), dict):
                        merged[key].update(value)
                    else:
                        merged[key] = value
                log(f"config loaded from {path}")
                return _expand(merged)
            except Exception as exc:
                log(f"config at {path} unreadable ({exc}); trying next")
    log("no config file found; using built-in defaults")
    return _expand(json.loads(json.dumps(DEFAULT_CONFIG)))


class Panel:
    def __init__(self, config=None):
        self.config = config or load_config()
        self._engines = {}
        self._credentials = None
        self._credentials_error = None

    def _engine(self, name):
        # Engines are built lazily, on first use: constructing one can
        # spawn subprocesses or a browser, so asking about one engine
        # must never pay the startup cost — or the failure modes — of
        # the others.
        if name not in self._engines:
            cfg = self.config.get(name, {})
            cls = {
                "gemini": GeminiEngine,
                "gemini_browser": GeminiBrowserEngine,
                "chatgpt": ChatGPTEngine,
                "perplexity": PerplexityEngine,
                "tokencrunch": TokenCrunchEngine,
            }[name]
            if name == "gemini_browser":
                cfg = self.config.get("gemini", {})
            self._engines[name] = cls(cfg, log)
        return self._engines[name]

    def _disabled(self, name):
        return not self.config.get(name, {}).get("enabled", True)

    # -- Gemini routing (GeminiUseAPI + GeminiRoute, in credentials.conf) ----
    def _load_panel_credentials(self):
        if self._credentials is None and self._credentials_error is None:
            try:
                self._credentials = load_credentials(log)
            except CredentialsError as exc:
                self._credentials_error = str(exc)
                log(f"credentials: {exc} — Gemini routing defaults to the API route")
        return self._credentials

    def _gemini_use_api(self):
        """Sammey1995's GeminiUseAPI rule: true (the default, including when no
        credentials file exists) = the API route serves ask_gemini, with an
        automatic browser fallback on authentication failure only; false =
        the browser route serves it directly."""
        creds = self._load_panel_credentials()
        if creds is None:
            return True
        return creds["gemini"].gemini_use_api

    def _gemini_route(self):
        """Sammey1995's GeminiRoute rule (Dec 2, 2026): 'api-first' (the
        default, including when the line is absent or no credentials file
        exists) | 'browser-first' | 'both'. Consulted only when
        GeminiUseAPI is true — GeminiUseAPI=false always serves the
        browser route directly, exactly as before this setting existed."""
        creds = self._load_panel_credentials()
        if creds is None:
            return "api-first"
        return creds["gemini"].gemini_route

    def _gemini_api_key(self):
        """credentials.conf's GeminiAPIKey ('' when unset or unreadable).
        The value itself is never logged — only handed to the API engine
        as its first-precedence key source."""
        creds = self._load_panel_credentials()
        if creds is None:
            return ""
        return creds["gemini"].gemini_api_key

    def _api_engine(self):
        """The Gemini API engine with the current GeminiAPIKey override
        applied (refreshed per call so a hand edit takes effect without
        a restart)."""
        engine = self._engine("gemini")
        engine.api_key_override = self._gemini_api_key()
        return engine

    def _ask_gemini_browser(self, prompt, model=None, timeout_s=300):
        res = self._engine("gemini_browser").ask(prompt, model=model, timeout_s=timeout_s)
        res.setdefault("route", "browser")
        return res

    @staticmethod
    def _route_served(res):
        """A route 'served' an ask when it produced a substantive outcome:
        an answer (ok) or the model's own refusal. Anything else — no
        answer, sign-in failure, engine error, route unavailable — is a
        route failure."""
        return res.get("status") in ("ok", "refused")

    @staticmethod
    def _one_line(text, limit=200):
        """First line of an error, capped — a browser engine error can be
        a whole multi-line launch log (seen live on the S10), which would
        bury the message it rides in. Full errors stay in the per-route
        breakdown and the engines' own logs."""
        text = (text or "").strip()
        return text.splitlines()[0][:limit] if text else ""

    def _ask_gemini_browser_first(self, prompt, model=None, timeout_s=300):
        """GeminiRoute=browser-first: the browser route (the web UI —
        a requested picker selection applied and verified, otherwise
        the profile's selected model) serves first; on any route failure
        the same ask falls back to the API route. The fallback result
        carries 'browser_error', mirroring 'api_error' on the api-first
        fallback."""
        res = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
        if self._route_served(res):
            log(f"ask gemini -> {res['status']} via browser route (GeminiRoute=browser-first) ({res['elapsed_s']}s)")
            return res
        log(f"ask gemini: browser route failed ({res.get('status')}: {res.get('error')}); falling back to the API route (GeminiRoute=browser-first)")
        api = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        api.setdefault("route", "api")
        api["browser_error"] = res.get("error") or res.get("status")
        log(f"ask gemini -> {api['status']} via api fallback (GeminiRoute=browser-first) ({api['elapsed_s']}s)")
        return api

    def _ask_gemini_both(self, prompt, model=None, timeout_s=300):
        """GeminiRoute=both: the same question goes to BOTH routes and
        both answers come back, labeled by route, in 'answer'; the
        per-route results ride along in 'answers_by_route'. If one route
        fails, the other's answer is returned with a plain note that the
        failed route produced none — the missing answer is never
        fabricated. If both fail, the result is an honest error."""
        started = time.time()
        api = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        api.setdefault("route", "api")
        web = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
        by_route = {
            label: {k: res.get(k) for k in ("status", "answer", "error", "elapsed_s")}
            for label, res in (("api", api), ("browser", web))
        }
        api_ok, web_ok = self._route_served(api), self._route_served(web)

        def section(label, res):
            if res.get("answer"):
                return f"[Gemini — {label} route]\n{res['answer']}"
            return f"[Gemini — {label} route]\n(Gemini declined to answer: {res.get('error') or 'refused'})"

        if api_ok and web_ok:
            status = "ok" if "ok" in (api["status"], web["status"]) else "refused"
            answer = section("API", api) + "\n\n" + section("browser", web)
            error = None
        elif api_ok or web_ok:
            good, bad, good_label, bad_label = (
                (api, web, "API", "browser") if api_ok else (web, api, "browser", "API")
            )
            status = good["status"]
            # The note stays one plain line (see _one_line); the failed
            # route's full error still rides along in answers_by_route.
            detail = self._one_line(bad.get("error") or bad.get("status")) or "no answer"
            answer = (good.get("answer") or "") + (
                f"\n\n[Note: the {bad_label} route failed ({detail}); "
                f"only the {good_label} route's answer is shown.]"
            )
            error = None
            log(f"ask gemini (both): {bad_label} route failed ({bad.get('status')}: {detail}); returning the {good_label} answer only")
        else:
            status = "error"
            answer = None
            error = (
                f"both Gemini routes failed — api: {self._one_line(api.get('error') or api.get('status'))}; "
                f"browser: {self._one_line(web.get('error') or web.get('status'))}"
            )
            log(f"ask gemini (both): both routes failed — {error}")
        return {
            "engine": "gemini",
            "status": status,
            "answer": answer,
            "error": error,
            "elapsed_s": round(time.time() - started, 2),
            "route": "both",
            "answers_by_route": by_route,
        }

    @staticmethod
    def _status_serves(st):
        """A route 'serves' in status terms when its state is 'ready' —
        the status vocabulary's equivalent of _route_served for asks
        (an ask result of ok/refused). Every other state (needs_signin,
        unavailable, error) means an ask down that route would fail."""
        return st.get("state") == "ready"

    def _gemini_status_browser_first(self):
        """Status twin of _ask_gemini_browser_first: the browser route
        serves first, so its state is the report whenever it could
        actually serve an ask. Any other browser state means the next
        ask falls back to the API route, so the API route's status is
        what gets reported — with the detail saying so, in the same
        shape as the api-first authentication fallback in
        _gemini_status below, so a reader can always tell which route
        an entry describes and why it is not the configured first
        route.

        Returns (entry, routes): routes maps each route actually
        probed to a snapshot of its status dict AS PROBED, before the
        fallback wording is folded into the entry's detail. The
        liveness record (panel_status) keys on those per-route states;
        the entry alone cannot carry the non-headline route's state
        once the two are merged into one detail line."""
        web = self._engine("gemini_browser").status()
        if self._status_serves(web):
            web.setdefault("route", "browser")
            return web, {"browser": dict(web)}
        log(f"gemini status: browser route not ready ({web.get('state')}: {web.get('detail')}); reporting the API route instead (GeminiRoute=browser-first fallback)")
        api = self._api_engine().status()
        api.setdefault("route", "api")
        probed_api = dict(api)
        api["detail"] = f"browser route not ready ({web.get('state')}: {web.get('detail')}); API route: {api['detail']}"
        return api, {"browser": dict(web), "api": probed_api}

    def _gemini_status_both(self):
        """Status twin of _ask_gemini_both: asks go to BOTH routes, so
        the status reports both, per route, in 'status_by_route' (the
        status counterpart of the ask's 'answers_by_route'). The
        headline state follows the ask's honesty rule — 'both' still
        serves while EITHER route can answer, so the state is 'ready'
        when at least one route is ready; when neither is, the
        headline takes the most actionable state — needs_signin first
        (a sign-in is the step the owner can actually take), then
        error, then unavailable — and the detail names each route's
        own state either way, so one route's failure is never hidden
        behind the other route's success."""
        started = time.time()
        api = self._api_engine().status()
        web = self._engine("gemini_browser").status()
        by_route = {
            label: {k: st.get(k) for k in ("state", "detail", "elapsed_s")}
            for label, st in (("api", api), ("browser", web))
        }
        states = (api.get("state"), web.get("state"))
        if "ready" in states:
            state = "ready"
        elif "needs_signin" in states:
            state = "needs_signin"
        elif "error" in states:
            state = "error"
        else:
            state = "unavailable"
        detail = (
            f"api route: {api.get('state')} — {self._one_line(api.get('detail'))}; "
            f"browser route: {web.get('state')} — {self._one_line(web.get('detail'))}"
        )
        entry = {
            "engine": "gemini",
            "state": state,
            "detail": detail,
            "elapsed_s": round(time.time() - started, 2),
            "route": "both",
            "status_by_route": by_route,
        }
        return entry, {"api": dict(api), "browser": dict(web)}

    def _gemini_status(self):
        entry, _routes = self._gemini_status_with_routes()
        return entry

    def _gemini_status_with_routes(self):
        # Status must describe the route ask_gemini will ACTUALLY use,
        # so this mirrors ask_gemini()'s routing branch for branch.
        # The earlier version consulted GeminiUseAPI only and always
        # reported the API route when it was on — under
        # GeminiRoute=browser-first or both, that described a route
        # asks were not using, and a health readout that blames the
        # wrong route sends diagnosis chasing the healthy route while
        # the broken one keeps failing asks. (Route-awareness approved
        # by Samuel, Dec 8, 2026.)
        #
        # Returns (entry, routes): the entry is exactly what
        # _gemini_status has always returned; routes maps each route
        # actually probed to a snapshot of its status dict as probed,
        # for the liveness record in panel_status. The probing itself
        # is unchanged — in particular api-first still never touches
        # the browser route while the API is healthy; liveness for an
        # unprobed route comes from its persisted record, labeled with
        # its own checked_at, never from a fresh probe invented here.
        if not self._gemini_use_api():
            st = self._engine("gemini_browser").status()
            st.setdefault("route", "browser")
            return st, {"browser": dict(st)}
        route_mode = self._gemini_route()
        if route_mode == "browser-first":
            return self._gemini_status_browser_first()
        if route_mode == "both":
            return self._gemini_status_both()
        # api-first (the default): exactly the long-standing behavior —
        # the API route's status, with the browser route reported
        # instead ONLY when the API fails to authenticate, mirroring
        # the ask path's fallback condition.
        st = self._api_engine().status()
        if is_auth_failure(st):
            log(f"gemini status: API failed to authenticate ({st.get('detail')}); reporting the browser route instead (GeminiUseAPI fallback)")
            fb = self._engine("gemini_browser").status()
            fb.setdefault("route", "browser")
            probed_fb = dict(fb)
            fb["detail"] = f"API route failed to authenticate ({st.get('detail')}); browser route: {fb['detail']}"
            return fb, {"api": dict(st), "browser": probed_fb}
        st.setdefault("route", "api")
        return st, {"api": dict(st)}

    # -- sign-in liveness (persistence measure 3) ----------------------------

    def _load_liveness_records(self):
        """The persisted liveness records, keyed 'engine:route'.
        Fail-open: a missing, unreadable, or malformed file yields an
        empty record set (history 'unknown' this call), never an
        exception — see the measure-3 note at _liveness_path."""
        try:
            with open(_liveness_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
            log("liveness: state file is not a JSON object; ignoring it")
        except Exception as exc:
            log(f"liveness: state file unreadable ({exc}); history unknown this call")
        return {}

    def _save_liveness_records(self, records):
        """Persist the records via a temp file + rename, so a crash
        mid-write leaves the previous whole file rather than a torn
        one. Fail-open like the load: a failed write is logged and
        forgotten, never raised into panel_status."""
        try:
            path = _liveness_path()
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(records, fh)
            os.replace(tmp, path)
        except Exception as exc:
            log(f"liveness: could not write state file ({exc}); continuing without history")

    def _attach_liveness(self, out, route_statuses):
        """Add the 'liveness' block to every seat's status entry.

        route_statuses maps each seat to the routes THIS call actually
        probed ({route: status dict}); those become fresh records.
        Routes with a persisted record that this call did not probe
        (the Gemini browser route under api-first with a healthy API
        is the standing example) keep their last record in by_route,
        labeled by its own old checked_at — history, honestly aged,
        never dressed up as a fresh probe. Records key on
        (engine, route) pairs throughout: a status describing the
        wrong route sends diagnosis chasing the healthy one, which is
        the failure the Dec 8 route-awareness fix removed from the
        headline entries and must not re-enter through liveness."""
        now = time.time()
        records = self._load_liveness_records()
        for name in ENGINES:
            entry = out[name]
            by_route = {}
            for route, st in (route_statuses.get(name) or {}).items():
                key = f"{name}:{route}"
                rec = _route_liveness(route, st, records.get(key), now)
                by_route[route] = rec
                records[key] = rec
            for key, prev in records.items():
                eng, sep, route = key.partition(":")
                if not sep or eng != name or route in by_route or not isinstance(prev, dict):
                    continue
                stale = dict(prev)
                lr = stale.get("last_ready_at")
                stale["last_ready_ago_s"] = (
                    round(now - lr, 1) if isinstance(lr, (int, float)) else None
                )
                by_route[route] = stale
            # The seat-level sign-in axis is the browser seat's: it is
            # the only route with a session to be in or out of. (For
            # ChatGPT/Perplexity it is simply their one route.) When
            # the browser route was not probed this call, the value is
            # history and the detail line says so — "at last check" —
            # rather than letting an old record read as a fresh fact.
            browser = by_route.get("browser") or {}
            signed_in = browser.get("signed_in")
            browser_fresh = "browser" in (route_statuses.get(name) or {})
            last_ready = None
            for rec in by_route.values():
                lr = rec.get("last_ready_at")
                if isinstance(lr, (int, float)) and (last_ready is None or lr > last_ready):
                    last_ready = lr
            state = entry.get("state", "error")
            parts = []
            if state == "ready":
                parts.append("ready now")
            elif state == "needs_signin":
                parts.append("needs sign-in")
            elif state == "unavailable":
                parts.append("unavailable")
            else:
                parts.append(state)
            if signed_in is True:
                parts.append("browser seat signed in" if browser_fresh
                             else "browser seat was signed in at last check")
            elif signed_in is False:
                parts.append("browser seat not signed in" if browser_fresh
                             else "browser seat was not signed in at last check")
            if state != "ready":
                if last_ready:
                    parts.append(f"last seen ready {_ago_text(now - last_ready)} ago")
                else:
                    parts.append("never seen ready")
            entry["liveness"] = {
                "state": state,
                "signed_in": signed_in,
                "detail": "; ".join(parts),
                "last_ready_at": last_ready,
                "last_ready_ago_s": round(now - last_ready, 1) if last_ready else None,
                "by_route": by_route,
            }
            log(f"liveness {name}: {state} — {entry['liveness']['detail']}")
        self._save_liveness_records(records)

    # -- tools -------------------------------------------------------------
    def panel_status(self):
        out = {}
        route_statuses = {}
        for name in ENGINES:
            if self._disabled(name):
                out[name] = {"engine": name, "state": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
                continue
            try:
                if name == "gemini":
                    out[name], route_statuses[name] = self._gemini_status_with_routes()
                else:
                    out[name] = self._engine(name).status()
                    # ChatGPT and Perplexity are single-route (browser)
                    # seats; the map exists so liveness can key every
                    # record on (engine, route) uniformly.
                    route_statuses[name] = {"browser": out[name]}
            except Exception as exc:
                out[name] = {"engine": name, "state": "error", "detail": f"status check raised: {exc}", "elapsed_s": 0.0}
            log(f"status {name}: {out[name]['state']} — {out[name]['detail']}")
        # Liveness (measure 3) rides on the same probes: it adds no
        # engine calls of its own, so a pre-panel-round check costs
        # exactly one panel_status, and its state file is fail-open —
        # a liveness failure must never take down the status call it
        # annotates.
        try:
            self._attach_liveness(out, route_statuses)
        except Exception as exc:
            log(f"liveness: attach failed ({exc}); status returned without it")
        # TokenCrunch is a tool, not an AI seat: it gets a plain status
        # entry (no liveness — there is no sign-in to persist), added
        # after the seat machinery so nothing above has to know about
        # it. Its absence from ENGINES also keeps `panel ask` and the
        # CLI status exit code seat-shaped, as before.
        if self._disabled("tokencrunch"):
            out["tokencrunch"] = {"engine": "tokencrunch", "state": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
        else:
            try:
                out["tokencrunch"] = self._engine("tokencrunch").status()
            except Exception as exc:
                out["tokencrunch"] = {"engine": "tokencrunch", "state": "error", "detail": f"status check raised: {exc}", "elapsed_s": 0.0}
            log(f"status tokencrunch: {out['tokencrunch']['state']} — {out['tokencrunch']['detail']}")
        return out

    # -- Option A advisory seat judge (Samuel, Dec 11, 2026) ----------------
    def panel_judge(self, question, rounds, seat=None, binding=None, timeout_s=300):
        """One advisory ruling from one AI seat on a FINISHED panel
        record (question + rounds, in the operator/judge.py record
        shape). Thin wrapper over judge_core.run_judge: it resolves
        the seat and binding defaults, delegates, and logs one line —
        seat, binding flag, outcome; never the record's content.

        Defaults: the standing judge is Gemini on its API route
        (run_judge pins the route), advisory (binding=False). An
        explicit argument wins; below that, an optional "judge"
        section in the config may carry standing defaults (absent by
        default — Option A ships with no standing policy to store, and
        a standing binding policy is Option B's step, not this one's).

        The result is the verdict object plus 'label' and 'display'
        (the labeled rendering), so every surface that shows a seat
        verdict — MCP payload included — carries the contestant label
        without each surface having to remember to add it. The judge
        runs ONLY when this method is called: no ask_* or panel_status
        path invokes it, which is what keeps Decision 4's letter true
        (no consensus machinery; judgment is supplied from outside the
        mechanical layer and recorded, never manufactured by it)."""
        cfg = self.config.get("judge")
        cfg = cfg if isinstance(cfg, dict) else {}
        seat = seat or cfg.get("seat") or "gemini"
        binding = cfg.get("binding", False) if binding is None else bool(binding)
        verdict = judge_core.run_judge(
            self, question, rounds, seat=seat, binding=binding, timeout_s=timeout_s
        )
        log(f"panel_judge seat={seat} binding={binding} -> {verdict['status']} (agreement={verdict['agreement']})")
        out = dict(verdict)
        out["label"] = judge_core.verdict_label(verdict)
        out["display"] = judge_core.render_verdict(verdict)
        return out

    # -- TokenCrunch (tool, not an AI seat) --------------------------------
    def tokencrunch_compress(self, text, mode="toon", timeout_s=None):
        """Front door for the TokenCrunch compress verb.

        The config gate runs first so a disabled tool reports
        "unavailable" instead of spawning the Node driver for nothing.
        The engine owns the verdict (record["status"]) — this method
        only routes and logs, and returns the engine's result dict
        unchanged so the MCP tool and the CLI verb present one shape.
        """
        if self._disabled("tokencrunch"):
            return {"engine": "tokencrunch", "status": "unavailable", "record": None, "output": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("tokencrunch").compress(text, mode=mode, timeout_s=timeout_s)
        rec = res.get("record") or {}
        log(f"tokencrunch compress mode={mode} -> {res['status']} (engine verdict: {rec.get('status')}, {res['elapsed_s']}s)")
        return res

    def tokencrunch_verify(self, mode, input_text, output_text, timeout_s=None):
        """Front door for the TokenCrunch verify verb.

        Decompression lives inside the engine's verify (Samuel's
        plan decision: there is no separate decompress verb), so this
        is the only route that can pronounce on a claimed output.
        "valid" is tri-state: None means verification never ran
        (disabled/unavailable) and must not be read as False, which
        means it ran and the claim failed.
        """
        if self._disabled("tokencrunch"):
            return {"engine": "tokencrunch", "status": "unavailable", "valid": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("tokencrunch").verify(mode, input_text, output_text, timeout_s=timeout_s)
        log(f"tokencrunch verify mode={mode} -> valid={res.get('valid')} ({res['elapsed_s']}s)")
        return res

    def ask_gemini(self, prompt, model=None, timeout_s=300):
        if self._disabled("gemini"):
            return {"engine": "gemini", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        if not self._gemini_use_api():
            res = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
            log(f"ask gemini -> {res['status']} via browser route (GeminiUseAPI=false) ({res['elapsed_s']}s)")
            return res
        route_mode = self._gemini_route()
        if route_mode == "browser-first":
            return self._ask_gemini_browser_first(prompt, model=model, timeout_s=timeout_s)
        if route_mode == "both":
            res = self._ask_gemini_both(prompt, model=model, timeout_s=timeout_s)
            log(f"ask gemini -> {res['status']} via both routes (GeminiRoute=both) ({res['elapsed_s']}s)")
            return res
        res = self._api_engine().ask(prompt, model=model, timeout_s=timeout_s)
        if is_auth_failure(res):
            log(f"ask gemini: API failed to authenticate ({res.get('error')}); falling back to the browser route (GeminiUseAPI rule)")
            fb = self._ask_gemini_browser(prompt, model=model, timeout_s=timeout_s)
            fb["api_error"] = res.get("error")
            log(f"ask gemini -> {fb['status']} via browser fallback ({fb['elapsed_s']}s)")
            return fb
        res.setdefault("route", "api")
        log(f"ask gemini -> {res['status']} via api route ({res['elapsed_s']}s)")
        return res

    # -- login (CLI only; sign-in is Sammey1995's supervised step) ------------------
    def login(self, name, supplied_code=None, code_prompt=None):
        """Supervised browser sign-in for one AI. Gemini's browser route has
        a real flow (google_login). ChatGPT and Perplexity sign in inside
        their own servers' browsers, which the operator does not drive — for
        them this reports their session state and whether credentials are
        registered, and leaves the actual sign-in to Sammey1995 in that window."""
        if name == "gemini":
            if self._disabled("gemini"):
                return {"engine": "gemini", "action": "login", "status": "unavailable", "detail": "disabled in config", "elapsed_s": 0.0}
            return self._engine("gemini_browser").login(supplied_code=supplied_code, code_prompt=code_prompt)
        creds = self._load_panel_credentials()
        registered = bool(creds and creds[name].has_credentials)
        if self._disabled(name):
            st = {"state": "unavailable", "detail": "disabled in config"}
        else:
            try:
                st = self._engine(name).status()
            except Exception as exc:
                st = {"state": "error", "detail": f"status check raised: {exc}"}
        if st["state"] == "ready":
            detail = "already signed in — the session in that engine's own browser is live"
            status = "ok"
        else:
            detail = (
                f"sign-in for {name} happens in that engine's own browser window, which the "
                f"operator does not drive — sign in there yourself (Perplexity: always 'Continue "
                f"with Google'). Current state: {st['state']} — {st['detail']}. "
                f"Credentials registered in credentials.conf: {'yes' if registered else 'no'} "
                f"(registered values are used by the Gemini browser flow today; the {name} "
                f"servers own their browsers)"
            )
            status = "needs_manual"
        return {"engine": name, "action": "login", "status": status, "detail": detail, "elapsed_s": 0.0}

    def ask_chatgpt(self, prompt, new_chat=False, timeout_s=300):
        if self._disabled("chatgpt"):
            return {"engine": "chatgpt", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("chatgpt").ask(prompt, new_chat=new_chat, timeout_s=timeout_s)
        log(f"ask chatgpt -> {res['status']} ({res['elapsed_s']}s)")
        return res

    def ask_perplexity(self, prompt, thread=None, advanced=False, timeout_s=300):
        if self._disabled("perplexity"):
            return {"engine": "perplexity", "status": "unavailable", "answer": None, "error": "disabled in config", "elapsed_s": 0.0}
        res = self._engine("perplexity").ask(prompt, thread=thread, advanced=advanced, timeout_s=timeout_s)
        log(f"ask perplexity -> {res['status']} ({res['elapsed_s']}s)")
        return res

    def close(self):
        # Best-effort by design: one engine's broken close (a dead
        # subprocess, an already-gone browser) must not stop the
        # remaining engines from closing, or turn shutdown itself
        # into an error the caller has to handle.
        for engine in self._engines.values():
            close = getattr(engine, "close", None)
            if close:
                try:
                    close()
                except Exception:
                    pass


# --------------------------------------------------------------------------
# MCP front door (stdio, newline-delimited JSON-RPC — same dialect the
# engine servers speak, so no third-party MCP package is needed anywhere).
# --------------------------------------------------------------------------

TOOLS = [
    {
        "name": "ask_gemini",
        "description": "Ask Google Gemini a question. Routing follows credentials.conf: GeminiUseAPI=false uses the browser route (gemini.google.com web session) directly. With GeminiUseAPI=true (default), the GeminiRoute setting picks the strategy: 'api-first' (default) uses the API connector and falls back to the browser route automatically ONLY when the API fails to authenticate; 'browser-first' uses the browser route first and falls back to the API when the browser route fails; 'both' asks BOTH routes and returns both answers labeled by route (plus a per-route breakdown in 'answers_by_route'), or the surviving answer with a note when one route fails. The result's 'route' field says which route served it ('api', 'browser', or 'both'); a fallback result also carries 'api_error' or 'browser_error'. Returns the common response object {engine, status, answer, error, elapsed_s}; status is one of ok|error|refused|needs_signin|unavailable.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The question or instruction"},
                "model": {"type": "string", "description": "Optional Gemini model: an API model name for the API route, or — for the browser route — a mode-picker selection: auto, hydrogen-low/medium/high, or neon-low/medium/high (applied and verified in the web UI before the ask; a selection that cannot be verified fails the browser ask instead of silently using the profile's leftover model)"},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "ask_chatgpt",
        "description": "Ask ChatGPT via the owner's signed-in Chrome (chatgpt-automation-mcp). Requires the Chrome/CDP session to be up; reports unavailable or needs_signin honestly when it is not.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "new_chat": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "ask_perplexity",
        "description": "Ask Perplexity via the patched perplexity-web-mcp (signed-in web session). Pass thread (a Perplexity thread URL) to continue an existing thread. Answer includes sources and the thread URL when present.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "thread": {"type": "string", "description": "Optional Perplexity thread URL to continue"},
                "advanced": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "panel_status",
        "description": "Report each engine's state (ready|needs_signin|unavailable|error) with a one-line reason. Makes no AI calls except Perplexity's session check. Each entry also carries a 'liveness' block (sign-in persistence measure 3): the seat's sign-in state per route — for Gemini, the API route reports its credential state (auth: key_configured|key_rejected|no_key, never the key itself) and the browser route its session state (signed_in true|false|null) — plus when each route was last seen ready, persisted across calls in a state file, so a seat that dropped since the last check is visible before a panel round starts. The result also carries a 'tokencrunch' entry (a tool, not an AI seat): its state and which modes are live.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "panel_judge",
        "description": "Option A (Samuel, Dec 11, 2026): ask ONE AI seat for a single ADVISORY ruling on a FINISHED panel — end-of-run judging, one ask, no rounds, no cross-talk; this is not panel_consult and runs no consensus loop. Inputs: 'question' and 'rounds' (the panel record's rounds: [{round, answers: {seat: {answer, status, verdict}}}]). The judge rules BLIND to Muse's vote (votes are never taken as input). The standing judge is Gemini via its API route, pinned inside run_judge (ask_gemini's route modes do not apply); 'seat' may name chatgpt instead; perplexity is excluded from judge candidacy in code. Returns the verdict object {schema, judge: {seat, route, model, role, binding, contestant}, run_id, round_judged, status: ok|no_ruling|judge_unavailable, agreement (true|false|null — null whenever there is no ruling, never guessed), conclusion, support, strongest_counterargument, favored_own_answer, verdict_line, raw_answer_sha256, elapsed_s} plus 'label' and 'display', the labeled rendering ('ADVISORY — judged by gemini (a contestant): ...'). 'binding' defaults to false; a seat verdict is a contestant's vote and is never the operator's.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question as put to the panel"},
                "rounds": {"type": "array", "description": "The finished panel's rounds, in the panel-record shape: [{round: int, answers: {seat: {answer: string, status: string, verdict: string|null}}}]"},
                "seat": {"type": "string", "enum": ["gemini", "chatgpt", "perplexity"], "description": "Judge seat (default gemini; perplexity is excluded and returns judge_unavailable)"},
                "binding": {"type": "boolean", "default": False, "description": "Whether the ruling would bind (Option B policy; default false = advisory)"},
                "timeout_s": {"type": "integer", "default": 300},
            },
            "required": ["question", "rounds"],
        },
    },
    {
        "name": "tokencrunch_compress",
        "description": "Losslessly restructure one JSON text with TokenCrunch (the browser-build engine driven in Node): mode 'toon' (TOON encoding), 'headroom' (Headroom lossless tables), or 'pipeline' (Headroom then TOON). Returns {engine, status, record, output, error, elapsed_s}: 'record' is the engine's own verdict object (status OK|NO-GAIN|FAILED-VERIFY-*|ERROR, reason_code, measured in/out token counts, SHA-256 of input and output, per-stage log, which proofs passed and at which tier); 'output' is the compressed text when the verdict is OK, else null — NO-GAIN (measured tokens not reduced) produces no output by design, and is a status 'ok' call with a NO-GAIN record, not an error. v1 limits: one item per call, 1 MB input cap. Payloads are byte-identical to the Android app's outputs for the same input and mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The input text (a JSON document for the tools to restructure; non-JSON passes the admission checks and reports NO-GAIN)"},
                "mode": {"type": "string", "enum": ["toon", "headroom", "pipeline"], "default": "toon"},
                "timeout_s": {"type": "integer", "default": 120},
            },
            "required": ["text"],
        },
    },
    {
        "name": "tokencrunch_verify",
        "description": "Verify a claimed TokenCrunch output against its input by running the DECODE-side proofs inside the engine (TOON decode round-trip / independent Headroom recovery, plus measured token counts, SHA-256 of both texts, the token-gain rule, and the CCR offload-marker scan) — never by re-compressing and comparing bytes. Returns {engine, status, valid, checks, in_tokens, out_tokens, in_sha256, out_sha256, detail, error, elapsed_s}: valid=true means every applicable proof passed; valid=false is a successful check with a negative verdict (status stays 'ok'), with 'detail' naming the failed link.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["toon", "headroom", "pipeline"]},
                "input": {"type": "string", "description": "The original input text"},
                "output": {"type": "string", "description": "The claimed compressed output text"},
                "timeout_s": {"type": "integer", "default": 120},
            },
            "required": ["mode", "input", "output"],
        },
    },
]


def _dispatch(panel, name, args):
    if name == "ask_gemini":
        return panel.ask_gemini(args.get("prompt", ""), model=args.get("model"), timeout_s=int(args.get("timeout_s", 300)))
    if name == "ask_chatgpt":
        return panel.ask_chatgpt(args.get("prompt", ""), new_chat=bool(args.get("new_chat", False)), timeout_s=int(args.get("timeout_s", 300)))
    if name == "ask_perplexity":
        return panel.ask_perplexity(args.get("prompt", ""), thread=args.get("thread"), advanced=bool(args.get("advanced", False)), timeout_s=int(args.get("timeout_s", 300)))
    if name == "panel_status":
        return panel.panel_status()
    if name == "panel_judge":
        return panel.panel_judge(args.get("question", ""), args.get("rounds") or [], seat=args.get("seat"), binding=args.get("binding"), timeout_s=int(args.get("timeout_s", 300)))
    if name == "tokencrunch_compress":
        return panel.tokencrunch_compress(args.get("text", ""), mode=args.get("mode", "toon"), timeout_s=int(args.get("timeout_s", 120)))
    if name == "tokencrunch_verify":
        return panel.tokencrunch_verify(args.get("mode", "toon"), args.get("input", ""), args.get("output", ""), timeout_s=int(args.get("timeout_s", 120)))
    raise KeyError(f"unknown tool: {name}")


def serve(panel):
    log("MCP serve starting (stdio)")
    out_lock = threading.Lock()

    def send(obj):
        with out_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        method = msg.get("method")
        mid = msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "the-operator", "version": VERSION},
            }})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}

            def run(mid=mid, name=name, args=args):
                try:
                    result = _dispatch(panel, name, args)
                    is_error = isinstance(result, dict) and result.get("status") not in (None, "ok")
                    send({"jsonrpc": "2.0", "id": mid, "result": {
                        "content": [{"type": "text", "text": json.dumps(result, indent=1)}],
                        "isError": bool(is_error),
                    }})
                except KeyError as exc:
                    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(exc)}})
                except Exception as exc:
                    send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"}})

            # Each call runs on its own thread: an ask can take
            # minutes, and handling it inline would freeze the stdio
            # loop behind it — the host's pings and any further
            # requests would go unanswered until the slowest engine
            # finished. send() is lock-guarded because these threads
            # all share the one stdout stream.
            threading.Thread(target=run, daemon=True).start()
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}})
    panel.close()
    log("MCP serve exiting (stdin closed)")


# --------------------------------------------------------------------------
# CLI front door
# --------------------------------------------------------------------------

def _print_result(res, as_json):
    if as_json:
        print(json.dumps(res, indent=1))
        return
    if "state" in res:  # a status entry
        print(f"{res['engine']}: {res['state']} — {res['detail']}")
        liv = res.get("liveness")
        if liv:
            print(f"  liveness: {liv['state']} — {liv['detail']}")
        return
    print(f"[{res['engine']}] status={res['status']} elapsed={res['elapsed_s']}s")
    if res.get("answer"):
        print(res["answer"])
    if res.get("sources"):
        print("\nSources:")
        for url in res["sources"]:
            print(f"  {url}")
    if res.get("thread"):
        print(f"\nThread: {res['thread']}")
    if res.get("error"):
        print(f"error: {res['error']}", file=sys.stderr)


def main(argv=None):
    global _verbose
    parser = argparse.ArgumentParser(prog="panel", description="The Operator — one driver over many AIs and tools: the operator drives, the switchboard holds the AIs (Gemini, ChatGPT, Perplexity, and more to come).")
    parser.add_argument("-v", "--verbose", action="store_true", help="log to stderr as well as the log file")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="per-engine status").add_argument("--json", action="store_true")
    ask_p = sub.add_parser("ask", help="ask one engine")
    ask_p.add_argument("engine", choices=ENGINES)
    ask_p.add_argument("prompt")
    ask_p.add_argument("--model")
    ask_p.add_argument("--thread")
    ask_p.add_argument("--advanced", action="store_true")
    ask_p.add_argument("--new-chat", action="store_true")
    ask_p.add_argument("--timeout", type=int, default=300)
    ask_p.add_argument("--json", action="store_true")
    login_p = sub.add_parser("login", help="supervised browser sign-in for one AI (Gemini browser route runs the Google login flow; ChatGPT/Perplexity report how their sign-in works)")
    login_p.add_argument("engine", choices=ENGINES)
    login_p.add_argument("--code", help="a 2FA code you already received (e.g. the text-message code) to finish the login with")
    login_p.add_argument("--json", action="store_true")
    judge_p = sub.add_parser("judge", help="Option A advisory seat judge: one seat rules once on a finished panel record file (end-of-run, advisory; the record's votes are withheld from the judge)")
    judge_p.add_argument("record", help="path to a panel record JSON file (operator/judge.py record shape)")
    judge_p.add_argument("--seat", default=None, help="judge seat (default: config's judge.seat, else gemini; perplexity is excluded)")
    judge_p.add_argument("--binding", action="store_true", help="mark the ruling binding (Option B policy; default advisory)")
    judge_p.add_argument("--timeout", type=int, default=300)
    judge_p.add_argument("--json", action="store_true")
    compress_p = sub.add_parser("compress", help="TokenCrunch: losslessly restructure one JSON file (or stdin) and print the compressed text; the verdict record goes to stderr, or to stdout with --json")
    compress_p.add_argument("file", nargs="?", default="-", help="input file, or - / omitted for stdin")
    compress_p.add_argument("--mode", choices=("toon", "headroom", "pipeline"), default="toon")
    compress_p.add_argument("--timeout", type=int, default=120)
    compress_p.add_argument("--json", action="store_true")
    sub.add_parser("serve", help="run the MCP server on stdio")
    sub.add_parser("version", help="print version")
    args = parser.parse_args(argv)
    if args.verbose:
        _verbose = True
    if args.cmd == "version":
        print(f"the-operator {VERSION}")
        return 0
    if not args.cmd:
        parser.print_help()
        return 2
    panel = Panel()
    try:
        if args.cmd == "judge":
            # The record is a file the operator assembled (the join
            # point of votes and answers); the judge sees it only
            # through record_for_judge, which withholds the votes.
            # An unreadable or malformed record is a usage error (2),
            # not an operational failure — no judge was ever asked.
            try:
                with open(args.record, encoding="utf-8") as fh:
                    record = json.load(fh)
            except Exception as exc:
                print(f"error: cannot read panel record {args.record}: {exc}", file=sys.stderr)
                return 2
            if not judge_core.validate_panel_record(record):
                print(f"error: {args.record} is not a valid panel record", file=sys.stderr)
                return 2
            view = judge_core.record_for_judge(record)
            res = panel.panel_judge(
                view["question"], view["rounds"],
                seat=args.seat,
                binding=True if args.binding else None,
                timeout_s=args.timeout,
            )
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print(res["display"])
            # Exit-code convention (DESIGN.md §5): 0 only on a ruling,
            # 1 on no_ruling / judge_unavailable — a script can tell
            # the difference between "the judge ruled" and "no ruling
            # exists" without parsing the verdict.
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "login":
            def _prompt_code():
                try:
                    return input("Enter the 2FA code from the text message (blank to stop): ").strip() or None
                except EOFError:
                    return None

            res = panel.login(args.engine, supplied_code=args.code, code_prompt=_prompt_code)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                print(f"[{res['engine']}] login: {res['status']} — {res['detail']}")
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "serve":
            serve(panel)
            return 0
        if args.cmd == "status":
            result = panel.panel_status()
            if args.json:
                print(json.dumps(result, indent=1))
            else:
                for name in ENGINES:
                    _print_result(result[name], False)
                if "tokencrunch" in result:
                    _print_result(result["tokencrunch"], False)
            # The exit code stays seat-shaped (ENGINES only): TokenCrunch
            # is reported in the listing but is a tool, not a seat, and
            # its state must not flip a status check that callers wrote
            # against the seats.
            return 0 if all(result[name]["state"] == "ready" for name in ENGINES) else 1
        if args.cmd == "compress":
            if args.file == "-":
                text = sys.stdin.read()
            else:
                with open(args.file, encoding="utf-8") as fh:
                    text = fh.read()
            res = panel.tokencrunch_compress(text, mode=args.mode, timeout_s=args.timeout)
            if args.json:
                print(json.dumps(res, indent=1))
            else:
                rec = res.get("record") or {}
                verdict = rec.get("status", res["status"])
                print(f"[tokencrunch] mode={args.mode} verdict={verdict} "
                      f"tokens={rec.get('in_tokens')}->{rec.get('out_tokens')} "
                      f"({res['elapsed_s']}s)", file=sys.stderr)
                if res.get("error"):
                    print(f"error: {res['error']}", file=sys.stderr)
                if res.get("output") is not None:
                    sys.stdout.write(res["output"])
                    if not res["output"].endswith("\n"):
                        sys.stdout.write("\n")
            # 0 when the engine produced a verdict (OK or NO-GAIN);
            # the payload's absence on NO-GAIN is the honesty rule.
            return 0 if res["status"] == "ok" else 1
        if args.cmd == "ask":
            if args.engine == "gemini":
                res = panel.ask_gemini(args.prompt, model=args.model, timeout_s=args.timeout)
            elif args.engine == "chatgpt":
                res = panel.ask_chatgpt(args.prompt, new_chat=args.new_chat, timeout_s=args.timeout)
            else:
                res = panel.ask_perplexity(args.prompt, thread=args.thread, advanced=args.advanced, timeout_s=args.timeout)
            _print_result(res, args.json)
            return 0 if res["status"] == "ok" else 1
    finally:
        panel.close()
    return 2


if __name__ == "__main__":
    sys.exit(main())
