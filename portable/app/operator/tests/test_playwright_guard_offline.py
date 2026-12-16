#!/usr/bin/env python3
"""Offline tests for the FIX-010 sync Playwright guard
(operator/switchboard/playwright_guard.py), Dec 15, 2026.

The guard exists because of the Dec 14, 2026 incident: one consult's
hydrogen open() started sync Playwright, its launch failed on the
shared profile, the started instance was never stopped, and the
next seat's start on the same thread died in 0.0 s on Playwright's
own loop check. The research's revised reachability model is
A ∩ (B1 ∪ B2) — B1 a caller asyncio loop, B2 a prior un-stopped
start on the same thread. These tests pin the guard against BOTH
conditions deterministically (the panel's settled position: a
deterministic negative test is worth more than reconstructing the
Dec 14 driver pattern), plus the structural invariants that keep
coverage from silently rotting:

- every guarded entry point refuses inside asyncio.run() (B1);
- a second start on a plain thread refuses with the FIRST start's
  stack in the message (B2, wrapper-tracked);
- a RAW (unguarded) first start is still caught, fingerprinted as
  Playwright's own loop via its run_as_sync task (B2, unwrapped) —
  this doubles as the end-to-end test-fire of the armed capture:
  the raised message must carry pid/ppid/argv/thread/task context;
- a session open() whose launch fails leaves NO active instance on
  the thread (the Dec 14 leak, closed) — the next start succeeds;
- the ref-counted share is the only way two leases coexist on one
  thread, and the instance stops exactly when the count reaches 0;
- the sys.modules backstop routes later imports of sync_playwright
  through the guard;
- statically: no production file outside playwright_guard.py calls
  sync_playwright( or imports playwright.sync_api (test files are
  excluded from the scan — they drive the guard through its own
  seams and fakes; the ban governs production call sites);
- the loop-stall watchdog reports a frozen loop with evidence
  instead of letting it hang silently (the Marionette shape).

Tests needing a real Playwright skip when it is not installed on
the machine (the Muse host has none); they run for real on the
installs (Mint VM verified for this pass).

Run:  python3 operator/tests/test_playwright_guard_offline.py
"""

import asyncio
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites).
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.switchboard import playwright_guard  # noqa: E402
from the_operator.switchboard.gemini_web import PlaywrightGeminiSession  # noqa: E402
from the_operator.switchboard.playwright_guard import (  # noqa: E402
    LoopStallWatchdog,
    SyncInAsyncContextError,
    SyncPlaywrightAlreadyActiveError,
    acquire_shared_sync_playwright,
    assert_not_on_loop_thread,
    start_sync_playwright,
    thread_active_playwright,
)


def _playwright_available():
    try:
        import playwright.sync_api  # noqa: F401

        return True
    except Exception:
        return False


_HAVE_PW = _playwright_available()


class _FakePlaywright:
    """A stand-in for a started Playwright object: records stops."""

    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


class _FakeContextManager:
    def __init__(self, pw):
        self._pw = pw

    def start(self):
        return self._pw


def _fake_factory(sink):
    """A sync_playwright factory whose start() returns a fresh fake
    and records it in sink (so tests can see what was started)."""

    def factory():
        pw = _FakePlaywright()
        sink.append(pw)
        return _FakeContextManager(pw)

    return factory


