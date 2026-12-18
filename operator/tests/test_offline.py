#!/usr/bin/env python3
"""Offline tests for The Operator (fake engines, no network).

Run:  python3 -m unittest discover -s operator/tests -v
or:   python3 operator/tests/test_offline.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path: REPO
# contains the operator/ package folder, which would otherwise shadow
# the stdlib module for any not-yet-loaded importer (see panel.py).
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package under this name)
from the_operator.panel import Panel  # noqa: E402
from the_operator import judge as judge_mod  # noqa: E402

FAKE_SERVER = os.path.join(HERE, "fake_mcp_server.py")
FAKE_GEMINI = os.path.join(HERE, "fake_gemini.py")
FAKE_GEMINI_KEYS = os.path.join(HERE, "fake_gemini_keys.py")
FAKE_GEMINI_RAISES = os.path.join(HERE, "fake_gemini_raises.py")


def write_conf(text):
    fd, path = tempfile.mkstemp(suffix=".conf")
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    return path


EMPTY_CONF = write_conf("# hermetic empty credentials for tests\n")


def judge_rounds():
    """A finished two-round panel in the operator/judge.py record
    shape: round 0 answers, round 1 answers with cross-talk verdicts —
    the material a judge ask is built from in the Judge* tests."""
    return [
        {"round": 0, "answers": {
            "gemini": {"answer": "Bananas are berries, botanically.", "status": "ok", "verdict": None},
            "chatgpt": {"answer": "Yes — bananas are true berries.", "status": "ok", "verdict": None},
            "perplexity": {"answer": "Bananas qualify as berries.", "status": "ok", "verdict": None}}},
        {"round": 1, "answers": {
            "gemini": {"answer": "Agreed: bananas are berries.", "status": "ok", "verdict": "AGREE"},
            "chatgpt": {"answer": "Agreed.", "status": "ok", "verdict": "AGREE"},
            "perplexity": {"answer": "Agreed.", "status": "ok", "verdict": "AGREE"}}},
    ]


def fake_config():
    return {
        "gemini": {"enabled": True, "script": FAKE_GEMINI, "model": None,
                   "browser": {"profile_dir": "/tmp/fake-gemini-profile", "headless": True, "env": {}, "login_timeout_s": 5,
                               # Hermetic route state: on a device whose Gemini
                               # failsafe route is cached (e.g. the S10's
                               # non-root-user route), the engine would adopt
                               # it and bypass the mocked standard factory.
                               # Point the state file at a fresh temp path so
                               # the engine starts on the standard route in
                               # tests. (Same fix the Perplexity config below
                               # got during the v1.1.0 rollout.)
                               "route_state_file": os.path.join(
                                   tempfile.mkdtemp(prefix="panel-test-"), "no-gemini-route.json")}},
        "chatgpt": {
            "enabled": True,
            "command": [sys.executable, FAKE_SERVER],
            "cwd": HERE,
            "cdp_url": "http://127.0.0.1:9",  # nothing there; status must say unavailable
            "env": {},
        },
        "perplexity": {
            "enabled": True,
            "command": [sys.executable, FAKE_SERVER],
            "cwd": HERE,
            "env": {},
            "login_timeout_s": 10,
            # Hermetic route state: on a device whose Perplexity failsafe
            # route is cached (e.g. the S10's non-root-user route), the
            # engine would adopt it and remap the fake server's paths
            # into the failsafe home, where the fake server does not
            # exist. Point the state file at a fresh temp path so the
            # engine starts on the standard route in tests.
            "route_state_file": os.path.join(
                tempfile.mkdtemp(prefix="panel-test-"), "no-route.json"),
        },
    }


class PanelOfflineTests(unittest.TestCase):
    def setUp(self):
        # Hermetic credentials: a real credentials.conf on this machine
        # (e.g. with GeminiUseAPI=false) must never leak into these tests.
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()
        self.panel = Panel(config=fake_config())

    def tearDown(self):
        self.panel.close()
        self._env.stop()

    def test_gemini_ok(self):
        res = self.panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertIn("banana", res["answer"])
        self.assertEqual(res["engine"], "gemini")

    def test_gemini_refused(self):
        res = self.panel.ask_gemini("BLOCKME please")
        self.assertEqual(res["status"], "refused")

    def test_gemini_quota_is_unavailable(self):
        res = self.panel.ask_gemini("RATEME please")
        self.assertEqual(res["status"], "unavailable")

    def test_gemini_missing_script(self):
        self.panel.config["gemini"]["script"] = "/nonexistent/gemini.py"
        self.panel._engines.pop("gemini", None)
        res = self.panel.ask_gemini("hi")
        self.assertEqual(res["status"], "unavailable")

    def test_perplexity_ok_parse(self):
        res = self.panel.ask_perplexity("what is a banana?")
        # FIX-084 (Dec 18, 2026): the MCP route cannot verify
        # delivery, so its parsed text is UNVERIFIED, never ok --
        # text/thread/sources all preserved, consensus refused.
        self.assertEqual(res["status"], "unverified")
        self.assertFalse(res["consensus_eligible"])
        self.assertIn("FAKE PPLX ANSWER", res["answer"])
        self.assertEqual(res["thread"], "https://www.perplexity.ai/search/fake-thread")
        self.assertEqual(len(res["sources"]), 2)

    def test_perplexity_status_ready(self):
        st = self.panel._engine("perplexity").status()
        self.assertEqual(st["state"], "ready")

    def test_chatgpt_status_unavailable_without_cdp(self):
        st = self.panel._engine("chatgpt").status()
        self.assertEqual(st["state"], "unavailable")

    def test_chatgpt_ask_unavailable_without_cdp(self):
        res = self.panel.ask_chatgpt("hi")
        self.assertEqual(res["status"], "unavailable")

    def test_panel_status_shape(self):
        st = self.panel.panel_status()
        # The three AI seats plus the TokenCrunch tool entry (Dec 11,
        # 2026: a tool, not a seat — present in the status map but not
        # in ENGINES).
        self.assertEqual(set(st.keys()), {"gemini", "chatgpt", "perplexity", "tokencrunch"})
        self.assertEqual(st["gemini"]["state"], "ready")
        self.assertEqual(st["chatgpt"]["state"], "unavailable")
        self.assertEqual(st["perplexity"]["state"], "ready")


class PerplexityLaunchDeathTests(unittest.TestCase):
    """The non-root-user failsafe keys on one specific failure signature:
    the server's browser dying at launch. These strings are the real error
    shapes (the first is verbatim from the Galaxy S10, Dec 1 2026)."""

    def test_real_s10_signature_matches(self):
        from the_operator.switchboard.perplexity_engine import browser_launch_died
        text = "Tool 'search' execution failed: browserType.launchPersistentContext: Target page, context or browser has been closed"
        self.assertTrue(browser_launch_died(text))

    def test_sigtrap_and_exit133_match(self):
        from the_operator.switchboard.perplexity_engine import browser_launch_died
        self.assertTrue(browser_launch_died("<process did exit: exitCode=null, signal=SIGTRAP>"))
        self.assertTrue(browser_launch_died("chrome exited with exitcode=133"))
        self.assertTrue(browser_launch_died("exit code 133."))  # punctuation still ends the exact code

    def test_generic_failures_do_not_match(self):
        from the_operator.switchboard.perplexity_engine import browser_launch_died
        self.assertFalse(browser_launch_died("not signed in"))
        self.assertFalse(browser_launch_died("No answer found"))
        self.assertFalse(browser_launch_died("network unreachable"))
        self.assertFalse(browser_launch_died("Target page, context or browser has been closed"))  # mid-session close, not a launch death
        # Longer codes sharing the 133 prefix are different failures and
        # must not engage the launch-death-only failsafe (see detector).
        self.assertFalse(browser_launch_died("chrome exited with exitcode=1330"))
        self.assertFalse(browser_launch_died("exitcode: 1337"))
        self.assertFalse(browser_launch_died("exit code 1330"))
        self.assertFalse(browser_launch_died(""))
        self.assertFalse(browser_launch_died(None))


class McpServeTests(unittest.TestCase):
    def test_serve_handshake_and_tools(self):
        env = dict(os.environ)
        env["PANEL_CONFIG"] = self._write_config()
        env["PANEL_CREDENTIALS"] = EMPTY_CONF
        proc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "panel.py"), "serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
        )
        try:
            def rpc(obj):
                proc.stdin.write(json.dumps(obj) + "\n")
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())

            init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "the-operator")
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.flush()
            tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = [t["name"] for t in tools["result"]["tools"]]
            self.assertEqual(names, ["ask_gemini", "ask_chatgpt", "ask_perplexity", "panel_status", "panel_consult", "panel_judge", "tokencrunch_compress", "tokencrunch_verify"])
            # panel_consult's presence is Samuel's Dec 13, 2026
            # direction (the five-seat default panel), superseding the
            # Dec 1, 2026 assertion that used to stand here pinning its
            # absence. What that old decision actually protected — no
            # consensus machinery — is pinned instead by
            # PanelConsultTests.test_consult_never_invokes_the_judge
            # and by the consult result carrying no verdict of its own.
            call = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "ask_gemini", "arguments": {"prompt": "banana?"}}})
            payload = json.loads(call["result"]["content"][0]["text"])
            self.assertEqual(payload["status"], "ok")
        finally:
            proc.stdin.close()
            proc.wait(timeout=10)

    def _write_config(self):
        import tempfile
        cfg = fake_config()
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            json.dump(cfg, fh)
        return path


class CredentialsConfTests(unittest.TestCase):
    """The credentials.conf assignment-line format (Sammey1995's style:
    GeminiLogin='fake@fakemail.com')."""

    def _load(self, text):
        from the_operator import credentials
        path = write_conf(text)
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path}):
            return credentials.load_credentials()

    def test_template_parses_with_placeholders(self):
        from the_operator import credentials
        template = os.path.join(REPO, "operator", "credentials.example.conf")
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": template}):
            settings = credentials.load_credentials()
        for name in ("gemini", "chatgpt", "perplexity"):
            self.assertEqual(settings[name].username, "")
            self.assertEqual(settings[name].password, "")
            self.assertFalse(settings[name].has_credentials)
            self.assertEqual(settings[name].use2fa_google, 0)
        self.assertTrue(settings["gemini"].gemini_use_api)  # default: API route
        self.assertEqual(settings["gemini"].gemini_route, "api-first")  # template ships the default
        self.assertEqual(settings["gemini"].gemini_api_key, "")  # ships empty
        self.assertTrue(settings["gemini"].use_login_with_google)
        self.assertTrue(settings["perplexity"].use_login_with_google)  # always Google (Sammey1995's rule)
        self.assertFalse(settings["chatgpt"].use_login_with_google)

    def test_sammey1995_style_assignments(self):
        settings = self._load(
            "GeminiLogin='fake@fakemail.com'\n"
            "GeminiPass='notrealfakepass'\n"
            "GeminiUseAPI=false\n"
            "GeminiUse2FAGoogle=2\n"
            "ChatGPTLogin='a@b.c'\n"
            "ChatGPTPass='p@ss word!'\n"
        )
        self.assertEqual(settings["gemini"].username, "fake@fakemail.com")
        self.assertEqual(settings["gemini"].password, "notrealfakepass")
        self.assertTrue(settings["gemini"].has_credentials)
        self.assertFalse(settings["gemini"].gemini_use_api)
        self.assertEqual(settings["gemini"].use2fa_google, 2)
        self.assertEqual(settings["chatgpt"].password, "p@ss word!")

    def test_password_with_inner_single_quote(self):
        settings = self._load("GeminiPass='a'b'\n")
        self.assertEqual(settings["gemini"].password, "a'b")

    def test_gemini_api_key_parsed_as_string(self):
        fake = "fak3-k3y_w!th#spec@l.chars"
        settings = self._load(f"GeminiAPIKey='{fake}'\n")
        self.assertEqual(settings["gemini"].gemini_api_key, fake)
        # Password-style handling: the value never appears in the repr.
        self.assertNotIn(fake, repr(settings["gemini"]))
        self.assertIn("gemini_api_key_set=True", repr(settings["gemini"]))
        # Other AIs never pick the Gemini key up.
        self.assertEqual(settings["chatgpt"].gemini_api_key, "")
        self.assertEqual(settings["perplexity"].gemini_api_key, "")

    def test_gemini_api_key_absent_defaults_empty(self):
        settings = self._load("GeminiLogin='fake@fakemail.com'\n")
        self.assertEqual(settings["gemini"].gemini_api_key, "")

    def test_gemini_route_absent_defaults_api_first(self):
        # A config written before GeminiRoute existed must behave exactly
        # as it always did: api-first.
        settings = self._load("GeminiLogin='fake@fakemail.com'\n")
        self.assertEqual(settings["gemini"].gemini_route, "api-first")

    def test_gemini_route_empty_defaults_api_first(self):
        settings = self._load("GeminiRoute=''\n")
        self.assertEqual(settings["gemini"].gemini_route, "api-first")

    def test_gemini_route_values_parse(self):
        for raw, want in (
            ("GeminiRoute='browser-first'\n", "browser-first"),
            ("GeminiRoute='both'\n", "both"),
            ("GeminiRoute='api-first'\n", "api-first"),
            ("GeminiRoute=Both\n", "both"),            # case-insensitive, bare value
            ("GeminiRoute='browser_first'\n", "browser-first"),  # underscore tolerated
        ):
            settings = self._load(raw)
            self.assertEqual(settings["gemini"].gemini_route, want, raw)
            # The Gemini-only key never leaks into the other sections.
            self.assertEqual(settings["chatgpt"].gemini_route, "api-first")
            self.assertEqual(settings["perplexity"].gemini_route, "api-first")

    def test_gemini_route_bad_value_raises(self):
        from the_operator.credentials import CredentialsError
        with self.assertRaises(CredentialsError):
            self._load("GeminiRoute='sideways'\n")

    def test_missing_file_defaults(self):
        from the_operator import credentials
        with mock.patch.object(credentials, "credentials_candidates", return_value=["/nonexistent/credentials.conf"]):
            settings = credentials.load_credentials()
        self.assertTrue(settings["gemini"].gemini_use_api)
        self.assertFalse(settings["gemini"].has_credentials)

    def test_bad_line_raises(self):
        from the_operator.credentials import CredentialsError
        with self.assertRaises(CredentialsError):
            self._load("this is not an assignment\n")

    def test_unterminated_quote_raises(self):
        from the_operator.credentials import CredentialsError
        with self.assertRaises(CredentialsError):
            self._load("GeminiPass='oops\n")

    def test_bad_bool_raises(self):
        from the_operator.credentials import CredentialsError
        with self.assertRaises(CredentialsError):
            self._load("GeminiUseAPI=maybe\n")

    def test_bad_2fa_raises(self):
        from the_operator.credentials import CredentialsError
        with self.assertRaises(CredentialsError):
            self._load("GeminiUse2FAGoogle=5\n")

    def _load_with_log(self, text):
        """load_credentials with a log collector, for warning tests."""
        from the_operator import credentials
        path = write_conf(text)
        messages = []
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path}):
            settings = credentials.load_credentials(log=messages.append)
        return settings, messages

    def test_duplicate_key_warns_and_last_wins(self):
        # A hand-edited file can grow a duplicated key by copy-paste
        # (e.g. a password rotation that adds the new line and leaves
        # the old). The parser keeps last-wins, but must SAY so through
        # the log — and the warning may name the key only, never a value.
        settings, messages = self._load_with_log(
            "GeminiLogin='first@x.y'\n"
            "GeminiLogin='second@x.y'\n"
        )
        self.assertEqual(settings["gemini"].username, "second@x.y")
        warnings = [m for m in messages if "duplicate" in m.lower()]
        self.assertTrue(warnings, messages)
        self.assertIn("GeminiLogin", warnings[0])
        self.assertNotIn("first@x.y", warnings[0])
        self.assertNotIn("second@x.y", warnings[0])

    def test_no_duplicate_no_warning(self):
        # The duplicate warning must not cry wolf on a clean file.
        _, messages = self._load_with_log(
            "GeminiLogin='only@x.y'\nGeminiPass='pw'\n"
        )
        self.assertFalse([m for m in messages if "duplicate" in m.lower()], messages)

    def test_bare_value_with_hash_survives(self):
        # A # glued to a bare value is part of the value (passwords and
        # API keys contain #); only a whitespace-led # starts a comment.
        settings = self._load("GeminiPass=pass#word#2\n")
        self.assertEqual(settings["gemini"].password, "pass#word#2")

    def test_quoted_value_with_hash_still_parses(self):
        settings = self._load("GeminiPass='pa#ss # word'\n")
        self.assertEqual(settings["gemini"].password, "pa#ss # word")

    def test_bare_trailing_comment_still_stripped(self):
        # The documented format: a trailing comment after whitespace is
        # still a comment on bare values.
        settings = self._load("GeminiLogin=user@example.com # the main account\n")
        self.assertEqual(settings["gemini"].username, "user@example.com")

    def test_comment_lines_still_ignored(self):
        # Whole-line comments are skipped even when they look like
        # assignments — the commented-out line must not win or raise.
        settings = self._load(
            "# GeminiLogin='nobody@x.y'\n"
            "GeminiLogin='real@x.y'\n"
            "# just a note\n"
        )
        self.assertEqual(settings["gemini"].username, "real@x.y")

    def test_totp_windows_batch_shim_goes_through_cmd(self):
        # On Windows the machine TOTP route is a .cmd shim (CreateProcess
        # cannot launch one directly): generate_totp_code must route it
        # through cmd /c and still extract the code from its output.
        from unittest import mock
        import the_operator.credentials as creds

        captured = {}

        class FakeProc:
            pid = 4242

            def __init__(self, cmd, **kwargs):
                captured["cmd"] = cmd
                captured["kwargs"] = kwargs
                kwargs["stdout"].write(b"Google: 123456")
                kwargs["stdout"].flush()

            def wait(self, timeout=None):
                return 0

        with mock.patch.object(creds.os, "name", "nt"), \
                mock.patch.object(creds.shutil, "which", return_value=r"C:\CLI\oauthgen.cmd"), \
                mock.patch.object(creds.subprocess, "Popen", FakeProc):
            code = creds.generate_totp_code(["oauthgen", "Google"])
        self.assertEqual(code, "123456")
        self.assertEqual(captured["cmd"], ["cmd", "/c", "oauthgen", "Google"])
        # The TOTP command must never inherit stdin or a pipe for stdout
        # (an ssh shim's grandchild could hold a pipe open forever).
        import subprocess as _sp
        self.assertEqual(captured["kwargs"].get("stdin"), _sp.DEVNULL)
        self.assertNotEqual(captured["kwargs"].get("stdout"), _sp.PIPE)

    def test_totp_hung_command_times_out_and_kills_tree(self):
        # A stalled TOTP route (the PC -> VM ssh path flapping) must fail
        # in bounded time with the process tree killed, never wedge the
        # login flow.
        from unittest import mock
        import the_operator.credentials as creds

        killed = []

        class HungProc:
            pid = 777

            def __init__(self, cmd, **kwargs):
                pass

            def wait(self, timeout=None):
                raise creds.subprocess.TimeoutExpired("cmd", timeout or 0)

        with mock.patch.object(creds.subprocess, "Popen", HungProc), \
                mock.patch.object(creds, "_kill_tree", side_effect=lambda p: killed.append(p.pid)), \
                mock.patch.object(creds.time, "sleep", lambda s: None):
            code = creds.generate_totp_code(["oauthgen", "Google"], timeout_s=1)
        self.assertIsNone(code)
        self.assertEqual(killed, [777, 777])  # one kill per attempt (2 attempts)


class GoogleLoginFlowTests(unittest.TestCase):
    """The sign-in choreography against scripted fake pages."""

    def _settings(self, mode=0):
        from the_operator.credentials import LoginSettings
        return LoginSettings("gemini", username="fake@fakemail.com", password="notrealfakepass",
                             use_login_with_google=True, use2fa_google=mode)

    def _flow(self, page, settings, totp_provider=None, max_steps=24):
        from the_operator.switchboard.google_login import GoogleLoginFlow
        return GoogleLoginFlow(page, settings, is_done=lambda: page.finished,
                               totp_provider=totp_provider, max_steps=max_steps)

    def test_identifier_passkey_then_password(self):
        # The consent screen that used to open this script is dropped:
        # since Samuel's Dec 17, 2026 call a consent wall stops the flow
        # unclicked (test_google_consent_offline.py owns that proof), so
        # this gauntlet now proves the passkey escape on its own.
        from the_operator.switchboard.google_login import OK
        from fake_gemini_web import FakeLoginPage, script_consent_identifier_passkey_password
        page = FakeLoginPage(script_consent_identifier_passkey_password()[1:])
        res = self._flow(page, self._settings(mode=0)).run()
        self.assertEqual(res.status, OK)
        self.assertNotIn("Accept all", page.clicked)       # consent never clicked
        self.assertIn("Try another way", page.clicked)     # passkey prompt bypassed
        self.assertIn("Enter your password", page.clicked)  # ...to the password path
        self.assertEqual(page.filled["email"], "fake@fakemail.com")
        self.assertEqual(page.filled["password"], "notrealfakepass")

    def test_totp_mode2_with_method_choice(self):
        from the_operator.switchboard.google_login import OK
        from fake_gemini_web import FakeLoginPage, script_identifier_password_method_code
        page = FakeLoginPage(script_identifier_password_method_code())
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, OK)
        self.assertIn("Google Authenticator", page.clicked)
        self.assertEqual(page.filled["code"], "123456")

    def test_sms_mode1_needs_code_then_submit(self):
        from the_operator.switchboard.google_login import NEEDS_CODE, OK
        from fake_gemini_web import FakeLoginPage, script_identifier_password_code
        page = FakeLoginPage(script_identifier_password_code())
        flow = self._flow(page, self._settings(mode=1))
        res = flow.run()
        self.assertEqual(res.status, NEEDS_CODE)  # the hand-off point: panel cannot read SMS
        res = flow.submit_code("654321")
        self.assertEqual(res.status, OK)
        self.assertEqual(page.filled["code"], "654321")

    def test_mode0_code_screen_is_manual(self):
        from the_operator.switchboard.google_login import NEEDS_MANUAL
        from fake_gemini_web import FakeLoginPage, script_identifier_password_code
        page = FakeLoginPage(script_identifier_password_code())
        res = self._flow(page, self._settings(mode=0)).run()
        self.assertEqual(res.status, NEEDS_MANUAL)

    def test_totp_provider_failure_is_manual(self):
        from the_operator.switchboard.google_login import NEEDS_MANUAL
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([
            {"text": "Sign in to continue. Email or phone", "fields": ["email"]},
            {"text": "Welcome. Enter your password", "fields": ["password"]},
            {"text": "Enter the 6-digit code from the Google Authenticator app", "fields": ["code"]},
        ])
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: None).run()
        self.assertEqual(res.status, NEEDS_MANUAL)

    def test_captcha_is_manual(self):
        from the_operator.switchboard.google_login import NEEDS_MANUAL
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([{"text": "Verify you are not a robot — recaptcha", "fields": []}])
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, NEEDS_MANUAL)

    def test_selection_page_not_treated_as_passkey_prompt(self):
        # Regression (live on the Windows PC, Dec 1 2026): the challenge
        # selection page lists a passkey option and a 'Try another way'
        # control; the passkey branch must fire only on the security-key
        # page itself — on the selection page the method choice owns it.
        from the_operator.switchboard.google_login import OK
        from fake_gemini_web import FakeLoginPage
        selection = {
            "text": "2-Step Verification. Choose how you want to sign in: Use your passkey. "
                    "Get a verification code from the Google Authenticator app. Try another way",
            "clicks": {"Google Authenticator": True, "Try another way": True},
        }
        page = FakeLoginPage([
            {"text": "Sign in to continue. Email or phone", "fields": ["email"]},
            {"text": "Welcome. Enter your password", "fields": ["password"]},
            {"text": "2-Step Verification. Complete sign-in using your security key (passkey). Try another way",
             "clicks": {"Try another way": True}},
            dict(selection),
            dict(selection),
            {"text": "Enter the 6-digit code from the Google Authenticator app", "fields": ["code"]},
        ])
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, OK)
        self.assertEqual(page.clicked.count("Try another way"), 1)
        self.assertIn("Google Authenticator", page.clicked)
        self.assertEqual(page.filled["code"], "123456")

    def test_account_chooser_picks_remembered_account(self):
        # A profile that remembers the account but is signed out lands on
        # Google's account chooser (no email field): the flow must click
        # the account entry and continue to the password step.
        from the_operator.switchboard.google_login import OK
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([
            {"text": "Choose an account. Sammey1995 fake@fakemail.com Signed out. Use another account",
             "clicks": {"fake@fakemail.com": True}},
            {"text": "Welcome. Enter your password", "fields": ["password"]},
            {"text": "Enter the 6-digit code from the Google Authenticator app", "fields": ["code"]},
        ])
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, OK)
        self.assertIn("fake@fakemail.com", page.clicked)
        self.assertEqual(page.filled["password"], "notrealfakepass")
        self.assertEqual(page.filled["code"], "123456")

    def test_code_submit_settling_page_is_success_not_error(self):
        # After a correct code submit, the settling page can still show
        # code-step text with no field; is_done() is the truth — the flow
        # must report success, not 'code field not found' (live on the
        # Windows PC, Dec 1 2026).
        from the_operator.switchboard.google_login import GoogleLoginFlow, OK
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([
            {"text": "Sign in to continue. Email or phone", "fields": ["email"]},
            {"text": "Welcome. Enter your password", "fields": ["password"]},
            {"text": "Enter the 6-digit code from the Google Authenticator app", "fields": ["code"]},
            {"text": "Enter the 6-digit code — one moment", "fields": []},
        ])
        flow = GoogleLoginFlow(page, self._settings(mode=2),
                               is_done=lambda: page.index >= 3,
                               totp_provider=lambda: "123456")
        res = flow.run()
        self.assertEqual(res.status, OK)
        self.assertEqual(page.filled["code"], "123456")

    def test_browser_rejected_is_manual_with_reason(self):
        from the_operator.switchboard.google_login import NEEDS_MANUAL
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([
            {"text": "Sign in to continue. Email or phone", "fields": ["email"]},
            {"text": "Couldn’t sign you in. This browser or app may not be secure. Try using a different browser.", "fields": []},
        ])
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, NEEDS_MANUAL)
        self.assertIn("may not be secure", res.detail)

    def test_password_page_with_passkey_upsell_fills_password(self):
        # The S10's password page carries a passkey upsell mentioning
        # 'Try another way' (Dec 1 2026): the flow must fill the
        # password there, not steer away to the challenge list (which
        # looped pwd -> selection -> pwd until the step budget died).
        from the_operator.switchboard.google_login import OK
        from fake_gemini_web import FakeLoginPage, script_password_page_with_passkey_upsell
        page = FakeLoginPage(script_password_page_with_passkey_upsell())
        res = self._flow(page, self._settings(mode=2), totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, OK)
        self.assertNotIn("Try another way", page.clicked)
        self.assertEqual(page.filled.get("password"), "notrealfakepass")

    def test_unknown_screen_stops_instead_of_guessing(self):
        from the_operator.switchboard.google_login import NEEDS_MANUAL
        from fake_gemini_web import FakeLoginPage
        page = FakeLoginPage([{"text": "Something went wrong", "fields": []}])
        res = self._flow(page, self._settings(mode=0), max_steps=3).run()
        self.assertEqual(res.status, NEEDS_MANUAL)


class DedicatedProfileGuardTests(unittest.TestCase):
    """Samuel's dedicated-profile rule (Dec 6, 2026): a panel browser
    must never run on the browser's main default profile. Resolution
    order: a profile the panel previously made for the seat wins;
    otherwise the panel creates one named "muse" in its own area; a
    default-profile location — or no profile at all at the launch
    seam — is refused outright, never fallen back to."""

    def setUp(self):
        import shutil

        from the_operator.switchboard import profile_guard

        self.guard = profile_guard
        self.tmp = tempfile.mkdtemp(prefix="panel-profile-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _default_chrome_dir(self):
        # In the guard's default list on every platform, so the refusal
        # tests mean the same thing on Linux and Windows installs.
        return os.path.join(os.path.expanduser("~"), ".config", "google-chrome")

    def test_resolve_uses_existing_configured_profile(self):
        seat = os.path.join(self.tmp, "seat-profile")
        os.makedirs(seat)
        resolved = self.guard.resolve_dedicated_profile(seat)
        self.assertEqual(resolved, os.path.abspath(seat))

    def test_resolve_creates_configured_profile_when_missing(self):
        seat = os.path.join(self.tmp, "seat-profile")
        resolved = self.guard.resolve_dedicated_profile(seat)
        self.assertEqual(resolved, os.path.abspath(seat))
        self.assertTrue(os.path.isdir(seat))

    def test_resolve_finds_existing_panel_profile(self):
        root = os.path.join(self.tmp, "panel")
        made = os.path.join(root, "muse")
        os.makedirs(made)
        resolved = self.guard.resolve_dedicated_profile(None, panel_root=root)
        self.assertEqual(resolved, os.path.abspath(made))

    def test_resolve_finds_existing_candidate_profile(self):
        candidate = os.path.join(self.tmp, "chatgpt-profile")
        os.makedirs(candidate)
        root = os.path.join(self.tmp, "panel")
        resolved = self.guard.resolve_dedicated_profile(
            None, panel_root=root, existing_candidates=[candidate])
        self.assertEqual(resolved, os.path.abspath(candidate))

    def test_resolve_creates_muse_profile_when_none_found(self):
        root = os.path.join(self.tmp, "panel")
        resolved = self.guard.resolve_dedicated_profile(None, panel_root=root)
        self.assertEqual(os.path.basename(resolved), "muse")
        self.assertEqual(os.path.dirname(resolved), os.path.abspath(root))
        self.assertTrue(os.path.isdir(resolved))

    def test_resolve_refuses_default_profile(self):
        with self.assertRaises(self.guard.ProfileGuardError):
            self.guard.resolve_dedicated_profile(self._default_chrome_dir())

    def test_assert_refuses_unset_profile(self):
        for unset in (None, "", "   "):
            with self.assertRaises(self.guard.ProfileGuardError):
                self.guard.assert_dedicated_profile(unset)

    def test_assert_refuses_default_profile_and_its_children(self):
        with self.assertRaises(self.guard.ProfileGuardError):
            self.guard.assert_dedicated_profile(self._default_chrome_dir())
        with self.assertRaises(self.guard.ProfileGuardError):
            self.guard.assert_dedicated_profile(
                os.path.join(self._default_chrome_dir(), "Default"))

    def test_session_refuses_default_profile(self):
        import the_operator.switchboard.gemini_web as gw

        with self.assertRaises(self.guard.ProfileGuardError):
            gw.PlaywrightGeminiSession(
                profile_dir=self._default_chrome_dir(), headless=True,
                env={}, log=lambda msg: None)

    def test_create_session_refuses_default_profile(self):
        import the_operator.switchboard.gemini_browser_engine as gbe

        with self.assertRaises(self.guard.ProfileGuardError):
            gbe.create_session(
                {"profile_dir": self._default_chrome_dir()}, lambda msg: None)

    def test_vendored_chatgpt_resolver_never_returns_default(self):
        # The vendored ChatGPT server installs standalone and cannot
        # import the operator guard, so it carries a self-contained copy
        # of the rule. Load just that function from the shipped source
        # (ast, not import — the module needs Playwright, which the
        # offline suite deliberately does not require) and exercise it
        # against a throwaway HOME.
        import ast
        from pathlib import Path

        source = os.path.join(
            REPO, "switchboard", "chatgpt", "src", "chatgpt_automation_mcp",
            "browser_controller.py")
        with open(source, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        # FIX-065: the resolver now guard-checks its candidates, so the
        # extraction carries the self-contained guard block with it
        # (patterns, error, helpers) — still ast, still no Playwright.
        import re as _re

        wanted = {"_profile_components", "_is_default_profile_path",
                  "_normalized_profile", "_panel_profile_candidates",
                  "_configured_profile_dir", "_panel_user_data_dir"}
        nodes = [node for node in tree.body
                 if (isinstance(node, ast.FunctionDef) and node.name in wanted)
                 or (isinstance(node, ast.ClassDef)
                     and node.name == "CDPProfileError")
                 or (isinstance(node, ast.Assign) and any(
                     getattr(t, "id", None) == "DEFAULT_PROFILE_PATTERNS"
                     for t in node.targets))]
        namespace = {"Path": Path, "os": os, "re": _re, "sys": sys}
        exec(compile(ast.Module(body=nodes, type_ignores=[]),
                     source, "exec"), namespace)
        resolver = namespace["_panel_user_data_dir"]

        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        env = {"HOME": home, "USERPROFILE": home,
               "OPERATOR_CHATGPT_PROFILE_DIR": ""}
        with mock.patch.dict(os.environ, env):
            created = resolver()
        self.assertEqual(created.name, "muse")
        self.assertTrue(created.is_dir())
        self.assertFalse(self.guard.is_default_profile_dir(str(created)))

        # A dedicated profile the panel made earlier (the long-standing
        # macOS automation dir) is found and reused, not replaced.
        earlier = (Path(home) / "Library" / "Application Support"
                   / "Google" / "Chrome-Automation")
        earlier.mkdir(parents=True)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(resolver(), earlier)


class GeminiBrowserEngineTests(unittest.TestCase):
    def test_create_session_defaults_profile_dir(self):
        # A partial browser config (no profile_dir — e.g. a device config
        # that only sets executable_path) must still get the default
        # profile location, never an empty path.
        session = self._orig_factory({}, lambda msg: None)
        self.assertTrue(session.profile_dir)
        self.assertTrue(session.profile_dir.endswith("gemini-profile"))

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession()
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()

    def tearDown(self):
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _engine(self):
        return self.gbe.GeminiBrowserEngine(fake_config()["gemini"], lambda msg: None)

    def test_status_ready_and_ask_ok(self):
        engine = self._engine()
        st = engine.status()
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "browser")
        res = engine.ask("banana?")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])

    def test_signed_out_is_needs_signin(self):
        from fake_gemini_web import FakeGeminiSession
        self.session = FakeGeminiSession(signed_in=False)
        engine = self._engine()
        self.assertEqual(engine.status()["state"], "needs_signin")
        self.assertEqual(engine.ask("hi")["status"], "needs_signin")

    def test_missing_playwright_is_unavailable(self):
        def boom(cfg, log):
            raise ImportError("no playwright")
        self.gbe.create_session = boom
        engine = self._engine()
        self.assertEqual(engine.status()["state"], "unavailable")
        self.assertEqual(engine.ask("hi")["status"], "unavailable")

    def test_login_with_credentials_and_totp(self):
        from fake_gemini_web import FakeGeminiSession, FakeLoginPage, script_identifier_password_method_code
        page = FakeLoginPage(script_identifier_password_method_code())
        self.session = FakeGeminiSession(signed_in=False, login_page=page)
        conf = write_conf(
            "GeminiLogin='fake@fakemail.com'\n"
            "GeminiPass='notrealfakepass'\n"
            "GeminiUseLoginWithGoogle=true\n"
            "GeminiUse2FAGoogle=2\n"
            f"GeminiTotpCommand='\"{sys.executable}\" -c print(123456)'\n"
        )
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf}):
            res = self._engine().login()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(page.filled["code"], "123456")

    def test_login_without_credentials_waits_for_manual_signin(self):
        from fake_gemini_web import FakeGeminiSession
        self.session = FakeGeminiSession(signed_in=False, sign_in_after=1)
        with mock.patch.object(self.gbe.time, "sleep", lambda s: None):
            res = self._engine().login()
        self.assertEqual(res["status"], "ok")

    def test_login_google_off_is_manual_for_gemini(self):
        conf = write_conf("GeminiLogin='fake@fakemail.com'\nGeminiPass='x'\nGeminiUseLoginWithGoogle=false\n")
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf}):
            res = self._engine().login()
        self.assertEqual(res["status"], "needs_manual")


class GeminiFailsafeTests(unittest.TestCase):
    """Launch-death on the standard route engages the worker failsafe
    (the Galaxy S10 condition: the browser dies at launch for the panel's
    own user, so the session runs in a worker subprocess, optionally as
    another user via su). Keyed ONLY to the launch-death signature."""

    LAUNCH_DEATH = ("BrowserType.launchPersistentContext: Target page, context or "
                    "browser has been closed (browser process exited, SIGTRAP)")

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        self.gbe = gbe
        self._orig_factory = gbe.create_session

        def dying(cfg, log):
            session = mock.Mock()
            session.open.side_effect = RuntimeError(self.LAUNCH_DEATH)
            return session

        gbe.create_session = dying
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()
        self._tmp = tempfile.mkdtemp(prefix="panel-failsafe-")

    def tearDown(self):
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _engine(self, worker_mode="signedin"):
        cfg = fake_config()["gemini"]
        cfg["browser"] = {
            "profile_dir": "/tmp/fake-gemini-profile",
            "headless": True, "env": {}, "login_timeout_s": 5,
            "worker_command": [sys.executable,
                               os.path.join(HERE, "fake_gemini_worker.py"), worker_mode],
            "route_state_file": os.path.join(self._tmp, "route.json"),
        }
        return self.gbe.GeminiBrowserEngine(cfg, lambda msg: None)

    def test_launch_death_falls_back_to_worker(self):
        engine = self._engine()
        st = engine.status()
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "failsafe:browser")
        res = engine.ask("banana?")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "failsafe:browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        engine.close()
        with open(os.path.join(self._tmp, "route.json")) as fh:
            state = json.load(fh)
        self.assertEqual(state["route"], "worker_command")

    def test_cached_route_skips_dying_factory(self):
        first = self._engine()
        self.assertEqual(first.status()["state"], "ready")
        first.close()

        def forbidden(cfg, log):
            raise AssertionError("standard factory must not run on the cached route")

        self.gbe.create_session = forbidden
        second = self._engine()
        self.assertEqual(second.status()["state"], "ready")
        self.assertEqual(second.ask("hi")["status"], "ok")
        second.close()

    def test_login_totp_through_worker(self):
        conf = write_conf(
            "GeminiLogin='fake@fakemail.com'\n"
            "GeminiPass='notrealfakepass'\n"
            "GeminiUseLoginWithGoogle=true\n"
            "GeminiUse2FAGoogle=2\n"
            f"GeminiTotpCommand='\"{sys.executable}\" -c print(123456)'\n"
        )
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf}):
            engine = self._engine(worker_mode="totp")
            res = engine.login()
            engine.close()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "failsafe:browser")

    def test_generic_failure_does_not_engage_failsafe(self):
        def plain_boom(cfg, log):
            session = mock.Mock()
            session.open.side_effect = RuntimeError("some ordinary failure")
            return session

        self.gbe.create_session = plain_boom
        engine = self._engine()
        self.assertEqual(engine.status()["state"], "error")
        self.assertFalse(os.path.exists(os.path.join(self._tmp, "route.json")))


class ReloginGuardTests(unittest.TestCase):
    """The guarded break-glass re-login fallback's discipline, tested
    at the guard itself with scripted confirm/login callables and a
    fake clock: cooldown (persisted, floored), one attempt per window,
    stamp-before-attempt, challenge-stop classification, alert
    raising/clearing, fail-closed on unreadable state. The live login
    these guard is exercised separately in GeminiReloginFallbackTests.
    """

    def setUp(self):
        from the_operator.switchboard.relogin_fallback import ReloginGuard
        self.ReloginGuard = ReloginGuard
        self._tmp = tempfile.mkdtemp(prefix="panel-relogin-")
        self.state_path = os.path.join(self._tmp, "relogin.json")
        self.lifecycle_path = os.path.join(self._tmp, "worker-lifecycle.jsonl")
        self.now = [1_000_000.0]
        self.login_calls = []

    def _guard(self, cooldown_s=3600):
        return self.ReloginGuard(self.state_path, lifecycle_path=self.lifecycle_path,
                                 log=lambda msg: None, cooldown_s=cooldown_s,
                                 now_fn=lambda: self.now[0])

    def _login(self, status="ok", detail="signed in"):
        def run():
            self.login_calls.append(self.now[0])
            return {"status": status, "detail": detail}
        return run

    def _state(self):
        with open(self.state_path) as fh:
            return json.load(fh)

    def _lifecycle(self):
        if not os.path.exists(self.lifecycle_path):
            return []
        with open(self.lifecycle_path) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_successful_attempt_records_and_clears(self):
        guard = self._guard()
        res = guard.attempt(lambda: True, self._login("ok"))
        self.assertTrue(res["attempted"])
        self.assertEqual(res["outcome"], "success")
        state = self._state()
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["last_attempt_at"], self.now[0])
        self.assertIsNone(state["attempt_in_progress_at"])
        self.assertFalse(state["alert"])
        records = [r for r in self._lifecycle() if r["kind"] == "relogin_attempt"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["outcome"], "success")

    def test_cooldown_blocks_second_attempt_and_persists_across_instances(self):
        guard = self._guard()
        guard.attempt(lambda: True, self._login("ok"))
        self.now[0] += 1800  # 30 min later: inside the 60-minute window
        res = guard.attempt(lambda: True, self._login("ok"))
        self.assertFalse(res["attempted"])
        self.assertEqual(res["reason"], "cooldown")
        self.assertEqual(len(self.login_calls), 1)
        # A NEW guard instance (a later panel process) honors the same
        # persisted cooldown — the promise is cross-process.
        self.now[0] += 1801  # now 3601 s after the attempt
        res = self._guard().attempt(lambda: True, self._login("ok"))
        self.assertTrue(res["attempted"])
        self.assertEqual(len(self.login_calls), 2)

    def test_cooldown_floor_cannot_be_configured_away(self):
        guard = self._guard(cooldown_s=60)  # a config typo must not weaken it
        self.assertEqual(guard.cooldown_s, 3600)
        guard.attempt(lambda: True, self._login("ok"))
        self.now[0] += 600
        res = guard.attempt(lambda: True, self._login("ok"))
        self.assertEqual(res["reason"], "cooldown")

    def test_stamp_lands_before_the_login_runs(self):
        # The one-attempt guarantee: by the time the login callable
        # executes, the persisted state already shows the attempt
        # spent and in progress — a crash mid-login cannot be retried
        # by the next process inside the window.
        seen = {}

        def run():
            seen.update(self._state())
            return {"status": "ok", "detail": ""}

        self._guard().attempt(lambda: True, run)
        self.assertEqual(seen["attempts"], 1)
        self.assertEqual(seen["last_attempt_at"], self.now[0])
        self.assertEqual(seen["attempt_in_progress_at"], self.now[0])

    def test_failed_attempt_is_not_retried_within_the_window(self):
        guard = self._guard()
        res = guard.attempt(lambda: True, self._login("error", "boom"))
        self.assertEqual(res["outcome"], "failed")
        res = guard.attempt(lambda: True, self._login("ok"))
        self.assertFalse(res["attempted"])
        self.assertEqual(res["reason"], "cooldown")
        self.assertEqual(len(self.login_calls), 1)
        state = self._state()
        self.assertEqual(state["failures"], 1)
        self.assertTrue(state["alert"])
        self.assertEqual(state["alert_reason"], "failed")

    def test_challenge_statuses_stop_and_alert(self):
        for status in ("needs_code", "needs_manual"):
            with self.subTest(status=status):
                self.login_calls = []
                if os.path.exists(self.state_path):
                    os.unlink(self.state_path)
                if os.path.exists(self.lifecycle_path):
                    os.unlink(self.lifecycle_path)
                res = self._guard().attempt(lambda: True, self._login(status, "wall"))
                self.assertEqual(res["outcome"], "challenge_stop")
                state = self._state()
                self.assertTrue(state["alert"])
                self.assertEqual(state["alert_reason"], "challenge_stop")
                records = [r for r in self._lifecycle() if r["kind"] == "relogin_attempt"]
                self.assertEqual(records[0]["outcome"], "challenge_stop")

    def test_unconfirmed_signout_spends_nothing(self):
        # The second probe disagrees (seat reads signed in): a
        # transient, not a retirement — no attempt, no state file.
        res = self._guard().attempt(lambda: False, self._login("ok"))
        self.assertFalse(res["attempted"])
        self.assertEqual(res["reason"], "not_confirmed")
        self.assertEqual(self.login_calls, [])
        self.assertFalse(os.path.exists(self.state_path))

    def test_probe_error_is_not_a_retirement(self):
        def boom():
            raise RuntimeError("probe exploded")

        res = self._guard().attempt(boom, self._login("ok"))
        self.assertFalse(res["attempted"])
        self.assertEqual(self.login_calls, [])

    def test_unreadable_state_fails_closed(self):
        with open(self.state_path, "w") as fh:
            fh.write("{not json")
        res = self._guard().attempt(lambda: True, self._login("ok"))
        self.assertFalse(res["attempted"])
        self.assertEqual(res["reason"], "blocked")
        self.assertEqual(res["blocked_reason"], "state_unreadable")
        self.assertEqual(self.login_calls, [])
        self.assertTrue(self._state()["alert"])

    def test_blocked_alerts_once_per_reason(self):
        guard = self._guard()
        guard.note_blocked("no_credentials", "nothing registered")
        guard.note_blocked("no_credentials", "nothing registered")
        records = [r for r in self._lifecycle() if r["kind"] == "relogin_blocked"]
        self.assertEqual(len(records), 1)
        self.assertTrue(self._state()["alert"])
        # A blocked guard spends no attempt.
        self.assertEqual(self._state()["attempts"], 0)

    def test_recovery_clears_the_alert_once(self):
        guard = self._guard()
        guard.attempt(lambda: True, self._login("error", "boom"))
        self.assertTrue(self._state()["alert"])
        guard.note_recovered()
        self.assertFalse(self._state()["alert"])
        guard.note_recovered()  # second call: no duplicate log record
        records = [r for r in self._lifecycle() if r["kind"] == "relogin_alert_cleared"]
        self.assertEqual(len(records), 1)


class GeminiReloginFallbackTests(unittest.TestCase):
    """Engine-level wiring: status() on an opted-in install triggers
    the guarded fallback on a confirmed sign-out; the same status on a
    non-opted-in install (the default) is byte-for-byte the old
    behavior. All sessions and logins are the scripted fakes."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession(signed_in=False)
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()
        self._tmp = tempfile.mkdtemp(prefix="panel-fallback-")

    def tearDown(self):
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _engine(self, **browser_overrides):
        cfg = fake_config()["gemini"]
        cfg["browser"] = dict(cfg["browser"])
        cfg["browser"].update({
            "profile_dir": os.path.join(self._tmp, "gemini-profile"),
            "relogin_state_file": os.path.join(self._tmp, "relogin.json"),
        })
        cfg["browser"].update(browser_overrides)
        return self.gbe.GeminiBrowserEngine(cfg, lambda msg: None)

    def _creds_conf(self):
        return write_conf(
            "GeminiLogin='fake@fakemail.com'\n"
            "GeminiPass='notrealfakepass'\n"
            "GeminiUseLoginWithGoogle=true\n"
            "GeminiUse2FAGoogle=2\n"
            f"GeminiTotpCommand='\"{sys.executable}\" -c print(123456)'\n"
        )

    def _guard_state(self):
        with open(os.path.join(self._tmp, "relogin.json")) as fh:
            return json.load(fh)

    def test_fallback_off_by_default_spends_nothing(self):
        engine = self._engine()  # no relogin_fallback key at all
        st = engine.status()
        self.assertEqual(st["state"], "needs_signin")
        self.assertNotIn("relogin_fallback", st)
        self.assertFalse(os.path.exists(os.path.join(self._tmp, "relogin.json")))

    def test_confirmed_signout_recovers_via_fallback(self):
        from fake_gemini_web import FakeGeminiSession, FakeLoginPage, script_identifier_password_method_code
        page = FakeLoginPage(script_identifier_password_method_code())
        self.session = FakeGeminiSession(signed_in=False, login_page=page)
        engine = self._engine(relogin_fallback=True)
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": self._creds_conf()}):
            st = engine.status()
        self.assertEqual(st["state"], "ready")
        self.assertIn("recovered by the guarded re-login fallback", st["detail"])
        state = self._guard_state()
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["last_outcome"], "success")
        self.assertFalse(state["alert"])
        self.assertEqual(st["relogin_fallback"]["last_outcome"], "success")
        with open(os.path.join(self._tmp, "worker-lifecycle.jsonl")) as fh:
            kinds = [json.loads(line)["kind"] for line in fh if line.strip()]
        self.assertIn("relogin_attempt", kinds)

    def test_challenge_stop_alerts_and_never_retries(self):
        from fake_gemini_web import FakeGeminiSession, FakeLoginPage
        # A CAPTCHA wall: the flow must stop (NEEDS_MANUAL), the guard
        # must classify it a challenge stop, raise the alert on the
        # status, and a second status() must NOT spend another attempt.
        page = FakeLoginPage([{"text": "Verify that you are not a robot — recaptcha"}])
        self.session = FakeGeminiSession(signed_in=False, login_page=page)
        engine = self._engine(relogin_fallback=True)
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": self._creds_conf()}):
            st = engine.status()
            self.assertEqual(st["state"], "needs_signin")
            self.assertTrue(st["relogin_fallback"]["alert"])
            self.assertEqual(st["relogin_fallback"]["last_outcome"], "challenge_stop")
            self.assertIn("ALERT", st["detail"])
            st2 = engine.status()
            self.assertEqual(st2["state"], "needs_signin")
        self.assertEqual(self._guard_state()["attempts"], 1)

    def test_no_credentials_blocks_without_spending(self):
        engine = self._engine(relogin_fallback=True)
        st = engine.status()  # EMPTY_CONF from setUp: nothing registered
        self.assertEqual(st["state"], "needs_signin")
        self.assertTrue(st["relogin_fallback"]["alert"])
        self.assertEqual(st["relogin_fallback"]["alert_reason"], "no_credentials")
        state = self._guard_state()
        self.assertEqual(state["attempts"], 0)
        self.assertIsNone(state["last_attempt_at"])

    def test_su_user_route_logs_beside_the_daemon_profile(self):
        # On a su_user install the config's profile_dir expands {HOME}
        # for the panel process (root) — a directory the resident
        # daemon never used. The fallback's lifecycle records must
        # land beside the DAEMON's profile (the worker user's home),
        # in the same JSONL history as the worker's own records.
        # (Resolution-level test: a live su_user status run needs a
        # real daemon socket, which the worker-session tests cover;
        # what is at risk HERE is only which path the guard is built
        # with.)
        browser_home = os.path.join(self._tmp, "browserhome")
        route_file = os.path.join(self._tmp, "route.json")
        with open(route_file, "w") as fh:
            json.dump({"route": "su_user", "user": "browser", "home": browser_home}, fh)
        # The engine resolves the route's home from the passwd entry,
        # not the state file — point 'browser' at the temp home.
        fake_pw = mock.Mock(pw_dir=browser_home)
        with mock.patch("pwd.getpwnam", return_value=fake_pw):
            engine = self._engine(relogin_fallback=True, route_state_file=route_file)
        guard = engine._relogin_guard()
        self.assertIsNotNone(guard)
        self.assertEqual(
            guard.lifecycle_path,
            os.path.join(browser_home, ".config", "the-operator", "worker-lifecycle.jsonl"))
        # And on the standard route the config's profile_dir governs.
        engine2 = self._engine(relogin_fallback=True)
        guard2 = engine2._relogin_guard()
        self.assertEqual(
            guard2.lifecycle_path,
            os.path.join(self._tmp, "worker-lifecycle.jsonl"))

    def test_transient_probe_disagreement_spends_nothing(self):
        from fake_gemini_web import FakeGeminiSession
        # First probe says signed out, the guard's confirmation probe
        # says signed in (sign_in_after=1 flips on the second call):
        # a transient, not a retirement.
        self.session = FakeGeminiSession(signed_in=False, sign_in_after=1)
        engine = self._engine(relogin_fallback=True)
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": self._creds_conf()}):
            st = engine.status()
        self.assertEqual(st["state"], "needs_signin")  # status's own probe said out
        self.assertFalse(os.path.exists(os.path.join(self._tmp, "relogin.json")))


