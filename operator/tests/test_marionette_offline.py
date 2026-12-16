#!/usr/bin/env python3
"""Offline tests for the Firefox/Marionette backend (Dec 14, 2026).

Run with the rest of the suite:
  python3 -m unittest discover -s operator/tests -v
or alone:
  python3 operator/tests/test_marionette_offline.py

Everything here is hermetic: the protocol tests run the real
MarionetteClient against a scripted fake Marionette server on a local
socket (no Firefox, no network beyond loopback), the Perplexity session
tests drive a stub page session, and the engine tests substitute a fake
Marionette session class. What these tests pin:

- the wire framing (length-prefixed JSON) survives replies split across
  TCP segments and replies coalesced into one segment;
- Firefox's scalar {"value": ...} wrapping is unwrapped, and only that
  exact shape is;
- server errors surface as MarionetteError with the server's own words,
  and a dead/absent endpoint surfaces as MarionetteUnavailable — the
  backend's own vocabulary, never the Chromium launch-death signature;
- the Perplexity ask loop only accepts an answer that is finished AND
  stable across consecutive reads, and maps wall/challenge/no-composer
  pages to the honest signals;
- the engine's backend selection defaults to "mcp" (the incumbent
  behavior) in code, in DEFAULT_CONFIG, and in config.example.json.
"""

import json
import os
import socket
import sys
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path, exactly
# as test_offline.py does (REPO's operator/ folder would shadow it).
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package)
from the_operator.panel import DEFAULT_CONFIG  # noqa: E402
from the_operator.switchboard import perplexity_engine  # noqa: E402
from the_operator.switchboard.marionette_session import (  # noqa: E402
    ELEMENT_KEY,
    ENTER_KEY,
    MarionetteClient,
    MarionetteError,
    MarionetteSession,
    MarionetteUnavailable,
)
from the_operator.switchboard.perplexity_marionette import (  # noqa: E402
    PerplexityAccessBlockedError,
    PerplexityMarionetteChallenge,
    PerplexityMarionetteNeedsSignin,
    PerplexityMarionetteSession,
)

QUIET = lambda msg: None  # noqa: E731 - tests keep the log silent


# ---------------------------------------------------------------------------
# A scripted fake Marionette server (real sockets, no Firefox).
# ---------------------------------------------------------------------------

def _frame(obj):
    payload = json.dumps(obj).encode("utf-8")
    return str(len(payload)).encode("ascii") + b":" + payload


class _FrameReader:
    """The server's half of the framing: buffer bytes, split on the
    first colon, read exactly <length> bytes (same rule as the client,
    reimplemented here so the fake does not share a bug with the code
    under test)."""

    def __init__(self, conn):
        self.conn = conn
        self.buf = b""

    def read(self):
        while True:
            if b":" in self.buf:
                len_str, rest = self.buf.split(b":", 1)
                length = int(len_str)
                if len(rest) >= length:
                    payload, self.buf = rest[:length], rest[length:]
                    return json.loads(payload.decode("utf-8"))
            chunk = self.conn.recv(65536)
            if not chunk:
                return None
            self.buf += chunk