class LoopCheckTests(unittest.TestCase):
    """B1: the loop refusal needs no Playwright at all — the guard
    raises before the factory is ever resolved."""

    def test_plain_thread_passes(self):
        self.assertIsNone(assert_not_on_loop_thread("test entry point"))

    def test_inside_asyncio_run_raises_with_capture(self):
        async def attempt():
            assert_not_on_loop_thread("test entry point", seat="s", routing="r")

        with self.assertRaises(SyncInAsyncContextError) as cm:
            asyncio.run(attempt())
        msg = str(cm.exception)
        # The capture is the product: it must name the process, the
        # thread, the coroutine driving the loop, and the full stack.
        for needle in ("pid=", "ppid=", "argv=", "thread=", "current_task",
                       "attempt", "stack (thread root)",
                       "active_instance_on_thread=False"):
            self.assertIn(needle, msg)

    def test_start_inside_asyncio_run_raises_sync_in_async(self):
        async def attempt():
            start_sync_playwright(seat="s")

        with self.assertRaises(SyncInAsyncContextError):
            asyncio.run(attempt())
        self.assertIsNone(thread_active_playwright())

    def test_session_open_inside_asyncio_run_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = PlaywrightGeminiSession(
                os.path.join(tmp, "seat-profile"), headless=True,
                log=lambda msg: None)

            async def attempt():
                session.open()

            with self.assertRaises(SyncInAsyncContextError):
                asyncio.run(attempt())

    def test_marionette_open_inside_asyncio_run_raises_before_factory(self):
        # The Marionette branch's guard must fire before the session
        # factory runs — a factory call would mean the socket path
        # was already entered on the loop thread.
        from the_operator.switchboard.gemini_marionette import (
            MarionetteGeminiSession,
        )

        called = []

        def factory():
            called.append(True)
            raise AssertionError("factory must not run on a loop thread")

        session = MarionetteGeminiSession({}, log=lambda msg: None,
                                          session_factory=factory)

        async def attempt():
            session.open()

        with self.assertRaises(SyncInAsyncContextError):
            asyncio.run(attempt())
        self.assertEqual(called, [])


class FakePlaywrightGuardTests(unittest.TestCase):
    """B2 and the ref-counted owner, driven through a fake factory
    injected at the guard's own seam (the fake creates no loop, so
    these pin the thread-local half of the model exactly)."""

    def setUp(self):
        self.started = []
        playwright_guard._reset_for_tests()
        playwright_guard._REAL_FACTORY = _fake_factory(self.started)

    def tearDown(self):
        playwright_guard._reset_for_tests()

    def test_double_start_raises_already_active_with_first_stack(self):
        lease = start_sync_playwright(seat="seat-one", routing="test")
        try:
            with self.assertRaises(SyncPlaywrightAlreadyActiveError) as cm:
                start_sync_playwright(seat="seat-two", routing="test")
            msg = str(cm.exception)
            # The first instance is named, and its start stack —
            # which contains THIS test's frames — rides in the
            # message, so a leak identifies its own origin.
            self.assertIn("seat-one", msg)
            self.assertIn("active_instance_start_stack", msg)
            self.assertIn("test_double_start_raises_already_active", msg)
            # Only ONE real start ever happened.
            self.assertEqual(len(self.started), 1)
        finally:
            lease.stop()
        self.assertTrue(self.started[0].stopped)
        self.assertIsNone(thread_active_playwright())

    def test_start_after_stop_succeeds(self):
        start_sync_playwright(seat="a").stop()
        lease = start_sync_playwright(seat="b")
        lease.stop()
        self.assertEqual(len(self.started), 2)

    def test_shared_acquire_refcounts(self):
        first = acquire_shared_sync_playwright(seat="one")
        second = acquire_shared_sync_playwright(seat="two")
        self.assertIs(first.playwright, second.playwright)
        self.assertEqual(len(self.started), 1)
        # A plain start still refuses while the shared instance lives.
        with self.assertRaises(SyncPlaywrightAlreadyActiveError):
            start_sync_playwright(seat="three")
        first.stop()
        self.assertFalse(self.started[0].stopped)  # one lease remains
        self.assertIsNotNone(thread_active_playwright())
        second.stop()
        self.assertTrue(self.started[0].stopped)  # count hit zero
        self.assertIsNone(thread_active_playwright())

    def test_lease_context_manager_releases(self):
        with start_sync_playwright(seat="ctx") as pw:
            self.assertIs(pw, self.started[0])
            self.assertIsNotNone(thread_active_playwright())
        self.assertIsNone(thread_active_playwright())
        self.assertTrue(self.started[0].stopped)


