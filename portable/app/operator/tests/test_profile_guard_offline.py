#!/usr/bin/env python3
"""Offline tests for the FIX-010 orphaned-browser startup check
(operator/switchboard/profile_guard.py) and the Gemini engine's
session-failure classification (Dec 15, 2026).

The orphan check exists because the seat lock cannot see a Chromium
whose driver died: these tests pin its precision. A false positive
refuses a legitimate launch; a false negative lets a launch die on
Chromium's singleton error and be recorded as a seat failure. The
/proc tree is fabricated, so both directions are exercised exactly:
right browser + right profile = holder; anything else = not.

The classification tests pin the taxonomy mapping at the engine
layer: orphan contention -> seat_busy (with the orphan's PIDs as
holder metadata), sync-in-asyncio -> seat_infra_error, and neither
message may carry the launch-death signature (the browser failsafe
keys on that signature ONLY, and a mis-keyed classification that
engaged it would be a second bug riding on the first).

Run:  python3 operator/tests/test_profile_guard_offline.py
"""

import asyncio
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites).
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.switchboard import profile_guard  # noqa: E402
from the_operator.switchboard.gemini_browser_engine import GeminiBrowserEngine  # noqa: E402
from the_operator.switchboard.gemini_web import (  # noqa: E402
    PlaywrightGeminiSession,
    SyncInAsyncContextError,
)
from the_operator.switchboard.perplexity_engine import browser_launch_died  # noqa: E402


def _fake_proc(proc_root, pid, argv):
    """One fabricated /proc/<pid> with the given NUL-joined cmdline."""
    pdir = os.path.join(proc_root, str(pid))
    os.makedirs(pdir)
    with open(os.path.join(pdir, "cmdline"), "wb") as fh:
        fh.write(b"\0".join(a.encode() for a in argv) + b"\0")


class OrphanScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proc = os.path.join(self._tmp.name, "proc")
        os.makedirs(self.proc)
        self.profile = os.path.join(self._tmp.name, "seat-profile")
        os.makedirs(self.profile)

    def tearDown(self):
        self._tmp.cleanup()

    def test_finds_browser_holding_the_profile(self):
        _fake_proc(self.proc, 4242, [
            "/usr/lib/chromium/chromium",
            f"--user-data-dir={self.profile}",
            "--headless=new",
        ])
        holders = profile_guard.find_profile_browser_processes(
            self.profile, proc_root=self.proc)
        self.assertEqual([h["pid"] for h in holders], [4242])

    def test_ignores_browser_on_a_different_profile(self):
        _fake_proc(self.proc, 4243, [
            "google-chrome",
            f"--user-data-dir={self.profile}-other",
        ])
        self.assertEqual(
            profile_guard.find_profile_browser_processes(self.profile, proc_root=self.proc),
            [])

    def test_ignores_non_browser_process_naming_the_profile(self):
        # An editor with the profile's config open names the path but
        # is not a browser; the exe-name condition exists for this.
        _fake_proc(self.proc, 4244, [
            "/usr/bin/vim", f"--user-data-dir={self.profile}", "notes.txt",
        ])
        self.assertEqual(
            profile_guard.find_profile_browser_processes(self.profile, proc_root=self.proc),
            [])

    def test_ignores_browser_without_user_data_dir(self):
        # A browser on the DEFAULT profile does not hold the seat's
        # dedicated one (and is separately refused by the dedicated-
        # profile guard if a launch ever aimed at it).
        _fake_proc(self.proc, 4245, ["/usr/lib/chromium/chromium", "--incognito"])
        self.assertEqual(
            profile_guard.find_profile_browser_processes(self.profile, proc_root=self.proc),
            [])

    def test_assert_profile_free_raises_with_holder_metadata(self):
        _fake_proc(self.proc, 4246, [
            "chromium", f"--user-data-dir={self.profile}",
        ])
        with self.assertRaises(profile_guard.ProfileInUseError) as ctx:
            profile_guard.assert_profile_free(self.profile, proc_root=self.proc)
        self.assertEqual(ctx.exception.holders[0]["pid"], 4246)
        # The refusal message must not trip the launch-death
        # detector — the failsafe keys on its signature only.
        self.assertFalse(browser_launch_died(str(ctx.exception)))

    def test_assert_profile_free_passes_when_free(self):
        self.assertEqual(
            profile_guard.assert_profile_free(self.profile, proc_root=self.proc),
            self.profile)


class ClassificationTests(unittest.TestCase):
    def _engine(self):
        # _classify_session_failure is pure (type + message checks);
        # build the engine without __init__ so no config, state
        # files, or subprocesses are touched.
        return object.__new__(GeminiBrowserEngine)

    def test_orphan_error_classifies_seat_busy_with_pids(self):
        exc = profile_guard.ProfileInUseError(
            "/tmp/profile", [{"pid": 777, "cmdline": "chromium ..."}])
        failure, holder = self._engine()._classify_session_failure(exc)
        self.assertEqual(failure, "seat_busy")
        self.assertEqual(holder["orphan_browser_pids"], [777])

    def test_orphan_message_from_worker_classifies_seat_busy(self):
        # Worker-route errors cross the process boundary as strings;
        # the marker match must catch the same family there.
        exc = RuntimeError(
            "worker op 'open' failed: panel browser launch refused: "
            "profile /p is already held by live browser process(es) (pid 88)")
        failure, _holder = self._engine()._classify_session_failure(exc)
        self.assertEqual(failure, "seat_busy")

    def test_sync_in_async_classifies_seat_infra_error(self):
        exc = SyncInAsyncContextError("asked to start inside a running asyncio loop")
        failure, _ = self._engine()._classify_session_failure(exc)
        self.assertEqual(failure, "seat_infra_error")

    def test_playwrights_own_sync_in_async_text_classifies_infra(self):
        # If Playwright's bare error ever reaches the engine anyway
        # (a path that bypasses open()'s pre-check), its text must
        # still classify as infrastructure, not a seat failure.
        exc = RuntimeError(
            "It looks like you are using Playwright Sync API inside "
            "the asyncio loop. Please use the Async API instead.")
        failure, _ = self._engine()._classify_session_failure(exc)
        self.assertEqual(failure, "seat_infra_error")

    def test_generic_error_is_unclassified(self):
        failure, holder = self._engine()._classify_session_failure(
            RuntimeError("some unrelated launch problem"))
        self.assertIsNone(failure)
        self.assertIsNone(holder)


class SyncGuardTests(unittest.TestCase):
    def test_open_inside_asyncio_loop_raises_named_error(self):
        # The pre-check must fire BEFORE Playwright is touched: the
        # named error is what the seat layer classifies, and raising
        # it must not require a browser, a display, or Playwright
        # itself to be installed.
        with tempfile.TemporaryDirectory() as tmp:
            profile = os.path.join(tmp, "seat-profile")
            session = PlaywrightGeminiSession(profile, log=lambda msg: None)

            async def attempt():
                session.open()

            with self.assertRaises(SyncInAsyncContextError):
                asyncio.run(attempt())


if __name__ == "__main__":
    unittest.main(verbosity=2)
