#!/usr/bin/env python3
"""FIX-065 regression tests: dedicated-profile guard + CDP attach.

Evidence: heartbeat-evidence/2026-12-17-1404/e-operator.md. Pins the
proven bypasses: any Chrome on 9222 adopted unverified, symlinks into
the owner's profile, current-user-only defaults (the su route), missing
Brave/Edge/snap/flatpak/beta/Firefox defaults, home/config roots,
orphan-scan misses and false positives, $VAR candidates skipped, and a
configured file crashing unclassified. Fake HOME / fake /proc / AST-
extracted vendored guard only — no browser, no port, no device. Whether
a live install's 9222/profile actually verifies is the live check owed
before fleet sync, not something this suite can claim.

Run:  python3 operator/tests/test_fix065_offline.py
"""

import ast
import base64
import json
import os
import platform
import re
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.switchboard import profile_guard as guard  # noqa: E402


def _vendored():
    """The shipped vendored guard block, ast-extracted (the module needs
    Playwright, which the offline suite deliberately does not)."""
    source = os.path.join(REPO, "switchboard", "chatgpt", "src",
                          "chatgpt_automation_mcp", "browser_controller.py")
    with open(source, encoding="utf-8") as fh:
        text = fh.read()
    tree = ast.parse(text)
    wanted = {
        "_profile_components", "_is_default_profile_path",
        "_normalized_profile", "_panel_profile_candidates",
        "_configured_profile_dir", "_panel_user_data_dir",
        "_expected_cdp_profiles", "_cdp_endpoint",
        "_user_data_dir_from_argv", "_user_data_dir_from_command",
        "_is_process_title", "_user_data_dir_values_from_command",
        "_proc_net_listen_inodes", "_linux_cdp_listeners",
        "_cdp_browser_pid", "_cdp_process_info_pids",
        "_cdp_pid_listeners",
        "_readlink_quiet", "_run_quiet", "_windows_cdp_listeners",
        "_darwin_cdp_listeners", "_find_cdp_listeners",
        "_check_cdp_listener",
    }
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name in wanted)
             or (isinstance(n, ast.ClassDef) and n.name == "CDPProfileError")
             or (isinstance(n, ast.Assign) and any(
                 getattr(t, "id", None) == "DEFAULT_PROFILE_PATTERNS"
                 for t in n.targets))]
    ns = {"Path": Path, "os": os, "re": re, "sys": sys,
          "platform": platform, "subprocess": subprocess,
          "urllib": urllib, "base64": base64, "json": json,
          "socket": socket, "struct": struct}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), source, "exec"), ns)
    ns["_source"] = text
    return ns


class DefaultPatternTests(unittest.TestCase):
    def test_other_users_platforms_and_browsers_refused(self):
        refused = [
            "/home/browser/.config/google-chrome",       # the su route
            "/root/.config/chromium",
            "/home/x/.config/BraveSoftware/Brave-Browser",
            "/home/x/.config/microsoft-edge",
            "/home/x/.config/google-chrome-beta",
            "/home/x/snap/chromium/common/chromium",
            "/home/x/.var/app/org.chromium.Chromium/config/chromium",
            "/home/x/.mozilla/firefox",
            r"C:\Users\x\AppData\Local\Google\Chrome\User Data",
            r"C:\Users\x\AppData\Local\Microsoft\Edge\User Data\Default",
            "/Users/x/Library/Application Support/google/chrome",  # APFS case
            "/home/x", "/home/x/.config", "~", "~/.config", "/",
        ]
        for path in refused:
            with self.assertRaises(guard.ProfileGuardError, msg=path):
                guard.assert_dedicated_profile(path)

    def test_legitimate_dedicated_profiles_allowed(self):
        for path in ("/home/browser/.config/the-operator/gemini-profile",
                     "/home/x/.config/the-operator/muse",
                     "/Users/x/Library/Application Support/Google/Chrome-Automation",
                     "/home/x/.chrome-muse",
                     r"C:\Users\x\.config\the-operator\chatgpt-profile"):
            self.assertTrue(guard.assert_dedicated_profile(path), path)

    def test_symlink_into_default_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            default = os.path.join(tmp, ".config", "google-chrome")
            os.makedirs(os.path.join(default, "Default"))
            link = os.path.join(tmp, "the-operator", "gemini-profile")
            os.makedirs(os.path.dirname(link))
            os.symlink(default, link)
            for path in (link, os.path.join(link, "Default"),
                         os.path.join(link, "not-yet-created")):
                with self.assertRaises(guard.ProfileGuardError, msg=path):
                    guard.assert_dedicated_profile(path)


