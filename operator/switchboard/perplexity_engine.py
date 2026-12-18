"""Perplexity engine adapter: managed subprocess of the patched perplexity-web-mcp.

The server drives a VISIBLE Chromium (Cloudflare blocks headless) and keeps
its own signed-in session. Sign-in is always "Continue with Google", done by
the owner himself in that server's browser window; this adapter only detects
session state. Its `login` tool returns "Already authenticated on
Perplexity.ai." when a session exists and otherwise opens a browser window
and waits for a human — so status checks call it with a bounded timeout and
treat a timeout as "no session confirmed" (needs_signin).

Non-root-user failsafe (added Dec 1, 2026): on some devices — the Galaxy S10
is the known case, where an old PRoot's fake-root (fake_id0) file-descriptor
handling trips Chromium's FD-ownership CHECK — the server's Chromium dies
the instant it launches as root: the first tool call fails with a
Playwright "browserType.launchPersistentContext: Target page, context or
browser has been closed" error (the browser process exits, SIGTRAP / exit
133). The SAME panel code and config run everywhere, so that failure is
detected here in the operator, not configured per device: when the first tool
call on a fresh standard-route client dies with that launch-death signature,
the operator looks for a non-root user on this machine whose HOME carries its
own perplexity install + Playwright browsers, and retries the server as
that user via `su`. The working route is cached in a small state file next
to the operator (`.perplexity_route.json`, never in config.json); if the
cached route later dies the same way, the cache is dropped and detection
runs again. Every switch is logged, and results report the route whenever
the failsafe is in use — it is a visible fallback, not silent magic.

Firefox/Marionette backend (added Dec 14, 2026, Samuel's direction): the
engine's browser backend is selectable in config — `backend: "mcp"` (the
default; everything above) or `backend: "marionette"`, which drives
Firefox over the Marionette protocol via perplexity_marionette.py instead
of the MCP server. The choice is per-install config, never a code default
change: an install that does not name the backend gets exactly the
behavior it has always had. The two backends share this engine's response
shapes and status vocabulary, and a result served by Firefox reports
route "marionette" — the same route-reporting habit as the failsafe.
The launch-death failsafe above belongs to the MCP/Chromium path only;
the Marionette backend has its own failure signals (see
marionette_session.py) and never feeds the launch-death detector.
"""

import json
import os
import re
import shlex
import shutil
import time

from ..mcp_client import McpClient, McpError, McpTimeout
from ..perplexity_delivery import classify_perplexity_answer
from .common import ensure_xvfb_display, looks_like_refusal, response
from .marionette_session import MarionetteUnavailable
from .perplexity_marionette import (
    PerplexityAccessBlockedError,
    PerplexityDeliveryError,
    PerplexityMarionetteChallenge,
    PerplexityMarionetteNeedsSignin,
    PerplexityMarionetteSession,
)

ENGINE = "perplexity"
_THREAD_RE = re.compile(r"\n\nThread:\s*(\S+)\s*$")
_SOURCE_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

_STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".perplexity_route.json")
_SERVER_REL = os.path.join("perplexity-web-mcp", "node_modules", "perplexity-web-mcp", "dist", "index.js")


def browser_launch_died(text):
    """True when an error string matches the known launch-death signature:
    the persistent-context launch itself died (Playwright reports the
    context/browser "has been closed" from launchPersistentContext, or the
    browser process's SIGTRAP / exit-133 shows through). Generic failures —
    needs_signin, network, timeouts, page-structure errors — do NOT match:
    none of them carry these markers."""
    low = (text or "").lower()
    if "launchpersistentcontext" in low:
        return True
    if "sigtrap" in low or "fd ownership" in low:
        return True
    # Exact 133 only (Dec 17, 2026, Bug Check+): plain substring tests
    # also matched exitcode=1330 / "exit code 1337", so an unrelated
    # process failure could engage the launch-death failsafe this
    # detector is deliberately keyed to alone. (?!\d) refuses a longer
    # number while keeping every previously accepted spelling and any
    # following punctuation, whitespace, or end-of-string.
    if re.search(r"(?:exitcode=133|exitcode: 133|exit code 133)(?!\d)", low):
        return True
    return False


