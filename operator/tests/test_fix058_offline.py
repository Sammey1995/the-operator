#!/usr/bin/env python3
"""FIX-058 regressions (Dec 17, 2026): Marionette recovery.

Scripted fake sockets only — no Firefox, no network. Each test pins a
proven probe shape from heartbeat-evidence/2026-12-17-1204/e-operator.md:
failed-open caching, hello/EOF socket retention, framing desync
re-sending side-effectful commands, per-recv (not deadline) timeouts,
discarded error codes, cascades aborting on a present-but-failing
element, transport death swallowed as an empty page, loose reply shapes.
"""
import json
import os
import socket
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator.switchboard import marionette_session as ms  # noqa: E402
from the_operator.switchboard.marionette_session import (  # noqa: E402
    ELEMENT_KEY, MarionetteClient, MarionetteError, MarionetteSession,
    MarionetteUnavailable)

HELLO = {"applicationType": "gecko", "marionetteProtocol": 3}


def frame(obj):
    payload = json.dumps(obj).encode()
    return str(len(payload)).encode() + b":" + payload


class FakeSock:
    """One scripted connection. handler(name, params, cmd_id) returns a
    reply object, raw bytes, or b'' for EOF. ``sent`` records commands
    so tests can prove a command was NOT re-sent."""

    def __init__(self, handler, hello=HELLO, trickle=None):
        self.handler, self.sent, self.closed = handler, [], False
        self.buf = frame(hello) if hello is not None else b""
        self.trickle = trickle  # (chunk_size, delay_s) for deadline tests
        self.timeouts = []

    def settimeout(self, t):
        self.timeouts.append(t)

    def sendall(self, data):
        _len, payload = data.split(b":", 1)
        _type, cmd_id, name, params = json.loads(payload)
        self.sent.append(name)
        reply = self.handler(name, params or {}, cmd_id)
        if reply is None:
            return
        self.buf += reply if isinstance(reply, bytes) else frame(reply)

    def recv(self, n):
        if not self.buf:
            return b""
        if self.trickle:
            size, delay = self.trickle
            time.sleep(delay)
            out, self.buf = self.buf[:size], self.buf[size:]
            return out
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        self.closed = True


def ok_handler(results=None, errors=None):
    results, errors = results or {}, errors or {}

    def handle(name, params, cmd_id):
        if name in errors:
            code, message = errors[name]
            return [1, cmd_id, {"error": code, "message": message}, None]
        if name == "WebDriver:NewSession":
            return [1, cmd_id, None, {"sessionId": "s1", "capabilities": {}}]
        value = results.get(name)
        return [1, cmd_id, None, value(params) if callable(value) else value]
    return handle


class Harness(unittest.TestCase):
    def connect_to(self, socks):
        """Each create_connection pops the next scripted socket."""
        queue = list(socks)
        patcher = mock.patch.object(
            ms.socket, "create_connection",
            side_effect=lambda addr, timeout=None: queue.pop(0))
        patcher.start()
        self.addCleanup(patcher.stop)
        return queue


