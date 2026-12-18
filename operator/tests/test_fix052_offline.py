#!/usr/bin/env python3
"""Offline regression tests for FIX-052 (Dec 17, 2026, 02:04 heartbeat).

The two holes beside FIX-045..048, plus the smaller residuals fixed in
the same packet so the fleet sync/retest loop runs once:

* Same-Panel concurrent threads drove one seat at once. The held-lock
  registry was Panel-wide with no owner, and serve() threads every
  tools/call on one Panel, so "already held" granted any thread.
  Reentrancy is now the owning thread's alone; other threads get
  seat_busy, exactly as another process would.
* A lock-machinery error part-way through a multi-lock acquisition
  leaked the locks already taken (loops sat before their try/finally,
  acquire_all had no cleanup, close() never released) — a seat locked
  until the MCP server died.
* The TokenCrunch timeout bounded only the read: a driver that never
  read stdin blocked a large job in the write forever. One deadline
  now covers write + read + the dead-driver retry.
* Config near-miss keys ({"Gemini": false}, "Enabled", "enable")
  failed open in silence, while a harmless _comment could ConfigError
  an install. Near misses warn loud; unknown sections are not walked.
* X display validation checked only the part before the dot
  (":99.evil" passed); liveness NaN/true timestamps rendered as facts.

Offline and hermetic: temp dirs, engine doubles, mocked X sockets, no
AI, no network, no install config.

Run:  python3 operator/tests/test_fix052_offline.py
"""