class ResolutionTests(unittest.TestCase):
    def test_var_candidate_honoured_file_refused_seat_qualified(self):
        with tempfile.TemporaryDirectory() as tmp:
            signed_in = os.path.join(tmp, "signed-in")
            os.makedirs(signed_in)
            with mock.patch.dict(os.environ, {"MYPROF": signed_in}):
                self.assertEqual(
                    guard.resolve_dedicated_profile(
                        None, panel_root=tmp, existing_candidates=["$MYPROF"]),
                    os.path.abspath(signed_in))
            a_file = os.path.join(tmp, "a-file")
            Path(a_file).write_text("x", encoding="utf-8")
            with self.assertRaises(guard.ProfileGuardError):
                guard.resolve_dedicated_profile(a_file)
            created = guard.resolve_dedicated_profile(
                None, panel_root=os.path.join(tmp, "panel"), seat="gemini")
            self.assertEqual(os.path.basename(created), "muse-gemini")
            # Seatless legacy path unchanged (existing installs keep theirs).
            legacy = guard.resolve_dedicated_profile(
                None, panel_root=os.path.join(tmp, "panel2"))
            self.assertEqual(os.path.basename(legacy), "muse")
            with self.assertRaises(guard.ProfileGuardError):
                guard.resolve_dedicated_profile(None, panel_root=tmp,
                                                seat="../escape")


def _fake_proc(root, pid, argv, cwd=None):
    pdir = os.path.join(root, str(pid))
    os.makedirs(pdir)
    with open(os.path.join(pdir, "cmdline"), "wb") as fh:
        fh.write(b"\0".join(a.encode() for a in argv) + b"\0")
    if cwd:
        os.symlink(cwd, os.path.join(pdir, "cwd"))