class FakeMarionetteServer:
    """Speaks just enough Marionette for the client/session tests.

    Scripting knobs (set before or between commands):
      url, title        — what GetCurrentURL / GetTitle report
      elements          — {selector: [element-id, ...]} for FindElements
      script_handler    — fn(script, args) -> value for ExecuteScript
      error_commands    — {command name: message} answered with an error
      split_replies     — send every reply frame in two TCP chunks
      stray_first       — precede the first reply with a wrong-id frame
      close_on_command  — drop the connection when the first command lands
    `actions` records (command, params) pairs in arrival order.
    """

    def __init__(self):
        self.url = "about:blank"
        self.title = "Fake Page"
        self.elements = {}
        self.script_handler = lambda script, args: None
        self.error_commands = {}
        self.split_replies = False
        self.stray_first = False
        self.close_on_command = False
        self.actions = []
        self._stray_sent = False
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(4)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self):
        try:
            self._listener.close()
        except OSError:
            pass

    def _serve(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _send(self, conn, obj):
        data = _frame(obj)
        if self.split_replies and len(data) > 4:
            cut = len(data) // 2
            conn.sendall(data[:cut])
            import time as _time
            _time.sleep(0.05)
            conn.sendall(data[cut:])
        else:
            conn.sendall(data)

    def _handle(self, conn):
        try:
            self._send(conn, {"applicationType": "gecko", "marionetteProtocol": 3})
            reader = _FrameReader(conn)
            while True:
                msg = reader.read()
                if msg is None:
                    return
                _type, cmd_id, name, params = msg
                params = params or {}
                if self.close_on_command:
                    return
                self.actions.append((name, params))
                if name in self.error_commands:
                    reply = [1, cmd_id, {"error": "no such element", "message": self.error_commands[name]}, None]
                else:
                    reply = [1, cmd_id, None, self._result(name, params)]
                if self.stray_first and not self._stray_sent:
                    self._stray_sent = True
                    self._send(conn, [1, cmd_id + 9999, None, {"value": "stray"}])
                self._send(conn, reply)
        except (OSError, ValueError):
            return
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _result(self, name, params):
        # Mimic Firefox 161's shapes: scalar results wrapped in
        # {"value": ...}; the session object and element references raw.
        if name == "WebDriver:NewSession":
            return {"sessionId": "fake-session-1", "capabilities": {}}
        if name == "WebDriver:Navigate":
            self.url = params.get("url", self.url)
            return {"value": None}
        if name == "WebDriver:GetCurrentURL":
            return {"value": self.url}
        if name == "WebDriver:GetTitle":
            return {"value": self.title}
        if name == "WebDriver:ExecuteScript":
            return {"value": self.script_handler(params.get("script", ""), params.get("args", []))}
        if name == "WebDriver:FindElements":
            ids = self.elements.get(params.get("value", ""), [])
            return [{ELEMENT_KEY: i} for i in ids]
        if name == "WebDriver:FindElement":
            ids = self.elements.get(params.get("value", ""), [])
            if ids:
                return {ELEMENT_KEY: ids[0]}
            return {"value": None}
        if name == "WebDriver:TakeScreenshot":
            return {"value": "aGVsbG8="}
        return {"value": None}


class MarionetteClientTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeMarionetteServer()
        self.addCleanup(self.server.stop)

    def client(self, **kw):
        kw.setdefault("timeout_s", 5)
        return MarionetteClient(host="127.0.0.1", port=self.server.port, log=QUIET, **kw)

    def test_hello_and_scalar_unwrap(self):
        client = self.client()
        hello = client.connect()
        self.assertEqual(hello["marionetteProtocol"], 3)
        session = client.command("WebDriver:NewSession", {"capabilities": {}})
        # The session object is NOT value-wrapped and must pass through.
        self.assertEqual(session["sessionId"], "fake-session-1")
        client.command("WebDriver:Navigate", {"url": "https://example.com/"})
        # Scalars ARE wrapped by the server and must be unwrapped.
        self.assertEqual(client.command("WebDriver:GetCurrentURL"), "https://example.com/")
        self.assertEqual(client.command("WebDriver:GetTitle"), "Fake Page")
        client.close()

    def test_split_replies_still_parse(self):
        self.server.split_replies = True
        client = self.client()
        client.connect()
        self.assertEqual(client.command("WebDriver:GetTitle"), "Fake Page")
        client.close()

    def test_stray_reply_id_is_ignored(self):
        self.server.stray_first = True
        client = self.client()
        client.connect()
        self.assertEqual(client.command("WebDriver:GetTitle"), "Fake Page")
        client.close()

    def test_server_error_carries_its_message(self):
        self.server.error_commands["WebDriver:FindElement"] = "No element found for selector"
        client = self.client()
        client.connect()
        with self.assertRaises(MarionetteError) as ctx:
            client.command("WebDriver:FindElement", {"using": "css selector", "value": "#nope"})
        self.assertIn("No element found for selector", str(ctx.exception))
        # A command error is NOT a transport failure.
        self.assertNotIsInstance(ctx.exception, MarionetteUnavailable)
        client.close()

    def test_no_listener_is_unavailable(self):
        # A port nothing listens on: bind one, close it, use it.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        dead_port = sock.getsockname()[1]
        sock.close()
        client = MarionetteClient(host="127.0.0.1", port=dead_port, timeout_s=2, log=QUIET)
        with self.assertRaises(MarionetteUnavailable):
            client.connect()

    def test_connection_drop_is_unavailable(self):
        self.server.close_on_command = True
        client = self.client()
        client.connect()
        with self.assertRaises(MarionetteUnavailable):
            client.command("WebDriver:GetTitle")
        client.close()


class _ChunkSocket:
    """A recv()-only socket stand-in fed scripted chunks, for framing
    tests that must control TCP segmentation exactly."""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._pending = b""

    def recv(self, n):
        while not self._pending and self._chunks:
            self._pending = self._chunks.pop(0)
        out, self._pending = self._pending[:n], self._pending[n:]
        return out


class MarionetteFramingTests(unittest.TestCase):
    def _client_with(self, chunks):
        client = MarionetteClient(host="127.0.0.1", port=1, timeout_s=2, log=QUIET)
        client._sock = _ChunkSocket(chunks)
        return client

    def test_frame_split_across_many_chunks(self):
        frame = _frame([1, 1, None, {"value": "hello"}])
        chunks = [frame[i:i + 3] for i in range(0, len(frame), 3)]
        client = self._client_with(chunks)
        self.assertEqual(client._read_frame(), [1, 1, None, {"value": "hello"}])

    def test_two_frames_coalesced_in_one_chunk(self):
        two = _frame([1, 1, None, {"value": "a"}]) + _frame([1, 2, None, {"value": "b"}])
        client = self._client_with([two])
        self.assertEqual(client._read_frame()[3], {"value": "a"})
        # The second frame must come from the buffer, not the socket
        # (the socket is now empty and would return b'' = EOF).
        self.assertEqual(client._read_frame()[3], {"value": "b"})

    def test_colons_inside_payload_do_not_break_framing(self):
        frame = _frame([1, 1, None, {"value": "https://example.com:8080/a:b"}])
        client = self._client_with([frame])
        self.assertEqual(client._read_frame()[3]["value"], "https://example.com:8080/a:b")


class MarionetteSessionTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeMarionetteServer()
        self.addCleanup(self.server.stop)
        self.server.elements = {"#ask-input": ["el-ask"], "textarea": ["el-ask"]}

    def session(self):
        return MarionetteSession(host="127.0.0.1", port=self.server.port, timeout_s=5, log=QUIET)

    def test_open_goto_accessors(self):
        def handler(script, args):
            if "innerText" in script:
                return "page body text"
            return None

        self.server.script_handler = handler
        with self.session() as session:
            self.assertEqual(session.session_id, "fake-session-1")
            session.goto("https://example.com/")
            self.assertEqual(session.url(), "https://example.com/")
            self.assertEqual(session.title(), "Fake Page")
            self.assertEqual(session.text(), "page body text")
        # close() deleted the session on the way out.
        self.assertIn("WebDriver:DeleteSession", [name for name, _ in self.server.actions])

    def test_find_and_type_first(self):
        with self.session() as session:
            self.assertEqual(session.find_element("#ask-input"), "el-ask")
            self.assertIsNone(session.find_element("#missing"))
            self.assertTrue(session.type_first(("#missing", "#ask-input"), "what is up?"))
            self.assertFalse(session.type_first(("#missing",), "nobody home"))
        names = [name for name, _ in self.server.actions]
        self.assertIn("WebDriver:ElementClick", names)
        self.assertIn("WebDriver:ElementClear", names)
        sent = [p for n, p in self.server.actions if n == "WebDriver:ElementSendKeys"]
        self.assertTrue(any(p.get("text") == "what is up?" for p in sent))

    def test_press_enter_sends_the_enter_key(self):
        with self.session() as session:
            self.assertTrue(session.press_enter(("#ask-input",)))
        sent = [p for n, p in self.server.actions if n == "WebDriver:ElementSendKeys"]
        self.assertTrue(any(p.get("text") == ENTER_KEY for p in sent))

    def test_click_button_uses_js_text_click(self):
        self.server.script_handler = lambda script, args: args and args[0] == "Submit"
        with self.session() as session:
            self.assertTrue(session.click_button("Submit"))
            self.assertFalse(session.click_button("Nonexistent label"))

    def test_accessors_degrade_to_empty_on_command_error(self):
        self.server.error_commands["WebDriver:GetCurrentURL"] = "browser went away"
        with self.session() as session:
            self.assertEqual(session.url(), "")


# ---------------------------------------------------------------------------
# Perplexity session tests against a stub page session (no sockets).
# ---------------------------------------------------------------------------

class StubPageSession:
    """The narrow session interface PerplexityMarionetteSession uses,
    scripted: `extracts` is a queue of extraction results (the last one
    repeats), `state` is the page-state result, `present` the set of
    selectors that 'exist'."""

    def __init__(self, extracts=(), state=None, present=("#ask-input",), text=""):
        self.extracts = list(extracts) or [{"answer": "", "sources": [], "url": "https://www.perplexity.ai/", "generating": False}]
        self.state = state or {"challenge": False, "loginVisible": False, "accountVisible": False, "url": "https://www.perplexity.ai/"}
        self.present = set(present)
        self._text = text
        self.typed = []
        self.entered = 0
        self.clicked = []
        self.visited = []
        self.closed = False
        # Composer simulation for the verify-before-submit flow:
        # box_text is what the ask box currently holds. Delivery is
        # scripted by route: insert_works says the one-shot
        # insertText event lands; per_char_works says per-character
        # SendKeys lands. submit_button says the page has a clickable
        # Submit button.
        self.box_text = ""
        self.insert_works = True
        self.per_char_works = True
        self.submit_button = False

    def open(self):
        return self

    def close(self):
        self.closed = True

    def goto(self, url):
        self.visited.append(url)

    def url(self):
        return self.visited[-1] if self.visited else ""

    def text(self):
        return self._text

    def evaluate(self, script, *args):
        # The Perplexity session issues four scripts: the composer
        # read/repair pair (mx-composer-* markers), the answer
        # extraction (mentions .prose) and the page-state read
        # (mentions loginVisible). Dispatch on those markers.
        if "mx-composer-text" in script:
            return self.box_text
        if "mx-composer-insert" in script:
            if self.insert_works:
                self.box_text = args[0]
            return True
        if "prose" in script:
            if len(self.extracts) > 1:
                return self.extracts.pop(0)
            return self.extracts[0]
        if "loginVisible" in script:
            return self.state
        return None

    def find_element(self, selector):
        return "el" if selector in self.present else None

    def type_first(self, selectors, text):
        if any(s in self.present for s in selectors):
            self.typed.append(text)
            # The raced delivery: only the first character survives.
            self.box_text = text[:1] if self.mangle_typing else text
            return True
        return False

    def press_enter(self, selectors):
        self.entered += 1
        return any(s in self.present for s in selectors)

    def click_first(self, selectors):
        self.clicked.extend(selectors)
        if any(s in self.present for s in selectors):
            return True
        return self.submit_button and any("Submit" in s for s in selectors)

    def click(self, element_id):
        pass

    def send_keys(self, element_id, text):
        # The clear chord (Ctrl+A + Backspace, with the WebDriver
        # modifier/release codes) empties the box; single characters
        # append when the per-character route works.
        if "\ue003" in text:
            self.box_text = ""
        elif self.per_char_works:
            self.box_text += text

    def wait(self, ms):
        pass


def _mx_session(stub, **cfg):
    cfg.setdefault("poll_s", 0)
    cfg.setdefault("stable_polls", 2)
    # The wall cases must not wait out the production ask-box patience.
    cfg.setdefault("box_wait_s", 0.2)
    cfg.setdefault("probe_wait_s", 0.2)
    return PerplexityMarionetteSession(cfg, QUIET, session_factory=lambda: stub)


class PerplexityMarionetteSessionTests(unittest.TestCase):
    SEARCH_URL = "https://www.perplexity.ai/search/what-is-the-capital-abc123"

    def test_ask_returns_finished_stable_answer(self):
        final = {"answer": "Paris is the capital of France.", "sources": ["https://example.com/paris"],
                 "url": self.SEARCH_URL, "generating": False}
        stub = StubPageSession(extracts=[
            {"answer": "", "sources": [], "url": "https://www.perplexity.ai/", "generating": False},
            {"answer": "Paris is the cap", "sources": [], "url": self.SEARCH_URL, "generating": True},
            final, final, final, final,
        ])
        answer, thread, sources = _mx_session(stub).ask("What is the capital of France?", timeout_s=30)
        self.assertEqual(answer, "Paris is the capital of France.")
        self.assertEqual(thread, self.SEARCH_URL)
        self.assertEqual(sources, ["https://example.com/paris"])
        self.assertEqual(stub.box_text, "What is the capital of France?")
        self.assertEqual(stub.entered, 1)

    def test_ask_never_accepts_a_still_generating_answer(self):
        growing = {"answer": "partial", "sources": [], "url": self.SEARCH_URL, "generating": True}
        stub = StubPageSession(extracts=[growing])
        with self.assertRaises(MarionetteError) as ctx:
            _mx_session(stub).ask("q", timeout_s=0.3)
        self.assertIn("did not finish", str(ctx.exception))

    def test_challenge_during_ask(self):
        stub = StubPageSession(state={"challenge": True, "loginVisible": False, "accountVisible": False, "url": "https://www.perplexity.ai/"})
        with self.assertRaises(PerplexityMarionetteChallenge):
            _mx_session(stub).ask("q", timeout_s=10)

    def test_login_wall_is_needs_signin(self):
        stub = StubPageSession(present=(), state={"challenge": False, "loginVisible": True, "accountVisible": False, "url": "https://www.perplexity.ai/"})
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            _mx_session(stub).ask("q", timeout_s=10)

    def test_missing_ask_box_without_wall_is_a_structure_error(self):
        stub = StubPageSession(present=())
        with self.assertRaises(MarionetteError) as ctx:
            _mx_session(stub).ask("q", timeout_s=10)
        self.assertIn("not found", str(ctx.exception))

    def test_thread_without_composer_is_needs_signin(self):
        stub = StubPageSession(present=())
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            _mx_session(stub).ask("follow up", thread=self.SEARCH_URL, timeout_s=10)

    def test_ask_repairs_a_raced_composer_before_submitting(self):
        # The Dec 14 live failure: the rich-text composer dropped
        # bulk-delivered text (the ask that went out was "W"). Here
        # the one-shot insert event does not take either, and the
        # per-character fallback must deliver the full prompt before
        # anything is submitted — via the Submit button, not Enter.
        final = {"answer": "Tokyo is the capital of Japan.", "sources": [],
                 "url": "https://www.perplexity.ai/session/uuid-1", "generating": False}
        stub = StubPageSession(extracts=[final, final, final])
        stub.insert_works = False
        stub.submit_button = True
        answer, thread, _sources = _mx_session(stub).ask("What is the capital of Japan?", timeout_s=30)
        self.assertEqual(answer, "Tokyo is the capital of Japan.")
        self.assertEqual(stub.box_text, "What is the capital of Japan?")
        self.assertEqual(stub.entered, 0)
        # Anonymous /session/ URLs are thread URLs too.
        self.assertEqual(thread, "https://www.perplexity.ai/session/uuid-1")

    def test_ask_refuses_when_composer_will_not_hold_the_prompt(self):
        stub = StubPageSession()
        stub.insert_works = False
        stub.per_char_works = False
        with self.assertRaises(MarionetteError) as ctx:
            _mx_session(stub).ask("What is the capital of Japan?", timeout_s=10)
        self.assertIn("did not accept", str(ctx.exception))
        # Nothing was submitted: no Enter was pressed.
        self.assertEqual(stub.entered, 0)

    def test_probe_ready_signed_in(self):
        signed = StubPageSession(state={"challenge": False, "loginVisible": False, "accountVisible": True, "url": "https://www.perplexity.ai/"})
        state, detail = _mx_session(signed).probe()
        self.assertEqual(state, "ready")
        self.assertIn("signed-in", detail)

    def test_probe_signed_out_with_ask_box_is_needs_signin(self):
        # FIX-004 soft-wall pass (Dec 15, 2026): the probe semantics
        # changed on purpose. The old behavior reported this page
        # "ready" ("anonymous asking works") — the lie by omission
        # the reconciled design removes: the profile is
        # DEMONSTRABLY signed out (a Log in control, no positive
        # marker), the ask box is present, and the probe must still
        # say needs_signin, with the raw booleans in the detail.
        anon = StubPageSession(state={"challenge": False, "loginVisible": True, "accountVisible": False, "url": "https://www.perplexity.ai/"})
        state, detail = _mx_session(anon).probe()
        self.assertEqual(state, "needs_signin")
        self.assertIn("signed_in=False", detail)
        self.assertIn("ask_box=True", detail)

    def test_probe_unknown_auth_state_is_an_error_never_ready(self):
        # No positive marker and no negative one: the page did not
        # render enough to tell. Unknown is an error state — the
        # old code called this "ready" on ask-box presence alone.
        blank = StubPageSession(state={"challenge": False, "loginVisible": False, "accountVisible": False, "url": "https://www.perplexity.ai/"})
        state, detail = _mx_session(blank).probe()
        self.assertEqual(state, "error")
        self.assertIn("signed_in=None", detail)

    def test_probe_detects_workspace_nav_as_signed_in(self):
        # Regression pin for the Dec 14 live finding: Perplexity's
        # signed-in workspace home has no avatar element the selector
        # matches, but always renders the workspace sidebar. A probe
        # that only looks for the avatar reports a signed-in profile
        # as anonymous.
        stub = StubPageSession(state={"challenge": False, "loginVisible": False,
                                      "accountVisible": False, "workspaceNav": True,
                                      "url": "https://www.perplexity.ai/"})
        state, detail = _mx_session(stub).probe()
        self.assertEqual(state, "ready")
        self.assertIn("signed-in", detail)

    def test_probe_wall_is_needs_signin(self):
        stub = StubPageSession(present=(), state={"challenge": False, "loginVisible": True, "accountVisible": False, "url": "https://www.perplexity.ai/"})
        state, _detail = _mx_session(stub).probe()
        self.assertEqual(state, "needs_signin")

    def test_probe_unavailable_propagates(self):
        def dead_factory():
            raise MarionetteUnavailable("cannot reach 127.0.0.1:2828")

        session = PerplexityMarionetteSession({}, QUIET, session_factory=dead_factory)
        with self.assertRaises(MarionetteUnavailable):
            session.probe()

    # -- soft-wall screening (FIX-004 remainder, Dec 15, 2026) --------------
    # The Dec 15 live shape: ask box present, prompt submitted, and
    # the "answer" is the sign-up wall text. These tests pin the
    # session-layer enforcement: the wall text is NEVER returned as
    # an answer; what is raised depends on the auth evidence.

    WALL = "Sign up and repeat your request."
    SIGNED_OUT = {"challenge": False, "loginVisible": True, "accountVisible": False, "url": "https://www.perplexity.ai/"}
    SIGNED_IN = {"challenge": False, "loginVisible": False, "accountVisible": True, "url": "https://www.perplexity.ai/"}
    UNKNOWN_AUTH = {"challenge": False, "loginVisible": False, "accountVisible": False, "url": "https://www.perplexity.ai/"}
    PROMPT = "What is the capital of France?"

    def _extract(self, answer, **extra):
        data = {"answer": answer, "sources": [], "url": self.SEARCH_URL,
                "generating": False, "question": self.PROMPT}
        data.update(extra)
        return data

    def test_wall_text_signed_out_is_needs_signin_never_an_answer(self):
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_OUT))
        with self.assertRaises(PerplexityMarionetteNeedsSignin) as ctx:
            _mx_session(stub).ask(self.PROMPT, timeout_s=10)
        # The wall text is quarantined on the exception as evidence.
        self.assertEqual(ctx.exception.wall_text, self.WALL)
        self.assertEqual(ctx.exception.wall_evidence["matched_phrase"],
                         "sign up and repeat your request")

    def test_wall_text_with_dom_gate_signals_is_needs_signin(self):
        stub = StubPageSession(
            extracts=[self._extract(self.WALL, auth_cta=True, answer_chrome=False)],
            state=dict(self.SIGNED_OUT))
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            _mx_session(stub).ask(self.PROMPT, timeout_s=10)

    def test_dom_gate_alone_catches_a_teaser_answer(self):
        # Round-2's false-negative shape: a genuine-looking teaser
        # (far over the text rule's length cap, so the text half is
        # dark) with a sign-in CTA and no answer chrome in the
        # response region, on a signed-out page. The DOM half must
        # carry it — silently storing the teaser as a genuine
        # answer is the worst outcome in the family.
        teaser = ("Paris is the capital of France, and the city has a long "
                  "and storied history stretching back to its founding as "
                  "a Roman settlement on the Seine, with arrondissements, "
                  "museums, and landmarks known around the whole world.")
        self.assertGreater(len(teaser), 200)
        stub = StubPageSession(
            extracts=[self._extract(teaser, auth_cta=True, answer_chrome=False)],
            state=dict(self.SIGNED_OUT))
        with self.assertRaises(PerplexityMarionetteNeedsSignin) as ctx:
            _mx_session(stub).ask(self.PROMPT, timeout_s=10)
        self.assertEqual(ctx.exception.wall_evidence["fired"], "dom")

    def test_wall_text_while_signed_in_is_a_conflict_error(self):
        # Grok's rule: a text match while the page says signed in is
        # an ERROR (the signals contradict), never auth_wall —
        # needs_signin would send the owner to sign in on a profile
        # that is already signed in.
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_IN))
        with self.assertRaises(PerplexityAccessBlockedError) as ctx:
            _mx_session(stub).ask(self.PROMPT, timeout_s=10)
        self.assertEqual(ctx.exception.failure, "signed_in_wall_conflict")
        self.assertEqual(ctx.exception.wall_text, self.WALL)

    def test_wall_text_unknown_auth_uncorroborated_is_returned_flagged(self):
        # Unknown auth + text match + no DOM corroboration: the
        # soft tier — the answer is returned, flagged in the turn
        # context for the engine's record, not classified as a wall.
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.UNKNOWN_AUTH))
        mx = _mx_session(stub)
        answer, _thread, _sources = mx.ask(self.PROMPT, timeout_s=10)
        self.assertEqual(answer, self.WALL)
        self.assertIn("wall_suspected", mx.last_turn_context)

    def test_genuine_answer_discussing_signup_walls_is_returned(self):
        text = ("When a logged-out visitor hits the wall, the page says "
                "\"Sign up and repeat your request.\" — the phrase appears "
                "mid-answer here as a quotation inside a much longer "
                "explanation of how the site's guest flow works.")
        stub = StubPageSession(extracts=[self._extract(text)], state=dict(self.SIGNED_IN))
        answer, _thread, _sources = _mx_session(stub).ask(self.PROMPT, timeout_s=10)
        self.assertEqual(answer, text)

    def test_short_genuine_answer_signed_in_is_returned(self):
        stub = StubPageSession(extracts=[self._extract("Paris.")], state=dict(self.SIGNED_IN))
        answer, _thread, _sources = _mx_session(stub).ask(self.PROMPT, timeout_s=10)
        self.assertEqual(answer, "Paris.")

    def test_session_expiring_after_a_good_probe_is_caught_at_delivery(self):
        # Matrix case: the probe said ready (signed in), then the
        # session expired — the ask itself must catch the wall.
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_IN))
        mx = _mx_session(stub)
        state, _detail = mx.probe()
        self.assertEqual(state, "ready")
        stub.state = dict(self.SIGNED_OUT)
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)

    def test_hysteresis_two_consecutive_walls_flip_the_cache(self):
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_OUT))
        mx = _mx_session(stub)
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)
        self.assertFalse(mx._session_blocked)  # one detection: no flip
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)
        self.assertTrue(mx._session_blocked)   # two consecutive: flipped
        # A flipped cache refuses BEFORE asking — even a page that
        # would now produce a genuine answer is not consulted.
        stub.extracts = [self._extract("Paris is the capital of France.")]
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)
        # The owner's sign-in is the recovery: a signed-in probe
        # clears the cache and reports ready.
        stub.state = dict(self.SIGNED_IN)
        state, _detail = mx.probe()
        self.assertEqual(state, "ready")
        self.assertFalse(mx._session_blocked)

    def test_hysteresis_genuine_answer_resets_the_streak(self):
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_OUT))
        mx = _mx_session(stub)
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)
        stub.extracts = [self._extract("Paris is the capital of France.")]
        answer, _t, _s = mx.ask(self.PROMPT, timeout_s=10)
        self.assertEqual(answer, "Paris is the capital of France.")
        stub.extracts = [self._extract(self.WALL)]
        with self.assertRaises(PerplexityMarionetteNeedsSignin):
            mx.ask(self.PROMPT, timeout_s=10)
        # Wall, genuine, wall: never two CONSECUTIVE walls.
        self.assertFalse(mx._session_blocked)

    def test_blocked_cache_tips_an_indeterminate_probe(self):
        stub = StubPageSession(extracts=[self._extract(self.WALL)], state=dict(self.SIGNED_OUT))
        mx = _mx_session(stub)
        for _ in range(2):
            with self.assertRaises(PerplexityMarionetteNeedsSignin):
                mx.ask(self.PROMPT, timeout_s=10)
        self.assertTrue(mx._session_blocked)
        stub.state = dict(self.UNKNOWN_AUTH)
        state, _detail = mx.probe()
        self.assertEqual(state, "needs_signin")