import errno
import json
import math
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module first (same discipline as the other
# suites): REPO's operator/ package would otherwise shadow it.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim: registers the package)
from the_operator import seat_locks  # noqa: E402
import the_operator.panel as panel_mod  # noqa: E402
from the_operator.switchboard import common  # noqa: E402


class _BlockingEngine:
    """An engine double whose ask parks until released, recording the
    maximum number of asks ever inside it at once — the heartbeat's
    probe metric (it measured 2; the interlock promises 1)."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self._mutex = threading.Lock()
        self._inside = 0
        self.max_concurrent = 0
        self.calls = 0

    def ask(self, prompt, **kwargs):
        with self._mutex:
            self.calls += 1
            self._inside += 1
            self.max_concurrent = max(self.max_concurrent, self._inside)
        self.entered.set()
        self.release.wait(timeout=10)
        with self._mutex:
            self._inside -= 1
        # delivery_verified: this double stands in for a route that
        # proved its send; without it the FIX-084 provenance gate
        # rightly demotes Perplexity-shaped results to unverified,
        # which is not what this concurrency test is about.
        return {"engine": "stub", "status": "ok", "answer": "x",
                "error": None, "elapsed_s": 0.0, "delivery_verified": True}


def _panel(tmp):
    # A non-empty programmatic config: Panel(config={}) loads from
    # disk, and this suite also runs on installs with a real config.
    panel = panel_mod.Panel(config={"panel": {}})
    panel._lock_base_dir = lambda: tmp
    return panel


class SamePanelConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_second_thread_on_same_panel_gets_seat_busy(self):
        # The proven bug, both unguarded seats: first ask in flight on
        # one thread, second call on the SAME Panel must be seat_busy,
        # and the engine must never see two asks at once.
        for verb, engine_name in (("ask_chatgpt", "chatgpt"),
                                  ("ask_perplexity", "perplexity")):
            with self.subTest(verb=verb):
                panel = _panel(self.base)
                engine = _BlockingEngine()
                panel._engines[engine_name] = engine
                first = {}
                t = threading.Thread(
                    target=lambda: first.update(
                        res=getattr(panel, verb)("one")), daemon=True)
                t.start()
                try:
                    self.assertTrue(engine.entered.wait(timeout=5))
                    second = getattr(panel, verb)("two")
                    self.assertEqual(second["status"], "seat_busy")
                    self.assertEqual(second["failure"], "seat_busy")
                    self.assertIn("same_panel_thread", second["holder"])
                    # ask_seat and a consult are the same door: neither
                    # may slip past the owner check.
                    self.assertEqual(
                        panel.ask_seat(engine_name, "three")["status"],
                        "seat_busy")
                    out = panel.panel_consult("q", seats=[engine_name])
                    self.assertEqual(
                        out["answers"][engine_name]["status"], "seat_busy")
                finally:
                    engine.release.set()
                    t.join(timeout=5)
                self.assertEqual(first["res"]["status"], "ok")
                self.assertEqual(engine.max_concurrent, 1)
                self.assertEqual(engine.calls, 1)
                # And the seat is free afterwards — busy was contention,
                # not a latch.
                self.assertEqual(getattr(panel, verb)("again")["status"], "ok")

    def test_owning_thread_reentrancy_still_works(self):
        # The layered path the registry exists for: consult locks,
        # ask_seat re-enters, ask_chatgpt re-enters again — all one
        # thread, so all granted, one file lock, released once.
        panel = _panel(self.base)
        engine = _BlockingEngine()
        engine.release.set()  # never parks
        panel._engines["chatgpt"] = engine
        out = panel.panel_consult("q", seats=["chatgpt"])
        self.assertEqual(out["answers"]["chatgpt"]["status"], "ok")
        self.assertEqual(panel._held_locks, {})
        probe = seat_locks.SeatLock(self.base, "chatgpt")
        self.assertTrue(probe.acquire(), "consult must leave the seat free")
        probe.release()

    def test_unknown_seat_never_builds_a_lock_path(self):
        # seats=["../escape"] used to create a lock file outside
        # locks/. The unknown seat is an error result, no file at all.
        panel = _panel(self.base)
        out = panel.panel_consult("q", seats=["../escape052"])
        self.assertEqual(out["answers"]["../escape052"]["status"], "error")
        self.assertFalse(os.path.exists(
            os.path.join(os.path.dirname(self.base), "escape052.lock")))
        with self.assertRaises(ValueError):
            seat_locks.SeatLock(self.base, "../escape052")


class MachineryErrorLeakTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def _fail_second_lock(self):
        """Patch _try_lock so the first acquisition succeeds for real
        and the second raises ENOLCK — the heartbeat's exact shape."""
        real = seat_locks._try_lock
        state = {"n": 0}

        def flaky(fd):
            state["n"] += 1
            if state["n"] == 2:
                raise OSError(errno.ENOLCK, "no locks available")
            return real(fd)

        return mock.patch.object(seat_locks, "_try_lock", flaky)

    def _assert_free(self, key):
        probe = seat_locks.SeatLock(self.base, key)
        self.assertTrue(probe.acquire(), f"{key} must not be leaked")
        probe.release()

    def test_consult_machinery_error_releases_what_it_took(self):
        panel = _panel(self.base)
        with self._fail_second_lock():
            with self.assertRaises(OSError):
                panel.panel_consult("q", seats=["chatgpt", "perplexity"])
        self.assertEqual(panel._held_locks, {})
        self._assert_free("chatgpt")  # sorted first: the leaked one
        self._assert_free("perplexity")

    def test_ask_gemini_machinery_error_releases_first_route(self):
        panel = _panel(self.base)
        with self._fail_second_lock():
            with self.assertRaises(OSError):
                panel.ask_gemini("q")
        self.assertEqual(panel._held_locks, {})
        self._assert_free("gemini-api")

    def test_acquire_all_machinery_error_releases_all(self):
        with self._fail_second_lock():
            with self.assertRaises(OSError):
                seat_locks.acquire_all(self.base, ["chatgpt", "perplexity"])
        self._assert_free("chatgpt")

    def test_close_releases_held_locks(self):
        # Even a lock leaked by some future path must be freeable by
        # closing the Panel — before, only process death freed it.
        panel = _panel(self.base)
        acquired, holder = panel._acquire_lock_key("chatgpt")
        self.assertTrue(acquired)
        self.assertIsNone(holder)
        panel.close()
        self.assertEqual(panel._held_locks, {})
        self._assert_free("chatgpt")

    def test_outer_layers_lock_survives_inner_error(self):
        # Cleanup releases only what the failing call took: a lock an
        # outer layer on this thread already held is that layer's.
        panel = _panel(self.base)
        panel._acquire_lock_key("chatgpt")
        try:
            with mock.patch.object(
                    seat_locks, "_try_lock",
                    side_effect=OSError(errno.ENOLCK, "no locks")):
                with self.assertRaises(OSError):
                    panel._acquire_lock_keys(("chatgpt", "perplexity"))
            self.assertIn("chatgpt", panel._held_locks)
        finally:
            panel.close()

    def test_huge_sidecar_reads_as_unknown_holder(self):
        other = seat_locks.SeatLock(self.base, "chatgpt")
        self.assertTrue(other.acquire())
        try:
            with open(other.meta_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": 1, "junk": "x" * 2_000_000}))
            self.assertEqual(seat_locks._read_holder(other.lock_path), {})
        finally:
            other.release()


class _Driver:
    """Node-driver double: 'never-reads' parks in stdin.write (the
    wedged pipe), 'slow-eof' dies late, 'good' echoes the job id,
    'bool-id'/'float-id' answer true/1.0 for job 1."""

    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.events = []
        self._job = {}
        self.killed = threading.Event()
        outer = self

        class _Stdin:
            def write(self, text):
                if outer.behaviour == "never-reads":
                    # A full pipe nobody drains: blocks until the driver
                    # is killed, exactly as the real write unblocks.
                    outer.killed.wait(timeout=10)
                    raise BrokenPipeError("driver killed")
                outer._job = json.loads(text)

            def flush(self):
                pass

            def close(self):
                pass

        class _Stdout:
            def readline(self):
                if outer.behaviour == "slow-eof":
                    time.sleep(0.4)
                    return ""
                if outer.behaviour == "bool-id":
                    return json.dumps({"job_id": True, "status": "OK"}) + "\n"
                if outer.behaviour == "float-id":
                    return json.dumps({"job_id": 1.0, "status": "OK"}) + "\n"
                return json.dumps({"job_id": outer._job.get("job_id"),
                                   "status": "OK"}) + "\n"

            def close(self):
                pass

        self.stdin, self.stdout = _Stdin(), _Stdout()

    def poll(self):
        return None

    def kill(self):
        self.events.append("kill")
        self.killed.set()

    def wait(self, timeout=None):
        return 0


class TokenCrunchWriteTimeoutTests(unittest.TestCase):
    def _engine(self, behaviours):
        from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine
        eng = TokenCrunchEngine({}, lambda msg: None)
        self.spawned = []
        queue = list(behaviours)

        def ensure():
            proc = _Driver(queue.pop(0))
            self.spawned.append(proc)
            eng._proc = proc
            return proc

        eng._ensure_driver = ensure
        return eng

    def test_write_to_wedged_driver_is_bounded(self):
        # Proven: 0.5 s budget, still blocked at 2.5 s in stdin.write.
        # Bound is loose for loaded machines; unbounded was forever.
        eng = self._engine(["never-reads"])
        started = time.time()
        with self.assertRaises(TimeoutError):
            eng._call({"mode": "toon", "text": "x" * 1000}, timeout_s=0.3)
        self.assertLess(time.time() - started, 2.0)
        self.assertEqual(self.spawned[0].events, ["kill"])
        self.assertIsNone(eng._proc)

    def test_real_pipe_write_to_sleeper_is_bounded(self):
        # The double above proves the shape; this is the heartbeat's
        # real-pipe probe (a child that never reads stdin, a job far
        # larger than any pipe buffer) so the bound is proven against
        # an actual OS pipe, not only a mock of one.
        import subprocess
        from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine
        eng = TokenCrunchEngine({}, lambda msg: None)

        def ensure():
            eng._proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
            return eng._proc

        eng._ensure_driver = ensure
        started = time.time()
        with self.assertRaises(TimeoutError):
            eng._call({"mode": "toon", "text": "x" * 5_000_000},
                      timeout_s=0.5)
        self.assertLess(time.time() - started, 3.0)
        self.assertIsNone(eng._proc)

    def test_retry_spends_from_the_same_deadline(self):
        # Two slow deaths inside one 0.5 s budget: the retry gets what
        # is LEFT, not a fresh budget (old code: 0.4 + 0.4 = 0.8 s and
        # a second full wait). Timeout, and well under two budgets.
        eng = self._engine(["slow-eof", "slow-eof"])
        started = time.time()
        with self.assertRaises((TimeoutError, ConnectionError)):
            eng._call({"selftest": True}, timeout_s=0.5)
        self.assertLess(time.time() - started, 1.2)

    def test_explicit_zero_timeout_is_refused_not_defaulted(self):
        eng = self._engine(["good"])
        for bad in (0, -1, math.nan, math.inf, True, "120"):
            with self.assertRaises(ValueError):
                eng._call({"selftest": True}, timeout_s=bad)
        self.assertEqual(self.spawned, [])

    def test_bool_and_float_job_ids_are_desync(self):
        # true == 1 and 1.0 == 1 in Python; neither is the id sent.
        for bad in ("bool-id", "float-id"):
            eng = self._engine([bad, "good"])
            reply = eng._call({"selftest": True}, timeout_s=5)
            self.assertEqual(reply["job_id"], 1)
            self.assertEqual(len(self.spawned), 2, f"{bad} must retry fresh")


class ConfigNearMissTests(unittest.TestCase):
    def _normalize(self, cfg):
        logs = []
        with mock.patch.object(panel_mod, "log", logs.append):
            out = panel_mod._normalize_config(cfg, "test-config")
        return out, logs

    def test_near_miss_keys_warn_loud_and_change_nothing(self):
        # SUPERSEDED Dec 18, 2026 (panel review): near-misses are now
        # ConfigErrors, not warnings -- a warning in an unread log
        # still left the disabled seat enabled.  Same cases, hardened
        # outcome; genuinely unknown keys still warn and pass (see
        # test_panel_honesty_offline).
        for cfg, meant in (
                ({"Gemini": False}, "gemini"),
                ({"gemini": {"Enabled": False}}, "enabled"),
                ({"gemini": {"enable": False}}, "enabled"),
                ({"gemini": {" enabled ": False}}, "enabled"),
                ({"CHATGPT": {"enabled": False}}, "chatgpt")):
            with self.assertRaises(panel_mod.ConfigError, msg=str(cfg)) as ctx:
                self._normalize(cfg)
            self.assertIn(meant, str(ctx.exception))
        # A correct config warns about nothing.
        _out, logs = self._normalize({"gemini": {"enabled": False}})
        self.assertEqual(logs, [])

    def test_comment_and_future_sections_never_strand_an_install(self):
        # The over-strict opposite edge: prose and future shapes pass
        # through untouched, boolean key names inside them included.
        cfg = {"_comment": {"enabled": "see docs"},
               "future": {"enabled": "auto", "timeout_s": "soon"},
               "gemini": {"_note": {"enabled": "off on Tuesdays"},
                          "enabled": True}}
        out, _logs = self._normalize(cfg)
        self.assertEqual(out["_comment"], {"enabled": "see docs"})
        self.assertEqual(out["future"]["enabled"], "auto")
        self.assertTrue(out["gemini"]["enabled"])

    def test_panel_seats_string_refused_empty_warned(self):
        with self.assertRaises(panel_mod.ConfigError):
            self._normalize({"panel": {"seats": "chatgpt"}})
        _out, logs = self._normalize({"panel": {"seats": []}})
        self.assertTrue(any("panel.seats is []" in m for m in logs))
        out, _ = self._normalize({"panel": {"seats": ["chatgpt"]}})
        self.assertEqual(out["panel"]["seats"], ["chatgpt"])
        self._normalize({"panel": {"seats": None}})  # the normal case

    def test_bad_timeouts_and_command_are_config_errors(self):
        for cfg in ({"tokencrunch": {"timeout_s": "banana"}},
                    {"tokencrunch": {"timeout_s": 0}},
                    {"gemini": {"browser": {"login_timeout_s": math.nan}}},
                    {"chatgpt": {"command": "chatgpt-mcp --flag"}}):
            with self.assertRaises(panel_mod.ConfigError, msg=str(cfg)):
                self._normalize(cfg)
        # Working spellings stay working: numeric string, argv list.
        out, _ = self._normalize({"tokencrunch": {"timeout_s": "120"},
                                  "chatgpt": {"command": ["x", "y"]}})
        self.assertEqual(out["tokencrunch"]["timeout_s"], 120)


class DisplayAndLivenessTests(unittest.TestCase):
    def test_display_grammar_is_whole_string_ascii(self):
        logs = []
        # A live X99 must not bless ":99.evil": refusal happens before
        # any socket is consulted, so no mock is even needed.
        for bad in (":99.evil", ":99.", ":99.999x", ":٩٩", ":²",
                    ":+99", ":-1", ":99:1", ": 99", 99, None, ""):
            self.assertFalse(
                common.ensure_xvfb_display(bad, logs.append, "t"),
                f"{bad!r} must be refused")
        # Leading zeros canonicalize to the socket Xvfb really makes.
        seen = []
        with mock.patch.object(common.os.path, "exists",
                               side_effect=lambda p: seen.append(p) or True), \
                mock.patch.object(common, "x_socket_live", return_value=True):
            self.assertTrue(common.ensure_xvfb_display(":00099.0", logs.append, "t"))
        self.assertEqual(seen, ["/tmp/.X11-unix/X99"])

    def test_liveness_bad_timestamps_are_unknown_not_facts(self):
        for bad in (math.nan, math.inf, True, "123", 0, -5, None):
            rec = panel_mod._route_liveness(
                "browser", {"state": "error", "detail": "down"},
                {"last_ready_at": bad}, now=1_800_000_000.0)
            self.assertIsNone(rec["last_ready_at"], f"{bad!r}")
            self.assertIsNone(rec["last_ready_ago_s"])
            # And the record is strict-JSON safe (no NaN re-save).
            json.dumps(rec, allow_nan=False)
        good = panel_mod._route_liveness(
            "browser", {"state": "error", "detail": "down"},
            {"last_ready_at": 1_799_999_940.0}, now=1_800_000_000.0)
        self.assertEqual(good["last_ready_ago_s"], 60.0)


if __name__ == "__main__":
    unittest.main()
