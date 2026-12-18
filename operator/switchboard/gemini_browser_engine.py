"""Gemini BROWSER engine adapter (Dec 1, 2026): ask Gemini through the
signed-in gemini.google.com web session instead of the API.

Selected by the 'GeminiUseAPI' setting in credentials.conf (see
operator/credentials.py): GeminiUseAPI=false picks this route directly;
GeminiUseAPI=true (the default) uses the API route and the panel falls
back to this route automatically when the API fails to authenticate.
Results carry "route": "browser" (the API route's results carry
"route": "api", and a fallback result also carries the API error it fell
back from) — the same route-reporting habit as the Perplexity failsafe.

The browser work itself lives in gemini_web.PlaywrightGeminiSession
(persistent profile, Playwright); the Google sign-in choreography lives
in google_login.GoogleLoginFlow. Sign-in remains Sammey1995's step: this
adapter never invents credentials — `login()` either uses the values he
registered in credentials.conf or, when none are registered, simply opens
the browser and waits while he signs in himself in the window.

The one exception is the GUARDED BREAK-GLASS RE-LOGIN FALLBACK
(Dec 11, 2026; relogin_fallback.py): on installs that opt in with the
browser config's 'relogin_fallback': true, a status() probe that finds
the seat genuinely signed out (two independent probes — server-side
session retirement is the proven cause on the proot installs) may spend
ONE config-driven login() under the guard's discipline: 60-minute
persisted cooldown, one attempt per window, stop on any challenge,
every attempt on the lifecycle record, failures raising an alert on
this engine's status dict. It is off by default and changes nothing on
installs that do not opt in.

Firefox/Marionette backend (added Dec 14, 2026, Samuel's direction):
the browser config's 'backend' key selects the session this adapter
drives — "playwright" (the default; everything above) or "marionette",
which drives Firefox over the Marionette protocol via
gemini_marionette.py instead of a Playwright/Chromium session. The
choice is per-install config, never a code default change: an install
that does not name the backend gets exactly the behavior it has always
had. The two backends share this adapter's response shapes and status
vocabulary, and a result served by Firefox reports route "marionette"
— the same route-reporting habit as the failsafe. The worker/daemon
launch routes and the launch-death failsafe belong to the
Playwright/Chromium backend only: the Marionette route's browser is
the already-running route Firefox, so there is no launch to die and
nothing to fail over to — its transport failures are reported in
Marionette's own vocabulary (MarionetteUnavailable -> this adapter's
'unavailable' state) and never feed the launch-death detector.
"""

import json
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time
import traceback

from ..answer_guards import (classify_gemini_answer, classify_ui_stub,
                             padded_label_warning)
from ..credentials import CredentialsError, generate_totp_code, load_credentials
from .common import looks_like_refusal, response
from .gemini_web import (
    SyncInAsyncContextError,
    SyncPlaywrightAlreadyActiveError,
    resolve_model_selection,
)
from .google_login import NEEDS_CODE, NEEDS_MANUAL, OK as LOGIN_OK, GoogleLoginFlow
from .marionette_session import MarionetteUnavailable
from .perplexity_engine import browser_launch_died
from .profile_guard import ProfileInUseError, assert_dedicated_profile, resolve_dedicated_profile
from .relogin_fallback import ReloginGuard

ENGINE = "gemini"

_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_web_worker.py")
_STATE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".gemini_route.json")


def _find_worker_user():
    """A non-root user the browser can run as when it dies at launch for
    the panel's own user (the S10 condition). The conventional 'browser'
    user wins; otherwise the first regular user with an existing home."""
    try:
        import pwd
    except ImportError:
        return None
    candidates = []
    for entry in pwd.getpwall():
        if entry.pw_uid == 0:
            continue
        if entry.pw_name != "browser" and entry.pw_uid < 1000:
            continue
        if not entry.pw_dir or not os.path.isdir(entry.pw_dir):
            continue
        candidates.append(entry.pw_name)
    candidates.sort(key=lambda name: (name != "browser", name))
    return candidates[0] if candidates else None


class _RemoteLoginPage:
    """The google_login.LoginPage interface, proxied to the worker."""

    def __init__(self, session):
        self._s = session

    def url(self):
        return self._s._call("page_url", 60) or ""

    def text(self):
        return self._s._call("page_text", 60) or ""

    def click_button(self, *labels):
        return bool(self._s._call("page_click", 60, labels=list(labels)))

    def click_text_at_point(self, label):
        return bool(self._s._call("page_click_point", 60, label=label))

    def fill_field(self, kind, value):
        return bool(self._s._call("page_fill", 60, kind=kind, value=value))

    def submit(self):
        return bool(self._s._call("page_submit", 60))

    def wait(self, ms):
        self._s._call("page_wait", 60, ms=ms)


