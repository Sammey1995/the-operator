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

# FIX-058 (Dec 17, 2026) framing/reply bounds. A real frame is a JSON
# reply (a base64 screenshot is the big one, a few MB); 64 MiB leaves
# generous headroom while refusing an absurd length prefix that would
# otherwise buffer without bound until EOF. The length prefix itself
# is at most a handful of digits, so a long run with no colon is not
# a slow frame — it is a desynchronized stream. Stray replies are
# normally zero and at most a late one or two after a timeout; a
# chatty source past this bound is a broken transport, not a reply
# worth waiting for.
MAX_FRAME_BYTES = 64 * 1024 * 1024
MAX_LENGTH_PREFIX = 16
MAX_STRAY_REPLIES = 32


class MarionetteError(Exception):
    """A Marionette command failed: the server replied with an error, a
    reply was malformed, or a command exceeded its timeout. The browser
    may still be alive — this is a command failure, not a transport one.

    ``code`` carries the server's structured WebDriver error code
    ("no such element", "invalid session id", ...) when it sent one
    (FIX-058). Callers must classify on the code, never on substrings
    of the human message: Firefox's message wording is not the code's
    wording, and an "invalid selector" message can contain the words
    "no such element" while meaning something entirely different."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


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

    def _desync(self, detail):
        """Framing desync is TRANSPORT DEATH (FIX-058), never a command
        error. Once the byte stream no longer parses as length-prefixed
        frames there is no resync point: keeping the socket meant every
        retry first SENT its command again (a submit click reached the
        wire three times in the probe) and then failed re-reading the
        same garbage prefix — duplicate side effects reported as a
        framing error. Closing here guarantees the next command starts
        on a fresh connection and nothing is re-sent on a poisoned one."""
        self.close()
        return MarionetteUnavailable(f"marionette: {detail} (connection closed; framing cannot resync)")

    def _read_frame(self, deadline=None):
        while True:
            if b":" in self._buf:
                len_str, rest = self._buf.split(b":", 1)
                # Digits only, bounded: int() alone accepted "-5" (which
                # sliced the buffer backwards) and absurd lengths that
                # buffered until EOF. A legitimate prefix is decimal
                # digits naming 1..MAX_FRAME_BYTES bytes.
                if not len_str.isdigit() or len(len_str) > MAX_LENGTH_PREFIX:
                    raise self._desync(f"malformed frame length {len_str[:40]!r}")
                length = int(len_str)
                if not 0 < length <= MAX_FRAME_BYTES:
                    raise self._desync(f"frame length {length} out of bounds")
                if len(rest) >= length:
                    payload, self._buf = rest[:length], rest[length:]
                    try:
                        return json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise self._desync(f"malformed frame payload: {exc}")
            elif len(self._buf) > MAX_LENGTH_PREFIX:
                # No colon in more bytes than a length prefix can occupy:
                # this stream will never become a frame by waiting.
                raise self._desync("no frame-length colon within the prefix bound")
            if deadline is not None:
                # FIX-058: timeout_s is a COMMAND deadline, not a
                # per-recv inactivity timer. Recomputing the socket
                # timeout from one monotonic deadline before every recv
                # means a wedged-but-dripping Firefox (2 bytes per 50 ms
                # in the probe) still times out on schedule instead of
                # resetting the clock with every chunk.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MarionetteError(f"marionette: timed out after {self.timeout_s}s waiting for a reply from {self.host}:{self.port}")
                if hasattr(self._sock, "settimeout"):
                    self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                # A plain timeout keeps the socket: id matching already
                # resyncs cleanly when the late reply finally arrives,
                # and that working recovery path must not be destroyed.
                raise MarionetteError(f"marionette: timed out after {self.timeout_s}s waiting for a reply from {self.host}:{self.port}")
            except OSError as exc:
                self.close()
                raise MarionetteUnavailable(f"marionette: connection to {self.host}:{self.port} failed while reading: {exc}")
            if not chunk:
                # EOF: Firefox exited or the tunnel dropped. That is the
                # endpoint being gone, not a command failing — callers
                # map it to 'unavailable'. FIX-058: clear the socket too,
                # or this client can never reconnect and recovery depends
                # entirely on consumers remembering to drop it.
                self.close()
                raise MarionetteUnavailable(f"marionette: {self.host}:{self.port} closed the connection")
            self._buf += chunk

    def _send_frame(self, obj):
        payload = json.dumps(obj).encode("utf-8")
        try:
            self._sock.sendall(str(len(payload)).encode("ascii") + b":" + payload)
        except OSError as exc:
            self.close()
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
        try:
            hello = self._read_frame(deadline=time.monotonic() + self.timeout_s)
        except MarionetteError:
            # FIX-058: ANY hello failure (timeout, EOF, garbage) clears
            # the socket. Before, only the wrong-shape hello closed it,
            # so a retry connect() hit the "already connected" early
            # return, handed back None, and command() sent on the failed
            # socket forever.
            self.close()
            raise
        # Presence of the key is not enough: {"marionetteProtocol": 999,
        # "applicationType": "toaster"} was accepted. Real Firefox says
        # gecko and a small integer protocol (3 today; the bound leaves
        # room for a future bump without accepting nonsense). bool is
        # excluded explicitly because bool is an int subclass.
        protocol = hello.get("marionetteProtocol") if isinstance(hello, dict) else None
        if (not isinstance(hello, dict)
                or hello.get("applicationType") != "gecko"
                or not isinstance(protocol, int) or isinstance(protocol, bool)
                or not 1 <= protocol <= 10):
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

    def command(self, name, params=None, timeout_s=None):
        """Run one WebDriver command and return its (unwrapped) result.
        Raises MarionetteError with the server's own error text when the
        server reports the command failed — the server's wording is the
        most useful diagnostic there is (e.g. 'no such element'), so it
        is carried through rather than summarized away.

        ``timeout_s`` overrides the client's default for this one
        command (teardown uses it: DeleteSession must not inherit a
        120 s command timeout). Either way it is ONE monotonic deadline
        for the whole command — sends, trickled chunks, and stray
        replies all spend from the same budget (FIX-058)."""
        if self._sock is None:
            self.connect()
        budget = self.timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + budget
        self._next_id += 1
        cmd_id = self._next_id
        self._send_frame([0, cmd_id, name, params or {}])
        strays = 0
        while True:
            reply = self._read_frame(deadline=deadline)
            # Shape floor (FIX-058): a reply is [1, int id, error,
            # result]. Type 99, a request-shaped type 0, and ids True /
            # 1.0 (Python equality with 1) were all accepted as real
            # results. A frame that parses but is not a reply means the
            # peer is not speaking this protocol on this stream, so it
            # is transport death like any other desync.
            if not (isinstance(reply, list) and len(reply) == 4):
                raise self._desync(f"malformed reply to {name}: {str(reply)[:160]}")
            reply_type, reply_id, error, result = reply
            if (reply_type != 1 or isinstance(reply_type, bool)
                    or not isinstance(reply_id, int) or isinstance(reply_id, bool)):
                raise self._desync(f"malformed reply to {name}: {str(reply)[:160]}")
            if reply_id != cmd_id:
                # Not our reply. Marionette answers commands in order, so
                # this should never happen; if it ever does, keep reading
                # for our own reply rather than returning the wrong one —
                # but only so many times: an unbounded stray loop let a
                # chatty source hold a command past any timeout.
                strays += 1
                if strays > MAX_STRAY_REPLIES:
                    raise self._desync(f"more than {MAX_STRAY_REPLIES} stray replies while waiting for {name}")
                self.log(f"marionette: ignoring reply id {reply_id} while waiting for {cmd_id}")
                continue
            if error is not None:
                if isinstance(error, dict):
                    # Keep BOTH the structured code and the message
                    # (FIX-058): discarding the code whenever a message
                    # existed forced callers to substring-match prose,
                    # which both missed real "no such element" errors
                    # and masked "invalid selector" ones as empty.
                    code = error.get("error") if isinstance(error.get("error"), str) else None
                    message = error.get("message") if isinstance(error.get("message"), str) else ""
                    detail = f"{code}: {message}" if code and message else (message or code or str(error))
                else:
                    code, detail = None, str(error)
                raise MarionetteError(f"marionette: {name} failed: {detail}", code=code)
            return _unwrap(result)

class MarionetteSession:
    """One browser session (one Firefox window/tab set) over a
    MarionetteClient, exposing the page operations the engines use.

    The accessor contract mirrors the codebase's existing page interface
    (gemini_web.PlaywrightLoginPage): url()/title()/text() degrade to ''
    on a COMMAND failure instead of raising, because callers poll them
    between steps while pages are navigating — a page mid-navigation is
    a normal state, and '' simply matches nothing the caller is looking
    for. Transport death (MarionetteUnavailable) propagates (FIX-058):
    a dead browser answering '' / False is a page-shaped lie that sends
    callers polling a corpse or reporting needs_signin. Actions (goto,
    click, type) DO raise: a caller that asked for an action needs to
    know it did not happen."""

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
        if self.session_id is not None:
            # Idempotent (FIX-058): a second open() used to send a second
            # NewSession, overwrite session_id, and delete neither —
            # Marionette allows ONE session, so the leak could also be
            # the thing refusing the next panel process.
            return self
        try:
            self.client.connect()
            result = self.client.command("WebDriver:NewSession", {"capabilities": {}})
        except MarionetteError:
            # A failed open leaves NO half-state (FIX-058): before, the
            # socket stayed connected with session_id=None, so the next
            # goto reconnected/reused it and navigated session-less
            # ("No active session") instead of retrying NewSession.
            self.session_id = None
            self.client.close()
            raise
        if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str) or not result["sessionId"]:
            self.client.close()
            raise MarionetteError(f"marionette: NewSession returned no sessionId: {str(result)[:160]}")
        self.session_id = result["sessionId"]
        return self

    def _command(self, name, params=None):
        """One session command, with exactly one invalid-session re-open.

        "invalid session id" (now visible because command() carries the
        structured code) means Firefox no longer has our session — a
        crashed tab process, a restarted route — but the endpoint is
        alive. The server did NOT execute the command (there was no
        session to execute it in), so re-opening and retrying once is
        safe even for side-effectful commands, and it closes the loop
        where a seat stayed broken for the process lifetime. Once only:
        a second invalid-session is a real failure, not a retry loop."""
        if self.session_id is None:
            self.open()
        try:
            return self.client.command(name, params)
        except MarionetteUnavailable:
            raise
        except MarionetteError as exc:
            if getattr(exc, "code", None) != "invalid session id":
                raise
            self.log("marionette: session invalid; re-opening once and retrying")
            self.session_id = None
            self.client.close()
            self.open()
            return self.client.command(name, params)

    def close(self):
        # DeleteSession first (lets Firefox release the session cleanly),
        # then the socket. Both best-effort, for the same reason as
        # MarionetteClient.close: teardown must never mask a result.
        if self.session_id is not None:
            try:
                # Short teardown budget (FIX-058): DeleteSession at the
                # full command timeout could hold close() for minutes on
                # a wedged Firefox, long after the result was decided.
                self.client.command("WebDriver:DeleteSession",
                                    timeout_s=min(5.0, getattr(self.client, "timeout_s", 5.0)))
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

    def _str_accessor(self, fetch):
        # Command errors degrade to '' (mid-navigation is normal);
        # transport death propagates; a non-string result is not a URL/
        # title/text and must not reach callers doing `in` / .split()
        # on it (FIX-058 shape floor) — '' matches nothing, safely.
        try:
            value = fetch()
        except MarionetteUnavailable:
            raise
        except MarionetteError:
            return ""
        return value if isinstance(value, str) else ""

    def url(self):
        return self._str_accessor(lambda: self._command("WebDriver:GetCurrentURL"))

    def title(self):
        return self._str_accessor(lambda: self._command("WebDriver:GetTitle"))

    def text(self):
        return self._str_accessor(
            lambda: self.evaluate("return document.body ? document.body.innerText : ''"))

    # -- actions -------------------------------------------------------------

    def goto(self, url):
        self._command("WebDriver:Navigate", {"url": url})

    def evaluate(self, script, *args):
        """Run JavaScript in the page and return its (unwrapped) result.
        The script receives the extra args as `arguments[0]`, etc. —
        passing values this way, instead of interpolating them into the
        script text, keeps quotes and markup in the values from breaking
        (or injecting into) the script."""
        return self._command("WebDriver:ExecuteScript", {"script": script, "args": list(args)})

    def find_elements(self, selector):
        """All element ids matching a CSS selector, [] when none match.
        'No such element' is the normal polling answer while a page is
        still rendering, so it maps to an empty result here; transport
        failures still raise (MarionetteUnavailable is not caught)."""
        try:
            result = self._command("WebDriver:FindElements", {"using": "css selector", "value": selector})
        except MarionetteUnavailable:
            raise
        except MarionetteError as exc:
            # Classify on the structured CODE (FIX-058), never prose:
            # a message like "Unable to locate element" carries code
            # "no such element", while an "invalid selector" message
            # containing those words is a broken selector that must
            # surface, not poll as "page not rendered yet" to timeout.
            if getattr(exc, "code", None) == "no such element":
                return []
            raise
        if not isinstance(result, list):
            # A dict/int result silently read as [] before; that is a
            # protocol shape failure, not an empty page.
            raise MarionetteError(f"marionette: FindElements returned {type(result).__name__}, not a list")
        return [item[ELEMENT_KEY] for item in result
                if isinstance(item, dict) and isinstance(item.get(ELEMENT_KEY), str) and item[ELEMENT_KEY]]

    def find_element(self, selector):
        ids = self.find_elements(selector)
        return ids[0] if ids else None

    def element_text(self, element_id):
        value = self._command("WebDriver:GetElementText", {"id": element_id})
        return value if isinstance(value, str) else ""

    def click(self, element_id):
        self._command("WebDriver:ElementClick", {"id": element_id})

    def clear(self, element_id):
        self._command("WebDriver:ElementClear", {"id": element_id})

    def send_keys(self, element_id, text):
        self._command("WebDriver:ElementSendKeys", {"id": element_id, "text": text})

    def _cascade(self, selectors, act, what):
        """Run ``act(element_id)`` on the first cascade candidate that
        both EXISTS and ACCEPTS the action (FIX-058). The cascade exists
        because markup drifts, but it used to skip only absent elements:
        a present-but-hidden/stale/intercepted first match — exactly
        what a redesign leaves behind — raised and the working second
        selector was never tried. Command errors fall through (logged);
        transport death re-raises at once (no selector fixes a dead
        browser); if every present candidate fails, the LAST error
        surfaces rather than a false "nothing there"."""
        last_error = None
        for selector in selectors:
            try:
                element_id = self.find_element(selector)
                if not element_id:
                    continue
                act(element_id)
                return True
            except MarionetteUnavailable:
                raise
            except MarionetteError as exc:
                last_error = exc
                self.log(f"marionette: {what} via {selector!r} failed ({exc}); trying next selector")
        if last_error is not None:
            raise last_error
        return False

    def click_first(self, selectors):
        """Click the first element from a selector cascade that exists.
        Pages rename their markup over time (this panel has the scars:
        Perplexity's #ask-input broke once already), so callers name
        several candidate selectors, most-specific first, and the first
        one the page actually has wins."""
        return self._cascade(selectors, self.click, "click")
    def type_first(self, selectors, text):
        """Focus, clear, and type into the first field a cascade finds.
        The click comes first because contenteditable composers (which
        several AI sites now use instead of textareas) only accept keys
        once focused; the clear matters because a follow-up box can
        retain a previous draft, and typing would append to it."""
        def _type(element_id):
            self.click(element_id)
            try:
                self.clear(element_id)
            except MarionetteUnavailable:
                raise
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
        return self._cascade(selectors, _type, "type")
    def press_enter(self, selectors):
        """Send the Enter KEY to the first field a cascade finds (form
        composers submit on the key, not on a newline character)."""
        return self._cascade(selectors, lambda eid: self.send_keys(eid, ENTER_KEY), "enter")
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
            except MarionetteUnavailable:
                # Dead browser, not "no such button" (FIX-058): trying
                # the remaining labels on a corpse and returning False
                # is how a transport drop read as a missing control.
                raise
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
            value = self._command("WebDriver:TakeScreenshot")
        except MarionetteUnavailable:
            raise
        except MarionetteError:
            return None
        return value if isinstance(value, str) and value else None