class _ProbeLoc:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def is_visible(self, timeout=None):
        return self._page.visible(self._selector)


class _ProbePage:
    """Minimal Playwright-page stand-in for signed_in() tests: the
    test supplies visible_fn(selector) -> bool, so each test scripts
    exactly which decisive selectors the "page" shows."""

    def __init__(self, visible_fn):
        self.url = "https://gemini.google.com/app"
        self._visible_fn = visible_fn

    def locator(self, selector):
        return _ProbeLoc(self, selector)

    def visible(self, selector):
        return self._visible_fn(selector)

    def wait_for_timeout(self, ms):
        pass


class GeminiSignedInProbeTests(unittest.TestCase):
    """The hardened signed_in() probe (Dec 2, 2026): only the account
    button proves a session; a persistent Sign-in control proves none;
    the prompt editor — present on the signed-out guest page too — is
    never evidence; unresolved states fail closed."""

    def _session(self, visible_fn):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/probe-profile", headless=True, env={}, log=lambda msg: None)
        session._ctx = object()  # pretend the browser is already open
        session._page = _ProbePage(visible_fn)
        session._goto_app = lambda: None
        return session

    def test_account_button_means_signed_in(self):
        session = self._session(lambda sel: "Google Account" in sel)
        self.assertTrue(session.signed_in())

    def test_persistent_signin_cta_means_signed_out(self):
        session = self._session(lambda sel: "ServiceLogin" in sel)
        self.assertFalse(session.signed_in())

    def test_editor_only_fails_closed(self):
        import itertools
        ticks = itertools.count(1000.0, 10.0)
        session = self._session(lambda sel: "rich-textarea" in sel)
        with mock.patch("time.time", side_effect=lambda: next(ticks)):
            self.assertFalse(session.signed_in())

    def test_transient_signin_cta_then_account_button(self):
        state = {"sightings": 0}

        def visible(sel):
            if "Google Account" in sel:
                return state["sightings"] >= 1
            if "ServiceLogin" in sel:
                state["sightings"] += 1
                return state["sightings"] == 1
            return False

        session = self._session(visible)
        self.assertTrue(session.signed_in())

    def test_any_tag_account_chip_means_signed_in(self):
        # The S24 daemon shell carries the account affordance on an
        # element that is neither <a> nor <button>: only the any-tag
        # aria-label selector matches.
        session = self._session(lambda sel: sel == "[aria-label*='Google Account']")
        self.assertTrue(session.signed_in())

    def test_signout_options_link_means_signed_in(self):
        session = self._session(lambda sel: "SignOutOptions" in sel)
        self.assertTrue(session.signed_in())

    def test_accounts_page_is_signed_out(self):
        session = self._session(lambda sel: True)
        session._page.url = "https://accounts.google.com/v3/signin/identifier"
        self.assertFalse(session.signed_in())


