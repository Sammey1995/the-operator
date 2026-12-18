#!/usr/bin/env python3
"""Offline regression tests for FIX-045..048 (Dec 17, 2026 heartbeat).

Four bugs, one theme: machinery that failed OPEN or failed silently.

* FIX-045 — a `null` seat-lock sidecar read as "already held by this
  Panel, proceed" while another driver held the seat. The holder is
  now always a dict ({} = busy, holder unknown), the sidecar is
  removed before unlocking (no deleting the next holder's record),
  and POSIX lock machinery errors stop masquerading as contention.
* FIX-046 — a TokenCrunch timeout was caught by the dead-driver
  retry (TimeoutError is an OSError) and the whole job re-ran, so
  every timeout took twice its budget. Timeouts are verdicts now;
  dead/desynced drivers still get their one fresh retry.
* FIX-047 — a malformed config silently fell back to defaults and
  re-enabled a disabled seat; "false" strings were truthy; a bare
  {"gemini": "false"} crashed; a partial browser section dropped
  profile_dir/DISPLAY. Existing-but-broken config is a loud
  ConfigError, booleans are understood or refused, and the merge is
  recursive — except env/models, which replace wholesale so an
  explicit env: {} never re-inherits a DISPLAY.
* FIX-048 — Perplexity trusted a stale X socket file's existence and
  both seats slept blindly after starting Xvfb. One shared helper
  probes liveness, clears stale files, and verifies the start.

Everything is offline and hermetic: temp dirs, driver doubles, mocked
Xvfb, no AI, no network, no install config (PANEL_CONFIG/HOME/_HERE
are redirected wherever loading is exercised, because this suite
also runs on installs that HAVE a real config.json).

Run:  python3 operator/tests/test_fix045_048_offline.py
"""

import errno
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites): REPO contains the operator/ package
# folder, which would otherwise shadow it.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package)
from the_operator import seat_locks  # noqa: E402
import the_operator.panel as panel_mod  # noqa: E402
from the_operator.switchboard import common  # noqa: E402


# --------------------------------------------------------------------------
# FIX-045: seat lock fail-closed
# --------------------------------------------------------------------------

class SeatLockFailClosedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _held_with_sidecar(self, text, seat="chatgpt"):
        """A lock genuinely held (separate descriptor, so flock refuses
        us exactly as it refuses a second driver) whose sidecar is then
        replaced with `text` — the corruption/manual-edit shapes."""
        other = seat_locks.SeatLock(self.base, seat, consult_id="other-driver")
        self.assertTrue(other.acquire())
        if text is None:
            os.unlink(other.meta_path)
        else:
            with open(other.meta_path, "w", encoding="utf-8") as fh:
                fh.write(text)
        return other

    def test_non_dict_sidecars_read_as_unknown_holder(self):
        # null was the proven fail-open; the rest of the JSON zoo must
        # land in the same safe place, because holder.get() on a list
        # is a crash in the contention path and None is a grant.
        for text in ("null\n", "[]", '"chatgpt"', "42", "true",
                     "{torn json", "", "   \n"):
            other = self._held_with_sidecar(text)
            try:
                self.assertEqual(seat_locks._read_holder(other.lock_path), {},
                                 f"sidecar {text!r} must read as holder-unknown")
            finally:
                other.release()
        other = self._held_with_sidecar(None)  # missing entirely
        try:
            self.assertEqual(seat_locks._read_holder(other.lock_path), {})
        finally:
            other.release()

    def test_valid_sidecar_still_read_verbatim(self):
        # Fail-closed must not cost the diagnostics: a real holder
        # record comes back exactly as written.
        other = self._held_with_sidecar(
            json.dumps({"pid": 123, "consult_id": "c-1", "seat": "chatgpt"}))
        try:
            holder = seat_locks._read_holder(other.lock_path)
            self.assertEqual(holder["consult_id"], "c-1")
            self.assertEqual(holder["pid"], 123)
        finally:
            other.release()

    def test_null_sidecar_never_grants_the_seat(self):
        # The heartbeat proof, as a regression: (False, None) means
        # "already held by this Panel, proceed" to every caller, so a
        # contended lock must NEVER produce it, whatever the sidecar
        # says. {} is busy-with-unknown-holder.
        other = self._held_with_sidecar("null\n")
        try:
            panel = panel_mod.Panel(config={"chatgpt": {"enabled": True}})
            panel._lock_base_dir = lambda: self.base
            acquired, holder = panel._acquire_lock_key("chatgpt")
            self.assertFalse(acquired)
            self.assertEqual(holder, {})
            # And the full ask path reports seat_busy without ever
            # building an engine — the seat was not asked.
            res = panel.ask_chatgpt("hello")
            self.assertEqual(res["status"], "seat_busy")
            self.assertEqual(res["failure"], "seat_busy")
            self.assertEqual(panel._engines, {})
            # acquire_all agrees: contended, holder unknown, no locks.
            locks, busy, holder = seat_locks.acquire_all(self.base, ["chatgpt"])
            self.assertIsNone(locks)
            self.assertEqual(busy, "chatgpt")
            self.assertEqual(holder, {})
        finally:
            other.release()

    def test_release_removes_sidecar_before_unlocking(self):
        # Ordering property: at the instant the lock is unlocked, our
        # sidecar must already be gone — otherwise a waiting driver
        # can acquire, write ITS record, and have this releaser delete
        # it. Observed from inside _unlock, the only place the race
        # window is visible deterministically.
        lock = seat_locks.SeatLock(self.base, "perplexity", consult_id="mine")
        self.assertTrue(lock.acquire())
        self.assertTrue(os.path.exists(lock.meta_path))
        seen = {}
        real_unlock = seat_locks._unlock

        def observing_unlock(fd):
            seen["sidecar_present_at_unlock"] = os.path.exists(lock.meta_path)
            return real_unlock(fd)

        with mock.patch.object(seat_locks, "_unlock", observing_unlock):
            lock.release()
        self.assertFalse(seen["sidecar_present_at_unlock"])
        # And the seat is genuinely free afterwards, with the next
        # holder's record intact.
        nxt = seat_locks.SeatLock(self.base, "perplexity", consult_id="next")
        self.assertTrue(nxt.acquire())
        try:
            self.assertEqual(
                seat_locks._read_holder(nxt.lock_path)["consult_id"], "next")
        finally:
            nxt.release()

    @unittest.skipIf(seat_locks.fcntl is None, "POSIX flock only")
    def test_posix_contention_errnos_vs_broken_machinery(self):
        # EWOULDBLOCK/EACCES are another driver; ENOLCK/EOPNOTSUPP are
        # broken machinery and must propagate instead of reporting
        # seat_busy forever with an empty holder.
        fd = os.open(os.path.join(self.base, "probe.lock"),
                     os.O_RDWR | os.O_CREAT, 0o644)
        try:
            for err in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                with mock.patch.object(
                        seat_locks.fcntl, "flock",
                        side_effect=OSError(err, os.strerror(err))):
                    self.assertFalse(seat_locks._try_lock(fd))
            for err in (errno.ENOLCK, errno.EOPNOTSUPP, errno.EBADF):
                with mock.patch.object(
                        seat_locks.fcntl, "flock",
                        side_effect=OSError(err, os.strerror(err))):
                    with self.assertRaises(OSError) as ctx:
                        seat_locks._try_lock(fd)
                    self.assertEqual(ctx.exception.errno, err)
        finally:
            os.close(fd)

    @unittest.skipUnless(os.path.isdir("/proc/self/fd"), "needs /proc fd table")
    def test_broken_machinery_error_does_not_leak_the_fd(self):
        # _try_lock raising is new (FIX-045); acquire() opened a
        # descriptor just before calling it, and a long-lived server
        # hitting ENOLCK per ask must not also exhaust its fd table.
        def fd_count():
            return len(os.listdir("/proc/self/fd"))

        before = fd_count()
        with mock.patch.object(seat_locks, "_try_lock",
                               side_effect=OSError(errno.ENOLCK, "no locks")):
            for _ in range(5):
                with self.assertRaises(OSError):
                    seat_locks.SeatLock(self.base, "chatgpt").acquire()
        self.assertEqual(fd_count(), before)


# --------------------------------------------------------------------------
# FIX-046: TokenCrunch timeout is a verdict, not a dead driver
# --------------------------------------------------------------------------