# ---------------------------------------------------------------------------
# FIX-031 (Dec 15, 2026): the generating flag, the stuck-flag override,
# and the normal branch's rot protection. These drive the ask loop
# with scripted extraction dicts that carry the new Layer 1/2 fields
# (last_chrome / soft_wall) the real _EXTRACT_JS now reports; the JS
# itself is covered by test_fix031_fixtures.py against live DOM
# snapshots.
# ---------------------------------------------------------------------------

class PerplexityFix031Tests(unittest.TestCase):
    SEARCH_URL = "https://www.perplexity.ai/search/what-stops-the-light-abc123"
    PROMPT = "What stops the light?"
    SIGNED_IN = {"challenge": False, "loginVisible": False, "accountVisible": True,
                 "url": "https://www.perplexity.ai/"}
    SIGNED_OUT = {"challenge": False, "loginVisible": True, "accountVisible": False,
                  "url": "https://www.perplexity.ai/"}
    WALL = "Sign up and repeat your request."

    def _extract(self, answer, **extra):
        data = {"answer": answer, "sources": [], "url": self.SEARCH_URL,
                "generating": False, "question": self.PROMPT,
                "last_chrome": False, "soft_wall": False}
        data.update(extra)
        return data

    def _session(self, stub, logs=None, **cfg):
        log = (logs.append if logs is not None else QUIET)
        cfg.setdefault("poll_s", 0)
        cfg.setdefault("stable_polls", 2)
        cfg.setdefault("box_wait_s", 0.2)
        cfg.setdefault("probe_wait_s", 0.2)
        return PerplexityMarionetteSession(cfg, log, session_factory=lambda: stub)

    def test_stuck_flag_with_finished_chrome_completes_via_override(self):
        # The FIX-031 wedge, scripted: the flag claims generation
        # forever, but the answer is stable and the LAST answer
        # carries its finished chrome. The ask must complete via
        # the Layer 2 override (after the extended window), and the
        # override firing must be LOGGED — it is the selector-rot
        # early warning.
        logs = []
        final = self._extract("The light stops here.", generating=True, last_chrome=True)
        stub = StubPageSession(extracts=[final], state=dict(self.SIGNED_IN))
        answer, _thread, _sources = self._session(stub, logs).ask(self.PROMPT, timeout_s=30)
        self.assertEqual(answer, "The light stops here.")
        self.assertTrue(any("override" in line for line in logs))

    def test_stuck_flag_wall_answer_via_override_is_screened(self):
        # The wall arm of the override: a soft wall renders no
        # finished chrome, so the trigger is the wall indicator.
        # The override must enter the SAME finish branch — the
        # wall text is screened and raised as needs_signin, never
        # returned as an answer and never a plain timeout.
        wall = self._extract(self.WALL, generating=True, soft_wall=True, auth_cta=True)
        stub = StubPageSession(extracts=[wall], state=dict(self.SIGNED_OUT))
        with self.assertRaises(PerplexityMarionetteNeedsSignin) as ctx:
            self._session(stub).ask(self.PROMPT, timeout_s=30)
        self.assertEqual(ctx.exception.wall_text, self.WALL)

    def test_stuck_flag_no_chrome_burns_to_timeout_with_stuck_wording(self):
        # Stable answer + finished chrome but the flag stuck AND
        # the override window configured out of reach: the ask
        # must NOT complete, and the timeout must say the flag
        # appears stuck (not a plain "still generating"), so the
        # next occurrence is diagnosable from the record alone.
        final = self._extract("A stable answer.", generating=True, last_chrome=True)
        stub = StubPageSession(extracts=[final], state=dict(self.SIGNED_IN))
        with self.assertRaises(MarionetteError) as ctx:
            self._session(stub, override_stable_polls=10 ** 9).ask(
                self.PROMPT, timeout_s=0.3)
        self.assertIn("flag appears stuck", str(ctx.exception))

    def test_stuck_flag_no_chrome_no_wall_never_completes(self):
        # Stability alone is not a finish: with the flag stuck and
        # NEITHER chrome nor a wall present, the override must not
        # fire — this is the mid-stream-pause guard on Layer 2.
        final = self._extract("A stable answer.", generating=True)
        stub = StubPageSession(extracts=[final], state=dict(self.SIGNED_IN))
        with self.assertRaises(MarionetteError) as ctx:
            self._session(stub).ask(self.PROMPT, timeout_s=0.3)
        self.assertIn("still generating", str(ctx.exception))

    def test_mid_stream_pause_returns_the_full_final_text(self):
        # A pause longer than the normal stability window (but
        # shorter than the override window, no chrome) must not
        # truncate the answer: the loop waits, the answer grows,
        # and the FULL final text is what comes back.
        paused = self._extract("First half of the answer.", generating=True)
        grown = self._extract("First half of the answer. Second half.", generating=True)
        final = self._extract("First half of the answer. Second half.",
                              generating=False, last_chrome=True)
        stub = StubPageSession(
            extracts=[paused, paused, paused, paused, grown, final, final, final],
            state=dict(self.SIGNED_IN))
        answer, _t, _s = self._session(stub).ask(self.PROMPT, timeout_s=30)
        self.assertEqual(answer, "First half of the answer. Second half.")

    def test_not_generating_pause_without_chrome_is_not_accepted_early(self):
        # The Neon correction to the NORMAL branch: if the flag
        # rots the other way (stuck FALSE), a stable read at the
        # normal window with no finished chrome must not be
        # accepted — the answer that later grows is the answer
        # returned. (Under the pre-fix loop this fixture completed
        # at the second stable read with the paused prefix.)
        paused = self._extract("Paused prefix.", generating=False)
        final = self._extract("Paused prefix. And the rest of it.",
                              generating=False, last_chrome=True)
        stub = StubPageSession(
            extracts=[paused, paused, paused, paused, final, final, final],
            state=dict(self.SIGNED_IN))
        answer, _t, _s = self._session(stub).ask(self.PROMPT, timeout_s=30)
        self.assertEqual(answer, "Paused prefix. And the rest of it.")