class _TimedProbeLoc:
    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    def is_visible(self, timeout=None):
        return self._page.visible(self._selector, timeout or 0)


class _TimedProbePage:
    """A probe page whose elements answer only when the check gives
    them time — the S24 shell's failure mode (Dec 2, 2026): the
    renderer is so starved that short-timeout visibility checks time
    out on a fully rendered page while patient ones land."""

    def __init__(self, visible_fn, evaluate_fn=None):
        self.url = "https://gemini.google.com/app"
        self._visible_fn = visible_fn
        self._evaluate_fn = evaluate_fn

    def locator(self, selector):
        return _TimedProbeLoc(self, selector)

    def visible(self, selector, timeout_ms):
        return self._visible_fn(selector, timeout_ms)

    def evaluate(self, script):
        if self._evaluate_fn is None:
            raise RuntimeError("no evaluate on this fake")
        return self._evaluate_fn(script)

    def wait_for_timeout(self, ms):
        pass


class GeminiSignedInSlowShellTests(unittest.TestCase):
    """The patient second poll phase (Dec 2, 2026): on a loaded shell
    the decisive signals land only under multi-second checks or via
    the DOM existence scan. The standard is unchanged — only positive
    account proof signs in, a persistent Sign-in control signs out,
    and an unreadable page still fails closed."""

    def _session(self, page):
        import itertools

        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/probe-profile", headless=True, env={}, log=lambda msg: None)
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        session._goto_app = lambda: None
        ticks = itertools.count(1000.0, 0.6)
        patcher = mock.patch("time.time", side_effect=lambda: next(ticks))
        patcher.start()
        self.addCleanup(patcher.stop)
        return session

    def test_account_chip_needs_patient_timeouts(self):
        # The chip is in the DOM the whole time, but no 300 ms check
        # ever sees it; the patient phase's 1500 ms checks do.
        page = _TimedProbePage(lambda sel, ms: "Google Account" in sel and ms >= 1000)
        session = self._session(page)
        self.assertTrue(session.signed_in())

    def test_existence_scan_proves_session_when_locators_starve(self):
        # No locator check ever lands, but the account proof exists in
        # the DOM (pre-rendered, hidden): the existence scan signs in.
        page = _TimedProbePage(lambda sel, ms: False, evaluate_fn=lambda script: True)
        session = self._session(page)
        self.assertTrue(session.signed_in())

    def test_patient_cta_streak_means_signed_out(self):
        # The Sign-in control is equally slow to answer: visible only
        # under patient checks, persistent across them -> signed out.
        page = _TimedProbePage(lambda sel, ms: "ServiceLogin" in sel and ms >= 1000)
        session = self._session(page)
        self.assertFalse(session.signed_in())

    def test_existence_scan_negative_still_fails_closed(self):
        page = _TimedProbePage(lambda sel, ms: False, evaluate_fn=lambda script: False)
        session = self._session(page)
        self.assertFalse(session.signed_in())

    def test_existence_scan_inconclusive_still_fails_closed(self):
        # evaluate itself is unreachable (raises): the scan must not
        # turn into evidence either way.
        page = _TimedProbePage(lambda sel, ms: False)
        session = self._session(page)
        self.assertFalse(session.signed_in())


class _AskLoc:
    """Locator stand-in for ask() tests. is_visible() simulates the
    starved-renderer shells the ask path exists for: an element only
    "appears" when the caller's timeout reaches the page state's
    *_min_ms threshold, so a test can prove the patient passes see
    what the brisk passes cannot."""

    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def _kind(self):
        import the_operator.switchboard.gemini_web as gw
        if self._selector in gw._EDITOR_SELECTORS:
            return "editor"
        if self._selector in gw._SEND_SELECTORS:
            return "send"
        if self._selector in gw._RESPONSE_SELECTORS:
            return "response"
        return "other"

    def is_visible(self, timeout=None):
        st = self._page.state
        if "Stop" in self._selector:
            # The page's generation signal (gemini_web._generating).
            # A slow_answer turn runs its generation clock down one
            # Stop check at a time; the check that runs it out
            # renders the pending answer and reports generation
            # over. Otherwise the static `generating` knob rules.
            if st.get("gen_checks_left", 0) > 0:
                st["gen_checks_left"] -= 1
                return True
            if st.get("slow_answer") and st.get("pending_response") is not None:
                st["responses"].append(st["pending_response"])
                st["pending_response"] = None
                st["responded"] = True
                return False
            return bool(st.get("generating", False))
        kind = self._kind()
        if kind == "editor":
            return (timeout or 0) >= st["editor_min_ms"]
        if kind == "send":
            return (timeout or 0) >= st["send_min_ms"]
        if kind == "response":
            if st.get("response_via_dom_only"):
                return False
            return st["responded"]
        return False

    def count(self):
        if self._kind() == "response":
            return 1 if self._page.state["responded"] else 0
        return 0

    def click(self, timeout=None):
        st = self._page.state
        if self._kind() == "editor" and st.get("editor_click_raises"):
            raise RuntimeError("click timed out waiting for actionability")
        if self._kind() == "send" and st["click_sends"]:
            self._page.do_send()

    def evaluate(self, expression, arg=None):
        return None

    def fill(self, text, timeout=None):
        if self._kind() == "editor":
            self._page.state["composer"] = text

    def inner_text(self, timeout=None):
        st = self._page.state
        if self._kind() == "editor":
            if st.get("editor_inner_text_lies"):
                return ""
            return st["composer"]
        if self._kind() == "response":
            return "banana" if st["responded"] else ""
        return ""


class _PickerLoc:
    """Locator stand-in for the mode picker (Dec 6, 2026 model
    selection): the picker button, the mode menu's radios, the
    Thinking level item, and the submenu's radios, all driven off
    _AskPage.state["picker"]. A radio click records itself in
    picker_clicks, applies (unless the matching *_stuck knob says the
    click lands without taking), and closes the whole menu — the
    real menu's behavior on any radio click."""

    def __init__(self, page, kind, index=0):
        self._page = page
        self._kind = kind
        self._index = index

    @property
    def first(self):
        return _PickerLoc(self._page, self._kind, 0)

    def nth(self, index):
        return _PickerLoc(self._page, self._kind, index)

    def click(self, timeout=None):
        st = self._page.state
        pk = st["picker"]
        if self._kind == "button":
            if st["picker_absent"]:
                raise RuntimeError("picker button never rendered")
            if st.get("picker_swallow_button_clicks", 0) > 0:
                # A locator click that lands and is swallowed (the
                # closing overlay's shield, a mid-re-render button):
                # the mechanism reports success, nothing opens.
                st["picker_swallow_button_clicks"] -= 1
                return
            pk["menu_open"] = not pk["menu_open"]
            if not pk["menu_open"]:
                pk["submenu_open"] = False
            return
        if self._kind == "thinking":
            # The session's fallback path: a click opens the submenu.
            pk["submenu_open"] = True
            return
        st["picker_clicks"].append((self._kind, self._index))
        if self._kind == "model" and not st["picker_model_stuck"]:
            pk["model"] = _AskPage._MODELS[self._index][0]
        if self._kind == "level" and not st["picker_level_stuck"]:
            pk["level"] = _AskPage._LEVELS[self._index][0]
        pk["menu_open"] = False
        pk["submenu_open"] = False

    def hover(self, timeout=None):
        if self._kind == "thinking":
            self._page.state["picker"]["submenu_open"] = True

    def get_attribute(self, name):
        if self._kind == "button" and name == "aria-label":
            return self._page._picker_state()["button"]
        return None

    def bounding_box(self, timeout=None):
        if self._kind == "button" and not self._page.state["picker_absent"]:
            return {"x": 10, "y": 10, "width": 80, "height": 24}
        return None

    def is_visible(self, timeout=None):
        if self._kind == "button":
            return not self._page.state["picker_absent"]
        return False


class _AskMouse:
    """page.mouse stand-in: the session's last-resort point click on
    the picker button lands on the button (the fake has no geometry
    to miss with), so it toggles the menu like a real click there."""

    def __init__(self, page):
        self._page = page

    def click(self, x, y):
        st = self._page.state
        if st["picker_absent"]:
            return
        pk = st["picker"]
        pk["menu_open"] = not pk["menu_open"]
        if not pk["menu_open"]:
            pk["submenu_open"] = False


class _AskKeyboard:
    def __init__(self, page):
        self._page = page

    def press(self, key):
        st = self._page.state
        if key == "Escape":
            # The session closes the picker menu with Escape.
            st["picker"]["menu_open"] = False
            st["picker"]["submenu_open"] = False
            return
        if key == "Enter" and st["enter_sends"] and st["composer"]:
            self._page.do_send()

    def insert_text(self, text):
        self._page.state["composer"] += text


class _AskPage:
    """A fake Gemini app page for ask(): the composer, send control
    and response element, with knobs for the loaded-shell behaviors
    (controls that answer only under patient timeouts, a send click
    swallowed by a still-disabled button, an Enter that never sends)."""

    def __init__(self, **state):
        self.url = "https://gemini.google.com/app"
        self.state = {"composer": "", "responded": False,
                      "editor_min_ms": 0, "send_min_ms": 0,
                      "click_sends": True, "enter_sends": True,
                      "dom_sends": False, "editor_inner_text_lies": False,
                      # Conversation model for the Dec 2 dialog/stale-
                      # answer tests: `responses` holds the response
                      # elements' texts in document order;
                      # `prior_response` seeds it with an earlier
                      # turn's answer; `answer_text` is what a new
                      # turn produces; `block_response` = the turn
                      # posts but its answer never renders;
                      # `dialog_on_send` = the break interstitial is
                      # served with the send and holds the answer
                      # until dismissed.
                      "responses": None, "prior_response": None,
                      "user_turns": None,
                      "answer_text": "banana", "block_response": False,
                      "dialog_up": False, "dialog_on_send": False,
                      "pending_response": None,
                      # Rollback model for the Dec 7 2026 fast-fail
                      # tests (see do_send): `rollbacks_left` = how
                      # many of the next sends the app rolls back;
                      # `sends` counts every do_send so a test can
                      # prove exactly how many sends an ask made;
                      # `pending_rollback` / `rollback_reads_left`
                      # stage the draft restore so it lands on a
                      # later composer read, as it did in the
                      # client-state capture (~4 s after the click,
                      # after send-confirm saw the emptied composer).
                      "rollbacks_left": 0, "pending_rollback": None,
                      "rollback_reads_left": 0, "sends": 0,
                      # Mode-picker state for the Dec 6 2026 model
                      # selection (see _PickerLoc / _picker_state):
                      # `picker` is the picker's own checked/open
                      # state; picker_absent removes the button;
                      # the *_stuck knobs let radio clicks land
                      # without changing the checked state, so the
                      # session's verify step can be watched failing;
                      # picker_clicks records every radio click.
                      "picker": None, "picker_absent": False,
                      "picker_model_stuck": False, "picker_level_stuck": False,
                      "picker_swallow_button_clicks": 0,
                      "picker_clicks": None}
        self.state.update(state)
        if self.state["responses"] is None:
            prior = self.state["prior_response"]
            self.state["responses"] = [prior] if prior else []
        if self.state["user_turns"] is None:
            # A seeded prior response implies its prompt posted
            # earlier; the turn list mirrors the response list.
            self.state["user_turns"] = ["earlier prompt"] if self.state["responses"] else []
        picker = {"model": "neon", "level": "low", "menu_open": False, "submenu_open": False}
        if self.state["picker"]:
            picker.update(self.state["picker"])
        self.state["picker"] = picker
        if self.state["picker_clicks"] is None:
            self.state["picker_clicks"] = []
        self.keyboard = _AskKeyboard(self)
        self.mouse = _AskMouse(self)

    # The picker's menus as the Dec 6 2026 live discovery recorded
    # them: (key, menu label, menu sublabel) in menu order.
    _MODELS = (("auto", "Auto", "Adapts to your needs"),
               ("hydrogen", "Everyday help", "4 Hydrogen"),
               ("neon", "Deeper analysis", "4 Neon"))
    _LEVELS = (("low", "Low", "Fast and efficient"),
               ("medium", "Medium", "Balanced depth"),
               ("high", "High", "Extra thorough"))

    def _picker_state(self):
        """The _PICKER_STATE_JS read against the fake picker. Mirrors
        the real DOM's shape (Dec 6 2026 discovery): with the menu
        closed its DOM is gone, so the radio lists read empty; with
        the menu open the hidden submenu's radios read too. The
        button names the model by its short name (not the menu
        label) and adds the level only when it is not Low."""
        st = self.state
        pk = st["picker"]
        if st["picker_absent"]:
            return {"button": None, "menuOpen": False, "submenuOpen": False,
                    "model": None, "models": [], "level": None, "levels": []}
        short = {"auto": "Auto", "hydrogen": "Hydrogen", "neon": "Neon"}[pk["model"]]
        button = f"Open mode picker, currently {short}"
        if pk["level"] != "low":
            button += f" {pk['level'].capitalize()}"
        if not pk["menu_open"]:
            return {"button": button, "menuOpen": False, "submenuOpen": False,
                    "model": None, "models": [], "level": None, "levels": []}
        models = [{"label": lbl, "sublabel": sub, "checked": key == pk["model"]}
                  for key, lbl, sub in self._MODELS]
        levels = [{"label": lbl, "sublabel": sub, "checked": key == pk["level"]}
                  for key, lbl, sub in self._LEVELS]
        return {"button": button, "menuOpen": True,
                "submenuOpen": pk["submenu_open"],
                "model": next((m for m in models if m["checked"]), None),
                "models": models,
                "level": next((l for l in levels if l["checked"]), None),
                "levels": levels}

    def do_send(self):
        """A send that took: the composer empties and the turn posts.
        The answer renders immediately — unless it is blocked
        outright, or the break interstitial is up / served with the
        send, in which case it stays pending until the dialog is
        dismissed (the live Laptop VM guest pattern, Dec 2 2026).

        Knobs for the Dec 5 2026 reload-round defects:
        `clears_without_turn` — the composer empties (so the send
        "confirms") but no turn ever posts and no answer can come
        (the Laptop VM guest's round-2 send); `answer_on_reload` —
        the turn posts but its answer never renders on this page
        instance, while the reloaded instance answers normally;
        `slow_answer` — the turn posts and generation starts, but
        the answer renders only when generation ends (modeled by
        the Stop-button checks in _AskLoc.is_visible)."""
        st = self.state
        prompt_text = st["composer"]
        st["composer"] = ""
        st["sends"] = st.get("sends", 0) + 1
        if st.get("rollbacks_left", 0) > 0:
            # The Dec 7 2026 client rollback, modeled on the
            # client-state capture: the send appears to take — the
            # composer clears, the user turn posts, generation
            # starts — and only THEN does the app tear the session
            # down and restore the draft. The teardown itself is
            # staged through `pending_rollback` and lands on a
            # later composer read (see evaluate's _COMPOSER_TEXT_JS
            # branch), because in the capture the restore arrived
            # ~4 s after the click: the engine's send-confirm had
            # already seen the emptied composer, and the lifecycle
            # record that shows the restored draft is the same one
            # that shows generation cleared and the turn gone.
            st["rollbacks_left"] -= 1
            st["user_turns"].append(prompt_text)
            st["generating"] = True
            st["pending_rollback"] = prompt_text
            st["rollback_reads_left"] = 2
            return
        if st.get("clears_without_turn"):
            return
        st["user_turns"].append(prompt_text)
        if st["block_response"]:
            return
        if st.get("slow_answer"):
            st["pending_response"] = st["answer_text"]
            st["gen_checks_left"] = st.get("gen_checks", 3)
            return
        if st.get("answer_after_polls"):
            # The Dec 6 2026 slow-delivery shape, clocked by the
            # wait's own polls: the turn posts and generation runs,
            # but the answer element renders only after the response
            # wait has polled N times (the counter lives in the
            # _RESPONSE_TEXT_JS read). Armed here, at the send, so
            # the pre-send baseline reads never count against it.
            st["_polls_left"] = st["answer_after_polls"]
            return
        if st.get("answer_on_reload") and not st.get("_reloaded"):
            return
        if st["dialog_on_send"]:
            st["dialog_up"] = True
        if st["dialog_up"]:
            st["pending_response"] = st["answer_text"]
            return
        st["responses"].append(st["answer_text"])
        st["responded"] = True

    def evaluate(self, expression, arg=None):
        import the_operator.switchboard.gemini_web as gw
        st = self.state
        if expression == gw._PICKER_STATE_JS:
            return self._picker_state()
        if expression == gw._PICKER_DOM_CLICK_JS:
            # The DOM click path: a different mechanism from the
            # locator click, so the swallow knob does not apply.
            if st["picker_absent"]:
                return False
            pk = st["picker"]
            pk["menu_open"] = not pk["menu_open"]
            if not pk["menu_open"]:
                pk["submenu_open"] = False
            return True
        if expression == gw._COMPOSER_TEXT_JS:
            if st.get("pending_rollback") is not None:
                # The staged rollback lands (see do_send): each
                # composer read counts it down, and the read that
                # runs it out applies the whole teardown at once —
                # draft restored verbatim, the phantom user turn
                # removed, generation cleared — mirroring the
                # capture, where all three facts changed in the
                # same lifecycle record. The countdown is sized so
                # the send-confirm's first read still sees the
                # emptied composer (the send DID confirm in the
                # capture) and the wait's first rollback poll is
                # the read that sees the restored draft.
                st["rollback_reads_left"] -= 1
                if st["rollback_reads_left"] <= 0:
                    restored = st["pending_rollback"]
                    st["pending_rollback"] = None
                    st["composer"] = restored
                    if st["user_turns"] and st["user_turns"][-1] == restored:
                        st["user_turns"].pop()
                    st["generating"] = False
            return st["composer"]
        if expression == gw._DOM_SEND_JS:
            if st["dom_sends"] and st["composer"]:
                self.do_send()
                return "button"
            return "enter-event" if st["composer"] else ""
        if expression == gw._USER_TURNS_JS:
            # The reload re-render lag applies to the turn list too:
            # a just-reloaded page reads as an empty conversation
            # until its history paints in (see reload()).
            if st.get("_render_lag", 0) > 0:
                st["_render_lag"] -= 1
                return {"count": 0, "last": ""}
            turns = st["user_turns"]
            return {"count": len(turns), "last": turns[-1] if turns else ""}
        if expression == gw._RESPONSE_TEXT_JS:
            if st.get("_render_lag", 0) > 0:
                st["_render_lag"] -= 1
                return ""
            if st.get("_polls_left") is not None:
                # answer_after_polls countdown (see do_send): each
                # response-text read is one wait poll; the poll that
                # runs the counter out renders the pending answer.
                st["_polls_left"] -= 1
                if st["_polls_left"] <= 0:
                    st["_polls_left"] = None
                    st["responses"].append(st["answer_text"])
                    st["responded"] = True
            if st.get("response_via_dom_only") and st["responses"]:
                return st["responses"][-1]
            return ""
        if expression == gw._RESPONSE_COUNT_JS:
            if st.get("_render_lag", 0) > 0:
                st["_render_lag"] -= 1
                return 0
            if st.get("render_flicker"):
                # A conversation whose rendered count changes on
                # every read — the stabilization poll can never
                # settle on it.
                st["_flick"] = not st.get("_flick", False)
                return len(st["responses"]) + (1 if st["_flick"] else 0)
            return len(st["responses"])
        if expression == gw._DISMISS_DIALOG_JS:
            if st["dialog_up"]:
                st["dialog_up"] = False
                if st["pending_response"] is not None:
                    st["responses"].append(st["pending_response"])
                    st["pending_response"] = None
                    st["responded"] = True
                return "You've been chatting with Gemini for a while… Got it"
            return ""
        return None

    def locator(self, selector):
        import the_operator.switchboard.gemini_web as gw
        if selector == gw._PICKER_BUTTON_SELECTOR:
            return _PickerLoc(self, "button")
        if selector == gw._MODE_ITEM_SELECTOR:
            return _PickerLoc(self, "model")
        if selector == gw._THINKING_ITEM_SELECTOR:
            return _PickerLoc(self, "thinking")
        if selector == gw._LEVEL_ITEM_SELECTOR:
            return _PickerLoc(self, "level")
        return _AskLoc(self, selector)

    def goto(self, url, wait_until=None, timeout=None):
        self.url = url

    def bring_to_front(self):
        pass

    def reload(self, wait_until=None, timeout=None):
        # A reload clears the composer; on shells whose first load's
        # composer was inert it also wires the send (the live S24/S9+
        # failure the ask retry exists for). `reload_render_lag`
        # models the Dec 5 2026 re-render: for the first N DOM reads
        # after the reload the conversation reads as EMPTY — its
        # history has not painted in yet — and only then do the
        # pre-existing turns and responses become visible.
        self.state["composer"] = ""
        self.state["reloads"] = self.state.get("reloads", 0) + 1
        self.state["_reloaded"] = True
        if self.state.get("reload_render_lag"):
            self.state["_render_lag"] = self.state["reload_render_lag"]
        if self.state.get("heals_on_reload"):
            self.state["click_sends"] = True
        if self.state.get("heals_clears_on_reload"):
            self.state["clears_without_turn"] = False

    def wait_for_timeout(self, ms):
        pass


class GeminiAskSendConfirmTests(unittest.TestCase):
    """ask()'s send-and-confirm (Dec 2, 2026): the send is only done
    when the composer empties. On the S9+ shell the single click +
    assumed send burned the full response wait twice with the prompt
    still in the composer; these fakes pin the escalation behavior."""

    def _session(self, page):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/ask-profile", headless=True, env={}, log=lambda msg: None)
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        return session

    def test_slow_send_button_still_sends(self):
        page = _AskPage(send_min_ms=2000, click_sends=True, enter_sends=False)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_swallowed_click_escalates_to_enter(self):
        page = _AskPage(click_sends=False, enter_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_editor_needs_patient_pass(self):
        page = _AskPage(editor_min_ms=2000, click_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_unsendable_prompt_returns_empty(self):
        page = _AskPage(click_sends=False, enter_sends=False)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "")

    def test_dom_send_rescues_swallowed_trusted_paths(self):
        page = _AskPage(click_sends=False, enter_sends=False, dom_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_lying_inner_text_does_not_fake_a_send(self):
        # The S9+ regression: inner_text read empty while the prompt
        # sat in the composer, so a locator-only confirm would pass
        # spuriously. The DOM read keeps the confirm honest: with no
        # send path working, ask() must return "" — promptly, not
        # after a full response wait on a turn that never began.
        page = _AskPage(editor_inner_text_lies=True, click_sends=False,
                        enter_sends=False, dom_sends=False)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "")

    def test_lying_inner_text_still_confirms_a_real_send(self):
        page = _AskPage(editor_inner_text_lies=True, click_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_response_read_via_dom_when_locators_blind(self):
        # The response renders but locator reads never see it (the
        # starved-renderer S9+ case): the DOM read still extracts it.
        page = _AskPage(click_sends=True, response_via_dom_only=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_editor_click_timeout_falls_back_to_dom_focus(self):
        page = _AskPage(editor_click_raises=True, click_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")

    def test_reload_round_rescues_inert_composer(self):
        # Round 1: no send path works (the post-login inert composer).
        # The ask reloads the app; round 2's composer sends.
        page = _AskPage(click_sends=False, enter_sends=False, dom_sends=False,
                        heals_on_reload=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")


class GeminiAskDialogAndStaleAnswerTests(unittest.TestCase):
    """The Dec 2, 2026 Laptop VM guest defects: (1) Gemini's "Try a
    short break" interstitial gates a sent turn's answer — the ask
    loop must dismiss it and log the dismissal; (2) a blocked turn
    must return "" — never the previous turn's answer, which the
    longest-match response read + deadline return used to hand back
    (the primes list for a "banana" ask)."""

    def _session(self, page, log=None):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/ask-profile", headless=True, env={},
            log=log if log is not None else (lambda msg: None))
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        return session

    def _fast_clock(self):
        import itertools
        ticks = itertools.count(1000.0, 2.0)
        time_patcher = mock.patch("time.time", side_effect=lambda: next(ticks))
        sleep_patcher = mock.patch("time.sleep", side_effect=lambda s: None)
        time_patcher.start()
        sleep_patcher.start()
        self.addCleanup(time_patcher.stop)
        self.addCleanup(sleep_patcher.stop)

    def test_break_dialog_dismissed_during_wait(self):
        # The interstitial is served with the send and holds the
        # answer; the wait's poll dismisses it, the answer renders,
        # and the dismissal is logged.
        logs = []
        page = _AskPage(dialog_on_send=True, click_sends=True)
        session = self._session(page, log=logs.append)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")
        self.assertTrue(any("dismissed a blocking dialog" in line for line in logs),
                        f"no dismissal logged: {logs}")

    def test_blocked_turn_never_returns_previous_answer(self):
        # The conversation already holds a longer earlier answer;
        # the new turn posts but is never answered. ask must return
        # "" (after its retry round), not the earlier text.
        page = _AskPage(prior_response="2, 3, 5, 7, 11, 13, 17, 19, 23, 29",
                        response_via_dom_only=True, block_response=True,
                        click_sends=True)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "")

    def test_await_returns_fresh_answer_not_baseline(self):
        page = _AskPage(prior_response="the primes list", response_via_dom_only=True)
        page.state["responses"].append("fresh answer")
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session._await_response(10, baseline=(1, "the primes list")),
                         "fresh answer")

    def test_await_identical_repeat_answer_still_counts(self):
        # "banana" after "banana": the text matches the baseline,
        # but the response ELEMENT is new (count grew), so the wait
        # must accept it — the count gate, not text identity, is
        # what separates a repeat from a stale read.
        page = _AskPage(prior_response="banana", response_via_dom_only=True)
        page.state["responses"].append("banana")
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session._await_response(10, baseline=(1, "banana")), "banana")

    def test_await_blocked_turn_returns_empty_at_deadline(self):
        page = _AskPage(prior_response="the primes list", response_via_dom_only=True)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session._await_response(10, baseline=(1, "the primes list")), "")