class _WorkerSession:
    """Session proxy: the real Playwright session lives in a worker
    subprocess (gemini_web_worker.py), spawned directly or as another
    user via `su`. Same interface the engine uses on
    PlaywrightGeminiSession: open / signed_in / ask / login_page / close.
    Only browser touching crosses the pipe — the login flow, TOTP
    generation and route decisions stay in the engine process."""

    def __init__(self, command, log):
        self.log = log
        self._proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, bufsize=1)
        self._seq = 0
        self._queue = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self):
        try:
            for line in self._proc.stdout:
                try:
                    self._queue.put(json.loads(line))
                except ValueError:
                    pass
        except Exception:
            pass

    def _call(self, op, timeout=120, **kw):
        self._seq += 1
        rid = self._seq
        try:
            self._proc.stdin.write(json.dumps({"id": rid, "op": op, **kw}) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise RuntimeError(f"gemini web worker is gone: {exc}")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = self._queue.get(timeout=max(1.0, deadline - time.time()))
            except queue.Empty:
                break
            if msg.get("id") != rid:
                # Not this call's reply: the worker answers in order,
                # so a mismatched id is a late reply to an op that
                # already timed out. Discarding it keeps a stale
                # result from being mistaken for this op's answer.
                continue
            if msg.get("ok"):
                return msg.get("result")
            raise RuntimeError(msg.get("error") or f"worker op '{op}' failed")
        raise RuntimeError(f"gemini web worker did not answer '{op}' within {timeout}s")

    def open(self):
        self._call("open", 180)

    def signed_in(self):
        return bool(self._call("signed_in", 180))

    def ask(self, prompt, timeout_s=300, model=None):
        return self._call("ask", max(1.0, float(timeout_s)), prompt=prompt, timeout_s=max(1.0, float(timeout_s) - 5), model=model)  # FIX-086: transport IS the budget; inner reserves 5s to report, never +120 past the cap

    # FIX-003/FIX-011 guard probes (Dec 15, 2026): the engine's
    # read-side guards run in this process, but the page lives in
    # the worker — these proxy the session's probe methods over the
    # same pipe as ask. A worker older than the ops answers with an
    # "unknown op" error; the engine treats that as unknown evidence
    # (diagnostics) or unverifiable mode (text mode), never as a
    # guessed value.
    def answer_diagnostics(self):
        try:
            return self._call("answer_diagnostics", 60) or {}
        except Exception:
            return {"generation_active": None, "finished_affordances": None}

    def _ensure_text_mode(self):
        try:
            return self._call("ensure_text_mode", 60)
        except Exception:
            return None

    def _start_fresh_conversation(self):
        return self._call("start_fresh_conversation", 60)

    def rollback_resends_used(self):
        try:
            return int(self._call("rollback_resends_used", 30) or 0)
        except Exception:
            return 0

    def login_page(self):
        return _RemoteLoginPage(self)

    def close(self):
        try:
            self._call("close", 10)
        except Exception:
            pass
        try:
            self._proc.terminate()
        except Exception:
            pass
        try:
            # Reap the child: an unreaped Popen gets polled again from
            # __del__ at interpreter exit, which on Windows can surface
            # as a noisy "handle is invalid" traceback after the worker
            # has already gone away cleanly.
            self._proc.wait(timeout=5)
        except Exception:
            pass


class _DaemonSession:
    """Session proxy for the RESIDENT worker daemon (Dec 2, 2026): the
    real Playwright session lives in a long-lived gemini_web_worker.py
    daemon serving a Unix socket; panel processes attach per op and the
    browser — and with it the signed-in session — survives panel-process
    restarts. Same interface the engine uses on _WorkerSession, plus the
    same _call() the login-page proxy needs. close() is deliberately a
    no-op here: a panel process ending must not end the session (the
    daemon's own 'shutdown' op is the explicit stop).

    Why: on the proot Android installs a session registered by one
    browser process is invalidated by Google when a different browser
    process presents it (verified live, Dec 2 2026 — cookies reach disk
    and decrypt fine; the server expires exactly the session cookies).
    One resident browser removes the process-change trigger entirely.
    The daemon is spawned on first use (under a file lock, so parallel
    panel processes cannot double-spawn) via the same worker command
    the stdio failsafe uses, extended with --serve-socket."""

    def __init__(self, command, socket_path, log, owner=None):
        self.command = command
        self.socket_path = socket_path
        self.log = log
        self.owner = owner  # su_user route: the socket dir must belong to
        # the worker's user, or the worker cannot bind its socket in it
        self._seq = 0

    # -- transport ---------------------------------------------------------
    def _connect(self, timeout):
        import socket as socket_mod

        sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.socket_path)
        return sock

    def _roundtrip(self, payload, timeout):
        import socket as socket_mod

        deadline = time.time() + timeout
        with self._connect(timeout) as sock:
            sock.sendall(payload)
            buf = b""
            while b"\n" not in buf:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RuntimeError("gemini worker daemon did not answer in time")
                sock.settimeout(remaining)
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                # A reply past this cap is a garbled stream, not an
                # answer: fail instead of buffering without bound
                # while waiting for a newline that may never come.
                # (The worker enforces the same cap on requests.)
                if len(buf) > 32 * 1024 * 1024:
                    raise RuntimeError("gemini worker daemon reply too large")
        line = buf.split(b"\n", 1)[0]
        return json.loads(line.decode("utf-8"))

    def _call(self, op, timeout=120, retry=True, **kw):
        # retry re-sends the op once after _ensure_daemon() — right
        # for read-only ops when the daemon died between calls, wrong
        # for ops with side effects: a timed-out ask is usually still
        # running in the daemon (its two rounds can outlast the call
        # window), and re-sending queues a duplicate ask behind it
        # while the caller waits a second full window (verified live
        # on the Laptop VM guest, Dec 2 2026: one panel ask, two
        # daemon asks, 852 s, reported "unreachable" against a healthy
        # daemon). Side-effecting ops pass retry=False and surface the
        # timeout honestly.
        self._seq += 1
        rid = self._seq
        payload = (json.dumps({"id": rid, "op": op, **kw}) + "\n").encode("utf-8")
        last_exc = None
        for attempt in (1, 2) if retry else (1,):
            try:
                msg = self._roundtrip(payload, timeout)
            except (OSError, ValueError) as exc:
                last_exc = exc
                if attempt == 1:
                    self._ensure_daemon()
                    continue
                raise RuntimeError(f"gemini worker daemon is unreachable: {exc}")
            if msg.get("id") != rid:
                raise RuntimeError("gemini worker daemon replied out of turn")
            if msg.get("ok"):
                return msg.get("result")
            raise RuntimeError(msg.get("error") or f"daemon op '{op}' failed")
        raise RuntimeError(f"gemini worker daemon is unreachable: {last_exc}")

    def _daemon_alive(self):
        try:
            with self._connect(2):
                return True
        except OSError:
            return False

    def _ensure_daemon(self):
        """Spawn the daemon if none answers on the socket. A lock file
        next to the socket serializes the check-and-spawn across panel
        processes; a stale socket file is swept before binding."""
        if self._daemon_alive():
            return
        lock_path = self.socket_path + ".lock"
        sock_dir = os.path.dirname(self.socket_path)
        os.makedirs(sock_dir, exist_ok=True)
        if self.owner:
            try:
                shutil.chown(sock_dir, user=self.owner)
            except (OSError, LookupError):
                pass
        lock_fh = open(lock_path, "a+")
        try:
            import fcntl

            fcntl.flock(lock_fh, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        try:
            if self._daemon_alive():
                return
            if os.path.exists(self.socket_path):
                try:
                    os.unlink(self.socket_path)
                except OSError:
                    pass
            log_path = self.socket_path + ".log"
            try:
                log_fh = open(log_path, "ab")
            except OSError:
                log_fh = subprocess.DEVNULL
            self.log(f"gemini-browser: starting resident worker daemon on {self.socket_path} "
                     f"(log: {log_path})")
            subprocess.Popen(
                self.command, stdin=subprocess.DEVNULL, stdout=log_fh,
                stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
            deadline = time.time() + 90
            while time.time() < deadline:
                if self._daemon_alive():
                    return
                time.sleep(0.5)
            raise RuntimeError(
                f"gemini worker daemon did not come up on {self.socket_path} within 90s "
                f"(see {log_path})")
        finally:
            try:
                import fcntl

                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            lock_fh.close()

    # -- session interface ---------------------------------------------------
    def open(self):
        self._call("open", 180)

    def signed_in(self):
        return bool(self._call("signed_in", 180))

    def ask(self, prompt, timeout_s=300, model=None):
        return self._call("ask", max(1.0, float(timeout_s)), retry=False, prompt=prompt, timeout_s=max(1.0, float(timeout_s) - 5), model=model)  # FIX-086: see _WorkerSession.ask

    # FIX-003/FIX-011 guard probes (Dec 15, 2026): same proxy set as
    # _WorkerSession. start_fresh_conversation is side-effecting, so
    # it passes retry=False like ask: re-sending a timed-out reset
    # could navigate twice and the caller would not know which
    # conversation it landed in.
    def answer_diagnostics(self):
        try:
            return self._call("answer_diagnostics", 60) or {}
        except Exception:
            return {"generation_active": None, "finished_affordances": None}

    def _ensure_text_mode(self):
        try:
            return self._call("ensure_text_mode", 60)
        except Exception:
            return None

    def _start_fresh_conversation(self):
        return self._call("start_fresh_conversation", 60, retry=False)

    def rollback_resends_used(self):
        try:
            return int(self._call("rollback_resends_used", 30) or 0)
        except Exception:
            return 0

    def login_page(self):
        return _RemoteLoginPage(self)

    def close(self):
        # Deliberately NOT forwarded: the daemon (and its browser, and
        # the session) outlives any one panel process by design.
        pass

    def shutdown(self):
        try:
            self._call("shutdown", 15)
        except Exception:
            pass


def create_session(browser_cfg, log):
    """Session factory (module-level so offline tests can substitute a
    fake). Raises ImportError when Playwright is not installed here.

    Backend selection (Dec 14, 2026): the browser config's 'backend'
    key — "playwright" unless the install explicitly names
    "marionette", in which case the session is the Firefox/Marionette
    one (gemini_marionette.py) built from the 'marionette' sub-config
    (host/port). The Marionette session needs no profile guard: it
    adopts the already-running route Firefox and its prepared
    profile, and launches nothing itself."""
    if str(browser_cfg.get("backend") or "playwright").strip().lower() == "marionette":
        from .gemini_marionette import MarionetteGeminiSession

        return MarionetteGeminiSession(browser_cfg.get("marionette") or {}, log=log)
    from .gemini_web import PlaywrightGeminiSession

    return PlaywrightGeminiSession(
        # Resolution goes through the dedicated-profile guard (Samuel's
        # rule, Dec 6 2026): the configured seat profile is validated —
        # a config naming the browser's default profile raises instead
        # of launching into the owner's own browser state — and created
        # if the panel has not made it yet.
        profile_dir=resolve_dedicated_profile(
            browser_cfg.get("profile_dir") or "~/.config/the-operator/gemini-profile"),
        headless=bool(browser_cfg.get("headless", False)),
        env=browser_cfg.get("env") or {},
        log=log,
        executable_path=browser_cfg.get("executable_path"),
    )


class GeminiBrowserEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.browser_cfg = cfg.get("browser") or {}
        # Browser backend: "playwright" unless the install's config
        # explicitly selects "marionette" (see the module docstring).
        # Read once at construction — a running engine never swaps
        # backends mid-life, the same way the Perplexity engine reads
        # its backend.
        self.backend = str(self.browser_cfg.get("backend") or "playwright").strip().lower()
        self._session = None
        self._unavailable_reason = None
        self._lock = threading.RLock()
        # Launch route: {"kind": "standard"} or a worker failsafe route
        # ({"kind": "su_user", "user": ..., "home": ...} or
        # {"kind": "worker_command", "command": [...]}), adopted from the
        # cached state file when one exists — the same pattern as the
        # Perplexity failsafe.
        self._route = {"kind": "standard"}
        self._failsafe_tried = False
        self._adopt_cached_route()
        if self.backend == "marionette":
            # The cached route (if any) belongs to the
            # Playwright/Chromium backend's launch machinery; on the
            # Marionette backend there is no launch route at all —
            # the session adopts the running route Firefox (see
            # _get_session) — so a stale cache must not leak its
            # "failsafe" wording into this backend's results.
            self._route = {"kind": "standard"}

    # -- failsafe route state --------------------------------------------------
    def _state_path(self):
        return self.browser_cfg.get("route_state_file") or _STATE_FILE

    def _adopt_cached_route(self):
        try:
            with open(self._state_path(), encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            return
        kind = state.get("route")
        if kind == "worker_command" and state.get("command"):
            self._route = {"kind": "worker_command", "command": list(state["command"])}
            self.log("gemini-browser: using cached worker failsafe route from "
                     + self._state_path())
        elif kind == "su_user" and state.get("user"):
            try:
                import pwd

                home = pwd.getpwnam(state["user"]).pw_dir
            except Exception:
                return
            self._route = {"kind": "su_user", "user": state["user"], "home": home}
            self.log(f"gemini-browser: using cached non-root-user failsafe route "
                     f"(browser runs as '{state['user']}') from {self._state_path()}")

    def _save_route_state(self):
        try:
            state = {"route": self._route["kind"]}
            if self._route["kind"] == "su_user":
                state["user"] = self._route.get("user")
                state["home"] = self._route.get("home")
            elif self._route["kind"] == "worker_command":
                state["command"] = self._route.get("command")
            with open(self._state_path(), "w", encoding="utf-8") as fh:
                json.dump(state, fh)
        except OSError as exc:
            self.log(f"gemini-browser: could not write route state file: {exc}")

    def _route_label(self):
        if self.backend == "marionette":
            # A Firefox-served result says so, like the failsafe's
            # results say so: the comparative record Samuel is
            # building (Firefox vs Chrome) is only readable if the
            # route is on every result.
            return "marionette"
        return "browser" if self._route["kind"] == "standard" else "failsafe:browser"

    def _daemon_socket_path(self, route):
        """Where the resident worker daemon listens. Config override
        'worker_socket' wins; the su_user route parks it directly in
        the worker user's home (owner-only, not shared /tmp — the
        panel-consulted placement); other worker routes park it next
        to the route state file.

        The short home-root name is load-bearing, not cosmetic: on the
        proot Android installs the daemon's socket path is translated
        to the host path (Termux rootfs prefix + guest path) before
        bind(), and a Unix socket path must fit the 108-byte sun_path
        limit. The rootfs prefix alone is ~77 bytes, so the original
        <home>/.config/the-operator/gemini-worker.sock (~132 bytes
        translated) overflowed it — proot accepted the bind yet the
        socket landed nowhere a second process could reach, and every
        cross-process attach failed with FileNotFoundError (verified
        live on the S24, Dec 2 2026). <home>/gw.sock translates to
        ~98 bytes and binds as a real, connectable socket file."""
        cfg = self.browser_cfg
        if cfg.get("worker_socket"):
            return os.path.expandvars(os.path.expanduser(str(cfg["worker_socket"])))
        if route.get("kind") == "su_user" and route.get("home"):
            return os.path.join(route["home"], "gw.sock")
        return os.path.join(os.path.dirname(self._state_path()), ".gemini-worker.sock")

    def _worker_command(self, route_user=None, serve_socket=None):
        """(command, route_dict) for the worker failsafe, or None when no
        worker route is available on this machine. serve_socket switches
        the worker into its resident daemon mode."""
        cfg = self.browser_cfg
        if cfg.get("worker_command"):
            base = [str(part) for part in cfg["worker_command"]]
            command = base + ["--serve-socket", serve_socket] if serve_socket else base
            # The persisted route keeps the BASE command: a cached route
            # must never smuggle daemon mode into a stdio spawn.
            return command, {"kind": "worker_command", "command": base}
        user = route_user or cfg.get("worker_user") or _find_worker_user()
        if not user:
            return None
        try:
            import pwd

            home = pwd.getpwnam(user).pw_dir
        except Exception:
            return None
        profile = cfg.get("profile_dir") or f"{home}/.config/the-operator/gemini-profile"
        # Validate (do NOT create) here: on the su route the worker —
        # running as the worker user — creates the dir itself at
        # session open; the engine running as another user must not
        # pre-create it with the wrong ownership. The assertion still
        # fails closed on an empty value or the browser's default
        # profile, so a bad config can never hand the worker a profile
        # that would land in the owner's main browser profile.
        profile = assert_dedicated_profile(profile)
        parts = [shutil.which("python3") or "/usr/bin/python3", _WORKER,
                 "--profile", profile]
        if cfg.get("headless"):
            parts.append("--headless")
        exe = cfg.get("executable_path") or shutil.which("chromium") \
            or shutil.which("google-chrome") or shutil.which("chromium-browser")
        if exe:
            parts += ["--executable-path", exe]
        if serve_socket:
            parts += ["--serve-socket", serve_socket]
        inner = " ".join(shlex.quote(part) for part in parts)
        if not cfg.get("headless"):
            display = (cfg.get("env") or {}).get("DISPLAY") or ":99"
            inner = f"DISPLAY={shlex.quote(display)} {inner}"
        return ["su", user, "-c", inner], {"kind": "su_user", "user": user, "home": home}

    def _daemon_enabled(self):
        return bool(self.browser_cfg.get("worker_daemon"))

    def _start_worker_session(self):
        route_user = self._route.get("user") if self._route["kind"] == "su_user" else None
        got = self._worker_command(route_user)
        if got is None:
            return None
        command, route = got
        if self._daemon_enabled():
            socket_path = self._daemon_socket_path(route)
            got = self._worker_command(route_user, serve_socket=socket_path)
            if got is None:
                return None
            command, route = got
            owner = route.get("user") if route.get("kind") == "su_user" else None
            session = _DaemonSession(command, socket_path, self.log, owner=owner)
            session.open()
            self._route = route
            return session
        session = _WorkerSession(command, self.log)
        session.open()
        self._route = route
        return session

    def _engage_failsafe(self, reason):
        """Switch to the worker route after a launch-death. Returns True
        when a worker session is live. Keyed ONLY to the launch-death
        signature — callers check browser_launch_died() before calling."""
        if self._failsafe_tried or self._route["kind"] != "standard":
            return False
        self._failsafe_tried = True
        self.log(f"gemini-browser: browser died at launch ({reason[:160]}); "
                 "trying the non-root-user worker failsafe")
        try:
            session = self._start_worker_session()
        except Exception as exc:
            self.log(f"gemini-browser: worker failsafe could not start: {exc}")
            return False
        if session is None:
            self.log("gemini-browser: no worker route available on this machine")
            return False
        self._session = session
        self._save_route_state()
        self.log(f"gemini-browser: worker failsafe engaged (route: {self._route['kind']})")
        return True

    # -- session management --------------------------------------------------
    def _get_session(self):
        if self.backend == "marionette":
            # The Marionette backend's whole session story: adopt the
            # already-running route Firefox through the factory. The
            # worker/daemon routes and the launch-death failsafe
            # below exist for a browser this process LAUNCHES; this
            # backend launches nothing, so none of that machinery may
            # engage — a cached worker route or a daemon setting in
            # the same config is simply not this backend's business.
            if self._session is not None:
                return self._session
            if self._unavailable_reason is not None:
                raise RuntimeError(self._unavailable_reason)
            # A transport failure here (the route Firefox is not up,
            # or its Marionette endpoint is gone) propagates AS
            # MarionetteUnavailable: status()/ask()/login() map that
            # type to their 'unavailable' shapes, and nothing is
            # latched — the route may come up later, and the next
            # call must be free to find it (the Perplexity backend's
            # drop-and-retry discipline, not the Playwright-missing
            # case's permanent _unavailable_reason).
            session = create_session(self.browser_cfg, self.log)
            session.open()
            self._session = session
            return session
        if self._session is not None:
            return self._session
        if self._unavailable_reason is not None:
            raise RuntimeError(self._unavailable_reason)
        if self._route["kind"] != "standard":
            session = self._start_worker_session()
            if session is None:
                raise RuntimeError("cached Gemini worker failsafe route is not usable")
            self._session = session
            return session
        if self._daemon_enabled():
            # Daemon mode (the proot installs): go straight to the
            # resident worker instead of a per-process browser, whose
            # session Google would invalidate at the next process change.
            try:
                session = self._start_worker_session()
            except Exception as exc:
                self.log(f"gemini-browser: resident worker daemon unavailable ({exc}); "
                         "falling back to a per-process browser")
                session = None
            if session is not None:
                self._session = session
                self._save_route_state()
                return session
        try:
            session = create_session(self.browser_cfg, self.log)
            session.open()
        except ImportError:
            self._unavailable_reason = (
                "Playwright is not installed on this machine, so the Gemini browser route "
                "cannot run here (the API route is unaffected)"
            )
            raise RuntimeError(self._unavailable_reason)
        except Exception as exc:
            if browser_launch_died(str(exc)) and self._engage_failsafe(str(exc)):
                return self._session
            raise
        self._session = session
        return session

    def _launch_note(self, exc):
        text = str(exc)
        if browser_launch_died(text):
            return (
                f"the browser died at launch (the known launch-death signature): {text[:200]}. "
                "The non-root-user worker failsafe could not run it on this device either — "
                "the API route is unaffected"
            )
        return f"browser session failed: {text[:240]}"

    # -- FIX-010 session-failure classification (Dec 15, 2026) ---------

    def _classify_session_failure(self, exc):
        """Classify a session-establishment failure for the record.

        Returns (failure, holder): failure is a seat-taxonomy value,
        or None for the generic error path; holder carries contention
        metadata for seat_busy. Two families must never be recorded
        as plain seat errors (the Dec 14, 2026 incident recorded both
        as answer failures):

        * An orphaned Chromium holding the seat's profile
          (ProfileInUseError) is CONTENTION — seat_busy, with the
          orphan's PIDs as the holder. The seat lock cannot see this
          holder (its driver is dead; the lock already released).
        * The sync-in-asyncio failure — this sync-API session
          invoked from a running asyncio loop — is INFRASTRUCTURE:
          seat_infra_error. The engine logs the full traceback for
          this family (see _log_failure_traceback): the research
          flagged the sync-fallback causal account as plausible,
          not proven, and the traceback is the proof artifact.

        Matching is by type for the in-process route and by message
        marker for the worker routes, whose errors cross the process
        boundary as strings. Neither family's message carries the
        launch-death signature, so neither can engage the browser
        failsafe — that detector stays keyed to its signature only.
        """
        text = str(exc)
        if isinstance(exc, ProfileInUseError):
            return "seat_busy", {"orphan_browser_pids": [h.get("pid") for h in exc.holders],
                                 "profile_dir": exc.profile_dir}
        if "already held by live browser process" in text:
            return "seat_busy", {"orphan_browser": text[:240]}
        if isinstance(exc, (SyncInAsyncContextError, SyncPlaywrightAlreadyActiveError)) or (
            "sync api" in text.lower() and "asyncio loop" in text.lower()
        ) or "playwright-guard capture" in text.lower():
            # FIX-010: both guard errors are infra errors, never seat
            # answer failures — B1 (caller brought a loop) and B2 (an
            # earlier start on the thread was never stopped) alike.
            # The capture marker covers the worker routes, where the
            # guard's errors cross the process boundary as strings and
            # the B2 message does not contain the sync/async phrase
            # pair the older marker keys on.
            return "seat_infra_error", None
        return None, None

    def _log_failure_traceback(self, exc):
        """Log the active exception's full traceback, line by line.

        Instrumentation, not decoration: session failures were
        historically stringified at this layer, which threw away
        exactly the evidence needed to prove how a failure arose
        (the FIX-010 sync-in-async chain was debated for a full
        research round because no traceback existed). The seat log
        is the diagnostic record; a traceback there costs lines and
        saves a research round."""
        try:
            for line in traceback.format_exc().rstrip().splitlines():
                self.log(f"gemini-browser: traceback: {line}")
        except Exception:
            self.log(f"gemini-browser: traceback unavailable for {exc!r}")

    # -- guarded re-login fallback ---------------------------------------------
    def _relogin_guard(self):
        """The guarded break-glass re-login fallback for THIS install,
        or None when the install does not opt in (browser config
        'relogin_fallback': true — off by default, so installs that
        never opted in behave exactly as before this feature existed).

        State placement mirrors the route state file's: the guard's
        state sits beside it (override: 'relogin_state_file'), because
        the cooldown is a property of the install, not of any one
        panel process. The lifecycle log is the worker's own — beside
        the DAEMON's profile — so the fallback's records land in the
        same history as the worker's browser_close records. On a
        su_user route the daemon's profile is the worker user's
        (run-gemini-worker.sh's convention, and _worker_command's own
        fallback): the config's profile_dir on those installs expands
        {HOME} for the PANEL process (root), a directory the resident
        daemon never used, so the route home wins there. The cooldown
        floor (60 minutes) is enforced inside ReloginGuard;
        'relogin_cooldown_s' may only lengthen it."""
        if not self.browser_cfg.get("relogin_fallback"):
            return None
        state_path = self.browser_cfg.get("relogin_state_file") or os.path.join(
            os.path.dirname(self._state_path()), ".gemini_relogin.json")
        profile = None
        if self._route.get("kind") == "su_user" and self._route.get("home"):
            profile = os.path.join(self._route["home"], ".config", "the-operator", "gemini-profile")
        if not profile:
            profile = self.browser_cfg.get("profile_dir")
        if not profile:
            profile = "~/.config/the-operator/gemini-profile"
        lifecycle_path = os.path.join(
            os.path.dirname(os.path.expandvars(os.path.expanduser(str(profile)))),
            "worker-lifecycle.jsonl")
        try:
            cooldown = int(self.browser_cfg.get("relogin_cooldown_s") or 3600)
        except (TypeError, ValueError):
            cooldown = 3600
        return ReloginGuard(state_path, lifecycle_path=lifecycle_path,
                            log=self.log, cooldown_s=cooldown)

    def _run_relogin_fallback(self, guard, session):
        """One pass through the guard, called from status() with the
        session already probed signed out once. Preflight first: an
        attempt may only be SPENT when the config-driven login can
        actually run unattended — with no registered credentials (or
        the Google-login switch off, or an unreadable credentials
        file) nothing could reach Google anyway, so the guard records
        the block and raises its alert WITHOUT consuming the attempt;
        Samuel hears about a fallback that cannot protect him instead
        of discovering it after a retirement. Returns the guard's
        result dict."""
        try:
            settings = load_credentials(self.log)["gemini"]
        except CredentialsError as exc:
            return guard.note_blocked("credentials_unreadable", str(exc))
        if not settings.has_credentials:
            return guard.note_blocked(
                "no_credentials",
                "no Gemini username/password is registered in credentials.conf, "
                "so the guarded re-login fallback has nothing to sign in with")
        if not settings.use_login_with_google:
            return guard.note_blocked(
                "google_login_off",
                "credentials.conf has 'Use Login with Google' off for Gemini, "
                "which the automated login flow requires")

        def confirm_signed_out():
            # The guard's second independent probe: status()'s probe
            # was the first. A probe ERROR is not evidence of a
            # retirement — it is a transient, and spends nothing.
            try:
                return not session.signed_in()
            except Exception:
                return False

        def run_login():
            result = self.login()
            if result.get("status") == "ok":
                # The flow's own completion check is this session's
                # signed_in probe, but re-probe once here so a
                # 'success' is never recorded for a seat that already
                # reads signed out again — an instant re-retirement
                # is a failed recovery, and the record must say so.
                try:
                    if not session.signed_in():
                        return {"status": "error",
                                "detail": "the re-login flow completed but the seat "
                                          "still reads signed out"}
                except Exception:
                    pass
            return result

        return guard.attempt(confirm_signed_out, run_login)

    # -- status ----------------------------------------------------------------
    def status(self):
        started = time.time()
        with self._lock:
            try:
                session = self._get_session()
                signed = session.signed_in()
            except Exception as exc:
                if isinstance(exc, MarionetteUnavailable):
                    # The Firefox route's transport died (at open, or
                    # mid-probe). Mapped in Marionette's own terms to
                    # this adapter's 'unavailable' — never into the
                    # launch-death failsafe below, which keys on a
                    # Chromium signature this error cannot carry.
                    return {"engine": ENGINE, "state": "unavailable",
                            "detail": f"Firefox/Marionette backend unreachable: {exc}",
                            "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
                if self._unavailable_reason is not None:
                    return {"engine": ENGINE, "state": "unavailable", "detail": self._unavailable_reason,
                            "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
                # FIX-010: as in ask() — an orphaned browser on the
                # profile and the sync-in-asyncio failure carry their
                # taxonomy values in the status record too, so a
                # health check never reports contention as breakage.
                failure, holder = self._classify_session_failure(exc)
                if failure is not None:
                    if failure == "seat_infra_error":
                        self._log_failure_traceback(exc)
                    out = {"engine": ENGINE, "state": "error", "detail": self._launch_note(exc),
                           "failure": failure,
                           "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
                    if holder:
                        out["holder"] = holder
                    return out
                if browser_launch_died(str(exc)) and self._engage_failsafe(str(exc)):
                    return self.status()
                return {"engine": ENGINE, "state": "error", "detail": self._launch_note(exc),
                        "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
        guard = self._relogin_guard()
        if signed:
            view = guard.note_recovered() if guard is not None else {}
            detail = "signed-in Gemini web session present (browser route)"
            if self._route["kind"] != "standard":
                detail += " (via the non-root-user worker failsafe)"
            out = {"engine": ENGINE, "state": "ready", "detail": detail,
                   "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
            if view:
                out["relogin_fallback"] = view
            return out
        # Signed out. On an opted-in install this health check is the
        # fallback's trigger: the guard confirms the sign-out with a
        # second probe, honors the persisted cooldown, and spends at
        # most one config-driven re-login. A successful recovery makes
        # THIS status call report the seat ready — the health check
        # found the seat down and the record shows what fixed it.
        fallback_result = None
        if guard is not None:
            with self._lock:
                try:
                    fallback_result = self._run_relogin_fallback(guard, session)
                except Exception as exc:  # noqa: BLE001 - the fallback must never take down the status it serves
                    self.log(f"gemini-browser: re-login fallback raised unexpectedly: {exc}")
                    fallback_result = None
            if fallback_result and fallback_result.get("outcome") == "success":
                with self._lock:
                    try:
                        signed = bool(session.signed_in())
                    except Exception:
                        signed = False
                if signed:
                    detail = ("signed-in Gemini web session present (browser route) — "
                              "recovered by the guarded re-login fallback after a "
                              "confirmed sign-out")
                    if self._route["kind"] != "standard":
                        detail += " (via the non-root-user worker failsafe)"
                    out = {"engine": ENGINE, "state": "ready", "detail": detail,
                           "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}
                    view = guard.status_view()
                    if view:
                        out["relogin_fallback"] = view
                    return out
        detail = ("no signed-in Gemini web session in the panel's browser profile — "
                  "sign in with `panel.py login gemini` (supervised) or in the profile's "
                  "browser window; sign-in is the owner's manual step")
        out = {
            "engine": ENGINE,
            "state": "needs_signin",
            "detail": detail,
            "elapsed_s": round(time.time() - started, 2),
            "route": self._route_label(),
        }
        if guard is not None:
            view = guard.status_view()
            if view:
                out["relogin_fallback"] = view
                if view.get("alert"):
                    # The alert must reach even detail-only readers of
                    # this status (the liveness annotation carries the
                    # detail line), not just readers of the structured
                    # key — an alert nobody sees is not an alert.
                    reason = view.get("alert_reason") or view.get("last_outcome") or "unknown"
                    out["detail"] = detail + (
                        f" [guarded re-login fallback ALERT: {reason} — the seat "
                        "needs Samuel; see the relogin_fallback status block]")
        return out

    # -- ask ---------------------------------------------------------------------
    def _session_rollback_used(self, session):
        """Rollback re-sends the session reports for its latest ask.

        The value is deliberately read defensively: direct sessions
        expose the counter, remote worker/daemon proxies may expose
        it through their protocol, and test doubles may not model it
        at all. An absent counter is treated as zero rather than
        allowed to disable the guard — the guard's own retry count
        still bounds this layer, and the session retains its own
        internal cap on every individual ask.
        """
        # Remote proxies expose the counter as a method (the value
        # lives in the worker process); direct sessions carry it as
        # an attribute. Either shape is read the same way here.
        method = getattr(session, "rollback_resends_used", None)
        if callable(method):
            try:
                return max(0, int(method() or 0))
            except MarionetteUnavailable:
                raise
            except Exception:
                return 0
        try:
            return max(0, int(getattr(session, "_rollback_resends_used", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _session_diagnostics(self, session):
        """Best-effort completion evidence from a session.

        Direct sessions implement answer_diagnostics(); remote and
        Marionette sessions may add the same method later. Unknown
        evidence stays None. It must never be coerced to False: the
        FIX-011 rule distinguishes "verified finished" from "could
        not tell", and treating a transport limitation as a failed
        completion test would manufacture stub verdicts.
        """
        method = getattr(session, "answer_diagnostics", None)
        if not callable(method):
            return {"generation_active": None, "finished_affordances": None,
                    "provenance": None}
        try:
            diag = method() or {}
        except MarionetteUnavailable:
            # Transport death is the caller's 'unavailable' outcome,
            # not missing evidence: a dead route must not be read as
            # an unfinished answer or an unverifiable mode.
            raise
        except Exception as exc:
            self.log(f"gemini-browser: answer diagnostics unavailable: {exc}")
            return {"generation_active": None, "finished_affordances": None,
                    "provenance": None}
        return {
            "generation_active": diag.get("generation_active"),
            "finished_affordances": diag.get("finished_affordances"),
            "provenance": diag.get("provenance"),
        }

    def _session_text_mode(self, session):
        """The session's plain-text-mode verdict, or None when the
        session cannot run the probe. For Hydrogen this distinction
        is load-bearing: FIX-011 permits a reset-and-retry only when
        text mode can actually be verified, so an old remote worker
        without the probe must not be treated as verified."""
        method = getattr(session, "_ensure_text_mode", None)
        if not callable(method):
            return None
        try:
            return method()
        except MarionetteUnavailable:
            raise
        except Exception as exc:
            self.log(f"gemini-browser: text-mode verification unavailable: {exc}")
            return None

    def _guarded_ask(self, session, prompt, timeout_s, selection, started,
                     delivery="inline", expected_tokens=()):
        """Ask once through the FIX-003/FIX-011 read-side guards.

        Why this wrapper exists: session.ask() can faithfully return
        page text that is not the model's answer — a generic Neon
        defection (FIX-003) or a Hydrogen image-pipeline status label
        (FIX-011). Returning either as status "ok" poisons the panel
        record. This wrapper classifies every non-empty answer before
        the engine is allowed to call it an answer.

        Retry accounting is intentionally conservative and visible in
        the result. Guard retries share the nominal two-resend budget
        with rollback: before a guard retry, the allowance is
        reduced by both guard retries already used and the rollback
        count reported by the just-finished session ask. A Tier-1
        retry changes delivery shape when the original was uploaded
        (upload -> inline) because occurrence #7 proved the identical
        consult could defect with an upload and answer fully inline.
        The browser session's own ask API is text-only, so "inline"
        is the only shape it can actually send; the result records
        the shape change rather than pretending an upload was resent.

        Hydrogen gets a pre-send text-mode check on every attempt.
        If an image tool mode cannot be verified, the ask fails
        before submission. A detected stub gets at most one
        reset-and-retry, in a fresh conversation, and only when text
        mode verifies. Exhausted or unretryable stubs return
        failure="seat_ui_stub" with answer=None; Panel maps that
        specific failure to its no_answer round status.

        Refusals are never retried. Tier-2 suspicious-short answers
        are returned with substance_gate="suspicious_short" so the
        driver can refuse to count them as a vote without discarding
        the evidence of what the seat said.
        """
        is_hydrogen = isinstance(selection, str) and selection.startswith("hydrogen")
        current_delivery = str(delivery or "inline").lower()
        # FIX-086: guard retries share the ask's ONE deadline.  Each
        # retry used to receive the full timeout_s again, so a stub or
        # defection retry could triple a seat's stated cap (Neon:
        # 120s cap, 228.47s elapsed, live).
        ask_deadline = time.monotonic() + float(timeout_s)
        guard_retries_used = 0
        stub_retries_used = 0
        delivery_retried = False

        while True:
            if is_hydrogen:
                text_mode = self._session_text_mode(session)
                if text_mode is not True:
                    res = response(
                        ENGINE, "error",
                        error=("Gemini Hydrogen plain-text mode could not be "
                               "verified before submission; the ask was not sent"),
                        started=started)
                    res["failure"] = "seat_ui_stub"
                    res["panel_status"] = "no_answer"
                    res["guard"] = {
                        "verdict": "text_mode_unverified",
                        "text_mode": text_mode,
                        "guard_retries_used": guard_retries_used,
                        "stub_retries_used": stub_retries_used,
                    }
                    res["route"] = self._route_label()
                    return res

            remaining = ask_deadline - time.monotonic()
            if remaining <= 2:
                res = response(
                    ENGINE, "error",
                    error=(f"Gemini web ask deadline spent ({timeout_s}s total, "
                           "phase: guard retry) before another attempt"),
                    started=started)
                res["failure"] = "seat_deadline_exceeded"
                res["route"] = self._route_label()
                return res
            answer = session.ask(prompt, timeout_s=remaining, model=selection)
            rollback_used = self._session_rollback_used(session)
            answer = (answer or "").strip()
            if not answer:
                res = response(
                    ENGINE, "error",
                    error=("Gemini web returned no answer (its page structure "
                           "may have changed, or the session expired)"),
                    started=started)
                res["failure"] = "seat_no_answer"
                res["route"] = self._route_label()
                return res

            # FIX-011 runs before the generic defection classifier on
            # Hydrogen: the incident text is a UI status label, not a
            # model refusal/defection, and it has its own accounting.
            # Non-Hydrogen seats get the text-only classification for
            # the padded-label WARNING only: expanding stub REJECTION
            # beyond Hydrogen was never decided, but a warning the
            # driver can see should not depend on which model ran.
            stub = None if is_hydrogen else classify_ui_stub(answer)
            if is_hydrogen:
                diag = self._session_diagnostics(session)
                stub = classify_ui_stub(
                    answer,
                    generation_active=diag.get("generation_active"),
                    finished_affordances=diag.get("finished_affordances"),
                    provenance=diag.get("provenance"))
                if stub["stub"]:
                    budget_left = 2 - guard_retries_used - rollback_used
                    can_retry = stub_retries_used < 1 and budget_left > 0
                    self.log(
                        "gemini-browser: Hydrogen UI stub detected "
                        f"(basis={','.join(stub['basis']) or 'unknown'}; "
                        f"answer={answer!r}; retry={'yes' if can_retry else 'no'})")
                    if can_retry:
                        # The retry is allowed only in a genuinely
                        # fresh conversation and only after text mode
                        # verifies there. A session that cannot reset
                        # or cannot verify mode does not get a retry
                        # in the contaminated state.
                        reset = getattr(session, "_start_fresh_conversation", None)
                        if callable(reset):
                            try:
                                reset()
                            except Exception as exc:
                                self.log(f"gemini-browser: Hydrogen stub reset failed: {exc}")
                                can_retry = False
                        else:
                            can_retry = False
                        if can_retry and self._session_text_mode(session) is True:
                            guard_retries_used += 1
                            stub_retries_used += 1
                            continue
                    res = response(
                        ENGINE, "error",
                        error=("Gemini Hydrogen returned an image-UI status "
                               "stub instead of a completed answer: "
                               f"{answer!r} (basis: {', '.join(stub['basis'])})"),
                        started=started)
                    res["failure"] = "seat_ui_stub"
                    res["panel_status"] = "no_answer"
                    res["guard"] = {
                        "verdict": "seat_ui_stub",
                        "basis": stub["basis"],
                        "diagnostics": diag,
                        "guard_retries_used": guard_retries_used,
                        "stub_retries_used": stub_retries_used,
                        "rollback_resends_used": rollback_used,
                    }
                    res["route"] = self._route_label()
                    return res

            verdict = classify_gemini_answer(
                answer, prompt, expected_tokens=expected_tokens)
            if verdict["verdict"] == "refusal" or looks_like_refusal(answer):
                res = response(ENGINE, "refused", answer=answer, started=started)
                res["failure"] = "seat_refusal"
                res["guard"] = verdict
                res["route"] = self._route_label()
                return res

            if verdict["verdict"] == "tier1_defection":
                budget_left = 2 - guard_retries_used - rollback_used
                self.log(
                    "gemini-browser: Tier-1 defection detected "
                    f"(length={verdict['length']}, overlap={verdict['overlap']:.3f}, "
                    f"delivery={current_delivery}, budget_left={budget_left})")
                if budget_left > 0:
                    # The original turn plainly posted: the defection
                    # itself is the posted turn's answer. That is the
                    # pre-retry check available at this layer; an
                    # empty result is handled above as no-answer and
                    # never enters this retry path.
                    guard_retries_used += 1
                    if current_delivery == "upload":
                        current_delivery = "inline"
                        delivery_retried = True
                    continue
                res = response(
                    ENGINE, "error",
                    error=("Gemini returned a generic defection instead of "
                           "an answer after the shared re-send budget was "
                           f"exhausted: {answer!r}"),
                    started=started)
                res["failure"] = "seat_error_boilerplate"
                res["guard"] = {
                    **verdict,
                    "guard_retries_used": guard_retries_used,
                    "rollback_resends_used": rollback_used,
                    "delivery": current_delivery,
                    "delivery_retried": delivery_retried,
                }
                res["route"] = self._route_label()
                return res

            status = "ok"
            res = response(ENGINE, status, answer=answer, started=started)
            if verdict["verdict"] == "tier2_suspicious":
                # Tier 2 is log/flag only at the seat. The answer is
                # preserved as evidence, but the flag is the contract
                # the consult driver uses for its minimum-substance
                # gate; silently treating it as an ordinary vote was
                # the failure mode FIX-003 was filed to prevent.
                res["substance_gate"] = "suspicious_short"
                self.log(
                    "gemini-browser: suspicious-short answer flagged "
                    f"(length={verdict['length']}, overlap={verdict['overlap']:.3f})")
            res["guard"] = {
                **verdict,
                "guard_retries_used": guard_retries_used,
                "rollback_resends_used": rollback_used,
                "delivery": current_delivery,
                "delivery_retried": delivery_retried,
            }
            if stub and stub.get("suspicious_padded_label"):
                # FIX-055 flag tier (Samuel, Dec 17, 2026): kept,
                # counted, and visibly warned -- never retried or
                # rejected on padding shape alone.
                res["suspicious_padded_label"] = True
                res["warning"] = padded_label_warning(stub["suspicious_basis"])
                res["guard"]["warning"] = res["warning"]
                self.log(
                    "gemini-browser: suspicious padded label flagged "
                    f"(basis={','.join(stub['suspicious_basis'])})")
            res["route"] = self._route_label()
            return res

    def ask(self, prompt, model=None, timeout_s=300, delivery="inline",
            expected_tokens=()):
        started = time.time()
        # Model selection (Dec 6, 2026; the picker mechanics live in
        # gemini_web — see MODEL_SELECTIONS there). An ask-level model
        # wins; the browser config's own "model" setting is the
        # default when the caller named none. What a value MEANS
        # depends on its shape:
        #   * one of the seven picker selections -> the session
        #     applies and verifies it in the mode picker before the
        #     prompt is sent, and a selection that cannot be applied
        #     or verified fails the ask loudly (ModelSelectionError
        #     out of the session, surfaced below like any ask error);
        #   * a selection-shaped value that resolves to nothing
        #     (a typo like "neon-hih") -> refused right here, for the
        #     same reason: silently falling back to the profile's
        #     leftover model is the failure this feature exists to
        #     prevent;
        #   * anything else is an API-route model name the panel
        #     handed to both routes — the web route keeps its
        #     historical behavior for those and ignores it (logged).
        # The config default is held to a stricter standard than an
        # ask-level value: in the browser section a model value can
        # only mean a picker selection, so a default that resolves to
        # nothing is a configuration error and is reported as one
        # instead of quietly asking the wrong model on every ask.
        selection = None
        effective = model
        from_config = False
        if effective is None:
            effective = self.browser_cfg.get("model")
            from_config = effective is not None
        if effective is not None:
            try:
                selection = resolve_model_selection(effective)
            except ValueError as exc:
                res = response(ENGINE, "error", error=f"gemini web model selection refused: {exc}", started=started)
                res["route"] = self._route_label()
                return res
            if selection is None:
                if from_config:
                    res = response(ENGINE, "error", error=(
                        f"the browser config's model {effective!r} is not a Gemini web model selection "
                        "(one of: auto, hydrogen-low, hydrogen-medium, hydrogen-high, "
                        "neon-low, neon-medium, neon-high) — fix or remove the browser "
                        "'model' setting in config.json"), started=started)
                    res["route"] = self._route_label()
                    return res
                self.log(f"gemini-browser: model {effective!r} is not a web picker selection; "
                         "the web route ignores it (it belongs to the API route)")
        with self._lock:
            try:
                session = self._get_session()
                if not session.signed_in():
                    res = response(ENGINE, "needs_signin", error="no signed-in Gemini web session — run `panel.py login gemini` (supervised); sign-in is the owner's manual step", started=started)
                    res["route"] = self._route_label()
                    return res
                return self._guarded_ask(
                    session, prompt, timeout_s, selection, started,
                    delivery=delivery, expected_tokens=expected_tokens)
            except Exception as exc:
                if isinstance(exc, MarionetteUnavailable):
                    # As in status(): the Firefox route's transport
                    # death is 'unavailable' in its own words, never a
                    # launch-death failsafe trigger.
                    res = response(ENGINE, "unavailable", error=f"Firefox/Marionette backend unreachable: {exc}", started=started)
                    res["route"] = self._route_label()
                    return res
                # FIX-010: contention (orphaned browser on the
                # profile) and the sync-in-asyncio infrastructure
                # failure are classified outcomes, not seat errors —
                # see _classify_session_failure. The infra family's
                # traceback is logged in full: it is the proof
                # artifact for the causal chain.
                failure, holder = self._classify_session_failure(exc)
                if failure is not None:
                    if failure == "seat_infra_error":
                        self._log_failure_traceback(exc)
                    res = response(ENGINE, "error", error=self._launch_note(exc), started=started)
                    res["failure"] = failure
                    if holder:
                        res["holder"] = holder
                    res["route"] = self._route_label()
                    return res
                if self._unavailable_reason is not None:
                    return response(ENGINE, "unavailable", error=self._unavailable_reason, started=started)
                if browser_launch_died(str(exc)) and self._engage_failsafe(str(exc)):
                    return self.ask(prompt, model=model, timeout_s=timeout_s,
                                    delivery=delivery,
                                    expected_tokens=expected_tokens)
                return response(ENGINE, "error", error=self._launch_note(exc), started=started)

    # -- login (supervised; CLI front door only) ----------------------------------
    def login(self, supplied_code=None, code_prompt=None):
        """Drive or supervise a sign-in. Returns a plain dict:
        {engine, action: 'login', status: ok|needs_code|needs_manual|error|unavailable,
         detail, elapsed_s}. code_prompt, when given, is a callable returning
        the SMS code Sammey1995 reads off his phone (the NEEDS_CODE hand-off)."""
        started = time.time()

        def done(status, detail):
            return {"engine": ENGINE, "action": "login", "status": status, "detail": detail,
                    "elapsed_s": round(time.time() - started, 2), "route": self._route_label()}

        try:
            settings = load_credentials(self.log)["gemini"]
        except CredentialsError as exc:
            return done("error", str(exc))
        if settings.has_credentials and not settings.use_login_with_google:
            # The automated flow needs the Google path (Gemini has no other
            # login). With NO credentials registered the setting is moot —
            # the supervised manual wait below is the path either way.
            return done(
                NEEDS_MANUAL,
                "credentials.conf has 'Use Login with Google' off for Gemini, but Gemini only "
                "signs in with a Google account — sign in manually in the browser window, or "
                "turn the setting on to use the automated flow",
            )
        with self._lock:
            try:
                session = self._get_session()
                if session.signed_in():
                    return done(LOGIN_OK, "already signed in — the browser session is live")
            except Exception as exc:
                if isinstance(exc, MarionetteUnavailable):
                    return done("unavailable", f"Firefox/Marionette backend unreachable: {exc}")
                if self._unavailable_reason is not None:
                    return done("unavailable", self._unavailable_reason)
                if browser_launch_died(str(exc)) and self._engage_failsafe(str(exc)):
                    return self.login(supplied_code=supplied_code, code_prompt=code_prompt)
                return done("error", self._launch_note(exc))

            if not settings.has_credentials:
                # Supervised manual login: open the (visible) browser on the
                # sign-in page and wait while Sammey1995 signs in himself.
                timeout_s = int(self.browser_cfg.get("login_timeout_s", 120))
                self.log(f"gemini-browser: no credentials registered; waiting up to {timeout_s}s for a manual sign-in in the browser window")
                deadline = time.time() + timeout_s
                while time.time() < deadline:
                    if session.signed_in():
                        return done(LOGIN_OK, "signed in manually in the browser window")
                    time.sleep(2)
                return done(NEEDS_MANUAL, f"still not signed in after {timeout_s}s — finish the sign-in in the browser window, then ask again")

            page = session.login_page()
            totp_provider = None
            if settings.use2fa_google == 2:
                command = settings.totp_command
                totp_provider = lambda: generate_totp_code(command)  # noqa: E731 - tiny closure is clearest here
            flow = GoogleLoginFlow(
                page,
                settings,
                is_done=session.signed_in,
                log=self.log,
                totp_provider=totp_provider,
            )
            result = flow.run(supplied_code=supplied_code)
            if result.status == NEEDS_CODE and code_prompt is not None:
                code = code_prompt()
                if code:
                    result = flow.submit_code(code)
            if result.status == LOGIN_OK:
                return done(LOGIN_OK, "signed in via the Google login flow")
            if result.status == NEEDS_CODE:
                return done(NEEDS_CODE, result.detail + " (re-run `panel.py login gemini --code <the code>` to finish)")
            if result.status == NEEDS_MANUAL:
                return done(NEEDS_MANUAL, result.detail)
            return done("error", result.detail)

    def close(self):
        with self._lock:
            if self._session is not None:
                try:
                    self._session.close()
                except Exception:
                    pass
                self._session = None