class _FakeDriver:
    """One Node-driver double with a scripted behaviour.

    behaviour: "hang" (never answers in test time), "closed" (EOF at
    once), "good" (echoes the job's id), "wrong-id" (answers some
    other job), "not-object" (JSON, but not a record). Records kill/
    wait so the reaping order can be asserted."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.events = []
        self._job = {}
        outer = self

        class _Stdin:
            def write(self, text):
                outer._job = json.loads(text)
            def flush(self):
                pass
            def close(self):
                pass

        class _Stdout:
            def readline(self):
                if outer.behaviour == "hang":
                    # Bounded: the reader thread is a daemon, but a
                    # test process should not carry a 30 s sleeper.
                    time.sleep(2)
                    return ""
                if outer.behaviour == "closed":
                    return ""
                if outer.behaviour == "wrong-id":
                    return json.dumps({"job_id": outer._job.get("job_id", 0) + 999,
                                       "status": "OK"}) + "\n"
                if outer.behaviour == "not-object":
                    return '["not", "a", "record"]\n'
                return json.dumps({"job_id": outer._job.get("job_id"),
                                   "status": "OK"}) + "\n"
            def close(self):
                pass

        self.stdin, self.stdout = _Stdin(), _Stdout()

    def poll(self):
        return None

    def kill(self):
        self.events.append("kill")

    def wait(self, timeout=None):
        self.events.append(("wait", timeout))
        return 0


class TokenCrunchTimeoutTests(unittest.TestCase):
    def _engine(self, behaviours):
        from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine
        eng = TokenCrunchEngine({}, lambda msg: None)
        self.spawned = []
        queue = list(behaviours)

        def ensure():
            # Each spawn is a fresh double, exactly as _ensure_driver
            # spawns a fresh Node after _drop_driver clears _proc.
            proc = _FakeDriver(queue.pop(0))
            self.spawned.append(proc)
            eng._proc = proc
            return proc

        eng._ensure_driver = ensure
        return eng

    def test_timeout_is_not_retried_and_takes_one_budget(self):
        # The proven bug: 0.5 s set, 1.00 s and 2 spawns. Spawn count
        # is the deterministic assertion; the elapsed bound is loose
        # on purpose (this suite runs on loaded phones) and only
        # guards against a whole second budget creeping back.
        eng = self._engine(["hang", "hang"])
        started = time.time()
        with self.assertRaises(TimeoutError):
            eng._call({"selftest": True}, timeout_s=0.3)
        elapsed = time.time() - started
        self.assertEqual(len(self.spawned), 1,
                         "a timeout must not re-run the job on a fresh driver")
        self.assertLess(elapsed, 1.5)
        # The wedged driver was dropped AND reaped, so the next call
        # starts fresh and no zombie is left behind.
        self.assertEqual(self.spawned[0].events[0], "kill")
        self.assertEqual(self.spawned[0].events[1][0], "wait")
        self.assertIsNotNone(self.spawned[0].events[1][1],
                             "the reap wait must be bounded")

    def test_dead_driver_still_gets_one_fresh_retry(self):
        # EOF before any answer IS a dead driver: the job was never
        # attempted to completion, so the retry the timeout fix
        # removed must still exist here.
        eng = self._engine(["closed", "good"])
        reply = eng._call({"selftest": True}, timeout_s=5)
        self.assertEqual(reply["status"], "OK")
        self.assertEqual(len(self.spawned), 2)

    def test_desynced_reply_is_never_returned_as_this_jobs(self):
        # A reply carrying another job's id (or no record shape at
        # all) would hand one prompt's verdict to another. It takes
        # the dead-driver path: drop, retry once fresh.
        for bad in ("wrong-id", "not-object"):
            eng = self._engine([bad, "good"])
            reply = eng._call({"mode": "toon", "text": "{}"}, timeout_s=5)
            self.assertEqual(reply["status"], "OK")
            self.assertEqual(reply["job_id"], 1)
            self.assertEqual(len(self.spawned), 2)

    def test_persistently_desynced_driver_fails_loud(self):
        eng = self._engine(["wrong-id", "wrong-id"])
        with self.assertRaises(ConnectionError):
            eng._call({"selftest": True}, timeout_s=5)
        self.assertEqual(len(self.spawned), 2)


# --------------------------------------------------------------------------
# FIX-047: config fail-closed
# --------------------------------------------------------------------------

class ConfigFailClosedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        self.path = os.path.join(self.base, "config.json")

    def tearDown(self):
        self._tmp.cleanup()

    def _load(self, payload):
        """Write payload (dict -> JSON, str -> verbatim) as the named
        PANEL_CONFIG and load it, hermetically."""
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(payload if isinstance(payload, str) else json.dumps(payload))
        with mock.patch.dict(os.environ, {"PANEL_CONFIG": self.path}):
            return panel_mod.load_config()

    def test_malformed_config_never_reenables_a_disabled_seat(self):
        # The heartbeat proof verbatim: one trailing comma used to
        # return defaults with gemini enabled=True.
        with self.assertRaises(panel_mod.ConfigError) as ctx:
            self._load('{"gemini": {"enabled": false},}')
        self.assertIn(self.path, str(ctx.exception))
        self.assertIn("refusing", str(ctx.exception))

    def test_missing_named_config_is_refused(self):
        missing = os.path.join(self.base, "nope.json")
        with mock.patch.dict(os.environ, {"PANEL_CONFIG": missing}):
            with self.assertRaises(panel_mod.ConfigError):
                panel_mod.load_config()

    def test_malformed_discovered_config_is_refused_too(self):
        # Not only PANEL_CONFIG: an install's own operator/config.json
        # is the owner's standing instruction, typo and all.
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        env = {k: v for k, v in os.environ.items() if k != "PANEL_CONFIG"}
        env.update({"HOME": self.base, "USERPROFILE": self.base})
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(panel_mod, "_HERE", self.base):
            with self.assertRaises(panel_mod.ConfigError):
                panel_mod.load_config()

    def test_windows_bom_config_still_loads(self):
        # A byte-order mark from a Windows editor is not a typo:
        # fail-closed must not strand an install over it.
        with open(self.path, "wb") as fh:
            fh.write(b"\xef\xbb\xbf" + json.dumps(
                {"gemini": {"enabled": False}}).encode("utf-8"))
        with mock.patch.dict(os.environ, {"PANEL_CONFIG": self.path}):
            cfg = panel_mod.load_config()
        self.assertIs(cfg["gemini"]["enabled"], False)

    def test_no_config_anywhere_still_means_defaults(self):
        # The legitimate fresh install must keep working: fail-closed
        # is about broken files, not absent ones.
        env = {k: v for k, v in os.environ.items() if k != "PANEL_CONFIG"}
        env.update({"HOME": self.base, "USERPROFILE": self.base})
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(panel_mod, "_HERE", self.base):
            cfg = panel_mod.load_config()
        self.assertIs(cfg["gemini"]["enabled"], True)
        self.assertEqual(cfg["gemini"]["browser"]["env"], {"DISPLAY": ":99"})

    def test_string_booleans_mean_what_they_say(self):
        cfg = self._load({
            "gemini": {"enabled": "false",
                       "browser": {"headless": "yes",
                                   "relogin_fallback": "off",
                                   "worker_daemon": "1"}},
            "perplexity": {"enabled": "TRUE", "ensure_display": "0"},
            "chatgpt": {"enabled": 0},
            "judge": {"binding": "no"},
        })
        self.assertIs(cfg["gemini"]["enabled"], False)
        self.assertIs(cfg["gemini"]["browser"]["headless"], True)
        self.assertIs(cfg["gemini"]["browser"]["relogin_fallback"], False)
        self.assertIs(cfg["gemini"]["browser"]["worker_daemon"], True)
        self.assertIs(cfg["perplexity"]["enabled"], True)
        self.assertIs(cfg["perplexity"]["ensure_display"], False)
        self.assertIs(cfg["chatgpt"]["enabled"], False)
        self.assertIs(cfg["judge"]["binding"], False)

    def test_nonsense_booleans_are_refused_not_guessed(self):
        for payload in ({"gemini": {"enabled": "banana"}},
                        {"gemini": {"enabled": 2}},
                        {"gemini": {"enabled": None}},
                        {"gemini": {"browser": {"headless": "maybe"}}}):
            with self.assertRaises(panel_mod.ConfigError, msg=repr(payload)):
                self._load(payload)

    def test_bare_boolean_section_is_the_enabled_shorthand(self):
        # {"gemini": "false"} used to AttributeError in _disabled.
        for payload, expected in (({"gemini": "false"}, False),
                                  ({"gemini": False}, False),
                                  ({"gemini": "true"}, True)):
            cfg = self._load(payload)
            self.assertIs(cfg["gemini"]["enabled"], expected)
            # Defaults for the rest of the section survive the shorthand.
            self.assertIn("profile_dir", cfg["gemini"]["browser"])
            panel = panel_mod.Panel(config=cfg)
            self.assertEqual(panel._disabled("gemini"), not expected)
        with self.assertRaises(panel_mod.ConfigError):
            self._load({"gemini": "banana"})
        with self.assertRaises(panel_mod.ConfigError):
            self._load({"panel": "false"})  # no enabled flag to shorthand

    def test_partial_browser_override_keeps_profile_and_display(self):
        # The shallow-merge bug: naming just the model dropped the
        # whole rest of gemini.browser.
        cfg = self._load({"gemini": {"browser": {"model": "auto",
                                                 "marionette": {"port": 9999}}}})
        browser = cfg["gemini"]["browser"]
        self.assertEqual(browser["model"], "auto")
        self.assertTrue(browser["profile_dir"].endswith("gemini-profile"))
        self.assertEqual(browser["env"], {"DISPLAY": ":99"})
        self.assertEqual(browser["backend"], "playwright")
        self.assertEqual(browser["marionette"],
                         {"host": "127.0.0.1", "port": 9999})

    def test_present_env_replaces_wholesale(self):
        # The deliberate exception: env: {} is how Windows installs and
        # the offline fakes say "no DISPLAY". Recursively merging env
        # would re-inject DISPLAY=:99 — pinned here so a future
        # "simplify the merge" cannot regress it.
        cfg = self._load({"perplexity": {"env": {}},
                          "gemini": {"browser": {"env": {"FOO": "1"}}}})
        self.assertEqual(cfg["perplexity"]["env"], {})
        self.assertEqual(cfg["gemini"]["browser"]["env"], {"FOO": "1"})
        # An env var named like a boolean key stays a string.
        cfg = self._load({"perplexity": {"env": {"enabled": "false"}}})
        self.assertEqual(cfg["perplexity"]["env"], {"enabled": "false"})

    def test_lists_replace_and_unknown_keys_survive(self):
        cfg = self._load({
            "_comment": "mine",
            "chatgpt": {"command": ["only-this"], "future_key": {"x": 1}},
            "brand_new_section": {"enabled": "false"},
        })
        self.assertEqual(cfg["_comment"], "mine")
        self.assertEqual(cfg["chatgpt"]["command"], ["only-this"])
        self.assertEqual(cfg["chatgpt"]["future_key"], {"x": 1})
        self.assertEqual(cfg["chatgpt"]["cdp_url"], "http://127.0.0.1:9222")
        self.assertIn("brand_new_section", cfg)

    def test_invalid_shapes_are_loud_at_load(self):
        for payload in ('["a", "list"]',
                        {"gemini": {"browser": "fast"}},
                        {"perplexity": {"env": "DISPLAY=:99"}},
                        {"panel": {"models": ["neon"]}}):
            with self.assertRaises(panel_mod.ConfigError, msg=repr(payload)):
                self._load(payload)

    def test_shipped_example_config_loads_clean(self):
        # The file every install copies must pass the new validation
        # exactly as shipped (_comment strings and all) — if this
        # breaks, the fix would strand real installs on sync.
        example = os.path.join(REPO, "operator", "config.example.json")
        with mock.patch.dict(os.environ, {"PANEL_CONFIG": example}):
            cfg = panel_mod.load_config()
        self.assertIs(cfg["gemini"]["enabled"], True)
        self.assertIs(cfg["gemini"]["browser"]["headless"], False)
        self.assertEqual(cfg["perplexity"]["env"], {"DISPLAY": ":99"})

    def test_defaults_are_not_mutated_by_a_load(self):
        self._load({"gemini": {"enabled": False,
                               "browser": {"env": {}, "model": "x"}}})
        self.assertIs(panel_mod.DEFAULT_CONFIG["gemini"]["enabled"], True)
        self.assertEqual(
            panel_mod.DEFAULT_CONFIG["gemini"]["browser"]["env"],
            {"DISPLAY": ":99"})
        self.assertNotIn("model", panel_mod.DEFAULT_CONFIG["gemini"]["browser"])

    def test_direct_panel_config_normalized_without_mutating_caller(self):
        mine = {"gemini": "false", "chatgpt": {"enabled": "no"}}
        panel = panel_mod.Panel(config=mine)
        self.assertTrue(panel._disabled("gemini"))
        self.assertTrue(panel._disabled("chatgpt"))
        # The caller's dict is theirs: normalization works on a copy,
        # and partial stays partial (no default DISPLAY injected).
        self.assertEqual(mine, {"gemini": "false", "chatgpt": {"enabled": "no"}})
        self.assertNotIn("perplexity", panel.config)
        with self.assertRaises(panel_mod.ConfigError):
            panel_mod.Panel(config={"gemini": {"enabled": "banana"}})

    def test_cli_reports_broken_config_and_exits_2(self):
        # One plain line, exit 2, no traceback, no seat asked.
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{"gemini": {"enabled": false},}')
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"PANEL_CONFIG": self.path}), \
                redirect_stderr(err):
            code = panel_mod.main(["status"])
        self.assertEqual(code, 2)
        self.assertIn("refusing to fall back", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


# --------------------------------------------------------------------------
# FIX-048: one verified X display helper, both seats
# --------------------------------------------------------------------------

@unittest.skipIf(os.name == "nt", "X11 display handling is POSIX-only")
class EnsureXvfbDisplayTests(unittest.TestCase):
    def setUp(self):
        # A display number nobody is using: /tmp/.X11-unix is shared
        # with the real machine, and these tests create/unlink sockets.
        os.makedirs("/tmp/.X11-unix", exist_ok=True)
        self.num = next(n for n in range(170, 220)
                        if not os.path.exists(f"/tmp/.X11-unix/X{n}"))
        self.display = f":{self.num}"
        self.sock_path = f"/tmp/.X11-unix/X{self.num}"
        self.logs = []
        self._servers = []

    def tearDown(self):
        for srv in self._servers:
            srv.close()
        for path in (self.sock_path, f"/tmp/.X{self.num}-lock"):
            try:
                os.unlink(path)
            except OSError:
                pass

    def _serve(self):
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.sock_path)
        srv.listen(5)
        self._servers.append(srv)
        return srv

    def _fake_xvfb(self, behaviour):
        """A Popen double: 'serve' binds the socket (a real start),
        'die' exits at once, 'never' runs but produces no socket."""
        calls = []
        outer = self

        class _Proc:
            def poll(self):
                return 1 if behaviour == "die" else None

        def popen(*args, **kwargs):
            calls.append(args)
            if behaviour == "serve":
                outer._serve()
            return _Proc()

        return calls, popen

    def _ensure(self, behaviour="serve", which="/usr/bin/Xvfb", **kw):
        calls, popen = self._fake_xvfb(behaviour)
        with mock.patch.object(common.shutil, "which", return_value=which), \
                mock.patch.object(common.subprocess, "Popen", popen):
            result = common.ensure_xvfb_display(
                self.display, self.logs.append, "test-seat", **kw)
        return result, calls

    def test_stale_socket_cleared_started_and_verified(self):
        # The tablet failure: a dead server's socket FILE remains.
        # Existence must not suppress the start, and success means
        # the new socket actually accepts.
        with open(self.sock_path, "w") as fh:
            fh.write("")
        with open(f"/tmp/.X{self.num}-lock", "w") as fh:
            fh.write("12345")
        result, calls = self._ensure("serve")
        self.assertTrue(result)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][:2], ["Xvfb", self.display])
        self.assertTrue(common.x_socket_live(self.sock_path))
        self.assertTrue(any("stale X socket" in m for m in self.logs))

    def test_live_socket_left_alone(self):
        self._serve()
        result, calls = self._ensure("serve")
        self.assertTrue(result)
        self.assertEqual(calls, [])

    def test_instantly_dying_xvfb_fails_fast_and_loud(self):
        started = time.time()
        result, calls = self._ensure("die", wait_s=5.0)
        self.assertFalse(result)
        self.assertEqual(len(calls), 1)
        # Death ends the wait; the old blind sleep paid 1.5 s and
        # still said nothing. Bound is loose for loaded phones.
        self.assertLess(time.time() - started, 3.0)
        self.assertTrue(any("did not produce a live X socket" in m
                            for m in self.logs))

    def test_socket_that_never_comes_up_is_bounded(self):
        result, _ = self._ensure("never", wait_s=0.3, poll_s=0.05)
        self.assertFalse(result)
        self.assertTrue(any("did not produce" in m for m in self.logs))

    def test_slow_start_is_waited_for_not_hoped_for(self):
        # Socket appears after the old 1.5 s blind sleep would have
        # given up hoping — here, scaled down: after several polls.
        calls, _ = self._fake_xvfb("never")

        class _Proc:
            def poll(self):
                return None

        def popen(*args, **kwargs):
            calls.append(args)
            threading.Timer(0.25, self._serve).start()
            return _Proc()

        with mock.patch.object(common.shutil, "which", return_value="/usr/bin/Xvfb"), \
                mock.patch.object(common.subprocess, "Popen", popen):
            self.assertTrue(common.ensure_xvfb_display(
                self.display, self.logs.append, "test-seat",
                wait_s=3.0, poll_s=0.05))

    def test_no_xvfb_and_traversal_display_refused(self):
        result, calls = self._ensure("serve", which=None)
        self.assertFalse(result)
        self.assertEqual(calls, [])
        # The display number is built into paths stale-clearing
        # unlinks; a traversal value must be refused before any of it.
        calls, popen = self._fake_xvfb("serve")
        with mock.patch.object(common.subprocess, "Popen", popen):
            self.assertFalse(common.ensure_xvfb_display(
                ":../../etc/x", self.logs.append, "test-seat"))
            self.assertFalse(common.ensure_xvfb_display(
                ":abc", self.logs.append, "test-seat"))
        self.assertEqual(calls, [])
        self.assertTrue(any("non-numeric" in m for m in self.logs))

    def test_perplexity_seat_uses_the_shared_verified_helper(self):
        # FIX-048 proper: Perplexity's own _ensure_display, stale
        # socket and all. Engine built without __init__ so no route
        # state file or client machinery is touched — only the
        # display path under test.
        from the_operator.switchboard.perplexity_engine import PerplexityEngine
        eng = object.__new__(PerplexityEngine)
        eng.cfg = {"env": {"DISPLAY": self.display}}
        eng.log = self.logs.append
        with open(self.sock_path, "w") as fh:
            fh.write("")  # stale: existence-only code returned here
        calls, popen = self._fake_xvfb("serve")
        with mock.patch.object(common.shutil, "which", return_value="/usr/bin/Xvfb"), \
                mock.patch.object(common.subprocess, "Popen", popen):
            eng._ensure_display()
        self.assertEqual(len(calls), 1, "stale socket must not suppress Xvfb")
        self.assertTrue(common.x_socket_live(self.sock_path))
        self.assertTrue(any(m.startswith("perplexity:") for m in self.logs))
        # ensure_display: false (a real boolean after FIX-047) opts out.
        eng.cfg = {"ensure_display": False, "env": {"DISPLAY": self.display}}
        with mock.patch.object(common.subprocess, "Popen",
                               side_effect=AssertionError("must not start")):
            eng._ensure_display()

    def test_gemini_seat_uses_the_same_helper(self):
        import the_operator.switchboard.gemini_web as gw
        # The historical name still probes, through the shared code.
        self.assertFalse(gw.PlaywrightGeminiSession._x_socket_live(self.sock_path))
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/x-profile-fix048", headless=False,
            env={"DISPLAY": self.display}, log=self.logs.append)
        seen = {}
        with mock.patch.object(
                gw, "ensure_xvfb_display",
                lambda display, log, label: seen.update(
                    display=display, label=label) or True):
            session._ensure_display()
        self.assertEqual(seen, {"display": self.display,
                                "label": "gemini-browser"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
