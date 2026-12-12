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
"""

import json
import os
import re
import shlex
import shutil
import time

from ..mcp_client import McpClient, McpError, McpTimeout
from .common import looks_like_refusal, response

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
    if "exitcode=133" in low or "exitcode: 133" in low or "exit code 133" in low:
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
        display server, not the browser; sign-in and browsing stay the owner's."""
        if not self.cfg.get("ensure_display", True):
            return
        display = (self.cfg.get("env") or {}).get("DISPLAY", "")
        if not display.startswith(":"):
            return
        num = display[1:].split(".")[0]
        socket_path = f"/tmp/.X11-unix/X{num}"
        if os.path.exists(socket_path):
            return
        import shutil
        import subprocess

        if not shutil.which("Xvfb"):
            self.log(f"perplexity: no X socket at {socket_path} and no Xvfb available")
            return
        self.log(f"perplexity: starting Xvfb on {display} (no live X socket found)")
        subprocess.Popen(
            ["Xvfb", display, "-screen", "0", "1440x900x24"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # Give Xvfb a moment to actually create its socket: returning
        # immediately would let the server launch against a display
        # that does not exist yet and fail for a purely timing reason.
        time.sleep(1.5)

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
        exactly like McpClient.call_tool and raises the same exceptions."""
        client = self._ensure_client()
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
        return client.call_tool(tool, args, timeout=timeout)

    # -- status --------------------------------------------------------------
    def status(self):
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

    def ask(self, prompt, thread=None, advanced=False, timeout_s=300):
        res = self._ask_once(prompt, thread=thread, advanced=advanced, timeout_s=timeout_s)
        note = self._route_note()
        if note:
            res["route"] = note
        return res

    def _ask_once(self, prompt, thread=None, advanced=False, timeout_s=300):
        started = time.time()
        try:
            client = self._ensure_client()
        except Exception as exc:
            return response(ENGINE, "unavailable", error=f"server failed to start: {exc}", started=started)
        try:
            if thread:
                text, result = self._call_with_failsafe("continue_thread", {"thread_url": thread, "query": prompt}, timeout=timeout_s + 60)
            elif advanced:
                text, result = self._call_with_failsafe("search_advanced", {"query": prompt, "sources": ["web"]}, timeout=timeout_s + 60)
            else:
                text, result = self._call_with_failsafe("search", {"query": prompt}, timeout=timeout_s + 60)
        except McpTimeout:
            self._drop_client()
            return response(ENGINE, "error", error=f"Perplexity call timed out after {timeout_s}s", started=started)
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
        status = "refused" if looks_like_refusal(answer) else "ok"
        return response(ENGINE, status, answer=answer, thread=out_thread, sources=sources, started=started)

    def close(self):
        self._drop_client()