class GeminiAskReloadRoundStaleAnswerTests(unittest.TestCase):
    """The Dec 5, 2026 Laptop VM guest failure, end to end: round 1's
    turn generated past its cap, the reload round's baseline snapshot
    was taken before the conversation re-rendered (so the previous
    turn's "4" registered as fresh), and the round-2 send's composer
    cleared while no turn ever posted — ask returned "4" for
    "What is 3+3?" with ok:true. The three-part fix pinned here:
    (1) the reload round waits for the conversation to settle before
    snapshotting its baseline, and does not send at all when it
    never settles; (2) a confirmed send must be followed by a turn
    actually starting, else the round is unanswered; (3) a turn that
    is still generating is never reloaded over."""

    def _session(self, page, log=None):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/ask-profile", headless=True, env={},
            log=log if log is not None else (lambda msg: None))
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        return session

    def _fast_clock(self):
        import itertools
        ticks = itertools.count(1000.0, 2.0)
        time_patcher = mock.patch("time.time", side_effect=lambda: next(ticks))
        sleep_patcher = mock.patch("time.sleep", side_effect=lambda s: None)
        time_patcher.start()
        sleep_patcher.start()
        self.addCleanup(time_patcher.stop)
        self.addCleanup(sleep_patcher.stop)

    def test_reload_round_never_returns_previous_turns_answer(self):
        # The exact Dec 5 shape: the conversation holds turn 1's "4";
        # every send clears the composer but posts no turn; the
        # reload's history paints in late. ask must return "" — on
        # the pre-fix code this returned "4".
        page = _AskPage(prior_response="4", response_via_dom_only=True,
                        clears_without_turn=True, reload_render_lag=6)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=120), "")
        # The baseline round 2 finally sent against was the SETTLED
        # conversation (turn 1's answer included), not the transient
        # empty read the lag opened with.
        self.assertEqual(session._last_baseline, (1, "4"))
        self.assertEqual(page.state.get("reloads", 0), 1)

    def test_reload_round_answers_once_conversation_settles(self):
        # Same lag, but the reloaded instance's send works: round 1
        # clears without posting (fails the turn check), round 2
        # waits out the paint-in, sends for real, and returns the
        # NEW turn's own answer.
        page = _AskPage(prior_response="4", answer_text="6",
                        response_via_dom_only=True,
                        clears_without_turn=True, heals_clears_on_reload=True,
                        reload_render_lag=4)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=120), "6")
        self.assertEqual(page.state.get("reloads", 0), 1)

    def test_stabilization_waits_out_render_lag(self):
        page = _AskPage(prior_response="4", response_via_dom_only=True,
                        reload_render_lag=6)
        session = self._session(page)
        self._fast_clock()
        page.reload()
        self.assertEqual(session._wait_for_conversation_stable(deadline_s=60), (1, "4"))

    def test_stabilization_fails_closed_when_never_settled(self):
        # A conversation whose rendered count changes on every read
        # never settles: the stabilization gives up (None) and the
        # reload round then refuses to send at all — no turn is
        # posted against an untrusted baseline.
        page = _AskPage(prior_response="4", response_via_dom_only=True,
                        render_flicker=True, clears_without_turn=True)
        session = self._session(page)
        self._fast_clock()
        self.assertIsNone(session._wait_for_conversation_stable(deadline_s=30))
        self.assertEqual(session.ask("What is 3+3?", timeout_s=120), "")
        self.assertEqual(page.state.get("reloads", 0), 1)
        self.assertEqual(page.state["user_turns"], ["earlier prompt"])

    def test_no_reload_while_turn_still_generating(self):
        # Round 1's turn posts but its answer never renders, and the
        # page is still generating when the round gives up: ask must
        # NOT reload (the reload would tear the live stream down) —
        # it ends with an honest "" and zero reloads.
        page = _AskPage(prior_response="4", response_via_dom_only=True,
                        block_response=True, generating=True)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=30), "")
        self.assertEqual(page.state.get("reloads", 0), 0)

    def test_live_turn_answer_collected_without_reload(self):
        # The slow-generation case the no-reload rule protects: the
        # round-1 turn is still streaming at its cap, then finishes.
        # ask waits on the live turn (never reloads) and returns its
        # own answer when it lands.
        page = _AskPage(prior_response="4", answer_text="6",
                        response_via_dom_only=True, slow_answer=True,
                        gen_checks=3)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=300), "6")
        self.assertEqual(page.state.get("reloads", 0), 0)

    def test_round_one_wait_runs_past_the_old_200s_cap(self):
        # The Dec 6 2026 shape that motivated the cap raise: the
        # turn posts, generation runs, but the answer renders only
        # after the response wait has polled ~120 times — on this
        # clock ~240 s into the wait, past where the old 200 s cap
        # (~100 polls) gave up and reloaded, inside the new 300 s
        # cap. ask must collect the answer from round 1 itself:
        # the new turn's own text, and no reload anywhere.
        page = _AskPage(prior_response="4", answer_text="6",
                        response_via_dom_only=True, answer_after_polls=120)
        session = self._session(page)
        self._fast_clock()
        # 600: timeout is the TOTAL deadline now (FIX-086) and round
        # 1 keeps a reserve inside it; the cap under test (300) is
        # what this pins, not the caller's budget.
        self.assertEqual(session.ask("What is 3+3?", timeout_s=600), "6")
        self.assertEqual(page.state.get("reloads", 0), 0)

    def test_idle_started_turn_is_never_blind_resent(self):
        # SUPERSEDED Dec 18, 2026 (FIX-096): the Dec 6 gate reloaded
        # and RESENT a turn that verifiably started but went idle.
        # That is the blind duplicate the panel banned -- the turn
        # may have committed server-side, and a resend can duplicate
        # it or bind a late-rendering first answer to the second
        # turn.  Ambiguous committed-but-unread now fails closed:
        # honest "", no reload, no second send.  Turns that never
        # started keep the reload recovery (tests above).
        page = _AskPage(prior_response="4", answer_text="6",
                        response_via_dom_only=True, answer_on_reload=True)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=300), "")
        self.assertEqual(page.state.get("reloads", 0), 0)

    def test_live_turn_that_never_finishes_returns_empty_not_stale(self):
        # Stale-answer negative control for the Dec 6 gate:
        # generation stays visibly active past every budget (the
        # gen clock effectively never runs out), the pending
        # answer never renders, and the ask must end with an
        # honest "" — never the previous turn's "4", never the
        # pending "6" — and never a reload over the live stream.
        page = _AskPage(prior_response="4", answer_text="6",
                        response_via_dom_only=True, slow_answer=True,
                        gen_checks=100000)
        session = self._session(page)
        self._fast_clock()
        self.assertEqual(session.ask("What is 3+3?", timeout_s=300), "")
        self.assertEqual(page.state.get("reloads", 0), 0)


class GeminiRollbackSignatureTests(unittest.TestCase):
    """_rollback_signature_hit (Dec 7, 2026): the pure signature
    test the fast-fail polls. Each signal alone is a healthy state;
    only all three together may judge a rollback, and these cases
    pin the boundaries — above all that a take (conversation path,
    no draft restore) and a still-generating send can never hit."""

    PROMPT = "What is 6 + 8? Reply with just the number."

    def _hit(self, path, generating, composer):
        import the_operator.switchboard.gemini_web as gw
        return gw._rollback_signature_hit(path, generating, composer, self.PROMPT)

    def test_full_signature_hits(self):
        self.assertTrue(self._hit("/app", False, self.PROMPT))

    def test_full_url_and_trailing_slash_forms_hit(self):
        # The session hands the judge a pathname; the capture
        # replay and any future caller may hand it a full URL —
        # both forms must judge the same fact.
        self.assertTrue(self._hit("https://gemini.google.com/app", False, self.PROMPT))
        self.assertTrue(self._hit("/app/", False, self.PROMPT))

    def test_conversation_path_never_hits(self):
        # A take's resting state: inside a conversation, idle,
        # composer empty. Even a composer that somehow held the
        # prompt text there must not read as a rollback — the
        # rollback is defined by the router's retreat to the bare
        # landing.
        self.assertFalse(self._hit("/app/db0ad313dd85a526", False, ""))
        self.assertFalse(self._hit("/app/db0ad313dd85a526", False, self.PROMPT))

    def test_generating_send_never_hits(self):
        # The slow-take guard: bare landing (the router has not
        # navigated yet) and even a restored-looking composer must
        # not fire while generation is active.
        self.assertFalse(self._hit("/app", True, self.PROMPT))

    def test_no_draft_no_hit(self):
        self.assertFalse(self._hit("/app", False, ""))
        self.assertFalse(self._hit("/app", False, None))

    def test_partial_draft_is_not_verbatim(self):
        # A prefix of the prompt is not the restored draft: the
        # app restores the whole unsent text, and judging on a
        # prefix could fire on a composer a user (or an earlier
        # partial fill) left behind.
        self.assertFalse(self._hit("/app", False, "What is 6 + 8?"))

    def test_whitespace_is_normalized(self):
        # The DOM renders the restored draft's line break as a
        # space; the words are the verbatim fact.
        self.assertTrue(self._hit(
            "/app", False, "What is 6 + 8?\nReply with just the number."))


class GeminiRollbackFastFailTests(unittest.TestCase):
    """The rollback fast-fail end to end (Dec 7, 2026), on the
    _AskPage rollback model: (a) a proven rollback is re-sent
    automatically and the ask answers; (b) an ordinary take makes
    exactly one send and never trips the detector; (c) an app that
    rolls back every send exhausts the per-ask re-send cap and the
    ask surfaces as dropped ("") instead of looping."""

    def _session(self, page, log=None):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/ask-profile", headless=True, env={},
            log=log if log is not None else (lambda msg: None))
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        return session

    def _fast_clock(self):
        import itertools
        ticks = itertools.count(1000.0, 2.0)
        time_patcher = mock.patch("time.time", side_effect=lambda: next(ticks))
        sleep_patcher = mock.patch("time.sleep", side_effect=lambda s: None)
        time_patcher.start()
        sleep_patcher.start()
        self.addCleanup(time_patcher.stop)
        self.addCleanup(sleep_patcher.stop)

    def test_rollback_detected_and_resent(self):
        logs = []
        page = _AskPage(rollbacks_left=1, click_sends=True)
        session = self._session(page, log=logs.append)
        self._fast_clock()
        self.assertEqual(
            session.ask("What is 6 + 8? Reply with just the number.", timeout_s=30),
            "banana")
        # Exactly two sends: the rolled-back original and the one
        # automatic re-send — which is the send that answered.
        self.assertEqual(page.state["sends"], 2)
        self.assertEqual(session._rollback_resends_used, 1)
        self.assertTrue(
            any("rolled back by the app" in line and "re-sending" in line
                for line in logs),
            f"no rollback re-send logged: {logs}")

    def test_take_never_triggers_a_resend(self):
        logs = []
        page = _AskPage(click_sends=True)
        session = self._session(page, log=logs.append)
        self._fast_clock()
        self.assertEqual(
            session.ask("What is 6 + 8? Reply with just the number.", timeout_s=30),
            "banana")
        self.assertEqual(page.state["sends"], 1)
        self.assertEqual(session._rollback_resends_used, 0)
        self.assertFalse(any("rolled back" in line for line in logs),
                         f"a take was misjudged as a rollback: {logs}")

    def test_repeated_rollbacks_stop_at_the_cap(self):
        logs = []
        page = _AskPage(rollbacks_left=99, click_sends=True)
        session = self._session(page, log=logs.append)
        self._fast_clock()
        # timeout is the TOTAL deadline now (FIX-086, no +90 slack),
        # so the fixture budgets realistically for two re-sends plus
        # a reload round on the fast clock.
        self.assertEqual(
            session.ask("What is 6 + 8? Reply with just the number.", timeout_s=600),
            "")
        # Per-ask cap spent exactly: round 1 made its original send
        # plus the 2 allowed re-sends; the reload round's send was
        # rolled back too and got NO further re-send (the allowance
        # is per ask, not per round), so the ask ends dropped after
        # 4 sends total — never a loop.
        self.assertEqual(session._rollback_resends_used, 2)
        self.assertEqual(page.state["sends"], 4)
        self.assertTrue(
            any("re-send cap" in line and "spent" in line for line in logs),
            f"cap exhaustion not logged: {logs}")


class GeminiModelSelectionResolveTests(unittest.TestCase):
    """resolve_model_selection (Dec 6, 2026): the seven picker
    selections resolve from any reasonable spelling; API-route model
    names resolve to None (not this route's business); a value that
    names a picker family without naming a real selection raises, so
    a typo can never silently become the profile's leftover model."""

    def test_all_seven_selections_resolve(self):
        import the_operator.switchboard.gemini_web as gw
        for key in ("auto", "hydrogen-low", "hydrogen-medium", "hydrogen-high",
                    "neon-low", "neon-medium", "neon-high"):
            self.assertEqual(gw.resolve_model_selection(key), key)

    def test_spellings_normalize(self):
        import the_operator.switchboard.gemini_web as gw
        self.assertEqual(gw.resolve_model_selection("Neon Medium"), "neon-medium")
        self.assertEqual(gw.resolve_model_selection("NEON_HIGH"), "neon-high")
        self.assertEqual(gw.resolve_model_selection("  hydrogen_low "), "hydrogen-low")
        self.assertEqual(gw.resolve_model_selection("Auto"), "auto")

    def test_api_model_names_are_not_selections(self):
        import the_operator.switchboard.gemini_web as gw
        self.assertIsNone(gw.resolve_model_selection("gemini-2.5-flash"))
        self.assertIsNone(gw.resolve_model_selection("models/gemini-2.5-pro"))
        self.assertIsNone(gw.resolve_model_selection(""))
        self.assertIsNone(gw.resolve_model_selection(None))

    def test_selection_shaped_typos_raise(self):
        import the_operator.switchboard.gemini_web as gw
        for bad in ("neon-hih", "hydrogen", "neon", "auto-high", "neon-medium-large"):
            with self.assertRaises(ValueError, msg=bad):
                gw.resolve_model_selection(bad)


class GeminiModelSelectionSessionTests(unittest.TestCase):
    """The session's picker driving (Dec 6, 2026): a requested
    selection is applied and verified by read-back BEFORE the prompt
    is sent; a selection that cannot be verified fails the ask
    loudly and sends nothing; no selection means the picker is never
    touched at all."""

    def _session(self, page):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/ask-profile", headless=True, env={}, log=lambda msg: None)
        session._ctx = object()  # pretend the browser is already open
        session._page = page
        return session

    def test_no_model_never_touches_the_picker(self):
        page = _AskPage(click_sends=True)
        session = self._session(page)
        self.assertEqual(session.ask("Reply with exactly one word: banana", timeout_s=30), "banana")
        self.assertEqual(page.state["picker_clicks"], [])
        self.assertFalse(page.state["picker"]["menu_open"])

    def test_applies_a_level_only_change(self):
        page = _AskPage(click_sends=True)  # starts neon / low
        session = self._session(page)
        answer = session.ask("Reply with exactly one word: banana", timeout_s=30, model="neon-medium")
        self.assertEqual(answer, "banana")
        self.assertEqual(page.state["picker"]["model"], "neon")
        self.assertEqual(page.state["picker"]["level"], "medium")
        # Only the Medium radio was clicked — the model already matched.
        self.assertEqual(page.state["picker_clicks"], [("level", 1)])

    def test_switches_model_and_level(self):
        page = _AskPage(click_sends=True)  # starts neon / low
        session = self._session(page)
        answer = session.ask("Reply with exactly one word: banana", timeout_s=30, model="hydrogen-high")
        self.assertEqual(answer, "banana")
        self.assertEqual(page.state["picker"]["model"], "hydrogen")
        self.assertEqual(page.state["picker"]["level"], "high")
        self.assertEqual(page.state["picker_clicks"], [("model", 1), ("level", 2)])

    def test_auto_selection_needs_no_level(self):
        page = _AskPage(click_sends=True, picker={"model": "neon", "level": "medium"})
        session = self._session(page)
        answer = session.ask("Reply with exactly one word: banana", timeout_s=30, model="auto")
        self.assertEqual(answer, "banana")
        self.assertEqual(page.state["picker"]["model"], "auto")
        self.assertEqual(page.state["picker_clicks"], [("model", 0)])

    def test_already_selected_clicks_no_radio(self):
        page = _AskPage(click_sends=True, picker={"model": "neon", "level": "medium"})
        session = self._session(page)
        answer = session.ask("Reply with exactly one word: banana", timeout_s=30, model="neon-medium")
        self.assertEqual(answer, "banana")
        self.assertEqual(page.state["picker_clicks"], [])

    def test_unverifiable_selection_fails_loudly_and_sends_nothing(self):
        import the_operator.switchboard.gemini_web as gw
        page = _AskPage(click_sends=True, picker_level_stuck=True)
        session = self._session(page)
        with self.assertRaises(gw.ModelSelectionError):
            session.ask("Reply with exactly one word: banana", timeout_s=30, model="neon-high")
        # The failure happened before any send: no turn ever posted.
        self.assertEqual(page.state["user_turns"], [])
        self.assertEqual(page.state["composer"], "")

    def test_stuck_model_fails_loudly(self):
        import the_operator.switchboard.gemini_web as gw
        page = _AskPage(click_sends=True, picker_model_stuck=True)
        session = self._session(page)
        with self.assertRaises(gw.ModelSelectionError):
            session.ask("Reply with exactly one word: banana", timeout_s=30, model="hydrogen-low")
        self.assertEqual(page.state["user_turns"], [])

    def test_swallowed_button_click_escalates_to_dom_click(self):
        # The first locator click on the picker button is swallowed
        # (the live Dec 6 2026 menu-open failure): the open must
        # escalate to the DOM-click mechanism and the apply must
        # still land. The wait deadlines run on a fake clock so the
        # swallowed attempt's poll does not burn real seconds.
        import the_operator.switchboard.gemini_web as gw
        page = _AskPage(click_sends=True, picker_swallow_button_clicks=1)
        session = self._session(page)
        ticks = [1000.0]

        def fake_time():
            ticks[0] += 2.0
            return ticks[0]

        with mock.patch.object(gw.time, "time", fake_time):
            session._apply_model_selection("neon-medium")
        self.assertEqual(page.state["picker"]["level"], "medium")

    def test_missing_picker_fails_loudly(self):
        import the_operator.switchboard.gemini_web as gw
        page = _AskPage(click_sends=True, picker_absent=True)
        session = self._session(page)
        with self.assertRaises(gw.ModelSelectionError):
            session.ask("Reply with exactly one word: banana", timeout_s=30, model="neon-low")
        self.assertEqual(page.state["user_turns"], [])

    def test_session_rejects_a_non_selection_model(self):
        # The engine resolves caller text; a raw API model name
        # reaching the session is a programming error and must not
        # be quietly ignored at this layer.
        import the_operator.switchboard.gemini_web as gw
        page = _AskPage(click_sends=True)
        session = self._session(page)
        with self.assertRaises(gw.ModelSelectionError):
            session.ask("hi", timeout_s=30, model="gemini-2.5-flash")


class GeminiEngineModelSelectionTests(unittest.TestCase):
    """The browser engine's half of the contract (Dec 6, 2026): an
    ask-level selection is canonicalized and handed to the session;
    an API model name is ignored by this route as it always was; a
    selection-shaped typo fails before any session work; the browser
    config's own model setting is the default, held to the strict
    standard (a bad default is a configuration error)."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession()
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()

    def tearDown(self):
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _engine(self, browser_model="__unset__"):
        cfg = fake_config()["gemini"]
        if browser_model != "__unset__":
            cfg["browser"]["model"] = browser_model
        return self.gbe.GeminiBrowserEngine(cfg, lambda msg: None)

    def test_ask_selection_is_canonicalized_for_the_session(self):
        res = self._engine().ask("hi", model="Neon Medium")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.session.asked_models, ["neon-medium"])

    def test_ask_without_model_passes_none(self):
        res = self._engine().ask("hi")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.session.asked_models, [None])

    def test_api_model_name_is_ignored_by_the_web_route(self):
        res = self._engine().ask("hi", model="gemini-2.5-flash")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.session.asked_models, [None])

    def test_selection_typo_fails_before_any_session_work(self):
        res = self._engine().ask("hi", model="neon-hih")
        self.assertEqual(res["status"], "error")
        self.assertIn("neon-hih", res["error"])
        self.assertEqual(self.session.asked, [])

    def test_config_default_model_applies(self):
        res = self._engine(browser_model="hydrogen-low").ask("hi")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.session.asked_models, ["hydrogen-low"])

    def test_ask_model_overrides_the_config_default(self):
        res = self._engine(browser_model="hydrogen-low").ask("hi", model="neon-high")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(self.session.asked_models, ["neon-high"])

    def test_bad_config_default_is_a_configuration_error(self):
        res = self._engine(browser_model="banana").ask("hi")
        self.assertEqual(res["status"], "error")
        self.assertIn("config", res["error"])
        self.assertEqual(self.session.asked, [])


# The skipIf below belongs to THIS class: it exercises Unix X11
# socket handling (socket.AF_UNIX), which Windows Python does not
# provide. Placement matters — the decorator applies to whatever
# class follows it; on Dec 6, 2026 the model-selection test classes
# were inserted between this decorator and this class, which both
# skipped the (platform-independent) resolve tests on Windows and
# un-skipped these display tests there (3 AF_UNIX errors on the PC
# install). Keep the decorator directly above this class.
@unittest.skipIf(os.name == "nt", "X11 display handling is POSIX-only")
class GeminiEnsureDisplayTests(unittest.TestCase):
    """_ensure_display's stale-socket handling (Dec 2, 2026): a dead
    X server's leftover socket file must not suppress the Xvfb start
    (the tablet's X99 died hours before the panel's first launch and
    every headed launch failed against the missing display)."""

    def _session(self, display):
        import the_operator.switchboard.gemini_web as gw
        return gw.PlaywrightGeminiSession(
            profile_dir="/tmp/x-profile", headless=False,
            env={"DISPLAY": display}, log=lambda msg: None)

    def test_x_socket_live(self):
        import socket as socket_mod
        import the_operator.switchboard.gemini_web as gw
        path = "/tmp/test-x-live.sock"
        srv = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        try:
            srv.bind(path)
            srv.listen(1)
            self.assertTrue(gw.PlaywrightGeminiSession._x_socket_live(path))
        finally:
            srv.close()
            os.unlink(path)
        plain = "/tmp/test-x-plain.sock"
        with open(plain, "w") as fh:
            fh.write("")
        try:
            self.assertFalse(gw.PlaywrightGeminiSession._x_socket_live(plain))
        finally:
            os.unlink(plain)
        self.assertFalse(gw.PlaywrightGeminiSession._x_socket_live("/tmp/test-x-missing.sock"))

    def test_stale_socket_cleared_and_xvfb_started(self):
        import shutil
        import subprocess
        from unittest import mock
        os.makedirs("/tmp/.X11-unix", exist_ok=True)
        sock = "/tmp/.X11-unix/X77"
        with open(sock, "w") as fh:
            fh.write("")
        popen_calls = []
        try:
            with mock.patch.object(shutil, "which", return_value="/usr/bin/Xvfb"), \
                 mock.patch.object(subprocess, "Popen", side_effect=lambda *a, **k: popen_calls.append(a)), \
                 mock.patch("time.sleep", lambda s: None):
                self._session(":77")._ensure_display()
            self.assertFalse(os.path.exists(sock))
            self.assertEqual(len(popen_calls), 1)
            self.assertEqual(popen_calls[0][0][:2], ["Xvfb", ":77"])
        finally:
            if os.path.exists(sock):
                os.unlink(sock)

    def test_live_socket_left_alone(self):
        import socket as socket_mod
        import subprocess
        from unittest import mock
        os.makedirs("/tmp/.X11-unix", exist_ok=True)
        sock = "/tmp/.X11-unix/X78"
        srv = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        popen_calls = []
        try:
            srv.bind(sock)
            srv.listen(1)
            with mock.patch.object(subprocess, "Popen", side_effect=lambda *a, **k: popen_calls.append(a)):
                self._session(":78")._ensure_display()
            self.assertEqual(popen_calls, [])
            self.assertTrue(os.path.exists(sock))
        finally:
            srv.close()
            if os.path.exists(sock):
                os.unlink(sock)


class GeminiLoginPageNavigationTests(unittest.TestCase):
    """login_page()'s follow-the-Sign-in-control step (Dec 2, 2026):
    skipped entirely while the flow sits on the Google sign-in page
    (navigating back to the app would destroy the flow), retried on
    the app page so a first attempt made while the guest shell was
    transiently broken does not strand later logins."""

    class _Loc:
        def __init__(self, page, selector):
            self._page = page
            self._selector = selector

        @property
        def first(self):
            return self

        def is_visible(self, timeout=None):
            return self._page.visible(self._selector)

        def click(self, timeout=None):
            self._page.clicked.append(self._selector)

    class _Page:
        def __init__(self, url, visible_fn):
            self.url = url
            self._visible_fn = visible_fn
            self.clicked = []

        def locator(self, selector):
            return GeminiLoginPageNavigationTests._Loc(self, selector)

        def visible(self, selector):
            return self._visible_fn(selector)

        def wait_for_timeout(self, ms):
            pass

    def _session(self, page):
        import the_operator.switchboard.gemini_web as gw
        session = gw.PlaywrightGeminiSession(
            profile_dir="/tmp/probe-profile", headless=True, env={}, log=lambda msg: None)
        session._ctx = object()
        session._page = page
        session._goto_calls = 0

        def _goto():
            session._goto_calls += 1

        session._goto_app = _goto
        return session

    def test_accounts_page_is_left_alone(self):
        page = self._Page("https://accounts.google.com/v3/signin/identifier", lambda sel: False)
        session = self._session(page)
        adapter = session.login_page()
        self.assertIsNotNone(adapter)
        self.assertEqual(session._goto_calls, 0)
        self.assertEqual(page.clicked, [])

    def test_app_page_signed_out_clicks_sign_in(self):
        page = self._Page(
            "https://gemini.google.com/app",
            lambda sel: "ServiceLogin" in sel or sel.startswith("a:text-is"),
        )
        session = self._session(page)
        session.login_page()
        self.assertTrue(page.clicked)

    def test_broken_shell_reloads_then_clicks_sign_in(self):
        # The proot Chromium's first load can render the degraded
        # 'Couldn't connect' shell: no Sign in control, only Reload.
        # After Reload the full guest shell (with the control) lands.
        import itertools

        state = {"reloaded": False}

        def visible(sel):
            if sel == ":text-is('Reload')":
                return not state["reloaded"]
            if "ServiceLogin" in sel:
                return state["reloaded"]
            return False

        page = self._Page("https://gemini.google.com/app", visible)
        real_locator = page.locator

        def locator(sel):
            loc = real_locator(sel)
            if sel == ":text-is('Reload')":
                real_click = loc.click

                def click(timeout=None):
                    state["reloaded"] = True
                    return real_click(timeout=timeout)

                loc.click = click
            return loc

        page.locator = locator
        session = self._session(page)
        ticks = itertools.count(1000.0, 10.0)
        with mock.patch("time.time", side_effect=lambda: next(ticks)):
            session.login_page()
        self.assertEqual(page.clicked[0], ":text-is('Reload')")
        self.assertTrue(any("ServiceLogin" in sel for sel in page.clicked[1:]))


class GeminiWorkerHolderTests(unittest.TestCase):
    """The worker's session holder caches the login page (a flow's
    page ops must not re-run the navigation step mid-flow) — but only
    when the navigation demonstrably took. A cached first attempt
    made while the app page was broken stranded every later login
    for the daemon's life (S24, Dec 2 2026)."""

    class _StubPage:
        def __init__(self, url):
            self.url = url

    class _StubSession:
        def __init__(self, url, signed=False):
            self.calls = 0
            self._page = GeminiWorkerHolderTests._StubPage(url)
            self._signed = signed

        def login_page(self):
            self.calls += 1
            return object()

        def signed_in(self):
            return self._signed

    def _holder(self, url, signed=False):
        import the_operator.switchboard.gemini_web_worker as gww

        stub = self._StubSession(url, signed)
        return gww._SessionHolder(stub), stub

    def test_caches_once_navigation_reached_signin_page(self):
        holder, stub = self._holder("https://accounts.google.com/v3/signin/identifier")
        holder.login_page()
        holder.login_page()
        self.assertEqual(stub.calls, 1)

    def test_caches_when_session_already_signed_in(self):
        holder, stub = self._holder("https://gemini.google.com/app", signed=True)
        holder.login_page()
        holder.login_page()
        self.assertEqual(stub.calls, 1)

    def test_retries_when_navigation_did_not_take(self):
        holder, stub = self._holder("https://gemini.google.com/app", signed=False)
        holder.login_page()
        holder.login_page()
        self.assertEqual(stub.calls, 2)

    def test_ask_forwards_the_model_selection(self):
        # The worker protocol's half of the Dec 6 2026 model
        # selection: the engine's canonical key must reach the
        # worker's session untouched, and an ask without the field
        # (an older engine) arrives as model=None.
        import the_operator.switchboard.gemini_web_worker as gww

        class _AskStub:
            def __init__(self):
                self.kwargs = None

            def ask(self, prompt, timeout_s=300, model=None):
                self.kwargs = {"prompt": prompt, "timeout_s": timeout_s, "model": model}
                return "stub answer"

        stub = _AskStub()
        holder = gww._SessionHolder(stub)
        out = holder.dispatch({"op": "ask", "prompt": "hi", "timeout_s": 42, "model": "neon-low"})
        self.assertEqual(out, "stub answer")
        self.assertEqual(stub.kwargs, {"prompt": "hi", "timeout_s": 42, "model": "neon-low"})
        holder.dispatch({"op": "ask", "prompt": "hi"})
        self.assertIsNone(stub.kwargs["model"])