@unittest.skipUnless(_HAVE_PW, "Playwright not installed on this machine")
class RealPlaywrightGuardTests(unittest.TestCase):
    """The real-API test-fires (Kimi's condition: an untested
    capture is not armed). These start Playwright's driver only —
    no browser is launched."""

    def tearDown(self):
        # A leaked record here would poison later suites in the same
        # discover process; clear defensively after real-API tests.
        rec = thread_active_playwright()
        if rec is not None:
            playwright_guard._reset_for_tests()

    def test_real_double_start(self):
        lease = start_sync_playwright(seat="real-one", routing="test")
        try:
            with self.assertRaises(SyncPlaywrightAlreadyActiveError):
                start_sync_playwright(seat="real-two", routing="test")
        finally:
            lease.stop()
        self.assertIsNone(thread_active_playwright())
        start_sync_playwright(seat="real-three").stop()

    def test_raw_first_start_is_caught_by_fingerprint(self):
        # B2 unwrapped: a start that bypassed the guard entirely
        # (third-party code, a raw call) still leaves Playwright's
        # internal loop running on this thread. The guard must catch
        # it, classify it as already-active (NOT as a caller loop),
        # and the capture must fingerprint the loop as Playwright's
        # own via the run_as_sync task.
        raw = playwright_guard._real_factory()().start()
        try:
            with self.assertRaises(SyncPlaywrightAlreadyActiveError) as cm:
                start_sync_playwright(seat="after-raw", routing="test")
            msg = str(cm.exception)
            self.assertIn("loop_matches_active_playwright=True", msg)
            # The dispatcher task's qualname is version-dependent
            # (Connection.run_as_sync in some releases,
            # PlaywrightContextManager.__enter__.<locals>.main in
            # others) — either marker proves the fingerprint fired.
            self.assertTrue(
                "run_as_sync" in msg or "PlaywrightContextManager" in msg,
                msg,
            )
            for needle in ("pid=", "ppid=", "argv=", "thread=",
                           "stack (thread root)"):
                self.assertIn(needle, msg)
        finally:
            raw.stop()

    def test_failed_launch_leaves_no_active_instance(self):
        # The Dec 14 leak, end to end: open() starts Playwright,
        # launch_persistent_context fails (here: a nonexistent
        # browser executable), and the thread must be clean
        # afterwards — the next start succeeds instead of dying as a
        # phantom double-start.
        with tempfile.TemporaryDirectory() as tmp:
            session = PlaywrightGeminiSession(
                os.path.join(tmp, "seat-profile"), headless=True,
                log=lambda msg: None,
                executable_path=os.path.join(tmp, "no-such-browser"))
            with self.assertRaises(Exception):
                session.open()
            self.assertIsNone(thread_active_playwright())
            lease = start_sync_playwright(seat="after-failure")
            lease.stop()


class BackstopTests(unittest.TestCase):
    """The sys.modules backstop: after installation, importing
    sync_playwright yields the guarded factory."""

    def setUp(self):
        self._saved_modules = {
            name: sys.modules.get(name)
            for name in ("playwright", "playwright.sync_api")
        }
        self.started = []
        pkg = types.ModuleType("playwright")
        pkg.__path__ = []
        api = types.ModuleType("playwright.sync_api")
        api.sync_playwright = _fake_factory(self.started)
        pkg.sync_api = api
        sys.modules["playwright"] = pkg
        sys.modules["playwright.sync_api"] = api
        playwright_guard._reset_for_tests()

    def tearDown(self):
        for name, mod in self._saved_modules.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod
        playwright_guard._reset_for_tests()
        if _HAVE_PW:
            # Restore the import-time state for later suites.
            playwright_guard.install_runtime_backstop()

    def test_backstop_routes_imports_through_guard(self):
        self.assertTrue(playwright_guard.install_runtime_backstop())
        self.assertTrue(playwright_guard.runtime_backstop_installed())
        from playwright.sync_api import sync_playwright

        handle = sync_playwright().start()
        try:
            self.assertIs(handle._lease.playwright, self.started[0])
            with self.assertRaises(SyncPlaywrightAlreadyActiveError):
                sync_playwright().start()
        finally:
            handle.stop()
        self.assertIsNone(thread_active_playwright())

    def test_backstop_start_inside_loop_raises(self):
        self.assertTrue(playwright_guard.install_runtime_backstop())
        from playwright.sync_api import sync_playwright

        async def attempt():
            sync_playwright().start()

        with self.assertRaises(SyncInAsyncContextError):
            asyncio.run(attempt())