def _user_setup_ok(home):
    """A usable failsafe home carries its own server install and browsers."""
    if not home or not os.path.isfile(os.path.join(home, _SERVER_REL)):
        return False
    cache = os.path.join(home, ".cache", "ms-playwright")
    try:
        return os.path.isdir(cache) and any(name.startswith("chromium") for name in os.listdir(cache))
    except OSError:
        return False


class PerplexityEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.login_timeout = int(cfg.get("login_timeout_s", 25))
        # Browser backend: "mcp" unless the install's config explicitly
        # selects "marionette" (see the module docstring). Read once at
        # construction — a running engine never swaps backends mid-life,
        # so a config edit takes effect on the next engine build, the
        # same way the launch command already behaves.
        self.backend = str(cfg.get("backend") or "mcp").strip().lower()
        self._mx_session = None
        self.client = None
        self._initialized = False
        # Launch route: {"kind": "standard"} or
        # {"kind": "su_user", "user": <name>, "home": <path>}.
        self._route = {"kind": "standard"}
        self._route_reason = None
        self._adopt_cached_route()

    # -- failsafe route state ----------------------------------------------
    def _state_path(self):
        return self.cfg.get("route_state_file") or _STATE_FILE

    def _adopt_cached_route(self):
        try:
            with open(self._state_path(), encoding="utf-8") as fh:
                state = json.load(fh)
        except Exception:
            return
        if state.get("route") != "su_user":
            return
        user, home = state.get("user"), state.get("home")
        if user and self._fallback_permitted() and _user_setup_ok(home):
            self._route = {"kind": "su_user", "user": user, "home": home}
            self._route_reason = state.get("reason")
            self.log(f"perplexity: using cached non-root-user failsafe route (server runs as '{user}') from {self._state_path()}")
        else:
            self.log("perplexity: cached failsafe route no longer usable; starting on the standard route")

    def _save_route_state(self):
        state = {
            "route": self._route["kind"],
            "user": self._route.get("user"),
            "home": self._route.get("home"),
            "reason": self._route_reason,
            "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        try:
            # Write-then-replace, never write in place: this file is
            # read back at every engine start, and a crash or power
            # loss mid-write would otherwise leave a truncated cache
            # that reads as corrupt state instead of a route.
            tmp = self._state_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=1)
            os.replace(tmp, self._state_path())
        except Exception as exc:
            self.log(f"perplexity: could not write route state file: {exc}")

    def _clear_route_state(self):
        try:
            os.unlink(self._state_path())
        except OSError:
            pass

    def _fallback_permitted(self):
        """The su fallback only makes sense as root on POSIX with su present
        (the failure it answers is a fake-root launch dying)."""
        return (
            os.name == "posix"
            and hasattr(os, "geteuid")
            and os.geteuid() == 0
            and shutil.which("su") is not None
        )

    def _find_failsafe_user(self):
        """First non-root user (the conventional 'browser' user preferred)
        whose HOME carries a perplexity install + Playwright browsers."""
        if not self._fallback_permitted():
            return None
        try:
            import pwd
        except ImportError:
            return None
        me = os.path.expanduser("~")
        candidates = []
        for entry in pwd.getpwall():
            home = entry.pw_dir
            if entry.pw_uid == 0 or not home or home == me:
                continue
            if not home.startswith("/home/"):
                continue
            if _user_setup_ok(home):
                candidates.append((entry.pw_name, home))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0] != "browser", item[0]))
        return candidates[0]

    def _route_note(self):
        if self._route.get("kind") == "su_user":
            return f"failsafe:{self._route['user']}"
        return None

    # -- launch spec ---------------------------------------------------------
    def _expand(self, value):
        if isinstance(value, list):
            return [self._expand(v) for v in value]
        value = str(value).replace("{HOME}", os.path.expanduser("~"))
        return os.path.expandvars(os.path.expanduser(value))

    def _env(self):
        env = dict(os.environ)
        for key, value in (self.cfg.get("env") or {}).items():
            env[key] = os.path.expandvars(os.path.expanduser(str(value)))
        return env

    def _launch_spec(self):
        """(command, cwd, env) for the current route. The standard route is
        exactly the configured launch. The su_user route rewrites the
        current HOME prefix in the configured command/cwd to the failsafe
        user's HOME (their own install copy) and runs it via su with HOME
        and DISPLAY set — the arrangement proven by hand on the S10."""
        command = self._expand(self.cfg.get("command") or [])
        cwd = self._expand(self.cfg["cwd"]) if self.cfg.get("cwd") else None
        env = self._env()
        if self._route.get("kind") != "su_user":
            return command, cwd, env
        user, home = self._route["user"], self._route["home"]
        mine = os.path.expanduser("~")

        def rewrite(value):
            if isinstance(value, str) and (value == mine or value.startswith(mine + "/")):
                return home + value[len(mine):]
            return value

        command = [rewrite(arg) for arg in command]
        cwd = rewrite(cwd) if cwd else cwd
        inner = []
        display = env.get("DISPLAY")
        if display:
            inner.append(f"DISPLAY={shlex.quote(display)}")
        inner.append(f"HOME={shlex.quote(home)}")
        inner.append("exec")
        inner.append(shlex.join(command))
        wrapped = ["su", "-s", "/bin/bash", user, "-c", " ".join(inner)]
        return wrapped, cwd, env

    def _ensure_display(self):
        """The server needs a visible display (Cloudflare blocks headless).
        If the configured DISPLAY has no live X socket and Xvfb is available,
        start one — the same thing the connector's own helper does. This is a
        display server, not the browser; sign-in and browsing stay the owner's.

        FIX-048 (Dec 17, 2026): this used to be a private copy that
        checked only that the socket FILE existed and then slept a
        blind 1.5 s after starting Xvfb — so a dead server's leftover
        socket suppressed the start entirely (the exact tablet
        failure Gemini's copy was fixed for on Dec 2, 2026, never
        ported here), and a slow or instantly-dying Xvfb was never
        noticed. Both seats now call the one shared, verified
        implementation in common.ensure_xvfb_display, so a display
        fix cannot again land in only one of them."""
        if not self.cfg.get("ensure_display", True):
            return
        display = (self.cfg.get("env") or {}).get("DISPLAY", "")
        # Config env values are strings in every sane install, but a
        # numeric DISPLAY in a hand-edited file must degrade to "no
        # local display to ensure", not an AttributeError mid-ask.
        if not isinstance(display, str) or not display.startswith(":"):
            return
        ensure_xvfb_display(display, self.log, "perplexity")

    def _ensure_client(self):
        if self.client is not None and self.client.alive() and self._initialized:
            return self.client
        self._ensure_display()
        if self.client is not None:
            self.client.stop()
        command, cwd, env = self._launch_spec()
        if not command:
            raise McpError("perplexity command not configured")
        self.client = McpClient(
            command,
            cwd=cwd,
            env=env,
            log=self.log,
            name="perplexity-mcp",
        )
        self.client.start()
        self.client.initialize(timeout=60)
        self._initialized = True
        return self.client

    def _drop_client(self):
        if self.client is not None:
            self.client.stop()
        self.client = None
        self._initialized = False

    def _switch_route_after_launch_death(self, probe_text):
        """React to a launch-death on the current route. Returns True when a
        different route is now in place and the call should be retried once.
        Standard route -> engage the non-root-user failsafe (if a suitable
        user exists here). Cached failsafe route -> it stopped working, so
        drop the cache and re-detect from the standard route."""
        if self._route.get("kind") == "su_user":
            user = self._route["user"]
            self.log(f"perplexity: cached failsafe route (user '{user}') hit the browser launch-death too; clearing the cached route and re-detecting from the standard route")
            self._route = {"kind": "standard"}
            self._route_reason = None
            self._clear_route_state()
            self._drop_client()
            return True
        found = self._find_failsafe_user()
        if not found:
            self.log("perplexity: browser launch-death detected on the standard route, but no non-root user with a perplexity install + browsers exists on this machine — no failsafe available")
            return False
        user, home = found
        self._route_reason = f"standard-route browser launch died ({(probe_text or '')[:120]}); Chromium cannot launch as this user on this device"
        self.log(f"perplexity: FAILSAFE ENGAGED — the server's browser dies at launch on the standard route; relaunching the server as non-root user '{user}' (home {home}), whose own install + browsers the failsafe uses")
        self._route = {"kind": "su_user", "user": user, "home": home}
        self._save_route_state()
        self._drop_client()
        return True

    def _call_with_failsafe(self, tool, args, timeout):
        """First tool call on a client, with one route switch if the call
        dies with the browser launch-death signature. Returns (text, result)
        exactly like McpClient.call_tool and raises the same exceptions.

        FIX-086: `timeout` is a total budget for BOTH attempts.  The
        route-switch retry used to receive the full timeout again, so
        a launch-death doubled the seat's cap."""
        deadline = time.monotonic() + float(timeout)
        client = self._ensure_client()
        timeout = max(1.0, deadline - time.monotonic())
        text, result, exc = None, None, None
        try:
            text, result = client.call_tool(tool, args, timeout=timeout)
        except McpTimeout:
            raise
        except Exception as err:  # noqa: BLE001 - probe text decides
            exc = err
        probe = None
        if exc is not None:
            probe = str(exc)
        elif isinstance(result, dict) and result.get("isError"):
            probe = text or ""
        if probe is None or not browser_launch_died(probe):
            if exc is not None:
                raise exc
            return text, result
        if not self._switch_route_after_launch_death(probe):
            if exc is not None:
                raise exc
            return text, result
        client = self._ensure_client()
        return client.call_tool(
            tool, args, timeout=max(1.0, deadline - time.monotonic()))

    # -- status --------------------------------------------------------------
    def status(self):
        if self.backend == "marionette":
            st = self._status_marionette()
            st["route"] = "marionette"
            return st
        st = self._status_once()
        note = self._route_note()
        if note:
            st["route"] = note
            # Durable rule: never launch Chromium as root inside a proot —
            # as fake-root it dies at launch (the Dec 5, 2026 S10 finding);
            # it only runs as the unprivileged browser user named here.
            st["detail"] = f"{st['detail']} (via the non-root-user failsafe: the server runs as '{self._route['user']}' because its browser dies at launch when run as root (fake-root inside this device's proot) and only runs as the unprivileged browser user)"
        return st

    def _status_once(self):
        started = time.time()
        try:
            client = self._ensure_client()
        except Exception as exc:
            return {"engine": ENGINE, "state": "unavailable", "detail": f"server failed to start: {exc}", "elapsed_s": round(time.time() - started, 2)}
        try:
            text, result = self._call_with_failsafe("login", {}, timeout=self.login_timeout)
        except McpTimeout:
            return {
                "engine": ENGINE,
                "state": "needs_signin",
                "detail": f"login tool did not confirm a session within {self.login_timeout}s — no usable signed-in session on this machine (sign-in is the owner's manual step; the server may have opened a login window)",
                "elapsed_s": round(time.time() - started, 2),
            }
        except Exception as exc:
            self._drop_client()
            return {"engine": ENGINE, "state": "error", "detail": f"login check failed: {exc}", "elapsed_s": round(time.time() - started, 2)}
        if isinstance(result, dict) and result.get("isError"):
            return {"engine": ENGINE, "state": "error", "detail": f"login tool failed: {text[:200]}", "elapsed_s": round(time.time() - started, 2)}
        if "already authenticated" in text.lower():
            return {"engine": ENGINE, "state": "ready", "detail": "signed-in session present", "elapsed_s": round(time.time() - started, 2)}
        if "login successful" in text.lower() or "now authenticated" in text.lower():
            return {"engine": ENGINE, "state": "ready", "detail": "session authenticated during check", "elapsed_s": round(time.time() - started, 2)}
        return {"engine": ENGINE, "state": "needs_signin", "detail": f"unexpected login reply: {text[:160]}", "elapsed_s": round(time.time() - started, 2)}

    # -- ask -------------------------------------------------------------------
    @staticmethod
    def _parse(text):
        thread = None
        match = _THREAD_RE.search(text or "")
        if match:
            thread = match.group(1)
            text = text[: match.start()]
        sources = []
        if "\n\nSources:\n" in text:
            text, _, src_block = text.partition("\n\nSources:\n")
            sources = [url for _title, url in _SOURCE_RE.findall(src_block)]
        return text.strip(), thread, sources

    def _fix004_verdict(self, answer, delivery_verified, started, thread=None,
                        sources=None, prompt=None, signed_in=None, page_signals=None):
        """Apply the FIX-004 record discipline to a Perplexity answer
        (Dec 15, 2026): a missing-payload claim is classified against
        whether delivery was VERIFIED on this route — false claim on
        the record when it was, an unverified claim (still not a
        vote) when it was not — and a genuine refusal stays a
        refusal. Since the soft-wall pass, the classifier also
        screens for blocked access FIRST (auth_wall and its
        taxonomy siblings, in perplexity_delivery.py), fed with the
        turn's auth state and page signals when the route has them.

        Returns (replacement, extras): replacement is a complete
        result dict that supersedes the normal answer return, or
        None when the answer stands — in which case extras carries
        the classification fields (answer_class, delivery_verified,
        and the wall_suspected flag when the soft tier fired) for
        the caller to merge into the standing answer's record. The
        claim/wall text is preserved in `seat_claim` / `wall_text`:
        evidence is kept, but it is never the recorded answer.

        THE WALL RECORD (the settled contract): status
        needs_signin, answer None, answer_class "auth_wall",
        answer_present False, delivery_verified stays TRUE —
        delivery is a transport fact and the wall proves transport
        worked; what failed was authentication. See the contract
        note in perplexity_delivery.py before consuming
        delivery_verified anywhere."""
        verdict = classify_perplexity_answer(
            answer, delivery_verified, is_refusal=looks_like_refusal(answer),
            prompt=prompt, signed_in=signed_in, page_signals=page_signals)
        if verdict["outcome"] == "auth_wall":
            res = response(
                ENGINE, "needs_signin",
                error=("Perplexity returned a sign-in wall instead of an "
                       "answer; the wall text is preserved in wall_text, "
                       "not counted as an answer (sign-in is the owner's "
                       "manual step)"),
                thread=thread, sources=sources, started=started)
            res["delivery_verified"] = delivery_verified
            res["answer_class"] = "auth_wall"
            res["answer_present"] = False
            res["access_subtype"] = "auth_wall"
            res["wall_text"] = answer
            res["wall_evidence"] = verdict["wall_evidence"]
            return res, {}
        if verdict["outcome"] in ("access_blocked", "signed_in_wall_conflict"):
            res = response(
                ENGINE, "error",
                error=(f"Perplexity's answer was blocked access "
                       f"({verdict['outcome']}"
                       f"{'/' + verdict['access_subtype'] if verdict['access_subtype'] else ''}); "
                       "the blocked text is preserved in wall_text, not "
                       "counted as an answer"),
                thread=thread, sources=sources, started=started)
            res["failure"] = verdict["failure"]
            res["delivery_verified"] = delivery_verified
            res["answer_class"] = verdict["answer_class"]
            res["answer_present"] = False
            res["access_subtype"] = verdict["access_subtype"]
            res["wall_text"] = answer
            res["wall_evidence"] = verdict["wall_evidence"]
            return res, {}
        if verdict["outcome"] == "genuine_refusal":
            return response(ENGINE, "refused", answer=answer, thread=thread,
                            sources=sources, started=started), {}
        if verdict["failure"] is None:
            extras = {"answer_class": verdict["answer_class"],
                      "delivery_verified": delivery_verified}
            if verdict["wall_suspected"]:
                # The soft tier rides along: the answer stands, the
                # doubt is on the record with its evidence.
                extras["wall_suspected"] = True
                extras["wall_evidence"] = verdict["wall_evidence"]
            return None, extras
        res = response(
            ENGINE, "error",
            error=(f"Perplexity claimed the consult payload was missing "
                   f"({verdict['outcome']}); the claim is recorded, not "
                   "counted as an answer"),
            thread=thread, sources=sources, started=started)
        res["failure"] = verdict["failure"]
        res["seat_claim"] = answer
        return res, {}

    def ask(self, prompt, thread=None, advanced=False, timeout_s=300):
        if self.backend == "marionette":
            res = self._ask_marionette(prompt, thread=thread, advanced=advanced, timeout_s=timeout_s)
            res["route"] = "marionette"
            return res
        res = self._ask_once(prompt, thread=thread, advanced=advanced, timeout_s=timeout_s)
        note = self._route_note()
        if note:
            res["route"] = note
        return res

    def _ask_once(self, prompt, thread=None, advanced=False, timeout_s=300):
        started = time.time()
        # FIX-086 total deadline: client startup spends from the same
        # budget, and the tool call gets what remains -- never the
        # old timeout+60 that turned a 300s cap into 365.98s live.
        deadline = time.monotonic() + float(timeout_s)
        try:
            client = self._ensure_client()
        except Exception as exc:
            return response(ENGINE, "unavailable", error=f"server failed to start: {exc}", started=started)
        try:
            if thread:
                text, result = self._call_with_failsafe("continue_thread", {"thread_url": thread, "query": prompt}, timeout=max(1.0, deadline - time.monotonic()))
            elif advanced:
                text, result = self._call_with_failsafe("search_advanced", {"query": prompt, "sources": ["web"]}, timeout=max(1.0, deadline - time.monotonic()))
            else:
                text, result = self._call_with_failsafe("search", {"query": prompt}, timeout=max(1.0, deadline - time.monotonic()))
        except McpTimeout:
            self._drop_client()
            return response(ENGINE, "error", error=f"Perplexity call timed out (total deadline {timeout_s}s, elapsed {round(time.time() - started, 2)}s, phase: tool call)", started=started)
        except Exception as exc:
            self._drop_client()
            low = str(exc).lower()
            if "not signed in" in low or "no follow-up composer" in low:
                return response(ENGINE, "needs_signin", error=str(exc)[:300], started=started)
            return response(ENGINE, "error", error=str(exc)[:300], started=started)
        if isinstance(result, dict) and result.get("isError"):
            low = (text or "").lower()
            if "not signed in" in low or "no follow-up composer" in low:
                return response(ENGINE, "needs_signin", error=(text or "")[:300], started=started)
            first = (text or "tool execution failed").splitlines()[0][:300]
            return response(ENGINE, "error", error=first, started=started)
        answer, out_thread, sources = self._parse(text or "")
        if not answer or answer.startswith("No answer found"):
            return response(ENGINE, "error", error="Perplexity returned no answer (its page structure may have changed, or no session)", started=started)
        # FIX-004: the MCP route cannot verify delivery (the server
        # owns the composer), so a missing-payload claim here is
        # recorded as UNVERIFIED — not counted as an answer, not
        # called false either. Verified-delivery adjudication is
        # the segmented test's job (operator/segmented_delivery_test).
        # The wall screen runs here too, but with no auth state and
        # no page signals from this route it can only reach the
        # soft tier — which is the honest reach for a route that
        # cannot see the page.
        replacement, extras = self._fix004_verdict(
            answer, delivery_verified=False, started=started,
            thread=out_thread, sources=sources, prompt=prompt)
        if replacement is not None:
            return replacement
        status = "refused" if looks_like_refusal(answer) else "ok"
        res = response(ENGINE, status, answer=answer, thread=out_thread, sources=sources, started=started)
        res.update(extras)
        return res

    # -- Marionette backend ------------------------------------------------
    # The Firefox route's half of this engine. It deliberately shares
    # NOTHING with the MCP path's machinery — no McpClient, no route
    # cache, and above all no launch-death failsafe: that detector is
    # keyed to the Chromium persistent-context signature, and feeding it
    # Firefox failures (or broadening it to catch them) would corrupt
    # the signal the S10 failsafe depends on. Marionette failures arrive
    # in their own vocabulary (marionette_session's exceptions) and are
    # mapped to the common shapes right here.

    def _ensure_marionette_session(self):
        if self._mx_session is None:
            self._mx_session = PerplexityMarionetteSession(self.cfg.get("marionette") or {}, self.log)
        return self._mx_session

    def _drop_marionette_session(self):
        if self._mx_session is not None:
            self._mx_session.close()
            self._mx_session = None

    def _status_marionette(self):
        started = time.time()
        try:
            state, detail = self._ensure_marionette_session().probe()
        except MarionetteUnavailable as exc:
            # The Firefox route is not running (or its Firefox died):
            # that is 'unavailable', not an engine error — the same
            # distinction _status_once draws when its server won't start.
            self._drop_marionette_session()
            return {"engine": ENGINE, "state": "unavailable", "detail": f"Firefox/Marionette backend unreachable: {exc}", "elapsed_s": round(time.time() - started, 2)}
        except Exception as exc:
            return {"engine": ENGINE, "state": "error", "detail": f"Marionette status probe failed: {exc}", "elapsed_s": round(time.time() - started, 2)}
        return {"engine": ENGINE, "state": state, "detail": detail, "elapsed_s": round(time.time() - started, 2)}

    def _ask_marionette(self, prompt, thread=None, advanced=False, timeout_s=300):
        started = time.time()
        if advanced:
            # search_advanced has no Marionette equivalent: the web
            # UI's advanced modes are signed-in UI state, not a
            # parameter a driver can pass. Say so in the log and run
            # the standard ask — never silently pretend the advanced
            # ask happened.
            self.log("perplexity: 'advanced' has no equivalent on the marionette route; running a standard ask")
        mx = self._ensure_marionette_session()
        try:
            answer, out_thread, sources = mx.ask(prompt, thread=thread, timeout_s=timeout_s)
        except PerplexityDeliveryError as exc:
            # FIX-004: delivery_error — the prompt never verifiably
            # reached the seat, so nothing about the seat can be
            # inferred. Distinct from every seat-side outcome.
            res = response(ENGINE, "error", error=str(exc)[:300], started=started)
            res["failure"] = "delivery_error"
            return res
        except PerplexityMarionetteNeedsSignin as exc:
            res = response(ENGINE, "needs_signin", error=str(exc)[:300], started=started)
            if exc.wall_text is not None:
                # FIX-004 soft wall: the session's detector caught
                # the wall and quarantined its text on the
                # exception. The record is the settled wall shape —
                # delivery_verified TRUE (transport worked; auth
                # failed), answer None, the wall text preserved as
                # evidence, never as the answer.
                res["delivery_verified"] = True
                res["answer_class"] = "auth_wall"
                res["answer_present"] = False
                res["access_subtype"] = "auth_wall"
                res["wall_text"] = exc.wall_text
                res["wall_evidence"] = exc.wall_evidence
            return res
        except PerplexityAccessBlockedError as exc:
            # Blocked access that is NOT a sign-in wall (challenge /
            # consent / paywall / signed-in conflict): an error with
            # the subtype on the record — mapping it to
            # needs_signin would prescribe the wrong remedy.
            res = response(ENGINE, "error", error=str(exc)[:300], started=started)
            res["failure"] = exc.failure
            res["delivery_verified"] = True
            res["answer_class"] = "access_blocked"
            res["answer_present"] = False
            res["access_subtype"] = exc.subtype
            res["wall_text"] = exc.wall_text
            res["wall_evidence"] = exc.wall_evidence
            return res
        except MarionetteUnavailable as exc:
            self._drop_marionette_session()
            return response(ENGINE, "unavailable", error=f"Firefox/Marionette backend unreachable: {exc}", started=started)
        except PerplexityMarionetteChallenge as exc:
            return response(ENGINE, "error", error=str(exc)[:300], started=started)
        except Exception as exc:
            return response(ENGINE, "error", error=str(exc)[:300], started=started)
        if not answer:
            return response(ENGINE, "error", error="Perplexity returned no answer via the marionette route (its page structure may have changed, or no session)", started=started)
        # FIX-004: this route's delivery IS verified (composer
        # read-back + post-submit question check in the session), so
        # a missing-payload claim here is false on the record. The
        # session already screened the answer for walls with the
        # turn's own evidence; its turn context feeds this
        # record-level classification so both layers judge on the
        # same signals (a fake session in tests has no context —
        # the classifier then runs on the answer alone).
        ctx = getattr(mx, "last_turn_context", None) or {}
        replacement, extras = self._fix004_verdict(
            answer, delivery_verified=True, started=started,
            thread=out_thread, sources=sources, prompt=prompt,
            signed_in=ctx.get("signed_in"),
            page_signals=ctx.get("page_signals"))
        if replacement is not None:
            return replacement
        status = "refused" if looks_like_refusal(answer) else "ok"
        res = response(ENGINE, status, answer=answer, thread=out_thread, sources=sources, started=started)
        res.update(extras)
        # Hybrid consent detection (Dec 18, 2026): a possible
        # hookless wall found AFTER a short/suspicious answer rides
        # on the record as flag_suspicious with its bounded DOM
        # summary. The answer above stands exactly as classified --
        # this flag is diagnosis captured for the day a real live
        # wall interferes, never a reason to discard or block.
        hookless = ctx.get("hookless_consent") or {}
        if hookless.get("possible"):
            res["flag_suspicious"] = "possible_hookless_consent_wall"
            res["hookless_consent_diagnostic"] = hookless
        return res

    def close(self):
        self._drop_client()
        self._drop_marionette_session()