@unittest.skipIf(os.name == "nt", "the worker daemon serves a Unix socket (POSIX-only route)")
class GeminiWorkerDaemonRobustnessTests(unittest.TestCase):
    """The resident daemon must survive a client that vanishes
    mid-request: the error reply to a dead socket raised BrokenPipeError
    out of the accept loop and killed the daemon (and its browser
    session) on the S24, Dec 2 2026. (The test itself was de-flaked on
    Dec 4 2026 — it had raced the daemon's bind/listen gap and guessed
    the daemon's progress with a fixed sleep; see the comments inside
    the test.)"""

    def test_dead_client_does_not_kill_the_daemon(self):
        import socket as socket_mod
        import threading
        import time

        import the_operator.switchboard.gemini_web_worker as gww

        class _StubSession:
            def __init__(self):
                # Set the moment the doomed dispatch has run, so the
                # test can wait until the daemon has actually taken the
                # dead client's request — and is about to attempt the
                # error reply to a socket whose owner is gone — instead
                # of guessing that moment with a fixed sleep.
                self.dispatch_ran = threading.Event()

            def open(self):
                return None

            def signed_in(self):
                time.sleep(0.3)  # let the client finish vanishing
                self.dispatch_ran.set()
                raise RuntimeError("boom")

            def close(self):
                return None

        def connect_when_listening(path, deadline_s=10):
            # The socket FILE appears at bind(), a moment before the
            # daemon thread calls listen() (a chmod sits between them);
            # a connect() landing in that window is refused with
            # ECONNREFUSED even though the daemon is perfectly healthy.
            # That bind/listen gap was this test's flake on the Mint VM
            # (Dec 2 2026: intermittent ConnectionRefusedError, passing
            # on rerun): the old code waited only for the file to exist
            # and then connected exactly once, so the refusal failed
            # the test. Retry until the daemon is actually accepting,
            # bounded by a deadline: here a refused connect means "not
            # listening YET", never "daemon dead" — daemon death is
            # what the request/response exchanges below prove or
            # disprove, and if the daemon really never comes up this
            # helper re-raises the last error at the deadline and the
            # test still fails, as it should.
            deadline = time.time() + deadline_s
            while True:
                sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
                try:
                    sock.connect(path)
                    return sock
                except OSError:
                    sock.close()
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.025)

        stub = _StubSession()
        holder = gww._SessionHolder(stub)
        sock_path = os.path.join(self._tmp_dir(), "gw.sock")
        thread = threading.Thread(target=gww._serve_socket, args=(holder, sock_path), daemon=True)
        thread.start()

        # Client 1: ask a question whose dispatch raises, then vanish
        # without reading the reply.
        gone = connect_when_listening(sock_path)
        gone.sendall(b'{"id": 1, "op": "signed_in"}\n')
        gone.close()
        # Wait until the daemon has run the doomed dispatch. Its very
        # next step is the error reply to client 1's dead socket — the
        # exact send that used to kill the daemon — and the accept loop
        # serves connections strictly one at a time, so it cannot
        # answer client 2 before it has survived that send. The old
        # fixed sleep(0.8) here guessed at this timing; on a loaded
        # machine the guess and the daemon's progress could drift
        # apart, which is the second half of the original flake.
        self.assertTrue(stub.dispatch_ran.wait(timeout=10))

        # Client 2: the daemon must still be serving.
        alive = connect_when_listening(sock_path)
        alive.settimeout(10)
        alive.sendall(b'{"id": 2, "op": "open"}\n')
        buf = b""
        while b"\n" not in buf:
            chunk = alive.recv(4096)
            self.assertTrue(chunk)
            buf += chunk
        alive.close()
        reply = json.loads(buf.split(b"\n")[0])
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"])

        # Clean stop so the thread and socket file go away.
        stop = connect_when_listening(sock_path)
        stop.settimeout(10)
        stop.sendall(b'{"id": 3, "op": "shutdown"}\n')
        stop.recv(4096)
        stop.close()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())

    def test_malformed_line_dropped_silently_by_real_daemon(self):
        # FIX-032 paired probe (Dec 15, 2026): the fake daemon's
        # fidelity contract — a malformed request line is dropped
        # SILENTLY (no reply frame) and the daemon keeps serving —
        # is asserted here against the REAL _serve_socket, not just
        # against the fake, so the claim is tested against
        # production behavior rather than against a reading of it.
        # The fake-side mirror of this exact exchange lives in
        # GeminiDaemonTests.test_daemon_survives_malformed_request_line.
        import socket as socket_mod
        import threading
        import time

        import the_operator.switchboard.gemini_web_worker as gww

        class _StubSession:
            def open(self):
                return None

        def connect_when_listening(path, deadline_s=10):
            # Same bind/listen-gap retry as the dead-client test
            # above: retry until the daemon is actually accepting,
            # bounded by a deadline.
            deadline = time.time() + deadline_s
            while True:
                sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
                try:
                    sock.connect(path)
                    return sock
                except OSError:
                    sock.close()
                    if time.time() >= deadline:
                        raise
                    time.sleep(0.025)

        holder = gww._SessionHolder(_StubSession())
        sock_path = os.path.join(self._tmp_dir(), "gw.sock")
        thread = threading.Thread(target=gww._serve_socket, args=(holder, sock_path), daemon=True)
        thread.start()

        # The same garbage bytes the fake is fed in GeminiDaemonTests:
        # a silent drop means the daemon closes the connection having
        # sent zero reply bytes — recv returns b"" (EOF), not a frame.
        bad = connect_when_listening(sock_path)
        bad.settimeout(10)
        bad.sendall(b"this is not json {\n")
        self.assertEqual(bad.recv(4096), b"")
        bad.close()

        # Still serving: a valid request on a fresh connection gets
        # its normal ok reply.
        alive = connect_when_listening(sock_path)
        alive.settimeout(10)
        alive.sendall(b'{"id": 2, "op": "open"}\n')
        buf = b""
        while b"\n" not in buf:
            chunk = alive.recv(4096)
            self.assertTrue(chunk)
            buf += chunk
        alive.close()
        reply = json.loads(buf.split(b"\n")[0])
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"])

        # Clean stop so the thread and socket file go away.
        stop = connect_when_listening(sock_path)
        stop.settimeout(10)
        stop.sendall(b'{"id": 3, "op": "shutdown"}\n')
        stop.recv(4096)
        stop.close()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive())

    def _tmp_dir(self):
        import tempfile

        return tempfile.mkdtemp(prefix="panel-daemon-test-")


class GeminiSessionPersistenceTests(unittest.TestCase):
    """Dec 11, 2026 (S24 pilot): the session-persistence battery's
    instrumentation — cookie fingerprints that never carry values, the
    extra-launch-args channel the password-store pin rides, the
    profile-release proof in close(), and the worker's lifecycle log
    with its previous-exit assessment."""

    def _tmp_dir(self):
        import tempfile

        return tempfile.mkdtemp(prefix="panel-persist-test-")

    def _session(self, profile, **kwargs):
        import the_operator.switchboard.gemini_web as gw

        kwargs.setdefault("headless", True)
        kwargs.setdefault("env", {})
        kwargs.setdefault("log", lambda msg: None)
        return gw.PlaywrightGeminiSession(profile_dir=profile, **kwargs)

    def test_fingerprints_hash_values_and_never_return_them(self):
        import hashlib
        import json as json_mod

        session = self._session(self._tmp_dir())

        class _Ctx:
            def cookies(self):
                return [
                    {"name": "OSID", "value": "secret-osid-value",
                     "domain": "gemini.google.com", "expires": 1800000000,
                     "secure": True, "httpOnly": True},
                    {"name": "__Secure-OSID", "value": "secret-secure-value",
                     "domain": "gemini.google.com", "expires": 1800000000,
                     "secure": True, "httpOnly": True},
                    {"name": "_ga", "value": "analytics-not-session-material",
                     "domain": ".google.com", "expires": 1800000000,
                     "secure": False, "httpOnly": False},
                ]

        session._ctx = _Ctx()
        out = session.cookie_fingerprints()
        self.assertEqual(set(out), {"OSID", "__Secure-OSID"})
        self.assertEqual(
            out["OSID"]["sha256"],
            hashlib.sha256(b"secret-osid-value").hexdigest())
        self.assertEqual(out["OSID"]["domain"], "gemini.google.com")
        # The whole point: no raw value anywhere in the result.
        blob = json_mod.dumps(out)
        self.assertNotIn("secret-osid-value", blob)
        self.assertNotIn("secret-secure-value", blob)
        self.assertNotIn("analytics-not-session-material", blob)

    def test_fingerprints_empty_when_browser_not_open(self):
        session = self._session(self._tmp_dir())
        self.assertEqual(session.cookie_fingerprints(), {})

    def test_extra_args_kept_for_launch(self):
        session = self._session(self._tmp_dir(),
                                extra_args=["--password-store=basic"])
        self.assertEqual(session.extra_args, ["--password-store=basic"])
        plain = self._session(self._tmp_dir())
        self.assertEqual(plain.extra_args, [])

    def test_close_without_browser_returns_release_status(self):
        session = self._session(self._tmp_dir())
        status = session.close()
        self.assertIsInstance(status, dict)
        # No browser ever held this throwaway profile: released where
        # /proc can prove it, unknown (None) where it cannot — never
        # False, and never an exception.
        self.assertIn(status["released"], (True, None))
        self.assertEqual(status["remaining_pids"], [])

    def test_worker_dispatch_fingerprints_op(self):
        import the_operator.switchboard.gemini_web_worker as gww

        class _Stub:
            def cookie_fingerprints(self):
                return {"OSID": {"sha256": "ab" * 32}}

        holder = gww._SessionHolder(_Stub())
        out = holder.dispatch({"op": "fingerprints"})
        self.assertEqual(out, {"OSID": {"sha256": "ab" * 32}})

    def test_lifecycle_log_and_previous_exit_assessment(self):
        import the_operator.switchboard.gemini_web_worker as gww

        tmp = self._tmp_dir()
        profile = os.path.join(tmp, "gemini-profile")
        os.makedirs(profile)
        log = gww._LifecycleLog(os.path.join(tmp, "worker-lifecycle.jsonl"))

        # No records yet: no prior exit to assess.
        self.assertEqual(
            gww._assess_previous_exit(log, profile)["prev_exit"],
            "no_prior_record")
        # A bare worker_start (the previous worker never recorded a
        # close) reads as presumed killed — the unplanned case.
        log.append({"kind": "worker_start"})
        assessment = gww._assess_previous_exit(log, profile)
        self.assertEqual(assessment["prev_exit"], "unrecorded_presumed_killed")
        self.assertFalse(assessment["singleton_lock_stale"])

        class _Stub:
            def cookie_fingerprints(self):
                return {"OSID": {"sha256": "cd" * 32}}

            def close(self):
                return {"released": True, "waited_s": 0.1, "remaining_pids": []}

        holder = gww._SessionHolder(_Stub())
        status = gww._close_with_record(holder, log, "shutdown_op", planned=True)
        self.assertTrue(status["released"])
        # After a recorded close, the next start sees a clean record.
        self.assertEqual(
            gww._assess_previous_exit(log, profile)["prev_exit"],
            "recorded_close")
        last = log.last_record()
        self.assertEqual(last["kind"], "browser_close")
        self.assertEqual(last["cause"], "shutdown_op")
        self.assertTrue(last["planned"])
        self.assertEqual(last["fingerprints"]["OSID"]["sha256"], "cd" * 32)
        # The log file is owner-only (it carries fingerprint hashes).
        self.assertEqual(
            os.stat(log.path).st_mode & 0o777, 0o600)


class GeminiDaemonCallRetryTests(unittest.TestCase):
    """_DaemonSession._call's retry (Dec 2, 2026): read-only ops
    re-send once after _ensure_daemon (the daemon may have died
    between panel processes), but ask must NOT — a timed-out ask is
    still running in the daemon, and the re-send queued a duplicate
    behind it while the caller burned a second full window and then
    reported the healthy daemon unreachable."""

    def _session(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        session = gbe._DaemonSession([], "/tmp/no-such-daemon.sock", lambda msg: None)
        calls = {"roundtrip": 0, "ensure": 0}

        def failing_roundtrip(payload, timeout):
            calls["roundtrip"] += 1
            raise TimeoutError("timed out")

        session._roundtrip = failing_roundtrip
        session._ensure_daemon = lambda: calls.__setitem__("ensure", calls["ensure"] + 1)
        return session, calls

    def test_ask_is_not_retried_on_timeout(self):
        session, calls = self._session()
        with self.assertRaises(RuntimeError):
            session.ask("hello", timeout_s=30)
        self.assertEqual(calls["roundtrip"], 1)

    def test_readonly_op_is_retried_once(self):
        session, calls = self._session()
        with self.assertRaises(RuntimeError):
            session.signed_in()
        self.assertEqual(calls["roundtrip"], 2)
        self.assertEqual(calls["ensure"], 1)


@unittest.skipIf(os.name == "nt", "the worker daemon serves a Unix socket (POSIX-only route)")
class GeminiDaemonTests(unittest.TestCase):
    """The resident worker daemon (Dec 2, 2026): with worker_daemon on,
    the engine attaches to a long-lived worker over a Unix socket
    instead of a per-process browser, so the session survives panel
    processes. Two engine instances must be served by the SAME daemon
    (the fake's ask counter proves it), and an engine's close() must
    not end the daemon."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        self.gbe = gbe
        self._orig_factory = gbe.create_session

        def forbidden(cfg, log):
            raise AssertionError("standard factory must not run in daemon mode")

        gbe.create_session = forbidden
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()
        self._tmp = tempfile.mkdtemp(prefix="panel-daemon-")
        self._sock = os.path.join(self._tmp, "worker.sock")

    def tearDown(self):
        self._shutdown_daemon()
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _shutdown_daemon(self):
        import socket as socket_mod
        if not os.path.exists(self._sock):
            return
        try:
            with socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM) as sock:
                sock.settimeout(5)
                sock.connect(self._sock)
                sock.sendall(b'{"id": 1, "op": "shutdown"}\n')
                sock.recv(4096)
        except OSError:
            pass

    def _engine(self, worker_mode="signedin"):
        cfg = fake_config()["gemini"]
        cfg["browser"] = {
            "profile_dir": "/tmp/fake-gemini-profile",
            "headless": True, "env": {}, "login_timeout_s": 5,
            "worker_daemon": True,
            "worker_socket": self._sock,
            "worker_command": [sys.executable,
                               os.path.join(HERE, "fake_gemini_daemon.py"), worker_mode],
            "route_state_file": os.path.join(self._tmp, "route.json"),
        }
        return self.gbe.GeminiBrowserEngine(cfg, lambda msg: None)

    def test_daemon_shared_across_engine_instances(self):
        first = self._engine()
        st = first.status()
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "failsafe:browser")
        res = first.ask("one?")
        self.assertIn("#1", res["answer"])
        first.close()  # must NOT stop the daemon

        second = self._engine()
        self.assertEqual(second.status()["state"], "ready")
        res = second.ask("two?")
        self.assertIn("#2", res["answer"])  # same daemon process served both
        second.close()

    def test_login_totp_through_daemon(self):
        conf = write_conf(
            "GeminiLogin='fake@fakemail.com'\n"
            "GeminiPass='notrealfakepass'\n"
            "GeminiUseLoginWithGoogle=true\n"
            "GeminiUse2FAGoogle=2\n"
            f"GeminiTotpCommand='\"{sys.executable}\" -c print(123456)'\n"
        )
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf}):
            engine = self._engine(worker_mode="totp")
            res = engine.login()
            engine.close()
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "failsafe:browser")

    def _connect_when_listening(self, deadline_s=10):
        # Same bind/listen-gap retry as
        # GeminiWorkerDaemonRobustnessTests: the socket FILE appears
        # at bind(), a moment before listen(); a connect() landing in
        # that window is refused even though the daemon is healthy.
        # Retry until the deadline; a daemon that never comes up
        # re-raises the last refusal and the test fails, as it should.
        import socket as socket_mod
        import time
        deadline = time.time() + deadline_s
        while True:
            sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
            try:
                sock.connect(self._sock)
                return sock
            except OSError:
                sock.close()
                if time.time() >= deadline:
                    raise
                time.sleep(0.025)

    def _send_raw_and_read_to_eof(self, payload):
        # Send raw bytes on a fresh connection and read until the
        # daemon closes it; returns every byte received. For a
        # malformed request line the production contract is a SILENT
        # drop, so the expected return is b"" followed by EOF.
        sock = self._connect_when_listening()
        try:
            sock.settimeout(10)
            sock.sendall(payload)
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    return data
                data += chunk
        finally:
            sock.close()

    def test_daemon_survives_malformed_request_line(self):
        # FIX-032 (Dec 15, 2026): a malformed request line must be
        # dropped silently — no reply, connection closed — and the
        # SAME daemon process must keep serving with its session
        # state intact, exactly as the real daemon's _serve_socket
        # guard behaves (the paired probe against the real daemon is
        # GeminiWorkerDaemonRobustnessTests
        # .test_malformed_line_dropped_silently_by_real_daemon).
        # Before the fix, the fake's unguarded json.loads propagated
        # into the serving loop's finally, which closed the listener
        # and unlinked the socket file: the whole fake died on one
        # bad line, session and ask counter destroyed.
        engine = self._engine()
        res = engine.ask("one?")
        self.assertIn("#1", res["answer"])

        # Garbage on a fresh connection: silent drop, zero reply bytes.
        self.assertEqual(
            self._send_raw_and_read_to_eof(b"this is not json {\n"), b"")

        # Same process, same session: the ask counter continues at
        # #2 (a restarted daemon would answer #1 again), and the
        # socket file the finally would have unlinked is still
        # there. The engine discards the daemon's Popen handle by
        # design (the daemon is a detached resident process), so the
        # continuing counter + surviving socket file ARE the
        # still-running proof.
        res = engine.ask("two?")
        self.assertIn("#2", res["answer"])
        self.assertTrue(os.path.exists(self._sock))
        engine.close()

    def test_daemon_survives_invalid_utf8_request_line(self):
        # The decode sits inside the same production guard as the
        # parse, so non-UTF-8 bytes get the identical silent drop —
        # a distinct raise site (UnicodeDecodeError, not
        # JSONDecodeError) through the same guard.
        engine = self._engine()
        res = engine.ask("one?")
        self.assertIn("#1", res["answer"])
        self.assertEqual(self._send_raw_and_read_to_eof(b"\xff\xfe\n"), b"")
        res = engine.ask("two?")
        self.assertIn("#2", res["answer"])
        self.assertTrue(os.path.exists(self._sock))
        engine.close()

    def test_daemon_survives_client_reset_mid_request(self):
        # Sibling S-1 of FIX-032: a client that sends a partial line
        # and then resets the connection makes the fake's recv raise
        # ConnectionResetError. In production _read_line sits inside
        # the same guard as the parse, so a reset is a silent drop
        # too; before the fix it killed the fake exactly like a
        # parse error did. The daemon serves connections strictly
        # one at a time, so the next ask being answered at all —
        # with the counter continuing — proves it survived the
        # reset connection; no sleep is needed to "give it time".
        import socket as socket_mod
        import struct
        engine = self._engine()
        res = engine.ask("one?")
        self.assertIn("#1", res["answer"])

        rst = self._connect_when_listening()
        rst.sendall(b'{"id": 9, "op": "ask", "prompt": "never fin')
        # SO_LINGER with a zero timeout: close() sends RST instead
        # of FIN, discarding the partial line in flight.
        rst.setsockopt(socket_mod.SOL_SOCKET, socket_mod.SO_LINGER,
                       struct.pack("ii", 1, 0))
        rst.close()

        res = engine.ask("two?")
        self.assertIn("#2", res["answer"])
        self.assertTrue(os.path.exists(self._sock))
        engine.close()


class GeminiRoutingTests(unittest.TestCase):
    """GeminiUseAPI: true = API first, browser ONLY on auth failure;
    false = browser directly."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession()
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session

    def tearDown(self):
        self.gbe.create_session = self._orig_factory

    def _panel(self, conf_text):
        path = write_conf(conf_text)
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=fake_config())
        self.addCleanup(panel.close)
        return panel

    def test_api_route_by_default(self):
        panel = self._panel("# nothing set\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "api")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertEqual(self.session.asked, [])  # browser never touched

    def test_fallback_on_missing_key(self):
        panel = self._panel("# nothing set\n")
        res = panel.ask_gemini("NOKEY please")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertIn("no gemini api key", res["api_error"])

    def test_fallback_on_rejected_key(self):
        panel = self._panel("# nothing set\n")
        res = panel.ask_gemini("BADKEY please")
        self.assertEqual(res["route"], "browser")
        self.assertIn("api_error", res)

    def test_no_fallback_on_quota(self):
        panel = self._panel("# nothing set\n")
        res = panel.ask_gemini("RATEME please")
        self.assertEqual(res["status"], "unavailable")
        self.assertEqual(res["route"], "api")
        self.assertNotIn("api_error", res)
        self.assertEqual(self.session.asked, [])

    def test_browser_direct_when_use_api_false(self):
        panel = self._panel("GeminiUseAPI=false\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])

    def test_status_browser_route_when_use_api_false(self):
        panel = self._panel("GeminiUseAPI=false\n")
        st = panel.panel_status()
        self.assertEqual(st["gemini"]["state"], "ready")
        self.assertEqual(st["gemini"]["route"], "browser")

    def test_status_falls_back_when_api_cannot_authenticate(self):
        fd, path = tempfile.mkstemp(suffix=".py")
        with os.fdopen(fd, "w") as fh:
            fh.write(
                "import sys\n"
                "DEFAULT_MODEL = 'fake'\n"
                # FIX-069 structured surface: the adapter consumes
                # return values, never captured prints.
                "def api_models(timeout_s=60, api_key=None):\n"
                "    return {'ok': False, 'error': 'no gemini api key configured'}\n"
                "def api_ask(model, prompt, timeout_s=60, api_key=None):\n"
                "    return {'ok': False, 'error': 'no gemini api key configured'}\n"
            )
        cfg = fake_config()
        cfg["gemini"]["script"] = path
        conf = write_conf("# nothing set\n")
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf}):
            panel = Panel(config=cfg)
            try:
                st = panel.panel_status()
            finally:
                panel.close()
        self.assertEqual(st["gemini"]["route"], "browser")
        self.assertEqual(st["gemini"]["state"], "ready")
        self.assertIn("failed to authenticate", st["gemini"]["detail"])