class OrphanScanTests(unittest.TestCase):
    def test_misses_and_false_positives(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc"); os.makedirs(proc)
            profile = os.path.join(tmp, "seat"); os.makedirs(profile)
            link = os.path.join(tmp, "link"); os.symlink(profile, link)
            _fake_proc(proc, 101, ["/x/headless_shell",
                                   f"--user-data-dir={profile}"])
            _fake_proc(proc, 102, ["/x/firefox", "--user-data-dir", profile])
            _fake_proc(proc, 103, ["/x/chrome", f"--user-data-dir={link}"])
            _fake_proc(proc, 104, ["/x/chromium", "--user-data-dir=seat"],
                       cwd=tmp)
            _fake_proc(proc, 105, ["/x/chrome",
                                   "--user-data-dir=/stale/elsewhere",
                                   f"--user-data-dir={profile}"])
            _fake_proc(proc, 106, ["/x/notchrome-editor",
                                   f"--user-data-dir={profile}"])
            _fake_proc(proc, 107, ["/x/chrome", "--type=renderer",
                                   f"--user-data-dir={profile}"])
            holders = guard.find_profile_browser_processes(
                profile, proc_root=proc)
            expected = [101, 102, 103, 104, 105]
            if sys.platform.startswith("win"):
                # pid 104 only: a relative --user-data-dir resolved through
                # a symlinked /proc/<pid>/cwd is a POSIX-only shape -- the
                # production scan finds no /proc on Windows and reports
                # unchecked (pinned below), so this code path never runs
                # there, and the fake symlink readlinks back in Windows
                # extended-length spelling. Not a Windows product bug;
                # the POSIX assertion stays unweakened.
                expected.remove(104)
            self.assertEqual(sorted(h["pid"] for h in holders), expected)

    def test_no_proc_is_unchecked_not_free(self):
        scan = guard.profile_holder_scan("/tmp/seat", proc_root="/nonexistent")
        self.assertFalse(scan["checked"])
        self.assertEqual(scan["holders"], [])
        self.assertIn("NOT checked", scan["detail"])
        lines = []
        guard.assert_profile_free("/tmp/seat", proc_root="/nonexistent",
                                  log=lines.append)
        self.assertTrue(lines and "NOT checked" in lines[0])


class VendoredGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v = _vendored()

    def test_patterns_identical_to_canonical(self):
        self.assertEqual(self.v["DEFAULT_PROFILE_PATTERNS"],
                         guard.DEFAULT_PROFILE_PATTERNS)

    def test_no_kill_all_and_one_connect(self):
        # The kill-every-Chrome launch path and the unverified connects
        # stay deleted: exactly one connect_over_cdp, in the verified
        # adopter, and no pkill/taskkill call anywhere.
        code = "\n".join(l for l in self.v["_source"].splitlines()
                         if not l.lstrip().startswith("#"))
        self.assertEqual(code.count("connect_over_cdp("), 1)
        self.assertNotIn("'pkill'", code)
        self.assertNotIn("'taskkill'", code)

    def test_symlinked_candidate_refused_configured_honoured(self):
        with tempfile.TemporaryDirectory() as tmp:
            default = Path(tmp) / ".config" / "google-chrome"
            default.mkdir(parents=True)
            area = Path(tmp) / ".config" / "the-operator"
            area.mkdir(parents=True)
            os.symlink(default, area / "chatgpt-profile")
            env = {"HOME": tmp, "USERPROFILE": tmp,
                   "OPERATOR_CHATGPT_PROFILE_DIR": ""}
            with mock.patch.dict(os.environ, env):
                with self.assertRaises(self.v["CDPProfileError"]):
                    self.v["_panel_user_data_dir"]()
            own = Path(tmp) / "dedicated-chatgpt"
            with mock.patch.dict(os.environ, dict(
                    env, OPERATOR_CHATGPT_PROFILE_DIR=str(own))):
                self.assertEqual(self.v["_panel_user_data_dir"](), own)
            with mock.patch.dict(os.environ, dict(
                    env, OPERATOR_CHATGPT_PROFILE_DIR=str(default))):
                with self.assertRaises(self.v["CDPProfileError"]):
                    self.v["_panel_user_data_dir"]()


class CdpListenerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v = _vendored()

    def _check(self, listeners, expected, url="http://127.0.0.1:9222"):
        return self.v["_check_cdp_listener"](
            url, expected=expected, finder=lambda port: listeners)

    def test_absent_verified_foreign_unverifiable(self):
        with tempfile.TemporaryDirectory() as tmp:
            seat = os.path.join(tmp, "chatgpt-profile"); os.makedirs(seat)
            other = os.path.join(tmp, ".chrome-muse"); os.makedirs(other)
            self.assertEqual(self._check(None, [seat])[0], "absent")
            state, info = self._check(
                [{"pid": 7, "argv": ["chrome", f"--user-data-dir={seat}"],
                  "cwd": tmp}], [seat])
            self.assertEqual((state, info["pid"]), ("verified", 7))
            # Another tool's DEDICATED profile is still foreign — the
            # check is "this seat's", not "any non-default".
            with self.assertRaises(self.v["CDPProfileError"]) as ctx:
                self._check([{"pid": 8, "argv": [
                    "chrome", f"--user-data-dir={other}"], "cwd": tmp}], [seat])
            self.assertIn("OPERATOR_CHATGPT_PROFILE_DIR", str(ctx.exception))
            # ...unless the install names it as its dedicated profile.
            self.assertEqual(self._check(
                [{"pid": 8, "argv": ["chrome", f"--user-data-dir={other}"],
                  "cwd": tmp}], [other])[0], "verified")
            for listeners in (
                    [],                                   # owner unreadable
                    [{"pid": 9, "argv": ["chrome"], "cwd": tmp}],   # default
                    [{"pid": 9, "argv": None, "command": None, "cwd": None}],
                    [{"pid": 7, "argv": ["chrome",
                                         f"--user-data-dir={seat}"], "cwd": tmp},
                     {"pid": 8, "argv": ["chrome",
                                         f"--user-data-dir={other}"], "cwd": tmp}],
            ):
                with self.assertRaises(self.v["CDPProfileError"], msg=str(listeners)):
                    self._check(listeners, [seat])

    def test_remote_refused_and_windows_command_parsed(self):
        with self.assertRaises(self.v["CDPProfileError"]):
            self._check(None, ["/x"], url="http://192.0.2.10:9222")
        parse = self.v["_user_data_dir_from_command"]
        self.assertEqual(
            parse(r'"C:\Chrome\chrome.exe" --remote-debugging-port=9222 '
                  r'--user-data-dir="C:\Users\S\.config\the-operator\muse" '
                  r'"https://chatgpt.com"'),
            r"C:\Users\S\.config\the-operator\muse")
        self.assertEqual(
            parse("/usr/bin/chrome --user-data-dir=/home/x/my profile "
                  "--no-first-run"), "/home/x/my profile")
        self.assertEqual(
            parse(r'chrome.exe "--user-data-dir=C:\Users\S F\.config\muse" '
                  r'"https://chatgpt.com"'),
            r"C:\Users\S F\.config\muse")
        self.assertEqual(self.v["_cdp_endpoint"]("127.0.0.1:9222/"),
                         ("127.0.0.1", 9222))

    def test_linux_listener_identification(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc")
            os.makedirs(os.path.join(proc, "net"))
            header = "  sl  local_address rem_address   st tx rx tr tm retrnsmt   uid  timeout inode\n"
            row = ("   0: 0100007F:2406 00000000:0000 0A 00000000:00000000 "
                   "00:00000000 00000000  1000        0 424242 1 x\n")  # 0x2406=9222
            Path(proc, "net", "tcp").write_text(header + row, encoding="utf-8")
            seat = os.path.join(tmp, "seat"); os.makedirs(seat)
            _fake_proc(proc, 555, ["chrome", f"--user-data-dir={seat}"], cwd=tmp)
            os.makedirs(os.path.join(proc, "555", "fd"))
            os.symlink("socket:[424242]", os.path.join(proc, "555", "fd", "9"))
            found = self.v["_linux_cdp_listeners"](9222, proc_root=proc)
            self.assertEqual([f["pid"] for f in found], [555])
            self.assertIsNone(self.v["_linux_cdp_listeners"](9333,
                                                             proc_root=proc))
            # Socket present, owner unreadable (another user): [] =
            # unverifiable, never absent.
            os.unlink(os.path.join(proc, "555", "fd", "9"))
            self.assertEqual(self.v["_linux_cdp_listeners"](9222,
                                                            proc_root=proc), [])


class ProcessTitleTests(unittest.TestCase):
    """Dec 17, 2026 live bug: Chrome rewrites its Linux process title as
    one space-joined string, so /proc cmdline splits into a single argv
    element and the CDP guard refused the verified-correct Mint Chrome
    ("no readable --user-data-dir"). The title is now parsed flat -- and
    every refusal the flat shape could have weakened is pinned here."""

    @classmethod
    def setUpClass(cls):
        cls.v = _vendored()

    def _check(self, listeners, expected):
        return self.v["_check_cdp_listener"](
            "http://127.0.0.1:9222", expected=expected,
            finder=lambda port: listeners)

    def test_title_with_seat_profile_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            seat = os.path.join(tmp, ".chrome-muse"); os.makedirs(seat)
            # The live Mint shape, about:blank positional and all: the
            # old flat parser would have swallowed " about:blank" into
            # the path even if it had been reached.
            for title in (
                    f"/opt/google/chrome/chrome --user-data-dir={seat} "
                    f"about:blank",
                    f"/opt/google/chrome/chrome --remote-debugging-port=9222 "
                    f"--user-data-dir={seat} --no-first-run about:blank",
                    f'chrome --user-data-dir="{seat}" about:blank',
                    f"chrome --user-data-dir {seat} about:blank",
                    f"chrome --user-data-dir={seat} --user-data-dir={seat} "
                    f"about:blank"):
                state, info = self._check(
                    [{"pid": 7720, "argv": [title], "cwd": tmp}], [seat])
                self.assertEqual((state, info["pid"]), ("verified", 7720),
                                 title)
            # A profile path WITH spaces survives when a switch bounds it.
            spaced = os.path.join(tmp, "my profile"); os.makedirs(spaced)
            self.assertEqual(self._check(
                [{"pid": 1, "cwd": tmp, "argv": [
                    f"chrome --user-data-dir={spaced} --no-first-run "
                    f"about:blank"]}], [spaced])[0], "verified")

    def test_title_refusals_stay_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            seat = os.path.join(tmp, "seat"); os.makedirs(seat)
            other = os.path.join(tmp, "other"); os.makedirs(other)
            titles = [
                # Foreign dedicated profile in a title: still foreign.
                f"/opt/google/chrome/chrome --user-data-dir={other} "
                f"about:blank",
                # Default-profile Chrome: no switch at all.
                "/opt/google/chrome/chrome --no-first-run about:blank",
                # The foreign sibling whose name extends the seat's with a
                # space: truncating at the space would wrongly verify it.
                f"chrome --user-data-dir={seat} extra",
                # Differing duplicates: a real duplicate and switch-shaped
                # positional text are indistinguishable flat -- refuse,
                # whichever order they come in.
                f"chrome --user-data-dir={other} --user-data-dir={seat}",
                f"chrome --user-data-dir={seat} --user-data-dir={other}",
                # Buried inside another token is not a switch.
                f"chrome https://x.example/?a=--user-data-dir={seat}",
                f"chrome --foo=--user-data-dir={seat} about:blank",
                # Unbalanced quoting: boundaries unknowable.
                f'chrome --user-data-dir="{seat} --no-first-run',
            ]
            for title in titles:
                with self.assertRaises(self.v["CDPProfileError"], msg=title):
                    self._check([{"pid": 9, "argv": [title], "cwd": tmp}],
                                [seat])

    def test_true_argv_unchanged_and_never_rejoined(self):
        with tempfile.TemporaryDirectory() as tmp:
            seat = os.path.join(tmp, "seat"); os.makedirs(seat)
            # Normal \0 argv, last-wins included, exactly as before.
            self.assertEqual(self._check(
                [{"pid": 7, "cwd": tmp, "argv": [
                    "chrome", "--user-data-dir=/stale/elsewhere",
                    f"--user-data-dir={seat}", "about:blank"]}],
                [seat])[0], "verified")
            # Boundaries are real here: a positional ELEMENT containing
            # switch-shaped text must not be promoted by re-joining.
            with self.assertRaises(self.v["CDPProfileError"]):
                self._check(
                    [{"pid": 8, "cwd": tmp, "argv": [
                        "chrome", f"https://x.example/ --user-data-dir={seat}"]}],
                    [seat])
            with self.assertRaises(self.v["CDPProfileError"]):
                self._check([{"pid": 8, "cwd": tmp, "argv": ["chrome"]}],
                            [seat])

    def test_orphan_and_release_scans_see_titles(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc"); os.makedirs(proc)
            profile = os.path.join(tmp, "seat"); os.makedirs(profile)
            other = os.path.join(tmp, "other"); os.makedirs(other)
            # One element each: _fake_proc joins with \0, so a single
            # space-joined string is precisely the rewritten title.
            _fake_proc(proc, 201, [f"/opt/google/chrome/chrome "
                                   f"--user-data-dir={profile} about:blank"])
            _fake_proc(proc, 202, [f"/opt/google/chrome/chrome --type=renderer "
                                   f"--user-data-dir={profile}"])
            _fake_proc(proc, 203, [f"chrome --user-data-dir={other} about:blank"])
            _fake_proc(proc, 204, [f"/opt/Google Chrome/chrome "
                                   f"--user-data-dir={profile} about:blank"])
            # Ambiguous duplicates naming this profile: the CDP guard
            # refuses to adopt on that guess; the orphan scan refuses to
            # LAUNCH on it, so it counts as a holder.
            _fake_proc(proc, 205, [f"chrome --user-data-dir={other} "
                                   f"--user-data-dir={profile}"])
            _fake_proc(proc, 206, [f"vim --user-data-dir={profile} notes"])
            holders = guard.find_profile_browser_processes(
                profile, proc_root=proc)
            self.assertEqual(sorted(h["pid"] for h in holders),
                             [201, 204, 205])
            # gemini_web's profile-release scan had the same blindness:
            # a still-dying title-shaped Chrome must read as present
            # (children included there -- release means ALL gone).
            from the_operator.switchboard import gemini_web
            session = object.__new__(gemini_web.PlaywrightGeminiSession)
            session.profile_dir = profile
            self.assertEqual(sorted(session._profile_browser_pids(proc)),
                             [201, 202, 204, 205])



class AndroidCdpPidTests(unittest.TestCase):
    """Dec 17, 2026 S9+ residual: Android denies /proc/net/tcp{,6}, so
    the inode route could never name tchrome. The CDP-pid route asks
    the listener for its browser pid and then holds that pid to the
    same /proc + exact-profile rules. Every way it could go wrong --
    foreign profile, wrong/absent port claim, dead or reused pid,
    stale SingletonLock, non-CDP or unstable answers -- must refuse;
    only a refused connect is absent, and a readable /proc/net
    (normal Linux) must never take this path at all. The probe is
    injected: this suite still opens no port."""

    @classmethod
    def setUpClass(cls):
        cls.v = _vendored()

    def _listeners(self, proc, probe):
        return self.v["_linux_cdp_listeners"](
            9222, proc_root=proc, cdp_probe=lambda host, port: probe)

    def _check(self, listeners, expected):
        return self.v["_check_cdp_listener"](
            "http://127.0.0.1:9222", expected=expected,
            finder=lambda port: listeners)

    def _chrome(self, proc, pid, profile, port=9222, lock_pid=None):
        os.makedirs(profile, exist_ok=True)
        argv = ["/usr/lib/chromium/chromium", "about:blank"]
        if port is not None:
            argv.append(f"--remote-debugging-port={port}")
        argv += ["--remote-debugging-address=127.0.0.1",
                 f"--user-data-dir={profile}", "--no-first-run"]
        _fake_proc(proc, pid, argv)
        if lock_pid is not None:
            os.symlink(f"localhost-{lock_pid}",
                       os.path.join(profile, "SingletonLock"))

    def test_valid_tchrome_shape_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc"); os.makedirs(proc)
            seat = os.path.join(tmp, ".chrome-termux")
            self._chrome(proc, 14394, seat, lock_pid=14394)
            found = self._listeners(proc, ("pid", 14394))
            state, info = self._check(found, [seat])
            self.assertEqual((state, info["pid"]), ("verified", 14394))

    def test_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc"); os.makedirs(proc)
            seat = os.path.join(tmp, ".chrome-termux")
            other = os.path.join(tmp, "another-tools-chrome")
            cases = {}
            # Foreign dedicated Chrome truthfully naming itself.
            self._chrome(proc, 201, other, lock_pid=201)
            cases["foreign profile"] = 201
            # Our profile, but debugging elsewhere / not at all: the
            # process that failed to bind must not lend its profile.
            self._chrome(proc, 202, seat, port=9333)
            cases["wrong port"] = 202
            self._chrome(proc, 203, seat, port=None)
            cases["no port claim"] = 203
            # Dead pid, and another uid's pid (no readable /proc entry).
            cases["dead pid"] = 999
            # Reused pid: now some other program entirely.
            _fake_proc(proc, 204, ["/usr/bin/vim", "notes"])
            cases["reused pid"] = 204
            # Stale/mismatched SingletonLock: profile's live browser
            # is not the process CDP named.
            locked = os.path.join(tmp, "locked")
            self._chrome(proc, 205, locked, lock_pid=777)
            for name, pid in cases.items():
                with self.assertRaises(self.v["CDPProfileError"], msg=name):
                    self._check(self._listeners(proc, ("pid", pid)), [seat])
            with self.assertRaises(self.v["CDPProfileError"]):
                self._check(self._listeners(proc, ("pid", 205)), [locked])
            # Non-CDP / unstable / unreadable listener: [] refuses.
            with self.assertRaises(self.v["CDPProfileError"]):
                self._check(self._listeners(
                    proc, ("unverifiable", "not CDP")), [seat])
            # Only a refused connect is absent.
            self.assertIsNone(self._listeners(proc, ("absent", None)))

    def test_readable_table_never_takes_cdp_route(self):
        # Normal Linux behaviour unchanged: tables readable, owner
        # unreadable stays [] even if a probe would name a pid.
        with tempfile.TemporaryDirectory() as tmp:
            proc = os.path.join(tmp, "proc")
            os.makedirs(os.path.join(proc, "net"))
            header = "  sl  local_address rem_address   st tx rx tr tm retrnsmt   uid  timeout inode\n"
            row = ("   0: 0100007F:2406 00000000:0000 0A 00000000:00000000 "
                   "00:00000000 00000000  1000        0 424242 1 x\n")
            Path(proc, "net", "tcp").write_text(header + row,
                                                encoding="utf-8")
            def boom(host, port):
                raise AssertionError("CDP route taken on readable /proc/net")
            self.assertEqual(self.v["_linux_cdp_listeners"](
                9222, proc_root=proc, cdp_probe=boom), [])

    def test_browser_pid_answer_validation(self):
        # _cdp_browser_pid itself, with the HTTP layer faked: a
        # websocket URL for another port/host, an unstable pid, and a
        # non-refused failure are unverifiable; refused is absent.
        v = dict(self.v)
        real = v["_cdp_browser_pid"]
        def fake_open(payload=None, error=None):
            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self, n): return json.dumps(payload).encode()
            class Opener:
                def open(self, url, timeout=None):
                    if error: raise error
                    return Resp()
            return lambda *a, **k: Opener()
        import urllib.request as ur
        good = {"webSocketDebuggerUrl":
                "ws://127.0.0.1:9222/devtools/browser/abc"}
        with mock.patch.object(ur, "build_opener",
                               fake_open(error=urllib.error.URLError(
                                   ConnectionRefusedError()))):
            self.assertEqual(real("127.0.0.1", 9222), ("absent", None))
        with mock.patch.object(ur, "build_opener",
                               fake_open(error=urllib.error.URLError(
                                   TimeoutError()))):
            self.assertEqual(real("127.0.0.1", 9222)[0], "unverifiable")
        for payload in ({"webSocketDebuggerUrl":
                         "ws://127.0.0.1:9333/devtools/browser/abc"},
                        {"webSocketDebuggerUrl":
                         "ws://10.0.0.9:9222/devtools/browser/abc"},
                        {"webSocketDebuggerUrl":
                         "ws://127.0.0.1:9222/devtools/page/abc"}, {}):
            with mock.patch.object(ur, "build_opener", fake_open(payload)):
                self.assertEqual(real("127.0.0.1", 9222)[0],
                                 "unverifiable", payload)
        # Unstable pid across the two asks refuses; stable passes.
        # _cdp_browser_pid resolves _cdp_process_info_pids in its own
        # namespace, so patch there, not in a copy.
        ns = real.__globals__
        keep = ns["_cdp_process_info_pids"]
        try:
            with mock.patch.object(ur, "build_opener", fake_open(good)):
                ns["_cdp_process_info_pids"] = lambda *a: [111, 222]
                self.assertEqual(real("127.0.0.1", 9222)[0], "unverifiable")
                ns["_cdp_process_info_pids"] = lambda *a: [111, 111]
                self.assertEqual(real("127.0.0.1", 9222), ("pid", 111))
        finally:
            ns["_cdp_process_info_pids"] = keep


if __name__ == "__main__":
    unittest.main(verbosity=2)