class CacheRecoveryTests(Harness):
    def test_failed_open_not_cached_either_consumer(self):
        from the_operator.switchboard.gemini_marionette import MarionetteGeminiSession
        from the_operator.switchboard.perplexity_marionette import PerplexityMarionetteSession

        class Flaky:
            def __init__(self, fail):
                self.fail, self.closed = fail, False

            def open(self):
                if self.fail:
                    raise MarionetteError("maximum active sessions")
                return self

            def close(self):
                self.closed = True

        for cls in (PerplexityMarionetteSession, MarionetteGeminiSession):
            made = [Flaky(True), Flaky(False)]
            seat = cls(cfg={}, log=lambda m: None,
                       session_factory=lambda: made.pop(0))
            with self.assertRaises(MarionetteError):
                seat._ensure_session()
            self.assertIsNone(seat._session, cls.__name__)
            good = seat._ensure_session()  # recovery without restart
            self.assertIs(seat._ensure_session(), good)

    def test_session_down_then_up_sends_newsession(self):
        refused = FakeSock(ok_handler(errors={
            "WebDriver:NewSession": ("session not created", "Maximum number of active sessions")}))
        healthy = FakeSock(ok_handler({"WebDriver:Navigate": {"value": None}}))
        self.connect_to([refused, healthy])
        session = MarionetteSession(timeout_s=5)
        with self.assertRaises(MarionetteError):
            session.open()
        self.assertTrue(refused.closed)
        session.goto("https://example.com/")  # must NewSession first, never session-less
        self.assertEqual(healthy.sent, ["WebDriver:NewSession", "WebDriver:Navigate"])

    def test_invalid_session_reopens_once(self):
        state = {"stale": True}

        def handler(name, params, cmd_id):
            if name == "WebDriver:NewSession":
                return [1, cmd_id, None, {"sessionId": "s", "capabilities": {}}]
            if state["stale"]:
                state["stale"] = False
                return [1, cmd_id, {"error": "invalid session id", "message": "gone"}, None]
            return [1, cmd_id, None, {"value": "https://x/"}]
        first, second = FakeSock(handler), FakeSock(handler)
        self.connect_to([first, second])
        session = MarionetteSession(timeout_s=5)
        session.open()
        self.assertEqual(session.url(), "https://x/")
        self.assertEqual(second.sent, ["WebDriver:NewSession", "WebDriver:GetCurrentURL"])

    def test_open_idempotent(self):
        sock = FakeSock(ok_handler())
        self.connect_to([sock])
        session = MarionetteSession(timeout_s=5)
        session.open(); session.open()
        self.assertEqual(sock.sent, ["WebDriver:NewSession"])


class TransportTests(Harness):
    def test_hello_failures_clear_socket_and_retry_reconnects(self):
        for hello in (None, {"marionetteProtocol": 999, "applicationType": "toaster"}):
            bad, good = FakeSock(ok_handler(), hello=hello), FakeSock(ok_handler())
            self.connect_to([bad, good])
            client = MarionetteClient(timeout_s=5)
            with self.assertRaises(MarionetteError):
                client.connect()
            self.assertIsNone(client._sock)
            self.assertEqual(client.connect(), HELLO)

    def test_eof_clears_socket(self):
        sock = FakeSock(lambda n, p, i: b"")
        self.connect_to([sock])
        client = MarionetteClient(timeout_s=5)
        with self.assertRaises(MarionetteUnavailable):
            client.command("WebDriver:GetTitle")
        self.assertIsNone(client._sock)

    def test_malformed_frame_is_transport_death_and_never_resends(self):
        for garbage in (b"garbage:{}", b"-5:hello", b"999999999999:x",
                        b"x" * 40, b"4:notj"):
            sock = FakeSock(lambda n, p, i, g=garbage: g)
            self.connect_to([sock])
            client = MarionetteClient(timeout_s=5)
            with self.assertRaises(MarionetteUnavailable, msg=garbage[:20]):
                client.command("WebDriver:ElementClick", {"id": "submit"})
            self.assertIsNone(client._sock)
            self.assertEqual(sock.sent, ["WebDriver:ElementClick"])  # once, ever

    def test_reply_shape_floors(self):
        for reply in (lambda i: [99, i, None, "x"], lambda i: [0, i, None, "x"],
                      lambda i: [1, True, None, "x"], lambda i: [1, 1.0, None, "x"]):
            sock = FakeSock(lambda n, p, i, r=reply: r(i))
            self.connect_to([sock])
            with self.assertRaises(MarionetteUnavailable):
                MarionetteClient(timeout_s=5).command("WebDriver:GetTitle")

    def test_stray_replies_bounded(self):
        sock = FakeSock(lambda n, p, i: b"".join(
            frame([1, i + 100 + k, None, "stray"]) for k in range(60)))
        self.connect_to([sock])
        with self.assertRaises(MarionetteUnavailable):
            MarionetteClient(timeout_s=5).command("WebDriver:GetTitle")

    def test_timeout_is_command_deadline_not_per_recv(self):
        # Reply trickles 2 bytes/50ms: a per-recv 0.2s timer would never
        # fire; the command deadline must.
        sock = FakeSock(ok_handler({"WebDriver:GetTitle": {"value": "x" * 60}}),
                        trickle=(2, 0.05))
        sock.buf = frame(HELLO)  # hello also trickles; connect first untimed-ish
        self.connect_to([sock])
        client = MarionetteClient(timeout_s=10)
        sock.trickle = None
        client.connect()
        sock.trickle = (2, 0.05)
        started = time.monotonic()
        with self.assertRaises(MarionetteError):
            client.command("WebDriver:GetTitle", timeout_s=0.2)
        self.assertLess(time.monotonic() - started, 0.6)

    def test_deletesession_short_budget(self):
        sock = FakeSock(ok_handler())
        self.connect_to([sock])
        session = MarionetteSession(timeout_s=120)
        session.open(); session.close()
        self.assertTrue(any(t <= 5.0 for t in sock.timeouts), sock.timeouts)