class GeminiRouteModeTests(unittest.TestCase):
    """GeminiRoute (Dec 2, 2026): 'browser-first' = browser serves first,
    API is the fallback on any browser-route failure; 'both' = both
    routes are asked and both answers come back labeled. GeminiUseAPI
    keeps its exact meaning: false = browser directly, GeminiRoute not
    consulted; an absent GeminiRoute = api-first (today's behavior)."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        self.gbe = gbe
        self._orig_factory = gbe.create_session
        self.session = None
        gbe.create_session = lambda cfg, log: self.session

    def tearDown(self):
        self.gbe.create_session = self._orig_factory

    def _panel(self, conf_text, session=None):
        from fake_gemini_web import FakeGeminiSession
        self.session = session if session is not None else FakeGeminiSession()
        path = write_conf(conf_text)
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=fake_config())
        self.addCleanup(panel.close)
        return panel

    # -- browser-first ------------------------------------------------------

    def test_browser_first_success_api_never_called(self):
        panel = self._panel("GeminiRoute='browser-first'\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertNotIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertEqual(self.session.asked, ["Reply with exactly one word: banana"])
        self.assertNotIn("browser_error", res)

    def test_browser_first_falls_back_when_browser_needs_signin(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiRoute='browser-first'\n",
                            session=FakeGeminiSession(signed_in=False))
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "api")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertIn("browser_error", res)
        self.assertIn("no signed-in Gemini web session", res["browser_error"])

    def test_browser_first_falls_back_when_browser_gives_no_answer(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiRoute='browser-first'\n",
                            session=FakeGeminiSession(answer=""))
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "api")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertIn("browser_error", res)

    # -- both ---------------------------------------------------------------

    def test_both_returns_two_labeled_answers(self):
        panel = self._panel("GeminiRoute='both'\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "both")
        self.assertIn("[Gemini — API route]", res["answer"])
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertIn("[Gemini — browser route]", res["answer"])
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertIsNone(res["error"])
        by_route = res["answers_by_route"]
        self.assertEqual(by_route["api"]["status"], "ok")
        self.assertIn("FAKE GEMINI ANSWER", by_route["api"]["answer"])
        self.assertEqual(by_route["browser"]["status"], "ok")
        self.assertIn("FAKE BROWSER ANSWER", by_route["browser"]["answer"])
        self.assertEqual(self.session.asked, ["Reply with exactly one word: banana"])

    def test_both_browser_failure_returns_api_answer_with_note(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiRoute='both'\n",
                            session=FakeGeminiSession(signed_in=False))
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "both")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertIn("the browser route failed", res["answer"])
        self.assertNotIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertEqual(res["answers_by_route"]["browser"]["status"], "needs_signin")
        self.assertEqual(res["answers_by_route"]["api"]["status"], "ok")

    def test_both_api_failure_returns_browser_answer_with_note(self):
        panel = self._panel("GeminiRoute='both'\n")
        res = panel.ask_gemini("NOKEY please")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "both")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertIn("the API route failed", res["answer"])
        self.assertNotIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertEqual(res["answers_by_route"]["api"]["status"], "unavailable")
        self.assertEqual(res["answers_by_route"]["browser"]["status"], "ok")

    def test_both_failure_note_is_one_line_full_error_kept_per_route(self):
        # A browser engine error can be a multi-line launch log (seen live
        # on the S10). The note in the answer must stay one plain line;
        # the full error remains available in answers_by_route.
        from fake_gemini_web import FakeGeminiSession

        class ExplodingSession(FakeGeminiSession):
            def ask(self, prompt, timeout_s=300, model=None):
                raise RuntimeError("kaboom first line\nSECOND LINE SHOULD NOT LEAK\nthird line")

        panel = self._panel("GeminiRoute='both'\n", session=ExplodingSession())
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertIn("the browser route failed (browser session failed: kaboom first line)", res["answer"])
        self.assertNotIn("SECOND LINE SHOULD NOT LEAK", res["answer"])
        self.assertIn("SECOND LINE SHOULD NOT LEAK", res["answers_by_route"]["browser"]["error"])

    def test_both_both_routes_fail_is_an_honest_error(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiRoute='both'\n",
                            session=FakeGeminiSession(signed_in=False))
        res = panel.ask_gemini("NOKEY please")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["route"], "both")
        self.assertIsNone(res["answer"])
        self.assertIn("both Gemini routes failed", res["error"])

    # -- precedence / defaults ----------------------------------------------

    def test_use_api_false_overrides_route_both(self):
        # GeminiUseAPI=false keeps its exact meaning — browser directly,
        # the API is never attempted — whatever GeminiRoute says.
        panel = self._panel("GeminiUseAPI=false\nGeminiRoute='both'\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", res["answer"])
        self.assertNotIn("answers_by_route", res)

    def test_explicit_api_first_matches_default(self):
        panel = self._panel("GeminiRoute='api-first'\n")
        res = panel.ask_gemini("Reply with exactly one word: banana")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "api")
        self.assertIn("FAKE GEMINI ANSWER", res["answer"])
        self.assertEqual(self.session.asked, [])  # browser never touched


class PanelConsultTests(unittest.TestCase):
    """Panel seats + panel_consult (Samuel, Dec 13, 2026): the panel
    is FIVE seats by default — Gemini Hydrogen and Gemini Neon (the
    browser route's two picker families, MEDIUM thinking by default),
    Gemini API (the API route as a seat of its own, not a fallback),
    ChatGPT, Perplexity — and a consult with no seat selection runs
    all five, on every install. A per-run override (e.g. Neon HIGH
    for one consult's judge work) applies to that run only and never
    rewrites the default."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession()
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session
        # Hermetic credentials, as in PanelOfflineTests: this machine's
        # real credentials.conf must never leak routing into these tests.
        self._env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        self._env.start()

    def tearDown(self):
        self.gbe.create_session = self._orig_factory
        self._env.stop()

    def _panel(self, config=None):
        panel = Panel(config=config if config is not None else fake_config())
        self.addCleanup(panel.close)
        return panel

    # -- the defaults themselves -------------------------------------------

    def test_default_panel_is_the_five_seats_in_order(self):
        from the_operator.panel import DEFAULT_SEATS
        self.assertEqual(
            list(DEFAULT_SEATS),
            ["gemini-hydrogen", "gemini-neon", "gemini-api", "chatgpt", "perplexity"],
        )
        panel = self._panel()
        self.assertEqual(panel.default_seats(), list(DEFAULT_SEATS))

    def test_browser_seats_default_to_medium_thinking(self):
        from the_operator.panel import SEATS
        self.assertEqual(SEATS["gemini-hydrogen"]["model"], "hydrogen-medium")
        self.assertEqual(SEATS["gemini-neon"]["model"], "neon-medium")
        # The API seat is a first-class seat in the same registry,
        # pinned to the API route — present in the list by design,
        # not constructed ad hoc by a consult that wants it.
        self.assertEqual(SEATS["gemini-api"]["engine"], "gemini")
        self.assertEqual(SEATS["gemini-api"]["route"], "api")

    # -- a default consult ---------------------------------------------------

    def test_default_consult_asks_all_five_seats(self):
        panel = self._panel()
        res = panel.panel_consult("Reply with exactly one word: banana")
        self.assertEqual(
            res["seats"],
            ["gemini-hydrogen", "gemini-neon", "gemini-api", "chatgpt", "perplexity"],
        )
        answers = res["answers"]
        self.assertEqual(set(answers), set(res["seats"]))
        # Both browser seats spoke through the (fake) web session, at
        # the default Medium picker selections, in panel order.
        self.assertEqual(self.session.asked_models, ["hydrogen-medium", "neon-medium"])
        for seat in ("gemini-hydrogen", "gemini-neon"):
            self.assertEqual(answers[seat]["status"], "ok")
            self.assertIn("FAKE BROWSER ANSWER", answers[seat]["answer"])
            self.assertEqual(answers[seat]["route"], "browser")
            self.assertEqual(answers[seat]["seat"], seat)
        # The API seat spoke through the API connector, as itself.
        self.assertEqual(answers["gemini-api"]["status"], "ok")
        self.assertIn("FAKE GEMINI ANSWER", answers["gemini-api"]["answer"])
        self.assertEqual(answers["gemini-api"]["route"], "api")
        self.assertEqual(answers["gemini-api"]["label"], "Gemini API")
        # Perplexity answered through its fake MCP server: text
        # present, status unverified (FIX-084 -- that route cannot
        # prove delivery, so it never counts as a consensus voice).
        self.assertEqual(answers["perplexity"]["status"], "unverified")
        self.assertIn("FAKE PPLX ANSWER", answers["perplexity"]["answer"])
        # ChatGPT's seat is present with its honest outcome (no CDP in
        # the fake config): a seat that cannot speak is reported, never
        # dropped and never given a fabricated answer.
        self.assertEqual(answers["chatgpt"]["status"], "unavailable")
        self.assertIsNone(answers["chatgpt"]["answer"])

    def test_consult_rounds_carry_the_judge_record_shape(self):
        panel = self._panel()
        res = panel.panel_consult("banana?", seats=["gemini-api"])
        self.assertEqual(len(res["rounds"]), 1)
        round_answers = res["rounds"][0]["answers"]
        self.assertEqual(set(round_answers), {"gemini-api"})
        entry = round_answers["gemini-api"]
        self.assertEqual(entry["status"], "ok")
        self.assertIn("FAKE GEMINI ANSWER", entry["answer"])
        # verdict None: the consult manufactures no judgment — that is
        # panel_judge's separate, explicit step (Decision 4).
        self.assertIsNone(entry["verdict"])

    def test_consult_never_invokes_the_judge(self):
        panel = self._panel()
        with mock.patch.object(judge_mod, "run_judge") as spy:
            panel.panel_consult("banana?", seats=["gemini-api"])
        spy.assert_not_called()

    # -- overrides -------------------------------------------------------------

    def test_per_run_override_applies_once_and_never_sticks(self):
        from the_operator.panel import SEATS
        panel = self._panel()
        res = panel.panel_consult("banana?", models={"gemini-neon": "neon-high"})
        self.assertEqual(self.session.asked_models, ["hydrogen-medium", "neon-high"])
        self.assertEqual(res["answers"]["gemini-neon"]["model"], "neon-high")
        # The default is untouched: the seat definition still says
        # medium, and the NEXT consult — with no override — asks
        # medium again. (The banana consult's Neon-HIGH judge is
        # exactly this shape: an override for one run.)
        self.assertEqual(SEATS["gemini-neon"]["model"], "neon-medium")
        self.session.asked_models.clear()
        panel.panel_consult("banana?")
        self.assertEqual(self.session.asked_models, ["hydrogen-medium", "neon-medium"])

    def test_standing_config_overrides_sit_between_default_and_run(self):
        cfg = fake_config()
        cfg["panel"] = {"seats": None, "models": {"gemini-neon": "neon-low"}}
        panel = self._panel(config=cfg)
        panel.panel_consult("banana?", seats=["gemini-hydrogen", "gemini-neon"])
        self.assertEqual(self.session.asked_models, ["hydrogen-medium", "neon-low"])
        # ...and a per-run override still beats the standing one.
        self.session.asked_models.clear()
        panel.panel_consult("banana?", seats=["gemini-neon"], models={"gemini-neon": "neon-high"})
        self.assertEqual(self.session.asked_models, ["neon-high"])

    def test_standing_config_seat_list_replaces_the_default(self):
        cfg = fake_config()
        cfg["panel"] = {"seats": ["perplexity", "chatgpt"], "models": {}}
        panel = self._panel(config=cfg)
        self.assertEqual(panel.default_seats(), ["perplexity", "chatgpt"])

    # -- seat selection and pinning --------------------------------------------

    def test_seat_subset_asks_only_those_seats(self):
        panel = self._panel()
        res = panel.panel_consult("banana?", seats=["gemini-api"])
        self.assertEqual(res["seats"], ["gemini-api"])
        self.assertEqual(set(res["answers"]), {"gemini-api"})
        self.assertEqual(self.session.asked, [])  # browser never touched

    def test_unknown_seat_is_an_error_entry_not_a_crash(self):
        panel = self._panel()
        res = panel.ask_seat("gemini-turbo", "banana?")
        self.assertEqual(res["status"], "error")
        self.assertIn("unknown panel seat", res["error"])
        # ...and inside a consult it fails as its own entry while the
        # real seats still speak.
        out = panel.panel_consult("banana?", seats=["gemini-turbo", "gemini-api"])
        self.assertEqual(out["answers"]["gemini-turbo"]["status"], "error")
        self.assertEqual(out["answers"]["gemini-api"]["status"], "ok")

    def test_seats_are_route_pinned_regardless_of_credentials_routing(self):
        # GeminiRoute=both makes the COMBINED ask_gemini return both
        # routes' answers in one result. The seats must not inherit
        # that: Hydrogen is the browser voice and the API seat is the
        # API voice, each speaking once, on its own route.
        path = write_conf("GeminiRoute='both'\n")
        with mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path}):
            panel = self._panel()
            hydrogen = panel.ask_seat("gemini-hydrogen", "banana?")
            api = panel.ask_seat("gemini-api", "banana?")
        self.assertEqual(hydrogen["route"], "browser")
        self.assertIn("FAKE BROWSER ANSWER", hydrogen["answer"])
        self.assertNotIn("FAKE GEMINI ANSWER", hydrogen["answer"])
        self.assertEqual(api["route"], "api")
        self.assertIn("FAKE GEMINI ANSWER", api["answer"])
        self.assertEqual(self.session.asked, ["banana?"])  # exactly one browser ask


class PanelConsultCliTests(unittest.TestCase):
    """The consult CLI verb end to end (subprocess, fake engines).
    Only non-browser seats are selected here: a subprocess cannot
    inherit the in-process fake browser session, and the browser
    seats are covered in-process by PanelConsultTests."""

    def _write_config(self):
        cfg = fake_config()
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            json.dump(cfg, fh)
        return path

    def _run_cli(self, *argv):
        env = dict(os.environ)
        env["PANEL_CONFIG"] = self._write_config()
        env["PANEL_CREDENTIALS"] = EMPTY_CONF
        return subprocess.run(
            [sys.executable, os.path.join(REPO, "panel.py"), *argv],
            capture_output=True, text=True, env=env, timeout=120,
        )

    def test_consult_verb_json_shape_and_seat_selection(self):
        proc = self._run_cli("consult", "banana?", "--seat", "gemini-api",
                             "--seat", "perplexity", "--json")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["seats"], ["gemini-api", "perplexity"])
        self.assertIn("FAKE GEMINI ANSWER", payload["answers"]["gemini-api"]["answer"])
        self.assertIn("FAKE PPLX ANSWER", payload["answers"]["perplexity"]["answer"])
        self.assertEqual(payload["answers"]["gemini-api"]["label"], "Gemini API")

    def test_consult_verb_rejects_a_malformed_model_pair(self):
        proc = self._run_cli("consult", "banana?", "--model", "neon-high")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("SEAT=MODEL", proc.stderr)


class _SpyApiEngine:
    """Stands in for the Gemini API engine in Panel._engines so a test
    can dictate the API route's status entry and prove whether the
    panel consulted it at all. Panel._api_engine sets api_key_override
    on whatever _engine('gemini') returns, hence the attribute."""

    def __init__(self, status_entry):
        self._status_entry = status_entry
        self.status_calls = 0
        self.api_key_override = None

    def status(self):
        self.status_calls += 1
        return dict(self._status_entry)

    def ask(self, *args, **kwargs):
        raise AssertionError("status tests must never ask")


_API_READY = {"engine": "gemini", "state": "ready",
              "detail": "API reachable, credential accepted", "elapsed_s": 0.01}
_API_NO_KEY = {"engine": "gemini", "state": "unavailable",
               "detail": "no gemini api key configured", "elapsed_s": 0.01}
_API_ERROR = {"engine": "gemini", "state": "error",
              "detail": "models call exploded", "elapsed_s": 0.01}


class GeminiStatusRouteTests(unittest.TestCase):
    """panel_status must describe the route ask_gemini will actually
    use (fix approved by Samuel, Dec 8, 2026). Before the fix,
    _gemini_status consulted GeminiUseAPI only, so under
    GeminiRoute=browser-first or both it reported the API route's
    health while asks ran down the browser route (or both) — a readout
    that blames the wrong route. These tests pin the status branches
    to the ask branches in GeminiRouteModeTests above."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        self.gbe = gbe
        self._orig_factory = gbe.create_session
        self.session = None
        gbe.create_session = lambda cfg, log: self.session

    def tearDown(self):
        self.gbe.create_session = self._orig_factory

    def _panel(self, conf_text, session=None, api_status=None):
        from fake_gemini_web import FakeGeminiSession
        self.session = session if session is not None else FakeGeminiSession()
        path = write_conf(conf_text)
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=fake_config())
        self.addCleanup(panel.close)
        spy = None
        if api_status is not None:
            spy = _SpyApiEngine(api_status)
            panel._engines["gemini"] = spy
        return panel, spy

    # -- browser-first ------------------------------------------------------

    def test_browser_first_status_reports_browser_when_ready(self):
        panel, spy = self._panel("GeminiRoute='browser-first'\n", api_status=_API_READY)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "browser")
        # Mirrors the ask: when the browser route serves, the API
        # route is never even consulted.
        self.assertEqual(spy.status_calls, 0)

    def test_browser_first_status_falls_back_to_api_when_browser_signed_out(self):
        from fake_gemini_web import FakeGeminiSession
        panel, spy = self._panel("GeminiRoute='browser-first'\n",
                                 session=FakeGeminiSession(signed_in=False),
                                 api_status=_API_READY)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "api")
        self.assertEqual(spy.status_calls, 1)
        # The detail says which route the entry describes and why it
        # is not the configured first route — the same shape as the
        # api-first authentication fallback.
        self.assertIn("browser route not ready (needs_signin:", st["detail"])
        self.assertIn("API route: API reachable, credential accepted", st["detail"])

    def test_browser_first_status_fallback_reports_api_failure_honestly(self):
        from fake_gemini_web import FakeGeminiSession
        panel, spy = self._panel("GeminiRoute='browser-first'\n",
                                 session=FakeGeminiSession(signed_in=False),
                                 api_status=_API_NO_KEY)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["state"], "unavailable")
        self.assertEqual(st["route"], "api")
        self.assertIn("browser route not ready (needs_signin:", st["detail"])
        self.assertIn("no gemini api key configured", st["detail"])

    # -- both ---------------------------------------------------------------

    def test_both_status_reports_both_routes_when_both_ready(self):
        panel, _ = self._panel("GeminiRoute='both'\n")
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["route"], "both")
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["status_by_route"]["api"]["state"], "ready")
        self.assertEqual(st["status_by_route"]["browser"]["state"], "ready")
        self.assertIn("api route: ready", st["detail"])
        self.assertIn("browser route: ready", st["detail"])

    def test_both_status_ready_when_only_one_route_ready(self):
        # 'both' still serves while either route can answer — the
        # headline says ready, and the per-route breakdown keeps the
        # signed-out route's failure visible.
        from fake_gemini_web import FakeGeminiSession
        panel, _ = self._panel("GeminiRoute='both'\n",
                               session=FakeGeminiSession(signed_in=False))
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["route"], "both")
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["status_by_route"]["api"]["state"], "ready")
        self.assertEqual(st["status_by_route"]["browser"]["state"], "needs_signin")
        self.assertIn("browser route: needs_signin", st["detail"])

    def test_both_status_needs_signin_when_no_route_ready(self):
        from fake_gemini_web import FakeGeminiSession
        panel, _ = self._panel("GeminiRoute='both'\n",
                               session=FakeGeminiSession(signed_in=False),
                               api_status=_API_NO_KEY)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["route"], "both")
        self.assertEqual(st["state"], "needs_signin")

    def test_both_status_needs_signin_beats_error(self):
        # The headline takes the most actionable state: a sign-in is
        # the step the owner can take, so it outranks a bare error.
        from fake_gemini_web import FakeGeminiSession
        panel, _ = self._panel("GeminiRoute='both'\n",
                               session=FakeGeminiSession(signed_in=False),
                               api_status=_API_ERROR)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["state"], "needs_signin")
        self.assertEqual(st["status_by_route"]["api"]["state"], "error")

    def test_both_status_error_beats_unavailable(self):
        from fake_gemini_web import FakeGeminiSession

        class ExplodingSigninSession(FakeGeminiSession):
            def signed_in(self):
                raise RuntimeError("kaboom")

        panel, _ = self._panel("GeminiRoute='both'\n",
                               session=ExplodingSigninSession(),
                               api_status=_API_NO_KEY)
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["route"], "both")
        self.assertEqual(st["state"], "error")
        self.assertEqual(st["status_by_route"]["browser"]["state"], "error")
        self.assertEqual(st["status_by_route"]["api"]["state"], "unavailable")

    # -- api-first is untouched ----------------------------------------------

    def test_api_first_status_never_touches_browser_when_api_ready(self):
        # The pre-fix behavior, pinned: api-first reports the API
        # route alone; the browser engine is not even constructed
        # unless the API fails to authenticate.
        from fake_gemini_web import FakeGeminiSession
        panel, _ = self._panel("GeminiRoute='api-first'\n",
                               session=FakeGeminiSession(signed_in=False))
        st = panel.panel_status()["gemini"]
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "api")
        self.assertNotIn("status_by_route", st)
        self.assertNotIn("gemini_browser", panel._engines)


class _StubSeatEngine:
    """Stands in for a single-route seat engine in Panel._engines so a
    liveness test can dictate the seat's status entry — the ChatGPT /
    Perplexity counterpart of _SpyApiEngine."""

    def __init__(self, status_entry):
        self._status_entry = status_entry
        self.status_calls = 0

    def status(self):
        self.status_calls += 1
        return dict(self._status_entry)


class PanelLivenessTests(unittest.TestCase):
    """Sign-in liveness in panel_status (persistence measure 3,
    approved by Samuel Dec 7, 2026, 23:32 CST): every seat entry gains
    a 'liveness' block — the sign-in state per route and when each
    route was last seen ready, persisted across calls in a state
    file — while the pre-existing status keys stay exactly as they
    were. The block exists so a seat that dropped since the last
    check is visible BEFORE a panel round starts, not discovered
    mid-panel."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        self.gbe = gbe
        self._orig_factory = gbe.create_session
        self.session = None
        gbe.create_session = lambda cfg, log: self.session
        # Hermetic liveness history: a fresh temp path per test, so
        # records from the machine's real panel use (or from other
        # tests) can neither leak in nor be clobbered.
        self.liveness_path = os.path.join(
            tempfile.mkdtemp(prefix="panel-liveness-"), "liveness.json")
        env = mock.patch.dict(os.environ, {"PANEL_LIVENESS_FILE": self.liveness_path})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.gbe.create_session = self._orig_factory

    def _panel(self, conf_text="# nothing set\n", session=None, api_status=None):
        from fake_gemini_web import FakeGeminiSession
        self.session = session if session is not None else FakeGeminiSession()
        path = write_conf(conf_text)
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": path})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=fake_config())
        self.addCleanup(panel.close)
        if api_status is not None:
            panel._engines["gemini"] = _SpyApiEngine(api_status)
        return panel

    # -- the block exists, and the old keys are untouched ---------------------

    def test_liveness_block_present_and_status_keys_unchanged(self):
        panel = self._panel()
        st = panel.panel_status()
        for name in ("gemini", "chatgpt", "perplexity"):
            entry = st[name]
            for key in ("engine", "state", "detail", "elapsed_s"):
                self.assertIn(key, entry)
            liv = entry["liveness"]
            for key in ("state", "signed_in", "detail", "last_ready_at",
                        "last_ready_ago_s", "by_route"):
                self.assertIn(key, liv)
        # Gemini under api-first with a healthy API: only the API
        # route was probed (the pinned api-first behavior), so it is
        # the only fresh route record; its liveness is the credential
        # axis — configured and accepted — with no sign-in claim.
        gem = st["gemini"]["liveness"]
        self.assertEqual(gem["state"], "ready")
        self.assertEqual(set(gem["by_route"].keys()), {"api"})
        self.assertEqual(gem["by_route"]["api"]["auth"], "key_configured")
        self.assertIsNone(gem["by_route"]["api"]["signed_in"])
        self.assertIsNotNone(gem["by_route"]["api"]["last_ready_at"])
        self.assertIsNone(gem["signed_in"])
        # ChatGPT without a CDP Chrome: engine down, so the sign-in
        # state is honestly unknown — never guessed.
        gpt = st["chatgpt"]["liveness"]
        self.assertEqual(gpt["state"], "unavailable")
        self.assertIsNone(gpt["signed_in"])
        self.assertEqual(gpt["by_route"]["browser"]["state"], "unavailable")
        self.assertEqual(gpt["by_route"]["browser"]["auth"], "unknown")
        self.assertIn("never seen ready", gpt["detail"])
        # Perplexity's fake session is authenticated.
        pplx = st["perplexity"]["liveness"]
        self.assertEqual(pplx["state"], "ready")
        self.assertIs(pplx["signed_in"], True)
        self.assertEqual(pplx["by_route"]["browser"]["auth"], "signed_in")

    # -- browser-seat sign-in states -------------------------------------------

    def test_browser_seat_signed_in(self):
        panel = self._panel("GeminiUseAPI=false\n")
        liv = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(liv["state"], "ready")
        self.assertIs(liv["signed_in"], True)
        rec = liv["by_route"]["browser"]
        self.assertEqual(rec["auth"], "signed_in")
        self.assertIsNotNone(rec["last_ready_at"])
        self.assertIn("browser seat signed in", liv["detail"])

    def test_browser_seat_signed_out_is_needs_signin(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiUseAPI=false\n",
                            session=FakeGeminiSession(signed_in=False))
        liv = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(liv["state"], "needs_signin")
        self.assertIs(liv["signed_in"], False)
        rec = liv["by_route"]["browser"]
        self.assertEqual(rec["auth"], "needs_signin")
        self.assertIsNone(rec["last_ready_at"])
        self.assertIn("never seen ready", liv["detail"])

    def test_single_route_seat_needs_signin(self):
        panel = self._panel()
        panel._engines["chatgpt"] = _StubSeatEngine({
            "engine": "chatgpt", "state": "needs_signin",
            "detail": "Chrome is up but ChatGPT is not ready", "elapsed_s": 0.01})
        liv = panel.panel_status()["chatgpt"]["liveness"]
        self.assertEqual(liv["state"], "needs_signin")
        self.assertIs(liv["signed_in"], False)
        self.assertEqual(liv["by_route"]["browser"]["auth"], "needs_signin")

    # -- last-seen-ready persistence -------------------------------------------

    def test_last_seen_ready_survives_a_later_drop(self):
        from fake_gemini_web import FakeGeminiSession
        session = FakeGeminiSession(signed_in=True)
        panel = self._panel("GeminiUseAPI=false\n", session=session)
        first = panel.panel_status()["gemini"]["liveness"]
        first_ready = first["by_route"]["browser"]["last_ready_at"]
        self.assertIsNotNone(first_ready)
        # The seat drops; the next call must say when it was last
        # whole, from the persisted record — the measure's whole point.
        session._signed = False
        second = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(second["state"], "needs_signin")
        rec = second["by_route"]["browser"]
        self.assertEqual(rec["last_ready_at"], first_ready)
        self.assertIsNotNone(rec["last_ready_ago_s"])
        self.assertGreaterEqual(rec["last_ready_ago_s"], 0)
        self.assertIn("last seen ready", second["detail"])
        # And the record really is on disk, keyed by (engine, route).
        with open(self.liveness_path, encoding="utf-8") as fh:
            on_disk = json.load(fh)
        self.assertEqual(on_disk["gemini:browser"]["last_ready_at"], first_ready)

    def test_unprobed_route_keeps_its_record_labeled_stale(self):
        # Seed history: the browser route was seen ready an hour ago.
        import time as _time
        old = _time.time() - 3600
        with open(self.liveness_path, "w", encoding="utf-8") as fh:
            json.dump({"gemini:browser": {
                "state": "ready", "signed_in": True, "auth": "signed_in",
                "detail": "signed-in Gemini web session present (browser route)",
                "checked_at": old, "last_ready_at": old, "last_ready_ago_s": 3600.0,
            }}, fh)
        panel = self._panel()  # api-first; API healthy -> browser not probed
        self.assertNotIn("gemini_browser", panel._engines)
        liv = panel.panel_status()["gemini"]["liveness"]
        stale = liv["by_route"]["browser"]
        self.assertEqual(stale["checked_at"], old)  # its own old timestamp
        self.assertGreaterEqual(stale["last_ready_ago_s"], 3600)
        fresh = liv["by_route"]["api"]
        self.assertGreater(fresh["checked_at"], old)
        # The seat detail must not dress the old record up as fresh.
        self.assertIn("at last check", liv["detail"])

    # -- the API credential axis -------------------------------------------------

    def test_both_mode_liveness_covers_both_routes(self):
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiRoute='both'\n",
                            session=FakeGeminiSession(signed_in=False))
        liv = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(liv["by_route"]["api"]["auth"], "key_configured")
        self.assertEqual(liv["by_route"]["browser"]["auth"], "needs_signin")
        self.assertIs(liv["by_route"]["browser"]["signed_in"], False)
        # Headline still serves via the API; the seat-level sign-in
        # axis reports the browser seat's own state regardless.
        self.assertEqual(liv["state"], "ready")
        self.assertIs(liv["signed_in"], False)

    def test_api_no_key_reports_no_key(self):
        panel = self._panel(api_status=_API_NO_KEY)
        liv = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(liv["by_route"]["api"]["state"], "unavailable")
        self.assertEqual(liv["by_route"]["api"]["auth"], "no_key")

    def test_api_rejected_key_reports_key_rejected(self):
        rejected = {"engine": "gemini", "state": "error",
                    "detail": "API key not valid. Please pass a valid API key.",
                    "elapsed_s": 0.01}
        panel = self._panel(api_status=rejected)
        liv = panel.panel_status()["gemini"]["liveness"]
        self.assertEqual(liv["by_route"]["api"]["auth"], "key_rejected")

    # -- fail-open state file -----------------------------------------------------

    def test_corrupt_liveness_file_degrades_not_breaks(self):
        # A torn or hand-mangled state file must degrade the history
        # to "unknown" — never break the status call it annotates.
        with open(self.liveness_path, "w", encoding="utf-8") as fh:
            fh.write("this is not json {")
        from fake_gemini_web import FakeGeminiSession
        panel = self._panel("GeminiUseAPI=false\n",
                            session=FakeGeminiSession(signed_in=False))
        st = panel.panel_status()
        liv = st["gemini"]["liveness"]
        self.assertEqual(liv["state"], "needs_signin")
        # No phantom history was invented from the corrupt file.
        self.assertIsNone(liv["by_route"]["browser"]["last_ready_at"])
        self.assertIn("never seen ready", liv["detail"])

    def test_unwritable_liveness_location_does_not_break_status(self):
        bad = os.path.join(tempfile.mkdtemp(prefix="panel-liveness-"),
                           "no-such-dir", "liveness.json")
        env = mock.patch.dict(os.environ, {"PANEL_LIVENESS_FILE": bad})
        env.start()
        self.addCleanup(env.stop)
        panel = self._panel()
        st = panel.panel_status()
        self.assertEqual(st["perplexity"]["state"], "ready")
        self.assertIn("liveness", st["perplexity"])

    def test_disabled_seat_still_gets_liveness(self):
        cfg = fake_config()
        cfg["perplexity"]["enabled"] = False
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=cfg)
        self.addCleanup(panel.close)
        entry = panel.panel_status()["perplexity"]
        self.assertEqual(entry["state"], "unavailable")
        self.assertEqual(entry["liveness"]["state"], "unavailable")
        self.assertEqual(entry["liveness"]["by_route"], {})


