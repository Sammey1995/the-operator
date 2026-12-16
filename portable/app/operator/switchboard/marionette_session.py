"""Marionette browser backend: a Firefox session driven over the Marionette
protocol, as an alternative to the Playwright/Chromium sessions the other
browser engines use (Samuel's direction, Dec 14, 2026).

Why this exists: the panel's browser work has always ridden Chromium —
Playwright in-process for Gemini, a Playwright server for Perplexity. Some
sites block or break in Chromium while working in Firefox, and Firefox
ships its own remote-control protocol, Marionette, that needs no extension
and no DevTools port: launch Firefox with --marionette and it listens on a
local TCP port (default 2828). This module is the shared session layer for
that route — a protocol client plus a page session exposing the same
narrow operations the engines already use against their Playwright pages
(goto, url/text that degrade to '' instead of raising, click by visible
text, type into the first matching field, submit, wait) — so an engine can
be wired onto Firefox without relearning how to drive a page.

Scope, stated plainly: this is the SESSION layer. It knows nothing about
any AI's page choreography; the per-site flows (Perplexity's ask box and
answer extraction today) live in their own modules on top of it, the same
way gemini_web.py's login-page interface sits under google_login.py.

Failure vocabulary, kept separate on purpose: transport failures (nothing
listening, socket closed mid-conversation) raise MarionetteUnavailable;
protocol/command failures (the server answered with an error, a command
timed out) raise MarionetteError. Neither has anything to do with the
Playwright launch-death signature that perplexity_engine.browser_launch_died
detects — that detector stays keyed to its own Chromium signature, and
this backend's failures are reported in this backend's own words.
"""

import json
import socket
import time

# The JSON key under which WebDriver-protocol servers return an element
# reference from FindElement/FindElements. It is a fixed string from the
# WebDriver spec (the "web element identifier"), not a Firefox invention.
ELEMENT_KEY = "element-6066-11e4-a52e-4f735466cecf"

# WebDriver's key codepoint for Return/Enter in ElementSendKeys. Sending
# the literal "\n" types a newline character into the field; the U+E007
# codepoint is the protocol's actual Enter KEY, which is what form
# submission handlers listen for.
ENTER_KEY = "\ue007"


class MarionetteError(Exception):
    """A Marionette command failed: the server replied with an error, a
    reply was malformed, or a command exceeded its timeout. The browser
    may still be alive — this is a command failure, not a transport one."""


class MarionetteUnavailable(MarionetteError):
    """The Marionette endpoint itself cannot be used: nothing is listening
    at the configured host/port, or the connection died underneath us.
    Kept distinct from a command error so callers can map it to their
    'unavailable' state (backend not up) instead of a generic error —
    the same distinction the MCP engines draw between 'server failed to
    start' and 'tool call failed'."""


def _unwrap(result):
    """Undo Firefox's scalar wrapping. Firefox's Marionette server wraps
    scalar command results in a one-key {"value": ...} object (observed
    live against Firefox 161: GetCurrentURL and GetTitle both answer that
    way), while structured results (a new session, an element reference)
    come back as their own objects. Unwrap ONLY the exact one-key shape:
    a genuine result object that happens to carry a "value" key among
    others must pass through untouched, or session/element payloads would
    be silently mangled."""
    if isinstance(result, dict) and set(result.keys()) == {"value"}:
        return result["value"]
    return result