# ---------------------------------------------------------------------------
# Engine wiring: backend selection + response mapping.
# ---------------------------------------------------------------------------

class FakeMXSession:
    """Stands in for PerplexityMarionetteSession in the engine tests."""

    instances = []
    ask_result = ("The answer text.", "https://www.perplexity.ai/search/x", ["https://example.com/src"])
    ask_exc = None
    probe_result = ("ready", "ask box present")

    def __init__(self, cfg, log):
        self.cfg = cfg
        FakeMXSession.instances.append(self)

    def ask(self, prompt, thread=None, timeout_s=300):
        if FakeMXSession.ask_exc is not None:
            raise FakeMXSession.ask_exc
        return FakeMXSession.ask_result

    def probe(self):
        if FakeMXSession.ask_exc is not None:
            raise FakeMXSession.ask_exc
        return FakeMXSession.probe_result

    def close(self):
        pass


class PerplexityBackendSelectionTests(unittest.TestCase):
    def setUp(self):
        FakeMXSession.instances = []
        FakeMXSession.ask_exc = None
        FakeMXSession.ask_result = ("The answer text.", "https://www.perplexity.ai/search/x", ["https://example.com/src"])
        FakeMXSession.probe_result = ("ready", "ask box present")

    def test_default_backend_is_mcp_everywhere(self):
        # Code default: an engine built from a bare config is the MCP one.
        self.assertEqual(perplexity_engine.PerplexityEngine({}, QUIET).backend, "mcp")
        # Built-in config default.
        self.assertEqual(DEFAULT_CONFIG["perplexity"]["backend"], "mcp")
        # Shipped example config default.
        with open(os.path.join(REPO, "operator", "config.example.json"), encoding="utf-8") as fh:
            example = json.load(fh)
        self.assertEqual(example["perplexity"]["backend"], "mcp")

    def _engine(self):
        return perplexity_engine.PerplexityEngine(
            {"backend": "marionette", "marionette": {"host": "127.0.0.1", "port": 2828}}, QUIET)

    def test_marionette_ask_maps_to_common_shape_with_route(self):
        with mock.patch.object(perplexity_engine, "PerplexityMarionetteSession", FakeMXSession):
            engine = self._engine()
            res = engine.ask("what is up?")
            # The MCP server was never involved.
            self.assertIsNone(engine.client)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer"], "The answer text.")
        self.assertEqual(res["thread"], "https://www.perplexity.ai/search/x")
        self.assertEqual(res["sources"], ["https://example.com/src"])
        self.assertEqual(res["route"], "marionette")
        # The marionette sub-config reached the session constructor.
        self.assertEqual(FakeMXSession.instances[0].cfg, {"host": "127.0.0.1", "port": 2828})

    def test_marionette_status_ready_with_route(self):
        with mock.patch.object(perplexity_engine, "PerplexityMarionetteSession", FakeMXSession):
            st = self._engine().status()
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["route"], "marionette")

    def test_marionette_needs_signin_mapping(self):
        FakeMXSession.ask_exc = PerplexityMarionetteNeedsSignin("no composer")
        with mock.patch.object(perplexity_engine, "PerplexityMarionetteSession", FakeMXSession):
            res = self._engine().ask("q")
        self.assertEqual(res["status"], "needs_signin")
        self.assertEqual(res["route"], "marionette")

    def test_marionette_unavailable_mapping(self):
        FakeMXSession.ask_exc = MarionetteUnavailable("cannot reach 127.0.0.1:2828")
        with mock.patch.object(perplexity_engine, "PerplexityMarionetteSession", FakeMXSession):
            engine = self._engine()
            res = engine.ask("q")
            st = engine.status()
        self.assertEqual(res["status"], "unavailable")
        self.assertEqual(st["state"], "unavailable")
        self.assertEqual(st["route"], "marionette")

    def test_marionette_challenge_is_an_error_not_a_failsafe_trigger(self):
        # A Cloudflare challenge on the Firefox route is reported as an
        # error in its own words; it must never be mistaken for the
        # Chromium launch-death the MCP failsafe keys on.
        FakeMXSession.ask_exc = PerplexityMarionetteChallenge("bot challenge")
        with mock.patch.object(perplexity_engine, "PerplexityMarionetteSession", FakeMXSession):
            res = self._engine().ask("q")
        self.assertEqual(res["status"], "error")
        self.assertIn("bot challenge", res["error"])
        self.assertFalse(perplexity_engine.browser_launch_died(res["error"]))


if __name__ == "__main__":
    unittest.main()