class GeminiRaisedAuthFailureTests(unittest.TestCase):
    """The REAL vendored gemini.py raises operational errors from
    cmd_ask/cmd_models (only its CLI wrappers print them). A rejected
    API key therefore reaches the adapter as a raised HTTPError whose
    response body carries 'API key not valid' — the panel must still
    classify it as an authentication failure and fall back to the
    browser route, while a raised quota error must NOT fall back."""

    def setUp(self):
        import the_operator.switchboard.gemini_browser_engine as gbe
        from fake_gemini_web import FakeGeminiSession
        self.gbe = gbe
        self.session = FakeGeminiSession()
        self._orig_factory = gbe.create_session
        gbe.create_session = lambda cfg, log: self.session

    def tearDown(self):
        self.gbe.create_session = self._orig_factory

    def _panel(self):
        cfg = fake_config()
        cfg["gemini"]["script"] = FAKE_GEMINI_RAISES
        conf = write_conf("# nothing set\n")
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf})
        env.start()
        self.addCleanup(env.stop)
        panel = Panel(config=cfg)
        self.addCleanup(panel.close)
        return panel

    def test_ask_falls_back_when_key_rejected_by_raise(self):
        panel = self._panel()
        res = panel.ask_gemini("hello")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "browser")
        self.assertIn("API key not valid", res["api_error"])

    def test_status_falls_back_when_key_rejected_by_raise(self):
        panel = self._panel()
        st = panel.panel_status()
        self.assertEqual(st["gemini"]["route"], "browser")
        self.assertEqual(st["gemini"]["state"], "ready")
        self.assertIn("failed to authenticate", st["gemini"]["detail"])

    def test_no_fallback_when_raised_error_is_quota(self):
        panel = self._panel()
        res = panel.ask_gemini("RATEME please")
        self.assertEqual(res["status"], "unavailable")
        self.assertEqual(res["route"], "api")
        self.assertNotIn("api_error", res)
        self.assertEqual(self.session.asked, [])


class GeminiApiKeyTests(unittest.TestCase):
    """GeminiAPIKey in credentials.conf: when non-empty it is the API
    route's FIRST key source, ahead of env GEMINI_API_KEY/GOOGLE_API_KEY
    and the key file; when empty, those sources serve in their existing
    order. All key values here are fake."""

    def _panel(self, conf_text):
        conf = write_conf(conf_text)
        env = mock.patch.dict(os.environ, {"PANEL_CREDENTIALS": conf})
        env.start()
        self.addCleanup(env.stop)
        # Hermetic key sources: no env keys, and a key-file path that
        # does not exist unless a test writes one. (patch.dict restores
        # the real environment on cleanup.)
        os.environ.pop("GEMINI_API_KEY", None)
        os.environ.pop("GOOGLE_API_KEY", None)
        os.environ["FAKE_GEMINI_KEY_FILE"] = os.path.join(
            tempfile.mkdtemp(prefix="panel-test-"), "no-key-file")
        cfg = fake_config()
        cfg["gemini"]["script"] = FAKE_GEMINI_KEYS
        panel = Panel(config=cfg)
        self.addCleanup(panel.close)
        return panel

    def _write_key_file(self, value):
        fd, path = tempfile.mkstemp(prefix="panel-test-key-")
        with os.fdopen(fd, "w") as fh:
            fh.write(value + "\n")
        os.environ["FAKE_GEMINI_KEY_FILE"] = path

    def test_config_key_beats_env(self):
        panel = self._panel("GeminiAPIKey='config-fake-key'\n")
        os.environ["GEMINI_API_KEY"] = "env-fake-key"
        res = panel.ask_gemini("banana?")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["route"], "api")
        self.assertIn("KEY=config-fake-key", res["answer"])

    def test_config_key_beats_google_env_and_file(self):
        panel = self._panel("GeminiAPIKey='config-fake-key'\n")
        os.environ["GOOGLE_API_KEY"] = "google-env-fake-key"
        self._write_key_file("file-fake-key")
        res = panel.ask_gemini("banana?")
        self.assertIn("KEY=config-fake-key", res["answer"])

    def test_empty_config_key_falls_through_to_env(self):
        panel = self._panel("GeminiAPIKey=''\n")
        os.environ["GEMINI_API_KEY"] = "env-fake-key"
        res = panel.ask_gemini("banana?")
        self.assertEqual(res["status"], "ok")
        self.assertIn("KEY=env-fake-key", res["answer"])

    def test_absent_config_key_falls_through_to_env(self):
        panel = self._panel("# no GeminiAPIKey line at all\n")
        os.environ["GEMINI_API_KEY"] = "env-fake-key"
        res = panel.ask_gemini("banana?")
        self.assertIn("KEY=env-fake-key", res["answer"])

    def test_empty_config_key_falls_through_to_file(self):
        panel = self._panel("GeminiAPIKey=''\n")
        self._write_key_file("file-fake-key")
        res = panel.ask_gemini("banana?")
        self.assertEqual(res["status"], "ok")
        self.assertIn("KEY=file-fake-key", res["answer"])

    def test_env_restored_after_config_key_ask(self):
        panel = self._panel("GeminiAPIKey='config-fake-key'\n")
        os.environ["GEMINI_API_KEY"] = "env-fake-key"
        panel.ask_gemini("banana?")
        self.assertEqual(os.environ.get("GEMINI_API_KEY"), "env-fake-key")

    def test_env_stays_unset_after_config_key_ask(self):
        panel = self._panel("GeminiAPIKey='config-fake-key'\n")
        panel.ask_gemini("banana?")
        self.assertNotIn("GEMINI_API_KEY", os.environ)

    def test_status_uses_config_key(self):
        panel = self._panel("GeminiAPIKey='config-fake-key'\n")
        st = panel.panel_status()
        self.assertEqual(st["gemini"]["state"], "ready")
        self.assertEqual(st["gemini"]["route"], "api")


class _FakeCaptureRequest:
    """The slice of a Playwright request the send-path capture reads."""

    def __init__(self, method="POST", post_data=None):
        self.method = method
        self.post_data = post_data


class _FakeCaptureResponse:
    """The slice of a Playwright response the send-path capture reads:
    url/status/request metadata at event time, body at drain time."""

    def __init__(self, url, body="", status=200, post_data=None, body_error=None):
        self.url = url
        self.status = status
        self.request = _FakeCaptureRequest(post_data=post_data)
        self._body = body
        self._body_error = body_error

    def text(self):
        if self._body_error is not None:
            raise self._body_error
        return self._body


class _FakeConsoleMessage:
    """The slice of a Playwright console message the channel layer
    reads: type, text, and an optional source location."""

    def __init__(self, type_, text, location=None):
        self.type = type_
        self.text = text
        self.location = location or {}


class _FakePageError:
    """The slice of a Playwright pageerror Error the channel layer
    reads: a stack when the build provides one."""

    def __init__(self, stack):
        self.stack = stack
        self.message = stack


class _FakeFrame:
    """The slice of a Playwright frame the nav hook reads: its URL."""

    def __init__(self, url):
        self.url = url


class _FakeCdpSession:
    """The slice of a Playwright CDP session the channel-body drain
    uses: send() answering Network.getResponseBody with a fixed body."""

    def __init__(self, body=""):
        self._body = body
        self.sent = []

    def send(self, method, params=None):
        self.sent.append((method, params))
        return {"body": self._body, "base64Encoded": False}