class MarionetteClient:
    """One connection to a Marionette server: hello handshake, then
    length-prefixed JSON commands ([0, id, name, params] out,
    [1, id, error, result] back), ids matched so a late or stray frame
    can never be mistaken for the reply we are waiting on."""

    def __init__(self, host="127.0.0.1", port=2828, timeout_s=60, log=None):
        self.host = host
        self.port = int(port)
        self.timeout_s = float(timeout_s)
        self.log = log or (lambda msg: None)
        self._sock = None
        self._buf = b""
        self._next_id = 0
        self.hello = None

    # -- framing ---------------------------------------------------------
    # Marionette frames every message as "<byte length>:<json>". The
    # length counts BYTES of the JSON payload, and the payload itself can
    # contain ':' inside strings — so the reader splits on the FIRST
    # colon only, then reads exactly <length> bytes, however many TCP
    # segments they arrive in. Replies may also arrive coalesced (two
    # frames in one segment); the buffer keeps the remainder for the
    # next read instead of discarding it.

    def _read_frame(self):
        while True:
            if b":" in self._buf:
                len_str, rest = self._buf.split(b":", 1)
                try:
                    length = int(len_str)
                except ValueError:
                    raise MarionetteError(f"marionette: malformed frame length {len_str[:40]!r}")
                if len(rest) >= length:
                    payload, self._buf = rest[:length], rest[length:]
                    try:
                        return json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise MarionetteError(f"marionette: malformed frame payload: {exc}")
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                raise MarionetteError(f"marionette: timed out after {self.timeout_s}s waiting for a reply from {self.host}:{self.port}")
            except OSError as exc:
                raise MarionetteUnavailable(f"marionette: connection to {self.host}:{self.port} failed while reading: {exc}")
            if not chunk:
                # EOF: Firefox exited or the tunnel dropped. That is the
                # endpoint being gone, not a command failing — callers
                # map it to 'unavailable'.
                raise MarionetteUnavailable(f"marionette: {self.host}:{self.port} closed the connection")
            self._buf += chunk

    def _send_frame(self, obj):
        payload = json.dumps(obj).encode("utf-8")
        try:
            self._sock.sendall(str(len(payload)).encode("ascii") + b":" + payload)
        except OSError as exc:
            raise MarionetteUnavailable(f"marionette: connection to {self.host}:{self.port} failed while sending: {exc}")

    # -- lifecycle ---------------------------------------------------------

    def connect(self):
        """Open the socket and consume the server's hello. The hello is
        not a reply to anything — it arrives unbidden on connect — so it
        must be read BEFORE the first command, or it would sit in the
        buffer and be mistaken for a command reply."""
        if self._sock is not None:
            return self.hello
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        except OSError as exc:
            raise MarionetteUnavailable(f"marionette: cannot reach {self.host}:{self.port}: {exc}")
        self._sock.settimeout(self.timeout_s)
        hello = self._read_frame()
        if not isinstance(hello, dict) or "marionetteProtocol" not in hello:
            self.close()
            raise MarionetteError(f"marionette: unexpected hello from {self.host}:{self.port}: {str(hello)[:160]}")
        self.hello = hello
        return hello

    def close(self):
        # Best-effort by design: close() runs on teardown paths where the
        # real result (or the real error) is already decided, and a close
        # failure must never mask it.
        try:
            if self._sock is not None:
                self._sock.close()
        except OSError:
            pass
        self._sock = None
        self._buf = b""

    # -- commands ----------------------------------------------------------

    def command(self, name, params=None):
        """Run one WebDriver command and return its (unwrapped) result.
        Raises MarionetteError with the server's own error text when the
        server reports the command failed — the server's wording is the
        most useful diagnostic there is (e.g. 'no such element'), so it
        is carried through rather than summarized away."""
        if self._sock is None:
            self.connect()
        self._next_id += 1
        cmd_id = self._next_id
        self._send_frame([0, cmd_id, name, params or {}])
        while True:
            reply = self._read_frame()
            if not (isinstance(reply, list) and len(reply) == 4):
                raise MarionetteError(f"marionette: malformed reply to {name}: {str(reply)[:160]}")
            _type, reply_id, error, result = reply
            if reply_id != cmd_id:
                # Not our reply. Marionette answers commands in order, so
                # this should never happen; if it ever does, keep reading
                # for our own reply rather than returning the wrong one.
                self.log(f"marionette: ignoring reply id {reply_id} while waiting for {cmd_id}")
                continue
            if error is not None:
                if isinstance(error, dict):
                    detail = error.get("message") or error.get("error") or str(error)
                else:
                    detail = str(error)
                raise MarionetteError(f"marionette: {name} failed: {detail}")
            return _unwrap(result)


