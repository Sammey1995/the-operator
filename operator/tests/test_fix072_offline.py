#!/usr/bin/env python3
"""Offline regression tests for FIX-072 (Dec 17, 2026, 16:04 heartbeat).

The seat interlock's IDENTITY and COVERAGE, as opposed to the lock
mechanics FIX-045/052 hardened:

* Lock identity came from diagnostic env vars (dirname of the
  liveness/log path, default /tmp/locks): two Panels differing only
  in PANEL_LIVENESS_FILE both held "chatgpt" at once, and unlinking
  a held lock file let a second driver flock a fresh inode. The base
  is now a fixed per-user state dir, pinned at construction, with an
  inode re-check after flock.
* panel_status and login touched seats with no lock, and status
  mutates (spawns clients, drops a concurrent ask's client on error,
  can open a login window / run re-login). Status now try-locks per
  seat (busy = holder + history, no probe, never a wait); login takes
  the lock outright.
* _engine() was unguarded check-then-set: a status+ask race built two
  engines and leaked one.
* A non-JSON consult_id raised after the flock and wedged the seat
  until process death; a huge one made the holder unreadable.
* Smaller: registry popped before OS unlock, consult duplicate /
  bare-string / unknown-spelled-like-a-lock-key shapes, disabled
  Gemini locking before its disabled check, and the library shapes
  (acquire_all string, inf/NaN waits, Windows names, release_all
  stopping early, wall-clock deadline).

Offline and hermetic: temp lock dirs, engine doubles, no AI, no
network, no install config, no real state dir touched (the one
resolver test only COMPUTES the path).

Run:  python3 operator/tests/test_fix072_offline.py
"""

import errno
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


class _FakeEngine:
    """An engine double that records every touch. status() can be told
    to raise the generic error whose real handler drops the client —
    the point of several tests is that it is never called at all."""

    def __init__(self, name="chatgpt", on_status=None, on_login=None):
        self.name = name
        self.asks = 0
        self.statuses = 0
        self.logins = 0
        self._on_status = on_status
        self._on_login = on_login

    def ask(self, prompt, **kwargs):
        self.asks += 1
        return {"engine": self.name, "status": "ok", "answer": "x",
                "error": None, "elapsed_s": 0.0}

    def status(self):
        self.statuses += 1
        if self._on_status:
            self._on_status()
        return {"engine": self.name, "state": "ready",
                "detail": "fake ready", "elapsed_s": 0.0}

    def login(self, supplied_code=None, code_prompt=None):
        self.logins += 1
        if self._on_login:
            self._on_login()
        return {"engine": self.name, "action": "login", "status": "ok",
                "detail": "fake login", "elapsed_s": 0.0}

    def close(self):
        pass


def _panel(tmp, config=None):
    # A non-empty programmatic config: Panel(config={}) loads from
    # disk, and this suite also runs on installs with a real config.
    panel = panel_mod.Panel(config=config or {"panel": {}})
    panel._lock_base_dir = lambda: tmp
    return panel