class SendCaptureTests(unittest.TestCase):
    """The diagnostic send-path capture (Dec 6, 2026): opt-in via
    MUSE_PANEL_SEND_CAPTURE, inert when unset, bodies only for
    submission-class calls, credentials never recorded (post data as
    length + hash, URL queries reduced to rpcids, token-shaped runs
    scrubbed from bodies). These tests pin those guarantees offline
    with fake response objects — no browser, no network."""

    def setUp(self):
        import shutil

        import the_operator.switchboard.gemini_web as gw

        self.gw = gw
        self.tmp = tempfile.mkdtemp(prefix="panel-send-capture-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.capture_path = os.path.join(self.tmp, "capture.jsonl")
        self._saved_env = os.environ.get("MUSE_PANEL_SEND_CAPTURE")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._saved_env is None:
            os.environ.pop("MUSE_PANEL_SEND_CAPTURE", None)
        else:
            os.environ["MUSE_PANEL_SEND_CAPTURE"] = self._saved_env

    def _session(self):
        session = self.gw.PlaywrightGeminiSession(
            profile_dir="/tmp/probe-profile", headless=True, env={}, log=lambda msg: None)
        return session

    def _records(self):
        import json

        with open(self.capture_path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_env_gate_unset_means_no_capture_path(self):
        os.environ.pop("MUSE_PANEL_SEND_CAPTURE", None)
        self.assertIsNone(self.gw._send_capture_path())

    def test_env_gate_set_returns_path(self):
        os.environ["MUSE_PANEL_SEND_CAPTURE"] = self.capture_path
        self.assertEqual(self.gw._send_capture_path(), self.capture_path)

    def test_hooks_inert_when_capture_not_installed(self):
        # A session that never installed the capture (the normal
        # case) must swallow every hook silently and write nothing.
        session = self._session()
        session._capture_event("ask_start", timeout_s=300)
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=PCck7e",
            body="payload"))
        session._drain_send_capture("test")
        self.assertFalse(os.path.exists(self.capture_path))

    def test_submission_url_classification(self):
        self.assertTrue(self.gw._capture_is_submission(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=X"))
        self.assertTrue(self.gw._capture_is_submission(
            "https://gemini.google.com/_/BardChatUi/data/StreamGenerate"))
        self.assertFalse(self.gw._capture_is_submission(
            "https://gemini.google.com/app"))
        self.assertFalse(self.gw._capture_is_submission(
            "https://www.google.com/images/branding/googlelogo/1x/googlelogo_color_272x92dp.png"))

    def test_url_summary_keeps_only_rpcids(self):
        path, rpcids = self.gw._capture_url_summary(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute"
            "?rpcids=PCck7e&f.sid=1234567890&bl=boq_secret_build&hl=en")
        self.assertEqual(path, "/_/BardChatUi/data/batchexecute")
        self.assertEqual(rpcids, "PCck7e")

    def test_redaction_scrubs_tokens_but_keeps_error_text(self):
        body = ('{"SNlM0e":"secret-token-value-here"} '
                'error: BardErrorInfo [1234] something readable went wrong '
                + "A" * 64)
        scrubbed, n = self.gw._redact_capture_body(body)
        self.assertNotIn("secret-token-value-here", scrubbed)
        self.assertNotIn("A" * 64, scrubbed)
        self.assertIn("BardErrorInfo", scrubbed)
        self.assertIn("something readable went wrong", scrubbed)
        self.assertEqual(n, 2)

    def test_metadata_written_immediately_body_deferred_to_drain(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_round = 1
        # A non-submission response: metadata lands at once, no body.
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/app", body="not recorded"))
        # A submission response: stashed, nothing written until drain.
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=PCck7e&f.sid=999",
            body=")]}'\n123\n[[\"wrb.fr\",\"PCck7e\"]]",
            post_data="f.req=the-prompt-payload"))
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["path"], "/app")
        self.assertNotIn("body", records[0])
        session._drain_send_capture("turn_verdict")
        records = self._records()
        bodies = [r for r in records if r.get("rpcids") == "PCck7e"]
        self.assertEqual(len(bodies), 1)
        self.assertIn("wrb.fr", bodies[0]["body"])
        # The post payload itself is never recorded — only its
        # length and hash, enough to compare two sends' payloads.
        self.assertNotIn("the-prompt-payload", bodies[0].get("body", ""))
        self.assertEqual(bodies[0]["post_len"], len("f.req=the-prompt-payload"))
        self.assertIn("post_sha256", bodies[0])
        drains = [r for r in records if r.get("event") == "capture_drain"]
        self.assertEqual(len(drains), 1)
        self.assertEqual(drains[0]["drained"], 1)

    def test_unreadable_body_recorded_as_error_not_raised(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=PCck7e",
            body_error=RuntimeError("body gone after navigation")))
        session._drain_send_capture("pre_reload")
        records = self._records()
        self.assertEqual(len(records), 2)  # body record + drain event
        self.assertIn("body gone", records[0]["body_error"])
        self.assertNotIn("body", records[0])

    # -- second layer (Dec 7, 2026): channel, console, identity -------------

    def test_channel_url_classification(self):
        self.assertTrue(self.gw._capture_is_channel(
            "https://gemini.google.com/punctual/multi-watch/channel?SID=x"))
        self.assertFalse(self.gw._capture_is_channel(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=X"))
        self.assertFalse(self.gw._capture_is_channel(
            "https://gemini.google.com/app"))

    def test_conv_id_extraction(self):
        self.assertEqual(
            self.gw._capture_conv_id("https://gemini.google.com/app/c_6ffd34ccf33eb8f3"),
            "c_6ffd34ccf33eb8f3")
        self.assertEqual(
            self.gw._capture_conv_id('f.req=[["c_0123abcdef4567",1]]'),
            "c_0123abcdef4567")
        self.assertIsNone(self.gw._capture_conv_id("https://gemini.google.com/app"))
        self.assertIsNone(self.gw._capture_conv_id(""))
        self.assertIsNone(self.gw._capture_conv_id(None))

    def test_new_hooks_inert_when_capture_not_installed(self):
        # Every second-layer hook on a session that never installed
        # the capture must be a silent no-op (the production case).
        session = self._session()
        session._on_capture_console(_FakeConsoleMessage("log", "hello"))
        session._on_capture_pageerror(_FakePageError("boom"))
        session._on_cdp_request({"requestId": "1", "request": {
            "url": "https://gemini.google.com/punctual/multi-watch/channel"}})
        session._on_cdp_data_received({"requestId": "1", "dataLength": 10,
                                       "encodedDataLength": 10, "timestamp": 1.0})
        session._on_cdp_loading_finished({"requestId": "1"})
        session._drain_channel_bodies()
        self.assertFalse(os.path.exists(self.capture_path))

    def test_console_and_pageerror_records_are_scrubbed(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._on_capture_console(_FakeConsoleMessage(
            "error", "fetch failed for token " + "B" * 64))
        session._on_capture_pageerror(_FakePageError(
            "TypeError: cannot read properties of undefined"))
        records = self._records()
        self.assertEqual([r["kind"] for r in records], ["console", "pageerror"])
        self.assertNotIn("B" * 64, records[0]["text"])
        self.assertIn("fetch failed", records[0]["text"])
        self.assertIn("TypeError", records[1]["text"])

    def test_nav_record_only_for_main_frame(self):
        session = self._session()
        session._capture_path = self.capture_path

        class _Page:
            main_frame = None

        page = _Page()
        main = _FakeFrame("https://gemini.google.com/app/c_0123abcdef4567")
        sub = _FakeFrame("https://gemini.google.com/iframe")
        page.main_frame = main
        session._page = page
        session._on_capture_nav(sub)
        self.assertFalse(os.path.exists(self.capture_path))
        session._on_capture_nav(main)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["kind"], "nav")
        self.assertEqual(records[0]["conv_id"], "c_0123abcdef4567")

    def test_cdp_chunk_flow_filters_to_tracked_requests(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._on_cdp_request({"requestId": "chan", "request": {
            "url": "https://gemini.google.com/punctual/multi-watch/channel?SID=secret"}})
        session._on_cdp_request({"requestId": "img", "request": {
            "url": "https://gemini.google.com/logo.png"}})
        session._on_cdp_data_received({"requestId": "img", "dataLength": 99,
                                       "encodedDataLength": 99, "timestamp": 2.0})
        session._on_cdp_data_received({"requestId": "chan", "dataLength": 512,
                                       "encodedDataLength": 500, "timestamp": 3.0})
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["kind"], "channel_data")
        self.assertEqual(records[0]["data_len"], 512)
        self.assertNotIn("secret", str(records[0]))

    def test_channel_body_fetched_at_drain_not_in_handler(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_cdp = _FakeCdpSession(
            body='[["turn","14"]] token=' + "C" * 64)
        session._on_cdp_request({"requestId": "chan", "request": {
            "url": "https://gemini.google.com/punctual/multi-watch/channel"}})
        session._on_cdp_loading_finished({"requestId": "chan"})
        # The handler alone must not have written the body yet —
        # the fetch is deferred to the drain (see _drain_channel_bodies).
        self.assertFalse(os.path.exists(self.capture_path))
        written = session._drain_channel_bodies()
        self.assertEqual(written, 1)
        records = self._records()
        self.assertEqual(records[0]["kind"], "channel_body")
        self.assertIn("turn", records[0]["body"])
        self.assertNotIn("C" * 64, records[0]["body"])

    def test_ws_frame_record_is_scrubbed(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._on_cdp_ws_frame("received", {"response": {
            "opcode": 1, "payloadData": "frame text " + "D" * 64}})
        records = self._records()
        self.assertEqual(records[0]["kind"], "ws_frame")
        self.assertEqual(records[0]["direction"], "received")
        self.assertNotIn("D" * 64, records[0]["payload"])
        self.assertIn("frame text", records[0]["payload"])

    def test_post_conv_recorded_but_payload_still_not(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=hNvQHb",
            body="[]",
            post_data='f.req=[["c_0123abcdef4567","the prompt itself"]]'))
        session._drain_send_capture("turn_verdict")
        records = self._records()
        bodies = [r for r in records if r.get("rpcids") == "hNvQHb"]
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]["post_conv"], "c_0123abcdef4567")
        self.assertNotIn("the prompt itself", str(bodies[0].get("body", "")))
        self.assertNotIn("post_data", bodies[0])

    # -- third layer (Dec 7, 2026): the jserror exception + server probe ----

    _JSERROR_URL = "https://gemini.google.com/_/BardChatUi/jserror?bl=boq_build&hl=en"

    def test_jserror_classification_is_exact(self):
        # Only the beacon endpoint itself qualifies — matched on
        # the path, so a query mention cannot smuggle another
        # endpoint in, and the beacon cannot hide behind one.
        self.assertTrue(self.gw._capture_is_jserror(self._JSERROR_URL))
        self.assertTrue(self.gw._capture_is_jserror(
            "https://gemini.google.com/_/BardChatUi/jserror"))
        self.assertFalse(self.gw._capture_is_jserror(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=jserror"))
        self.assertFalse(self.gw._capture_is_jserror(
            "https://gemini.google.com/app?next=jserror"))
        self.assertFalse(self.gw._capture_is_jserror(
            "https://gemini.google.com/_/BardChatUi/data/StreamGenerate"))

    def test_jserror_body_recorded_inside_send_window(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_send_window = True
        session._on_send_capture_response(_FakeCaptureResponse(
            self._JSERROR_URL, status=204,
            post_data="Error: frobnicate state lost\nat send (app.js:1) token=" + "E" * 64))
        records = self._records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        # The confession is on the record — scrubbed, marked as
        # the exception, with the payload's length + hash kept.
        self.assertEqual(rec["post_body_exception"], "jserror_send_window")
        self.assertIn("frobnicate state lost", rec["post_body"])
        self.assertNotIn("E" * 64, rec["post_body"])
        self.assertIn("post_len", rec)
        self.assertIn("post_sha256", rec)

    def test_jserror_body_not_recorded_outside_send_window(self):
        session = self._session()
        session._capture_path = self.capture_path
        # Window closed (page load / sign-in / between asks): the
        # beacon is an ordinary post — metadata only.
        session._capture_send_window = False
        session._on_send_capture_response(_FakeCaptureResponse(
            self._JSERROR_URL, status=204,
            post_data="Error: load-time complaint"))
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertNotIn("post_body", records[0])
        self.assertIn("post_len", records[0])

    def test_other_post_bodies_never_recorded_even_in_window(self):
        # The exception is the beacon ONLY: a submission post in
        # the same window still records length + hash, never data.
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_send_window = True
        session._on_send_capture_response(_FakeCaptureResponse(
            "https://gemini.google.com/_/BardChatUi/data/batchexecute?rpcids=PCck7e",
            body="[]", post_data="f.req=the-whole-prompt-payload"))
        session._drain_send_capture("turn_verdict")
        records = self._records()
        bodies = [r for r in records if r.get("rpcids") == "PCck7e"]
        self.assertEqual(len(bodies), 1)
        self.assertNotIn("post_body", bodies[0])
        self.assertNotIn("the-whole-prompt-payload", str(bodies[0]))

    def test_ask_return_drain_closes_send_window(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_send_window = True
        session._drain_send_capture("turn_verdict")
        self.assertTrue(session._capture_send_window)
        session._drain_send_capture("ask_return")
        self.assertFalse(session._capture_send_window)

    def test_server_state_probe_refused_without_capture(self):
        # A production session (capture never installed) must
        # refuse the probe outright — and refuse it as a value,
        # never by raising into the worker's dispatch.
        session = self._session()
        result = session.capture_server_state("6 + 8")
        self.assertIn("error", result)
        self.assertFalse(os.path.exists(self.capture_path))

    def test_server_needle_verdict(self):
        thread = {"user_turns": ["What is 2 + 2?", "What is 6 + 8?"],
                  "responses": ["4"]}
        verdict = self.gw._server_needle_verdict(thread, "6 + 8")
        self.assertTrue(verdict["found"])
        self.assertEqual(verdict["turn_index"], 1)
        # Index 1 has no paired response: the turn exists, its
        # answer does not — the probe must say exactly that.
        self.assertIsNone(verdict["answer"])
        verdict = self.gw._server_needle_verdict(thread, "2 + 2")
        self.assertTrue(verdict["found"])
        self.assertEqual(verdict["answer"], "4")
        verdict = self.gw._server_needle_verdict(thread, "9 + 9")
        self.assertFalse(verdict["found"])
        self.assertEqual(verdict["user_turns"], 2)

    # -- fourth layer (Dec 7, 2026): client-state capture ------------------

    def _client_session(self):
        session = self._session()
        session._capture_path = self.capture_path
        session._capture_round = 2
        return session

    def test_client_state_nav_record_scrubbed_and_timed(self):
        # The centerpiece record: a pushState call's target and
        # call stack. The URL is reduced to path + conversation id
        # (its query — session material — never lands), the stack
        # is scrubbed like a body, and since_click_s is computed
        # from the PAGE's wall timestamp against the wall-clock
        # click mark.
        session = self._client_session()
        session._capture_click_wall = 1000.0
        session._on_client_state_push({}, {
            "cs": "nav", "method": "pushState",
            "url": "https://gemini.google.com/app/c_0123abcdef4567?f.sid=zzz",
            "stack": "Error\n    at navigate (app.js:1) token " + "F" * 64,
            "page_ts": 1002.5})
        records = self._records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["kind"], "client_state")
        self.assertEqual(rec["cs_type"], "nav")
        self.assertEqual(rec["method"], "pushState")
        self.assertEqual(rec["page_path"], "/app/c_0123abcdef4567")
        self.assertEqual(rec["conv_id"], "c_0123abcdef4567")
        self.assertEqual(rec["since_click_s"], 2.5)
        self.assertEqual(rec["ts_wall"], 1002.5)
        self.assertNotIn("F" * 64, rec["stack"])
        self.assertNotIn("f.sid", str(rec))
        self.assertIn("navigate", rec["stack"])

    def test_client_state_error_record(self):
        # A swallowed rejection's confession: kind, message, and
        # stack all land, scrubbed; a non-string field degrades to
        # empty rather than breaking the record.
        session = self._client_session()
        session._on_client_state_push({}, {
            "cs": "error", "error_kind": "unhandledrejection",
            "message": "turn creation failed",
            "stack": "Error: turn creation failed\n    at send (app.js:9)",
            "page_ts": 1001.0})
        records = self._records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["cs_type"], "error")
        self.assertEqual(rec["error_kind"], "unhandledrejection")
        self.assertIn("turn creation failed", rec["message"])
        self.assertIn("at send", rec["stack"])

    def test_client_state_lifecycle_record_whitelisted(self):
        # The sampler's signature lands field by field; an
        # unexpected field the page invents does NOT ride along —
        # the record vocabulary is the layer's contract.
        session = self._client_session()
        session._on_client_state_push({}, {
            "cs": "lifecycle", "generating": True, "composer_len": 0,
            "composer_head": "", "title": "Gemini", "path": "/app",
            "responses": 3, "user_turns": 4, "last_response_len": 2,
            "surprise_field": "must not be filed", "page_ts": 1001.0})
        records = self._records()
        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["cs_type"], "lifecycle")
        self.assertTrue(rec["generating"])
        self.assertEqual(rec["responses"], 3)
        self.assertEqual(rec["user_turns"], 4)
        self.assertEqual(rec["page_path"], "/app")
        self.assertNotIn("surprise_field", rec)

    def test_client_state_stream_frame_scrubbed_and_capped(self):
        # A stream frame's content lands scrubbed, with the
        # ORIGINAL length + hash kept; an over-cap chunk is
        # truncated and says so.
        session = self._client_session()
        chunk = "frame text " + "G" * 64
        session._on_client_state_push({}, {
            "cs": "stream_frame", "stream_id": 1, "frame_idx": 0,
            "chunk": chunk, "page_ts": 1001.0})
        # Readable text (spaces break every token run, so the scrub
        # leaves it intact) sized past the cap: the cap, not the
        # scrub, is what must bite here.
        big = "word " * (self.gw._CLIENT_STATE_CHUNK_LIMIT // 5 + 100)
        session._on_client_state_push({}, {
            "cs": "stream_frame", "stream_id": 1, "frame_idx": 1,
            "chunk": big, "page_ts": 1001.1})
        records = self._records()
        self.assertEqual(len(records), 2)
        self.assertIn("frame text", records[0]["chunk"])
        self.assertNotIn("G" * 64, records[0]["chunk"])
        self.assertEqual(records[0]["chunk_len"],
                         len(chunk.encode("utf-8")))
        self.assertIn("chunk_sha256", records[0])
        self.assertTrue(records[1]["chunk_truncated"])
        self.assertEqual(len(records[1]["chunk"]),
                         self.gw._CLIENT_STATE_CHUNK_LIMIT)
        self.assertEqual(records[1]["chunk_len"],
                         len(big.encode("utf-8")))

    def test_client_state_stream_open_reduces_url(self):
        session = self._client_session()
        session._on_client_state_push({}, {
            "cs": "stream_open", "stream_id": 3, "via": "fetch",
            "url": "https://gemini.google.com/v1/processSession?key=secret",
            "page_ts": 1001.0})
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["page_path"], "/v1/processSession")
        self.assertNotIn("secret", str(records[0]))

    def test_client_state_inert_without_capture(self):
        # The production case: no capture installed, every push is
        # a silent no-op and nothing is written.
        session = self._session()
        session._on_client_state_push({}, {
            "cs": "nav", "method": "pushState",
            "url": "https://gemini.google.com/app", "stack": "s",
            "page_ts": 1.0})
        self.assertFalse(os.path.exists(self.capture_path))

    def test_client_state_unknown_type_and_garbage_dropped(self):
        # Unknown cs types and non-dict payloads are dropped, not
        # filed — and never raise into the binding dispatch.
        session = self._client_session()
        session._on_client_state_push({}, {"cs": "telepathy", "page_ts": 1.0})
        session._on_client_state_push({}, "not a dict")
        session._on_client_state_push({}, {"no_cs": True})
        self.assertFalse(os.path.exists(self.capture_path))

    def test_client_state_js_covers_the_four_pieces(self):
        # A structural pin on the injected script: all four pieces
        # present (nav hook, error surface, lifecycle sampler,
        # stream tee), the binding name it reports through, and
        # the idempotence guard that keeps re-installation safe.
        js = self.gw._CLIENT_STATE_JS
        self.assertIn("pushState", js)
        self.assertIn("replaceState", js)
        self.assertIn("unhandledrejection", js)
        self.assertIn("setInterval", js)
        self.assertIn("processsession", js.lower())
        self.assertIn("clone", js)
        self.assertIn(self.gw._CLIENT_STATE_BINDING, js)
        self.assertIn("__museClientState", js)

    def test_client_state_install_swallows_page_failures(self):
        # No page at all: a quiet return. A page whose every
        # registration raises: the install logs and returns, never
        # raising into open().
        session = self._session()
        session._capture_path = self.capture_path
        session._install_client_state_capture()

        class _HostilePage:
            def expose_binding(self, name, fn):
                raise RuntimeError("no bindings here")

            def add_init_script(self, **kwargs):
                raise RuntimeError("no init scripts here")

            def evaluate(self, script):
                raise RuntimeError("no evaluate here")

        session._page = _HostilePage()
        session._ctx = None
        session._install_client_state_capture()
        # The hostile page's binding failure disables the layer:
        # only the earlier no-page attempt's nothing was written.
        self.assertFalse(os.path.exists(self.capture_path))


class JudgePromptTests(unittest.TestCase):
    """operator/judge.py build_judge_prompt + record helpers (pure,
    no panel): the prompt carries the question and every seat's
    answers, NEVER the operator's vote (blindness is the feature's
    credibility), and is deterministic so accumulated judge results
    stay comparable across panels."""

    def test_prompt_contains_question_and_all_answers(self):
        prompt = judge_mod.build_judge_prompt("Are bananas berries?", judge_rounds())
        self.assertIn("Are bananas berries?", prompt)
        self.assertIn("Bananas are berries, botanically.", prompt)
        self.assertIn("Yes — bananas are true berries.", prompt)
        self.assertIn("Bananas qualify as berries.", prompt)
        self.assertIn("ROUND 0", prompt)
        self.assertIn("ROUND 1", prompt)

    def test_prompt_is_deterministic(self):
        a = judge_mod.build_judge_prompt("q?", judge_rounds())
        b = judge_mod.build_judge_prompt("q?", judge_rounds())
        self.assertEqual(a, b)

    def test_prompt_withholds_the_operators_vote(self):
        # The vote's reason is a sentinel string: if it (or the votes
        # array at all) reaches the judge's view, the blindness rule
        # is broken and "the judge agrees with Muse" would measure
        # anchoring instead of judgment.
        record = judge_mod.new_panel_record("Are bananas berries?", run_id="t1")
        for entry in judge_rounds():
            judge_mod.add_round(record, entry["answers"])
        judge_mod.add_vote(record, "claude", True, "CLAUDE-SENTINEL-REASON")
        self.assertTrue(judge_mod.validate_panel_record(record))
        view = judge_mod.record_for_judge(record)
        self.assertNotIn("votes", view)
        prompt = judge_mod.build_judge_prompt(view["question"], view["rounds"])
        self.assertNotIn("CLAUDE-SENTINEL-REASON", prompt)
        # The deep copy protects the original record: it still holds
        # the vote — the record is the join point where vote and
        # verdict meet AFTER the verdict exists.
        self.assertEqual(len(record["votes"]), 1)

    def test_blind_seats_hides_seat_names(self):
        prompt = judge_mod.build_judge_prompt("q?", judge_rounds(), blind_seats=True)
        self.assertNotIn("gemini", prompt.lower())
        self.assertNotIn("chatgpt", prompt.lower())
        self.assertNotIn("perplexity", prompt.lower())
        self.assertIn("Seat A", prompt)

    def test_validate_record_rejects_bad_shapes(self):
        self.assertFalse(judge_mod.validate_panel_record({}))
        self.assertFalse(judge_mod.validate_panel_record({"schema": "other/1"}))
        self.assertFalse(judge_mod.validate_panel_record("not a dict"))
        bad = judge_mod.new_panel_record("q?")
        bad["rounds"] = [{"round": 0, "answers": {"gemini": {"status": "ok"}}}]
        self.assertFalse(judge_mod.validate_panel_record(bad))


class JudgeVerdictParseTests(unittest.TestCase):
    """parse_judge_verdict is fail-closed: anything short of one
    complete, unambiguous ruling block after the LAST ruling header is
    None — never a partial verdict. A parser that guesses would
    manufacture rulings nobody made."""

    CLEAN = (
        "Some deliberation first.\n"
        "JUDGE RULING\n"
        "CONCLUSION: Bananas are berries.\n"
        "SUPPORT: chatgpt, gemini\n"
        "COUNTERARGUMENT: Culinary usage disagrees.\n"
        "VERDICT: AGREE"
    )

    def test_clean_agree_block_parses(self):
        v = judge_mod.parse_judge_verdict(self.CLEAN)
        self.assertIsNotNone(v)
        self.assertIs(v["agreement"], True)
        self.assertEqual(v["conclusion"], "Bananas are berries.")
        self.assertEqual(v["support"], ["chatgpt", "gemini"])
        self.assertEqual(v["strongest_counterargument"], "Culinary usage disagrees.")
        self.assertEqual(v["verdict_line"], "VERDICT: AGREE")
        self.assertIsNone(v["verdict_reason"])
        import hashlib
        self.assertEqual(
            v["raw_answer_sha256"],
            hashlib.sha256(self.CLEAN.encode("utf-8")).hexdigest(),
        )

    def test_disagree_with_reason_parses(self):
        text = self.CLEAN.replace(
            "VERDICT: AGREE", "VERDICT: DISAGREE — the record ignores cost"
        ).replace("CONCLUSION: Bananas are berries.", "CONCLUSION: The plan is sound.")
        v = judge_mod.parse_judge_verdict(text)
        self.assertIsNotNone(v)
        self.assertIs(v["agreement"], False)
        self.assertEqual(v["verdict_reason"], "the record ignores cost")

    def test_missing_header_is_none(self):
        self.assertIsNone(judge_mod.parse_judge_verdict(
            "CONCLUSION: X.\nSUPPORT: gemini\nCOUNTERARGUMENT: Y.\nVERDICT: AGREE"))

    def test_missing_verdict_line_is_none(self):
        self.assertIsNone(judge_mod.parse_judge_verdict(
            "JUDGE RULING\nCONCLUSION: X.\nSUPPORT: gemini\nCOUNTERARGUMENT: Y."))

    def test_missing_counterargument_is_none(self):
        # The counterargument is a required field, never optional —
        # a ruling that names no opposition is not a ruling.
        self.assertIsNone(judge_mod.parse_judge_verdict(
            "JUDGE RULING\nCONCLUSION: X.\nSUPPORT: gemini\nVERDICT: AGREE"))

    def test_empty_conclusion_is_none(self):
        self.assertIsNone(judge_mod.parse_judge_verdict(
            "JUDGE RULING\nCONCLUSION:\nSUPPORT: gemini\nCOUNTERARGUMENT: Y.\nVERDICT: AGREE"))

    def test_missing_support_label_is_none(self):
        self.assertIsNone(judge_mod.parse_judge_verdict(
            "JUDGE RULING\nCONCLUSION: X.\nCOUNTERARGUMENT: Y.\nVERDICT: AGREE"))

    def test_echoed_record_never_parses_as_a_ruling(self):
        # §8.6's named hazard: the fake's happy path ECHOES the whole
        # prompt, and the prompt contains both the record (full of
        # cross-talk VERDICT lines) and a format example. If that echo
        # parsed, a seat merely repeating the panel back would be
        # certified as the judge's ruling. The parser anchors on the
        # LAST column-0 header line; the prompt's example is indented,
        # so the echo contains no parseable block at all.
        prompt = judge_mod.build_judge_prompt("Are bananas berries?", judge_rounds())
        echoed = f"FAKE GEMINI ANSWER (model=fake-model-1): {prompt}"
        self.assertIsNone(judge_mod.parse_judge_verdict(echoed))

    def test_conflicting_verdict_lines_are_none(self):
        text = self.CLEAN + "\nVERDICT: DISAGREE"
        self.assertIsNone(judge_mod.parse_judge_verdict(text))

    def test_duplicate_label_with_different_value_is_none(self):
        text = self.CLEAN.replace(
            "CONCLUSION: Bananas are berries.",
            "CONCLUSION: Bananas are berries.\nCONCLUSION: Bananas are not berries.",
        )
        self.assertIsNone(judge_mod.parse_judge_verdict(text))

    def test_unparseable_verdict_value_is_none(self):
        text = self.CLEAN.replace("VERDICT: AGREE", "VERDICT: agree, mostly")
        self.assertIsNone(judge_mod.parse_judge_verdict(text))

    def test_binding_requires_a_named_supporter(self):
        text = self.CLEAN.replace("SUPPORT: chatgpt, gemini", "SUPPORT:")
        # Advisory: an empty support list may stand.
        v = judge_mod.parse_judge_verdict(text)
        self.assertIsNotNone(v)
        self.assertEqual(v["support"], [])
        # Binding: a ruling that would bind must name at least one
        # supporting seat.
        self.assertIsNone(judge_mod.parse_judge_verdict(text, binding=True))

    def test_non_string_and_empty_are_none(self):
        self.assertIsNone(judge_mod.parse_judge_verdict(None))
        self.assertIsNone(judge_mod.parse_judge_verdict(""))
        self.assertIsNone(judge_mod.parse_judge_verdict("   "))


class JudgeSeatUnavailableTests(unittest.TestCase):
    """A judge that could not be asked, or whose seat is excluded,
    yields status judge_unavailable with agreement None (JSON null) —
    never a guessed boolean."""

    def setUp(self):
        patcher = unittest.mock.patch.dict(
            os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panel = Panel(fake_config())

    def test_missing_engine_script_is_unavailable(self):
        self.panel.config["gemini"]["script"] = "/nonexistent/gemini.py"
        self.panel._engines.pop("gemini", None)
        v = self.panel.panel_judge("q?", judge_rounds())
        self.assertEqual(v["status"], "judge_unavailable")
        self.assertIsNone(v["agreement"])

    def test_quota_refusal_is_unavailable(self):
        # RATEME in the question lands in the judge prompt, and the
        # fake engine answers quota/unavailable — the seat was asked
        # but could not serve, which is judge_unavailable, not a
        # ruling against the panel.
        v = self.panel.panel_judge("RATEME q?", judge_rounds())
        self.assertEqual(v["status"], "judge_unavailable")
        self.assertIsNone(v["agreement"])

    def test_perplexity_is_excluded_from_candidacy(self):
        v = self.panel.panel_judge("q?", judge_rounds(), seat="perplexity")
        self.assertEqual(v["status"], "judge_unavailable")
        self.assertIsNone(v["agreement"])
        self.assertIn("excluded", v["reason"])

    def test_disabled_seat_is_unavailable(self):
        self.panel.config["gemini"]["enabled"] = False
        v = self.panel.panel_judge("q?", judge_rounds())
        self.assertEqual(v["status"], "judge_unavailable")
        self.assertIsNone(v["agreement"])


class JudgeLabelingTests(unittest.TestCase):
    """The labeling contract: every seat verdict carries judge.binding
    and judge.contestant=True set by the PROGRAM, and every rendering
    is prefixed with the contestant label — no bare seat verdicts."""

    def setUp(self):
        patcher = unittest.mock.patch.dict(
            os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panel = Panel(fake_config())

    def test_happy_path_verdict_is_labeled_advisory(self):
        v = self.panel.panel_judge("Are bananas berries?", judge_rounds())
        self.assertEqual(v["status"], "ok")
        self.assertIs(v["agreement"], True)
        self.assertEqual(v["judge"]["seat"], "gemini")
        self.assertEqual(v["judge"]["route"], "api")
        self.assertEqual(v["judge"]["model"], "fake-model-1")
        self.assertIs(v["judge"]["contestant"], True)
        self.assertIs(v["judge"]["binding"], False)
        self.assertEqual(v["round_judged"], 1)
        self.assertEqual(v["label"], "ADVISORY — judged by gemini (a contestant):")
        self.assertTrue(v["display"].startswith(v["label"]))
        self.assertIn("VERDICT: AGREE", v["display"])
        self.assertTrue(judge_mod.validate_judge_verdict(v))

    def test_binding_verdict_is_labeled_binding(self):
        v = self.panel.panel_judge("q?", judge_rounds(), binding=True)
        self.assertEqual(v["status"], "ok")
        self.assertIs(v["judge"]["binding"], True)
        self.assertTrue(v["label"].startswith("BINDING — judged by gemini (a contestant):"))

    def test_judge_favoring_its_own_seat_is_recorded(self):
        # JUDGESELF makes the fake's ruling name only gemini in
        # SUPPORT: the self-preference fact is recorded on the
        # verdict, not patched away — the track record is the point.
        v = self.panel.panel_judge("JUDGESELF q?", judge_rounds())
        self.assertEqual(v["status"], "ok")
        self.assertEqual(v["support"], ["gemini"])
        self.assertIs(v["favored_own_answer"], True)

    def test_garbage_reply_is_no_ruling_not_a_verdict(self):
        v = self.panel.panel_judge("JUDGEGARBAGE q?", judge_rounds())
        self.assertEqual(v["status"], "no_ruling")
        self.assertIsNone(v["agreement"])
        self.assertTrue(v["raw_answer_sha256"])
        self.assertTrue(v["display"].startswith("ADVISORY — judged by gemini (a contestant):"))

    def test_verdict_joins_the_record_beside_the_vote(self):
        # The record is the join point: Muse's vote stays in `votes`,
        # untouched, and the seat's verdict lands in `judge_verdicts`.
        record = judge_mod.new_panel_record("Are bananas berries?", run_id="join1")
        for entry in judge_rounds():
            judge_mod.add_round(record, entry["answers"])
        judge_mod.add_vote(record, "claude", True, "botany is clear")
        verdict = judge_mod.run_judge(self.panel, record["question"], record["rounds"])
        self.assertEqual(verdict["status"], "ok")
        judge_mod.attach_judge_verdict(record, verdict)
        self.assertEqual(len(record["votes"]), 1)
        self.assertEqual(record["votes"][0]["voter"], "claude")
        self.assertEqual(len(record["judge_verdicts"]), 1)
        self.assertEqual(record["judge_verdicts"][0]["judge"]["seat"], "gemini")
        # An unlabeled object cannot enter a record quietly.
        with self.assertRaises(ValueError):
            judge_mod.attach_judge_verdict(record, {"status": "ok"})


class JudgeNotImplicitTests(unittest.TestCase):
    """Decision 4's letter, pinned: the judge runs only when
    panel_judge is called. The ordinary ask paths and panel_status
    must never invoke it — no judging happens as a side effect."""

    def setUp(self):
        patcher = unittest.mock.patch.dict(
            os.environ, {"PANEL_CREDENTIALS": EMPTY_CONF})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.panel = Panel(fake_config())

    def test_ordinary_asks_never_invoke_the_judge(self):
        with unittest.mock.patch.object(
            judge_mod, "run_judge", wraps=judge_mod.run_judge
        ) as spy:
            self.panel.ask_gemini("banana")
            self.panel.ask_chatgpt("banana")
            self.panel.ask_perplexity("banana")
            self.panel.panel_status()
            self.assertEqual(spy.call_count, 0)
            # And the positive half: one explicit panel_judge call is
            # exactly one judge ask — not a loop, not per-round.
            self.panel.panel_judge("q?", judge_rounds())
            self.assertEqual(spy.call_count, 1)


class JudgeCliTests(unittest.TestCase):
    """The `judge` CLI verb on a record file: exit 0 on a ruling, 1
    on no ruling, 2 on a record that cannot be read as a record —
    and the labeled verdict on stdout."""

    def _write_config(self):
        path = os.path.join(tempfile.mkdtemp(), "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(fake_config(), fh)
        return path

    def _write_record(self, question):
        record = judge_mod.new_panel_record(question, run_id="cli1")
        for entry in judge_rounds():
            judge_mod.add_round(record, entry["answers"])
        path = os.path.join(tempfile.mkdtemp(), "record.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(record, fh)
        return path

    def _run_judge_cli(self, record_path):
        env = dict(os.environ)
        env["PANEL_CONFIG"] = self._write_config()
        env["PANEL_CREDENTIALS"] = EMPTY_CONF
        return subprocess.run(
            [sys.executable, os.path.join(REPO, "panel.py"), "judge", record_path],
            capture_output=True, text=True, timeout=120, env=env,
        )

    def test_cli_judge_ruling_exits_zero_with_label(self):
        proc = self._run_judge_cli(self._write_record("Are bananas berries?"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ADVISORY — judged by gemini (a contestant):", proc.stdout)
        self.assertIn("VERDICT: AGREE", proc.stdout)

    def test_cli_judge_no_ruling_exits_one(self):
        proc = self._run_judge_cli(self._write_record("JUDGEGARBAGE q?"))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no ruling", proc.stdout)

    def test_cli_judge_bad_record_exits_two(self):
        path = os.path.join(tempfile.mkdtemp(), "record.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"not": "a record"}, fh)
        proc = self._run_judge_cli(path)
        self.assertEqual(proc.returncode, 2)


class TokenCrunchEngineTests(unittest.TestCase):
    """The TokenCrunch adapter: honest status vocabulary and the
    Node-driven compress/verify round trip. The ready-path tests need
    a real Node on PATH (every install has one — the other engines'
    servers are Node too); they skip cleanly where it is absent."""

    def setUp(self):
        from the_operator.switchboard.tokencrunch_engine import TokenCrunchEngine

        self.cls = TokenCrunchEngine

    def _engine(self, cfg=None):
        return self.cls(cfg or {}, lambda msg: None)

    def test_status_unavailable_without_node(self):
        # With no node discoverable and none configured, the adapter
        # must say unavailable and name the missing piece — never
        # ready, never a bare error.
        with mock.patch(
            "the_operator.switchboard.tokencrunch_engine.shutil.which",
            return_value=None,
        ):
            st = self._engine().status()
        self.assertEqual(st["engine"], "tokencrunch")
        self.assertEqual(st["state"], "unavailable")
        self.assertIn("node", st["detail"])

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_status_ready_and_gate_ids_pinned(self):
        eng = self._engine()
        try:
            st = eng.status()
            self.assertEqual(st["state"], "ready", st["detail"])
            self.assertIn("toon/headroom/pipeline", st["detail"])
        finally:
            eng.close()

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_compress_verify_round_trip_and_tamper(self):
        eng = self._engine()
        try:
            text = (
                '{"users":[{"id":1,"name":"user1","active":true},'
                '{"id":2,"name":"user2","active":false},'
                '{"id":3,"name":"user3","active":true}]}'
            )
            res = eng.compress(text, mode="pipeline")
            self.assertEqual(res["status"], "ok", res.get("error"))
            self.assertEqual(res["record"]["status"], "OK")
            self.assertLess(res["record"]["out_tokens"], res["record"]["in_tokens"])
            ver = eng.verify("pipeline", text, res["output"])
            self.assertEqual(ver["status"], "ok")
            self.assertTrue(ver["valid"], ver.get("detail"))
            bad = eng.verify("pipeline", text, res["output"].replace("user1", "user9"))
            self.assertFalse(bad["valid"])
        finally:
            eng.close()

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_no_gain_is_a_verdict_not_an_error(self):
        # Prose input: the engine's honest NO-GAIN must surface as a
        # status-ok call carrying the NO-GAIN record and no output —
        # the adapter must not dress it up as a failure or a result.
        eng = self._engine()
        try:
            res = eng.compress("just some prose, not json", mode="toon")
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["record"]["status"], "NO-GAIN")
            self.assertIsNone(res["output"])
        finally:
            eng.close()

    def test_panel_status_carries_tokencrunch_entry(self):
        cfg = {
            "gemini": {"enabled": False},
            "chatgpt": {"enabled": False},
            "perplexity": {"enabled": False},
            "tokencrunch": {"enabled": False},
        }
        panel = Panel(config=cfg)
        try:
            out = panel.panel_status()
            self.assertIn("tokencrunch", out)
            self.assertEqual(out["tokencrunch"]["state"], "unavailable")
            self.assertEqual(out["tokencrunch"]["detail"], "disabled in config")
        finally:
            panel.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