class MarionetteSession:
    """One browser session (one Firefox window/tab set) over a
    MarionetteClient, exposing the page operations the engines use.

    The accessor contract mirrors the codebase's existing page interface
    (gemini_web.PlaywrightLoginPage): url()/title()/text() degrade to ''
    on any failure instead of raising, because callers poll them between
    steps while pages are navigating — a page mid-navigation is a normal
    state, and '' simply matches nothing the caller is looking for.
    Actions (goto, click, type) DO raise: a caller that asked for an
    action needs to know it did not happen."""

    def __init__(self, host="127.0.0.1", port=2828, log=None, timeout_s=60, client=None):
        self.log = log or (lambda msg: None)
        # `client` is injectable so offline tests can drive the session
        # against a scripted fake without a socket; production callers
        # leave it None and get a real MarionetteClient for host/port.
        self.client = client or MarionetteClient(host=host, port=port, timeout_s=timeout_s, log=self.log)
        self.session_id = None

    # -- lifecycle ---------------------------------------------------------

    def open(self):
        """Connect and create the WebDriver session. Capabilities are
        left empty on purpose: the Firefox this route targets is already
        running (launched with --marionette and the route's own profile),
        so the session must adopt it exactly as it is — asking for
        capabilities like a fresh profile or a different binary would
        make Marionette try to launch a different browser than the one
        the route prepared."""
        self.client.connect()
        result = self.client.command("WebDriver:NewSession", {"capabilities": {}})
        if not isinstance(result, dict) or not result.get("sessionId"):
            raise MarionetteError(f"marionette: NewSession returned no sessionId: {str(result)[:160]}")
        self.session_id = result["sessionId"]
        return self

    def close(self):
        # DeleteSession first (lets Firefox release the session cleanly),
        # then the socket. Both best-effort, for the same reason as
        # MarionetteClient.close: teardown must never mask a result.
        if self.session_id is not None:
            try:
                self.client.command("WebDriver:DeleteSession")
            except MarionetteError:
                pass
            self.session_id = None
        self.client.close()

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()
        return False

    # -- degrading accessors -------------------------------------------------

    def url(self):
        try:
            return self.client.command("WebDriver:GetCurrentURL") or ""
        except MarionetteError:
            return ""

    def title(self):
        try:
            return self.client.command("WebDriver:GetTitle") or ""
        except MarionetteError:
            return ""

    def text(self):
        try:
            return self.evaluate("return document.body ? document.body.innerText : ''") or ""
        except MarionetteError:
            return ""

    # -- actions -------------------------------------------------------------

    def goto(self, url):
        self.client.command("WebDriver:Navigate", {"url": url})

    def evaluate(self, script, *args):
        """Run JavaScript in the page and return its (unwrapped) result.
        The script receives the extra args as `arguments[0]`, etc. —
        passing values this way, instead of interpolating them into the
        script text, keeps quotes and markup in the values from breaking
        (or injecting into) the script."""
        return self.client.command("WebDriver:ExecuteScript", {"script": script, "args": list(args)})

    def find_elements(self, selector):
        """All element ids matching a CSS selector, [] when none match.
        'No such element' is the normal polling answer while a page is
        still rendering, so it maps to an empty result here; transport
        failures still raise (MarionetteUnavailable is not caught)."""
        try:
            result = self.client.command("WebDriver:FindElements", {"using": "css selector", "value": selector})
        except MarionetteError as exc:
            if "no such element" in str(exc):
                return []
            raise
        ids = []
        for item in result or []:
            if isinstance(item, dict) and item.get(ELEMENT_KEY):
                ids.append(item[ELEMENT_KEY])
        return ids

    def find_element(self, selector):
        ids = self.find_elements(selector)
        return ids[0] if ids else None

    def element_text(self, element_id):
        return self.client.command("WebDriver:GetElementText", {"id": element_id}) or ""

    def click(self, element_id):
        self.client.command("WebDriver:ElementClick", {"id": element_id})

    def clear(self, element_id):
        self.client.command("WebDriver:ElementClear", {"id": element_id})

    def send_keys(self, element_id, text):
        self.client.command("WebDriver:ElementSendKeys", {"id": element_id, "text": text})

    def click_first(self, selectors):
        """Click the first element from a selector cascade that exists.
        Pages rename their markup over time (this panel has the scars:
        Perplexity's #ask-input broke once already), so callers name
        several candidate selectors, most-specific first, and the first
        one the page actually has wins."""
        for selector in selectors:
            element_id = self.find_element(selector)
            if element_id:
                self.click(element_id)
                return True
        return False

    def type_first(self, selectors, text):
        """Focus, clear, and type into the first field a cascade finds.
        The click comes first because contenteditable composers (which
        several AI sites now use instead of textareas) only accept keys
        once focused; the clear matters because a follow-up box can
        retain a previous draft, and typing would append to it."""
        for selector in selectors:
            element_id = self.find_element(selector)
            if element_id:
                self.click(element_id)
                try:
                    self.clear(element_id)
                except MarionetteError:
                    # Some contenteditable elements refuse ElementClear;
                    # typing into an empty fresh-page composer is the
                    # normal case, so a refused clear is not fatal —
                    # but a refused clear on a NON-empty box would
                    # corrupt the prompt, so select-all + delete as the
                    # fallback before giving the text to the element.
                    # (WebDriver key codepoints: U+E009 is Control,
                    # U+E003 is Backspace — the chord is Ctrl+A, Bksp.)
                    self.send_keys(element_id, "\ue009" + "a" + "\ue003")
                self.send_keys(element_id, text)
                return True
        return False

    def press_enter(self, selectors):
        """Send the Enter KEY to the first field a cascade finds (form
        composers submit on the key, not on a newline character)."""
        for selector in selectors:
            element_id = self.find_element(selector)
            if element_id:
                self.send_keys(element_id, ENTER_KEY)
                return True
        return False

    # JS click by visible text, mirroring the Playwright login page's
    # approach and its reasoning: some pages swallow synthesized clicks
    # on their controls while a DOM click() on the element itself works.
    _CLICK_TEXT_JS = """
        const label = arguments[0];
        const els = [...document.querySelectorAll('button, a, [role="button"], [role="link"], [role="option"], li')];
        const visible = els.filter(e => e.getClientRects().length);
        const exact = visible.find(e => (e.textContent || '').trim() === label);
        if (exact) { exact.click(); return true; }
        const containing = visible
            .filter(e => (e.textContent || '').includes(label))
            .sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
        if (containing.length) { containing[0].click(); return true; }
        return false;
    """

    def click_button(self, *labels):
        """DOM-click the visible element whose text is (or contains) one
        of the labels, most specific match first. Returns success."""
        for label in labels:
            try:
                if self.evaluate(self._CLICK_TEXT_JS, label):
                    return True
            except MarionetteError:
                continue
        return False

    def wait(self, ms):
        # Marionette has no page-side wait_for_timeout; pacing in this
        # codebase is the caller's (poll loops sleep between checks), so
        # a plain sleep is the honest equivalent — same fallback the
        # Playwright login page uses when its page is gone.
        time.sleep(max(0, int(ms)) / 1000.0)

    def screenshot_b64(self):
        """A base64 PNG of the current viewport, or None on failure.
        Diagnostic aid: when a flow fails against a live page, a
        screenshot is how a human sees what the page actually showed."""
        try:
            return self.client.command("WebDriver:TakeScreenshot") or None
        except MarionetteError:
            return None