def _only_chatgpt(tmp):
    """A Panel where only ChatGPT is enabled, so panel_status probes
    exactly the seat under test (TokenCrunch off too)."""
    panel = _panel(tmp, {"panel": {},
                         "gemini": {"enabled": False},
                         "perplexity": {"enabled": False},
                         "tokencrunch": {"enabled": False}})
    return panel


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name
        # Liveness history stays in the temp dir too: status tests
        # must never read or write an install's real record.
        patcher = mock.patch.dict(os.environ, {
            "PANEL_LIVENESS_FILE": os.path.join(self.base, "liveness.json")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _hold(self, key, consult_id="other-driver"):
        lock = seat_locks.SeatLock(self.base, key, consult_id=consult_id)
        self.assertTrue(lock.acquire())
        self.addCleanup(lock.release)
        return lock

    def _assert_free(self, key):
        probe = seat_locks.SeatLock(self.base, key)
        self.assertTrue(probe.acquire(), f"{key} must not be held")
        probe.release()


class LockIdentityTests(_TmpCase):
    def test_diagnostic_env_cannot_split_the_interlock(self):
        # The proven bug verbatim: two Panels differing only in
        # diagnostic env both held "chatgpt". The state dir is
        # redirected (in code, the visible test seam) to the temp
        # base; every diagnostic variable then differs between the
        # two constructions, and exclusion must still hold.
        with mock.patch.object(panel_mod, "_operator_state_dir",
                               lambda: self.base):
            with mock.patch.dict(os.environ, {
                    "PANEL_LIVENESS_FILE": "/elsewhere/a/liveness.json",
                    "PANEL_LOG_FILE": "/elsewhere/a/panel.log",
                    "TMPDIR": "/elsewhere/a", "TEMP": "/elsewhere/a"}):
                first = panel_mod.Panel(config={"panel": {}})
            with mock.patch.dict(os.environ, {
                    "PANEL_LIVENESS_FILE": "/elsewhere/b/liveness.json",
                    "PANEL_LOG_FILE": "/elsewhere/b/panel.log",
                    "TMPDIR": "/elsewhere/b", "TEMP": "/elsewhere/b"}):
                second = panel_mod.Panel(config={"panel": {}})
        self.assertEqual(first._lock_base_dir(), second._lock_base_dir())
        acquired, holder = first._acquire_lock_key("chatgpt")
        self.assertTrue(acquired)
        try:
            acquired2, holder2 = second._acquire_lock_key("chatgpt")
            self.assertFalse(acquired2)
            self.assertIsNotNone(holder2)
        finally:
            first.close()
            second.close()

    @unittest.skipIf(sys.platform.startswith("win"),
                     "POSIX home-from-passwd shape; Windows anchors LOCALAPPDATA")
    def test_real_resolver_ignores_diagnostic_and_home_env(self):
        # Computes the path only — nothing is created. HOME and XDG
        # join the diagnostic variables: launch environments rewrite
        # all of them, and none may move the interlock.
        plain = panel_mod._operator_state_dir()
        with mock.patch.dict(os.environ, {
                "PANEL_LIVENESS_FILE": "/elsewhere/liveness.json",
                "PANEL_LOG_FILE": "/elsewhere/panel.log",
                "TMPDIR": "/elsewhere", "HOME": "/elsewhere/home",
                "XDG_STATE_HOME": "/elsewhere/state"}):
            self.assertEqual(panel_mod._operator_state_dir(), plain)
        self.assertTrue(plain.endswith(
            os.path.join(".local", "state", "the-operator")), plain)
        self.assertNotIn(tempfile.gettempdir(), plain)

    def test_lock_base_pinned_at_construction(self):
        # A long-lived server's interlock must not move mid-life even
        # if its environment does.
        panel = _panel(self.base)
        panel._lock_base = self.base
        del panel._lock_base_dir  # back to the real method
        with mock.patch.dict(os.environ,
                             {"PANEL_LIVENESS_FILE": "/elsewhere/x.json"}):
            self.assertEqual(panel._lock_base_dir(), self.base)

    @unittest.skipIf(
        sys.platform.startswith("win"),
        "POSIX-only attack shape: Windows sharing/byte-range locking "
        "refuses to unlink the open lock file at all (WinError 32, seen "
        "live Dec 17, 2026), so a held lock cannot be unlinked under "
        "acquisition there; the inode re-check still runs, it just has "
        "no unlink to catch")
    def test_unlinked_under_acquisition_is_retried_not_granted(self):
        # The file is unlinked between open and the identity check:
        # the flocked inode excludes nobody, so acquisition must
        # retry on the path as it now stands — and the lock it ends
        # up with must genuinely exclude a second driver.
        path = os.path.join(self.base, "locks", "chatgpt.lock")
        real = seat_locks._try_lock
        state = {"n": 0}

        def unlink_once(fd):
            got = real(fd)
            state["n"] += 1
            if state["n"] == 1 and got:
                os.unlink(path)
            return got

        lock = seat_locks.SeatLock(self.base, "chatgpt")
        with mock.patch.object(seat_locks, "_try_lock", unlink_once):
            self.assertTrue(lock.acquire())
        try:
            self.assertGreaterEqual(state["n"], 2)
            other = seat_locks.SeatLock(self.base, "chatgpt")
            self.assertFalse(other.acquire(),
                             "the retried lock must exclude for real")
        finally:
            lock.release()

    @unittest.skipIf(
        sys.platform.startswith("win"),
        "POSIX-only attack shape: Windows sharing/byte-range locking "
        "refuses to unlink the open lock file at all (WinError 32, seen "
        "live Dec 17, 2026), so a held lock cannot be unlinked under "
        "acquisition there; the inode re-check still runs, it just has "
        "no unlink to catch")
    def test_path_replaced_forever_fails_loud_never_grants(self):
        path = os.path.join(self.base, "locks", "chatgpt.lock")
        real = seat_locks._try_lock

        def always_unlink(fd):
            got = real(fd)
            if got and os.path.exists(path):
                os.unlink(path)
            return got

        lock = seat_locks.SeatLock(self.base, "chatgpt")
        with mock.patch.object(seat_locks, "_try_lock", always_unlink):
            with self.assertRaises(OSError) as ctx:
                lock.acquire()
        self.assertEqual(ctx.exception.errno, errno.ESTALE)
        self._assert_free("chatgpt")


class StatusLockTests(_TmpCase):
    def test_busy_seat_is_reported_not_probed(self):
        self._hold("chatgpt")
        panel = _only_chatgpt(self.base)
        fake = _FakeEngine()
        panel._engines["chatgpt"] = fake
        out = panel.panel_status()
        self.assertEqual(out["chatgpt"]["state"], "seat_busy")
        self.assertEqual(out["chatgpt"]["holder"]["consult_id"], "other-driver")
        self.assertEqual(out["chatgpt"]["lock_dir"],
                         os.path.join(self.base, "locks"))
        self.assertEqual(fake.statuses, 0, "a held seat must not be probed")
        # Liveness still attaches (history only, no fresh probe).
        self.assertEqual(out["chatgpt"]["liveness"]["state"], "seat_busy")

    def test_status_cannot_drop_a_concurrent_asks_client(self):
        # Same Panel, serve() shape: an ask in flight on one thread,
        # status on another. The fake's status raises the generic
        # error whose real handler _drop_client()s — it must simply
        # never run while the ask holds the seat.
        panel = _only_chatgpt(self.base)
        entered, release = threading.Event(), threading.Event()

        class Blocking(_FakeEngine):
            def ask(self, prompt, **kwargs):
                entered.set()
                release.wait(timeout=10)
                return super().ask(prompt, **kwargs)

        def explode():
            raise AssertionError("status probed a held seat")

        fake = Blocking(on_status=explode)
        panel._engines["chatgpt"] = fake
        result = {}
        t = threading.Thread(
            target=lambda: result.update(res=panel.ask_chatgpt("q")),
            daemon=True)
        t.start()
        try:
            self.assertTrue(entered.wait(timeout=5))
            out = panel.panel_status()
            self.assertEqual(out["chatgpt"]["state"], "seat_busy")
            self.assertIn("same_panel_thread", out["chatgpt"]["holder"])
            self.assertEqual(fake.statuses, 0)
        finally:
            release.set()
            t.join(timeout=5)
        self.assertEqual(result["res"]["status"], "ok")

    def test_free_seat_is_probed_under_the_lock(self):
        panel = _only_chatgpt(self.base)
        seen = {}

        def during():
            probe = seat_locks.SeatLock(self.base, "chatgpt")
            seen["excluded"] = not probe.acquire()
            if not seen["excluded"]:
                probe.release()

        fake = _FakeEngine(on_status=during)
        panel._engines["chatgpt"] = fake
        out = panel.panel_status()
        self.assertEqual(out["chatgpt"]["state"], "ready")
        self.assertEqual(out["chatgpt"]["lock_dir"],
                         os.path.join(self.base, "locks"))
        self.assertTrue(seen["excluded"],
                        "another driver must be excluded during the probe")
        self._assert_free("chatgpt")  # and the lock is handed back

    def test_owner_thread_status_probes_under_its_own_lock(self):
        # No deadlock, no self-busy: the thread holding the seat may
        # status it, and still holds it afterwards.
        panel = _only_chatgpt(self.base)
        fake = _FakeEngine()
        panel._engines["chatgpt"] = fake
        acquired, _ = panel._acquire_lock_key("chatgpt")
        self.assertTrue(acquired)
        try:
            out = panel.panel_status()
            self.assertEqual(out["chatgpt"]["state"], "ready")
            self.assertEqual(fake.statuses, 1)
            self.assertIn("chatgpt", panel._held_locks)
        finally:
            panel.close()

    def test_gemini_half_free_status_hands_the_free_half_back(self):
        # Browser held, API free: busy, no probe of either route, and
        # status must not squat on the API lock it took on the way in.
        self._hold("gemini-browser")
        panel = _panel(self.base, {"panel": {},
                                   "chatgpt": {"enabled": False},
                                   "perplexity": {"enabled": False},
                                   "tokencrunch": {"enabled": False}})
        panel._gemini_status_with_routes = lambda: self.fail(
            "a held Gemini must not be probed")
        out = panel.panel_status()
        self.assertEqual(out["gemini"]["state"], "seat_busy")
        self._assert_free("gemini-api")

    def test_lock_machinery_error_is_an_error_not_a_probe(self):
        panel = _only_chatgpt(self.base)
        fake = _FakeEngine()
        panel._engines["chatgpt"] = fake
        with mock.patch.object(
                seat_locks, "_try_lock",
                side_effect=OSError(errno.ENOLCK, "no locks")):
            out = panel.panel_status()
        self.assertEqual(out["chatgpt"]["state"], "error")
        self.assertEqual(fake.statuses, 0,
                         "unverifiable exclusion grants nothing")


class LoginLockTests(_TmpCase):
    def test_gemini_login_refused_while_browser_held(self):
        self._hold("gemini-browser")
        panel = _panel(self.base)
        fake = _FakeEngine("gemini")
        panel._engines["gemini_browser"] = fake
        res = panel.login("gemini")
        self.assertEqual(res["status"], "seat_busy")
        self.assertEqual(res["failure"], "seat_busy")
        self.assertEqual(fake.logins, 0)

    def test_gemini_login_runs_under_the_browser_lock_only(self):
        panel = _panel(self.base)
        seen = {}

        def during():
            for key in ("gemini-browser", "gemini-api"):
                probe = seat_locks.SeatLock(self.base, key)
                seen[key] = probe.acquire()
                if seen[key]:
                    probe.release()

        panel._engines["gemini_browser"] = _FakeEngine("gemini",
                                                       on_login=during)
        res = panel.login("gemini")
        self.assertEqual(res["status"], "ok")
        self.assertFalse(seen["gemini-browser"], "profile excluded in login")
        self.assertTrue(seen["gemini-api"],
                        "login never touches the API route, so it does not lock it")
        self._assert_free("gemini-browser")

    def test_chatgpt_login_refused_while_held_and_unknown_named(self):
        self._hold("chatgpt")
        panel = _panel(self.base)
        fake = _FakeEngine()
        panel._engines["chatgpt"] = fake
        panel._load_panel_credentials = lambda: None
        res = panel.login("chatgpt")
        self.assertEqual(res["status"], "seat_busy")
        self.assertEqual(fake.statuses, 0,
                         "even login's status probe may not touch a held seat")
        self.assertEqual(panel.login("bogus")["status"], "error")


class EngineCacheTests(_TmpCase):
    def test_concurrent_first_use_builds_one_engine(self):
        panel = _panel(self.base)
        built = []

        class Slow:
            def __init__(self, cfg, log):
                built.append(self)
                time.sleep(0.2)  # the race window, held wide open

        got = []
        with mock.patch.object(panel_mod, "ChatGPTEngine", Slow):
            threads = [threading.Thread(
                target=lambda: got.append(panel._engine("chatgpt")),
                daemon=True) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertEqual(len(built), 1, "one engine, none leaked")
        self.assertTrue(all(g is built[0] for g in got))


class ConsultIdTests(_TmpCase):
    def test_non_json_consult_id_never_wedges_the_seat(self):
        # The proven wedge: ask_seat(consult_id={"a"}) raised after
        # the flock, registry empty, seat busy until process death.
        panel = _panel(self.base)
        panel._engines["chatgpt"] = _FakeEngine()
        res = panel.ask_seat("chatgpt", "q", consult_id={"a"})
        self.assertEqual(res["status"], "ok")
        self.assertEqual(panel._held_locks, {})
        self.assertEqual(panel.ask_seat("chatgpt", "q2")["status"], "ok")

    def test_huge_consult_id_holder_still_readable(self):
        lock = seat_locks.SeatLock(self.base, "chatgpt",
                                   consult_id="x" * 9000)
        self.assertTrue(lock.acquire())
        try:
            holder = seat_locks._read_holder(lock.lock_path)
            self.assertEqual(holder["pid"], os.getpid())
            self.assertLessEqual(len(holder["consult_id"]), 200)
        finally:
            lock.release()

    def test_unprintable_consult_id_is_a_diagnostic_loss_only(self):
        class Hostile:
            def __str__(self):
                raise RuntimeError("no")

        lock = seat_locks.SeatLock(self.base, "chatgpt",
                                   consult_id=Hostile())
        self.assertTrue(lock.acquire())
        lock.release()


class SmallerShapeTests(_TmpCase):
    def test_release_unlocks_before_registry_pop(self):
        panel = _panel(self.base)
        panel._acquire_lock_key("chatgpt")
        lock = panel._held_locks["chatgpt"][0]
        real_release = lock.release
        seen = {}

        def spying_release():
            seen["registered_during_unlock"] = "chatgpt" in panel._held_locks
            real_release()

        lock.release = spying_release
        panel._release_lock_key("chatgpt")
        self.assertTrue(seen["registered_during_unlock"])
        self.assertEqual(panel._held_locks, {})
        self._assert_free("chatgpt")

    def test_consult_duplicate_string_and_unknown_lock_key(self):
        panel = _panel(self.base)
        fake = _FakeEngine()
        panel._engines["chatgpt"] = fake
        out = panel.panel_consult("q", seats=["chatgpt", "chatgpt"])
        self.assertEqual(out["seats"], ["chatgpt"])
        self.assertEqual(fake.asks, 1, "asked once, recorded once")
        out = panel.panel_consult("q", seats="chatgpt")
        self.assertEqual(out["seats"], ["chatgpt"],
                         "a bare string is one seat, not seven characters")
        self.assertEqual(out["answers"]["chatgpt"]["status"], "ok")
        # Unknown spelled like a lock key, that resource held: the
        # typo must read unknown, never retryable-looking contention.
        self._hold("gemini-browser")
        out = panel.panel_consult("q", seats=["gemini-browser"])
        self.assertEqual(out["answers"]["gemini-browser"]["status"], "error")
        self.assertIn("unknown panel seat",
                      out["answers"]["gemini-browser"]["error"])

    def test_disabled_gemini_never_locks_or_reports_busy(self):
        self._hold("gemini-api")
        self._hold("gemini-browser")
        panel = _panel(self.base, {"panel": {},
                                   "gemini": {"enabled": False}})
        self.assertEqual(panel.ask_gemini("q")["status"], "unavailable")
        self.assertEqual(
            panel.ask_seat("gemini-neon", "q")["status"], "unavailable")
        out = panel.panel_consult("q", seats=["gemini-neon", "gemini-api"])
        self.assertEqual(out["answers"]["gemini-neon"]["status"], "unavailable")
        self.assertEqual(out["answers"]["gemini-api"]["status"], "unavailable")

    def test_library_shapes(self):
        with self.assertRaises(ValueError):
            seat_locks.acquire_all(self.base, "ab")
        for wait in (math.inf, -math.inf, math.nan):
            with self.assertRaises(ValueError):
                seat_locks.SeatLock(self.base, "chatgpt", wait_timeout_s=wait)
        for name in ("CON", "con.lock", "COM1", "chatgpt:ads", "chatgpt ",
                     " chatgpt", "chatgpt.", "*", "x" * 300, "a|b", "a\x01b"):
            with self.assertRaises(ValueError, msg=name):
                seat_locks.SeatLock(self.base, name)
        # Every production key still passes, obviously and pinned.
        for name in ("gemini-browser", "gemini-api", "chatgpt", "perplexity"):
            seat_locks.SeatLock(self.base, name)

    def test_release_all_releases_past_a_raising_release(self):
        locks, busy, _ = seat_locks.acquire_all(
            self.base, ["chatgpt", "perplexity"])
        self.assertIsNone(busy)
        real = locks[0].release

        def raising():
            real()
            raise RuntimeError("release broke")

        locks[0].release = raising
        with self.assertRaises(RuntimeError):
            seat_locks.release_all(locks)
        self._assert_free("chatgpt")
        self._assert_free("perplexity")  # the later lock was not abandoned

    def test_wait_deadline_is_monotonic_not_wall_clock(self):
        self._hold("chatgpt")
        contender = seat_locks.SeatLock(self.base, "chatgpt",
                                        wait_timeout_s=0.3)
        # If the deadline consulted the wall clock, this would blow
        # up; monotonic carries it to a plain busy False.
        with mock.patch.object(seat_locks.time, "time",
                               side_effect=AssertionError("wall clock")):
            self.assertFalse(contender.acquire())


if __name__ == "__main__":
    unittest.main(verbosity=2)