class ErrorCodeAndCascadeTests(Harness):
    def session_with(self, handler):
        sock = FakeSock(handler)
        self.connect_to([sock])
        session = MarionetteSession(timeout_s=5)
        session.open()
        return session, sock

    def test_code_carried_and_classified_not_prose(self):
        session, _ = self.session_with(ok_handler(errors={
            "WebDriver:FindElements": ("no such element", "Unable to locate element: #ask")}))
        self.assertEqual(session.find_elements("#ask"), [])
        session, _ = self.session_with(ok_handler(errors={
            "WebDriver:FindElements": ("invalid selector", "no such element syntax")}))
        with self.assertRaises(MarionetteError) as ctx:
            session.find_elements("##bad")
        self.assertEqual(ctx.exception.code, "invalid selector")

    def test_cascade_falls_through_present_but_failing(self):
        def handler(name, params, cmd_id):
            if name == "WebDriver:NewSession":
                return [1, cmd_id, None, {"sessionId": "s"}]
            if name == "WebDriver:FindElements":
                return [1, cmd_id, None, [{ELEMENT_KEY: "bad" if params["value"] == "#a" else "good"}]]
            if params.get("id") == "bad":
                return [1, cmd_id, {"error": "element not interactable", "message": "hidden"}, None]
            return [1, cmd_id, None, {"value": None}]
        for act in (lambda s: s.click_first(("#a", "#b")),
                    lambda s: s.type_first(("#a", "#b"), "hi"),
                    lambda s: s.press_enter(("#a", "#b"))):
            session, _ = self.session_with(handler)
            self.assertTrue(act(session))

    def test_cascade_all_failing_surfaces_last_error_absent_is_false(self):
        session, _ = self.session_with(ok_handler(
            {"WebDriver:FindElements": [{ELEMENT_KEY: "e"}]},
            errors={"WebDriver:ElementClick": ("element not interactable", "hidden")}))
        with self.assertRaises(MarionetteError):
            session.click_first(("#a",))
        session, _ = self.session_with(ok_handler({"WebDriver:FindElements": []}))
        self.assertFalse(session.click_first(("#a",)))

    def test_transport_death_propagates_from_accessors(self):
        session, sock = self.session_with(ok_handler())
        sock.handler = lambda n, p, i: b""  # EOF from now on
        for fetch in (session.url, session.title, session.text,
                      session.screenshot_b64, lambda: session.click_button("Sign in")):
            session.client._sock = sock  # re-arm the corpse for each accessor
            session.session_id = "s1"
            with self.assertRaises(MarionetteUnavailable):
                fetch()

    def test_accessor_shape_floors(self):
        session, _ = self.session_with(ok_handler({"WebDriver:GetCurrentURL": {"odd": 1}}))
        self.assertEqual(session.url(), "")
        session, _ = self.session_with(ok_handler({"WebDriver:FindElements": {"x": 1}}))
        with self.assertRaises(MarionetteError):
            session.find_elements("#a")
        session, _ = self.session_with(ok_handler(
            {"WebDriver:FindElements": [{ELEMENT_KEY: 7}, {ELEMENT_KEY: "ok"}]}))
        self.assertEqual(session.find_elements("#a"), ["ok"])


if __name__ == "__main__":
    unittest.main()