class StaticCoverageTests(unittest.TestCase):
    """The structural invariant: outside playwright_guard.py, no
    production file calls sync_playwright( and none imports
    playwright.sync_api. (The vendored switchboard tree is scanned
    too — it is async-only today, and its hash pinning makes any
    drift loud; test files are excluded by design, see docstring.)"""

    # The lookbehind keeps longer identifiers out (start_sync_
    # playwright, acquire_shared_sync_playwright are the sanctioned
    # wrapper's own name), while a raw call — bare or through an
    # attribute (sync_api.sync_playwright() — still matches.
    _CALL = re.compile(r"(?<![\w])sync_playwright\s*\(")
    _IMPORT = re.compile(r"playwright\.sync_api")

    def _scan(self, roots):
        offenders = []
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for name in filenames:
                    if not name.endswith(".py"):
                        continue
                    path = os.path.join(dirpath, name)
                    if os.path.basename(path) == "playwright_guard.py":
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    if self._CALL.search(text) or self._IMPORT.search(text):
                        offenders.append(os.path.relpath(path, REPO))
        return offenders

    def test_no_raw_sync_playwright_outside_guard(self):
        # operator/tests is excluded: fakes and fixtures there drive
        # the guard through its seams. Scan the two production trees
        # plus the package's non-test modules and the root shims.
        roots = [
            os.path.join(REPO, "operator", "switchboard"),
            os.path.join(REPO, "switchboard"),
        ]
        offenders = self._scan(roots)
        pkg_offenders = []
        operator_dir = os.path.join(REPO, "operator")
        for name in os.listdir(operator_dir):
            if name.endswith(".py"):
                path = os.path.join(operator_dir, name)
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                if self._CALL.search(text) or self._IMPORT.search(text):
                    pkg_offenders.append(f"operator/{name}")
        for shim in ("panel.py", "the_operator.py"):
            path = os.path.join(REPO, shim)
            if os.path.exists(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                if self._CALL.search(text) or self._IMPORT.search(text):
                    pkg_offenders.append(shim)
        self.assertEqual(offenders + pkg_offenders, [])


class WatchdogTests(unittest.TestCase):
    """The stall watchdog: a loop frozen by a blocking call must be
    reported with evidence, not hang in silence."""

    def test_watchdog_reports_frozen_loop(self):
        reports = []
        done = threading.Event()

        def run_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            async def blocker():
                time.sleep(1.6)  # the freeze: blocking I/O on the loop thread

            watchdog = LoopStallWatchdog(
                loop, stall_after_s=0.5, poll_s=0.05,
                on_stall=reports.append)
            watchdog.start()
            loop.run_until_complete(blocker())
            watchdog.stop()
            loop.close()
            done.set()

        thread = threading.Thread(target=run_loop, daemon=True)
        thread.start()
        self.assertTrue(done.wait(timeout=10))
        self.assertEqual(len(reports), 1)
        report = reports[0]
        self.assertGreaterEqual(report["beats"], 1)
        self.assertIn("thread_stacks", report)
        self.assertIn("blocker", report["thread_stacks"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
