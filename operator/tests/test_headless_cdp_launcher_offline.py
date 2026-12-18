#!/usr/bin/env python3
"""Offline tests for the standalone Windows headless CDP launcher.

Everything live is fabricated -- netstat, the CIM process table, Popen, the
CDP HTTP probe, the clock -- so these tests prove the REFUSALS and the
ownership rules exactly, and prove nothing about a real Chrome. That split
is the point: the dangerous bugs here are adopting a stranger, launching
into the default profile, exposing CDP, or killing a browser we did not
start, and all four are decidable offline. Whether a real headless Chrome
on the desktop PC / the laptop binds, answers, and closes cleanly stays
an owed live check, named as such.

Run:  python3 operator/tests/test_headless_cdp_launcher_offline.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401, E402  (pin stdlib first)

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.switchboard.headless_cdp_launcher import (  # noqa: E402
    CREATE_NO_WINDOW,
    HeadlessCdpError,
    HeadlessCdpLauncher,
)

PORT = 9222
VERSION = {"Browser": "Chrome/999.0",
           "webSocketDebuggerUrl": f"ws://127.0.0.1:{PORT}/devtools/browser/abc-123"}


class FakeProc:
    """A Popen handle that records exactly what was done to it."""

    def __init__(self, pid=4321, exit_code=None, stubborn=False):
        self.pid = pid
        self._exit = exit_code
        self.stubborn = stubborn
        self.actions = []

    def poll(self):
        return self._exit

    def wait(self, timeout=None):
        self.actions.append(("wait", timeout))
        if self._exit is None and self.stubborn:
            raise subprocess.TimeoutExpired("chrome", timeout)
        if self._exit is None:
            self._exit = 0
        return self._exit

    def terminate(self):
        self.actions.append("terminate")
        if not self.stubborn:
            self._exit = -15

    def kill(self):
        self.actions.append("kill")
        self._exit = -9


class FakeWindows:
    """netstat + CIM + Popen over one mutable, fabricated machine."""

    def __init__(self, profile, chrome):
        self.profile = profile
        self.chrome = chrome
        self.listeners = []       # [(address, pid)]
        self.processes = {}       # pid -> command line or None
        self.launches = []
        self.proc = FakeProc()
        self.on_launch = None     # test hook: what the launch "causes"

    def command(self, profile=None, headless=True, port=PORT,
                address="127.0.0.1", extra=""):
        parts = [f'"{self.chrome}"']
        if headless:
            parts.append("--headless=new")
        if address is not None:
            parts.append(f"--remote-debugging-address={address}")
        if port is not None:
            parts.append(f"--remote-debugging-port={port}")
        parts.append(f"--user-data-dir={profile or self.profile}")
        if extra:
            parts.append(extra)
        parts.append("about:blank")
        return " ".join(parts)

    def runner(self, argv, timeout=15):
        if argv[0] == "netstat":
            if argv[-1] == "tcpv6":
                rows = [r for r in self.listeners if ":" in r[0]]
            else:
                rows = [r for r in self.listeners if ":" not in r[0]]
            return "\n".join(
                f"  TCP    {addr}:{PORT}    0.0.0.0:0    LISTENING    {pid}"
                for addr, pid in rows)
        if argv[0] == "powershell.exe":
            return json.dumps([{"ProcessId": pid, "CommandLine": cmd}
                               for pid, cmd in self.processes.items()])
        raise AssertionError(f"unexpected helper command {argv!r}")

    def popen(self, argv, **kwargs):
        self.launches.append((argv, kwargs))
        if self.on_launch is not None:
            self.on_launch(self, argv)
        else:
            # The ordinary success: our PID listens, with our exact argv as
            # its CIM command line.
            self.listeners = [("127.0.0.1", self.proc.pid)]
            self.processes[self.proc.pid] = \
                f'"{argv[0]}" ' + " ".join(argv[1:])
        return self.proc


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self._tmp.name
        self.profile = os.path.join(root, "the-operator", "chatgpt-profile")
        os.makedirs(self.profile)
        # Presence only -- the launcher must never need profile contents.
        with open(os.path.join(self.profile, "Local State"), "w") as fh:
            fh.write("{}")
        self.chrome = os.path.join(root, "chrome.exe")
        with open(self.chrome, "w") as fh:
            fh.write("not a real browser")
        self.win = FakeWindows(self.profile, self.chrome)
        self.now = [1000.0]
        self.closed = []

    def tearDown(self):
        self._tmp.cleanup()

    def make(self, probe=lambda: dict(VERSION), **overrides):
        kwargs = dict(
            profile_dir=self.profile, chrome_path=self.chrome,
            startup_timeout_s=5, _platform="Windows",
            _popen=self.win.popen, _runner=self.win.runner, _probe=probe,
            _sleep=lambda s: self.now.__setitem__(0, self.now[0] + s),
            _monotonic=lambda: self.now[0],
            _browser_close=self.closed.append)
        kwargs.update(overrides)
        return HeadlessCdpLauncher(**kwargs)

    # -- configuration refusals -------------------------------------------
    def test_remote_wildcard_and_localhost_cdp_are_refused(self):
        for url in ("http://192.0.2.20:9222", "http://0.0.0.0:9222",
                    "http://localhost:9222", "http://127.0.0.1:80",
                    "https://127.0.0.1:9222", "http://127.0.0.1:9222/json",
                    "http://user@127.0.0.1:9222", "http://127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(HeadlessCdpError):
                self.make(cdp_url=url)

    def test_non_windows_is_refused_not_approximated(self):
        with self.assertRaises(HeadlessCdpError):
            self.make(_platform="Linux")

    def test_default_profile_is_refused(self):
        default = os.path.join(self._tmp.name, "Google", "Chrome", "User Data")
        os.makedirs(default)
        with open(os.path.join(default, "Local State"), "w") as fh:
            fh.write("{}")
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=default)

    def test_missing_profile_is_refused_and_not_created(self):
        missing = os.path.join(self._tmp.name, "nope", "profile")
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=missing)
        self.assertFalse(os.path.exists(missing))

    def test_empty_directory_is_not_a_profile(self):
        empty = os.path.join(self._tmp.name, "empty")
        os.makedirs(empty)
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=empty)

    def test_fresh_profile_needs_explicit_opt_in_and_chrome_creates_it(self):
        # Dec 18, 2026 live blocker: no profile existed, so a launcher that
        # only reuses profiles could never start a new seat. Opt-in is
        # explicit, the directory starts absent, and success requires the
        # "Local State" Chrome itself writes -- nothing is copied in.
        fresh = os.path.join(self._tmp.name, "new", "chatgpt-profile")
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=fresh)
        self.win = FakeWindows(fresh, self.chrome)
        def chrome_first_run(win, argv):
            with open(os.path.join(fresh, "Local State"), "w") as fh:
                fh.write("{}")
            win.listeners = [("127.0.0.1", win.proc.pid)]
            win.processes[win.proc.pid] = f'"{argv[0]}" ' + " ".join(argv[1:])
        self.win.on_launch = chrome_first_run
        info = self.make(profile_dir=fresh, allow_fresh_profile=True).ensure()
        self.assertTrue(info["owned"])

    def test_fresh_opt_in_still_refuses_a_nonempty_wrong_directory(self):
        wrong = os.path.join(self._tmp.name, "documents")
        os.makedirs(wrong)
        with open(os.path.join(wrong, "taxes.txt"), "w") as fh:
            fh.write("not a profile")
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=wrong, allow_fresh_profile=True)

    def test_fresh_chrome_that_writes_no_profile_is_refused(self):
        fresh = os.path.join(self._tmp.name, "ghost", "profile")
        self.win = FakeWindows(fresh, self.chrome)
        with self.assertRaises(HeadlessCdpError):
            self.make(profile_dir=fresh, allow_fresh_profile=True).ensure()
        # Our verified process is stopped cleanly, never left holding it.
        self.assertEqual(self.closed, [VERSION["webSocketDebuggerUrl"]])

    def test_unbounded_timeout_and_missing_chrome_are_refused(self):
        with self.assertRaises(HeadlessCdpError):
            self.make(startup_timeout_s=10 ** 9)
        with self.assertRaises(HeadlessCdpError):
            self.make(chrome_path=os.path.join(self._tmp.name, "chrome.exe.missing"))

    # -- the one happy launch ----------------------------------------------
    def test_launch_is_headless_windowless_loopback_and_owned(self):
        launcher = self.make()
        info = launcher.ensure()
        self.assertEqual(info, {"pid": 4321, "owned": True,
                                "profile_dir": self.profile,
                                "cdp_url": "http://127.0.0.1:9222",
                                "browser": "Chrome/999.0"})
        (argv, kwargs), = self.win.launches
        self.assertEqual(kwargs["creationflags"], CREATE_NO_WINDOW)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        for flag in ("--headless=new", "--remote-debugging-address=127.0.0.1",
                     "--remote-debugging-port=9222",
                     f"--user-data-dir={self.profile}", "about:blank"):
            self.assertIn(flag, argv)
        # No sandbox/security/automation-hiding surgery, and no service URL.
        joined = " ".join(argv)
        for banned in ("--no-sandbox", "AutomationControlled",
                       "--disable-web-security", "http://", "https://"):
            self.assertNotIn(banned, joined)
        # A second ensure() reuses the proven browser, never relaunches.
        self.assertEqual(launcher.ensure()["pid"], 4321)
        self.assertEqual(len(self.win.launches), 1)

    def test_stop_closes_only_our_handle_cleanly_then_idempotently(self):
        launcher = self.make()
        launcher.ensure()
        launcher.stop()
        self.assertEqual(self.closed, [VERSION["webSocketDebuggerUrl"]])
        self.assertNotIn("terminate", self.win.proc.actions)
        launcher.stop()         # idempotent: nothing left to touch
        self.assertEqual(len(self.closed), 1)

    def test_stop_falls_back_to_terminate_of_the_same_handle(self):
        launcher = self.make(
            _browser_close=lambda _url: (_ for _ in ()).throw(OSError("gone")))
        launcher.ensure()
        launcher.stop()
        self.assertIn("terminate", self.win.proc.actions)

    # -- strangers, GUI sessions, orphans ----------------------------------
    def test_foreign_listener_is_refused_never_adopted_or_launched_over(self):
        self.win.listeners = [("127.0.0.1", 777)]
        self.win.processes[777] = self.win.command(
            profile=os.path.join(self._tmp.name, "someone-elses"))
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()
        self.assertEqual(self.win.launches, [])

    def test_wildcard_bound_listener_is_refused(self):
        self.win.listeners = [("0.0.0.0", 777)]
        self.win.processes[777] = self.win.command()
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()
        self.assertEqual(self.win.launches, [])

    def test_gui_chrome_on_the_profile_is_refused(self):
        # A human's visible session must be neither driven nor fought.
        self.win.listeners = [("127.0.0.1", 777)]
        self.win.processes[777] = self.win.command(headless=False)
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()
        self.assertEqual(self.win.launches, [])

    def test_profile_holder_without_the_port_is_refused(self):
        self.win.processes[777] = self.win.command(port=None, address=None)
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()
        self.assertEqual(self.win.launches, [])

    def test_unreadable_chrome_command_line_fails_closed(self):
        self.win.processes[777] = None
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()

    def test_verified_existing_headless_is_adopted_and_never_stopped(self):
        self.win.listeners = [("127.0.0.1", 777)]
        self.win.processes[777] = self.win.command()
        launcher = self.make()
        info = launcher.ensure()
        self.assertEqual((info["pid"], info["owned"]), (777, False))
        self.assertEqual(self.win.launches, [])
        launcher.stop()
        self.assertEqual(self.closed, [])       # not ours: left running

    # -- races and bounded failure ------------------------------------------
    def test_port_taken_between_check_and_bind_stops_only_ours(self):
        def race(win, _argv):
            win.listeners = [("127.0.0.1", 999)]
            win.processes[999] = win.command()
            win.processes[win.proc.pid] = win.command()
        self.win.on_launch = race
        with self.assertRaises(HeadlessCdpError):
            self.make().ensure()
        # Only our handle was stopped, and NO Browser.close was sent: the
        # answering endpoint belonged to pid 999, so a polite close would
        # have closed a stranger's browser.
        self.assertIn("terminate", self.win.proc.actions)
        self.assertEqual(self.closed, [])

    def test_websocket_pointing_elsewhere_is_refused(self):
        bad = dict(VERSION,
                   webSocketDebuggerUrl="ws://127.0.0.1:9333/devtools/browser/x")
        with self.assertRaises(HeadlessCdpError):
            self.make(probe=lambda: bad).ensure()
        self.assertIn("terminate", self.win.proc.actions)

    def test_startup_timeout_is_bounded_and_stops_our_process(self):
        launcher = self.make(probe=lambda: None, startup_timeout_s=2)
        with self.assertRaises(HeadlessCdpError):
            launcher.ensure()
        self.assertLessEqual(self.now[0], 1002.0 + 0.001)
        self.assertIn("terminate", self.win.proc.actions)

    def test_early_exit_is_a_named_failure_not_a_wait(self):
        self.win.proc = FakeProc(exit_code=21)
        with self.assertRaises(HeadlessCdpError) as caught:
            self.make(probe=lambda: None).ensure()
        self.assertIn("exited", str(caught.exception))

    def test_unreadable_process_table_fails_closed(self):
        with self.assertRaises(HeadlessCdpError):
            self.make(_runner=lambda _a, timeout=15: None).ensure()
        self.assertEqual(self.win.launches, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
