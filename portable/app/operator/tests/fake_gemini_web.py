"""Fake browser pieces for offline tests of the Gemini browser route and
the Google login flow — no Playwright, no network, no real accounts.

CONTRACT — what this file impersonates:
* FakeLoginPage impersonates the google_login page interface (the
  protocol spelled out in operator/switchboard/google_login.py's module
  docstring; the real implementation is
  operator/switchboard/gemini_web.py:PlaywrightLoginPage over a live
  Playwright page). Same method set and return shapes: url()/text() ->
  str, click_button(*labels)/click_text_at_point(label)/
  fill_field(kind, value)/submit() -> bool, wait(ms) -> None.
* FakeGeminiSession impersonates the gemini_browser_engine session
  interface (real implementations:
  operator/switchboard/gemini_web.py:PlaywrightGeminiSession and the
  Marionette equivalent in gemini_marionette.py): open(),
  signed_in() -> bool, ask(prompt, timeout_s=300, model=None) -> str,
  login_page(), close(), plus the FIX-003/FIX-011 guard surface
  documented on the class.

SCOPE: consumed by the offline tests of the login flow, the browser
engine's worker/daemon transports (via the subprocess fakes that import
this module), and the answer-guard paths. Hermetic by construction:
nothing here opens a socket, a browser, or a file.

LIFECYCLE / STATE: both fakes are plain in-memory state machines, one
instance per test (or per fake worker/daemon process). FakeLoginPage
state only moves forward — `index` never decreases and there is no
reset — mirroring a real sign-in, which cannot un-show a screen.
FakeGeminiSession is reusable across asks; close() only records the
call (the `closed` flag), it does not disable the session.

NOT simulated (do not write a test that depends on these):
* No DOM, geometry, or visibility: a "screen" is one dict, every label
  on it is equally clickable, and click_text_at_point has no point —
  see its comment.
* No real time: wait() records instead of sleeping (see its comment),
  so pacing assertions read the `waits` list, never a clock.
* No navigation errors, redirects, or mid-load states: url()/text()
  degrade-to-'' failure modes of the real page (gemini_web.py:
  PlaywrightLoginPage.url/text) have no counterpart here — the fake
  is either on a scripted screen or finished.
* FakeGeminiSession never raises: no launch failures, timeouts, or
  send drops. Failure-path tests use scripted answers/diagnostics or
  a different fake, not exceptions from this one.

FakeLoginPage implements the google_login page interface as a scripted
state machine: a list of screens, each {"text": ..., "fields": [...],
"clicks": {label: True}}. fill_field succeeds only on screens listing the
field; click_button advances only on screens listing the label; submit
advances one screen. Reaching the end of the script = signed in.
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


class FakeLoginPage:
    """Scripted stand-in for gemini_web.PlaywrightLoginPage.

    One list entry = one Google screen. The class's whole fidelity
    budget is spent on WHICH actions a screen accepts, because that
    is what the login flow's step logic branches on; rendering, real
    URLs, and timing are deliberately not modeled (see the module
    docstring's NOT-simulated list)."""

    def __init__(self, script):
        self.script = script
        self.index = 0
        self.filled = {}
        self.clicked = []
        self.waits = []

    @property
    def finished(self):
        return self.index >= len(self.script)

    def url(self):
        # The URL flips to the /app URL only once the script is
        # finished, because the real flow treats the URL as a
        # signed-in signal: google_login.py's is_done polling and
        # FakeGeminiSession.signed_in() both key off page state, and
        # the real browser lands on the app URL only after the last
        # sign-in screen. Flipping early would let a test pass with a
        # flow that declares success mid-script.
        if self.finished:
            return "https://gemini.google.com/app"
        return "https://accounts.google.com/v3/signin/identifier"

    def text(self):
        if self.finished:
            return ""
        return self.script[self.index].get("text", "")

    def click_button(self, *labels):
        # Advance ONLY when one of the labels is listed on the current
        # screen; an unlisted click is a no-op returning False. That
        # mirrors the real page (gemini_web.py:
        # PlaywrightLoginPage.click_button clicks the first VISIBLE
        # match and returns False when nothing matches): "that button
        # is not on this screen" is exactly the failure mode the
        # login-flow tests exercise — e.g. a passkey upsell that must
        # NOT be clickable from the password screen's step. Never
        # advance speculatively here: a fake that clicked through
        # anyway would certify flows that stall on the real page.
        if self.finished:
            return False
        clicks = self.script[self.index].get("clicks", {})
        for label in labels:
            if label in clicks:
                self.clicked.append(label)
                self.index += 1
                return True
        return False

    def click_text_at_point(self, label):
        # Geometry is NOT simulated: this collapses to click_button.
        # The real method (gemini_web.py:
        # PlaywrightLoginPage.click_text_at_point) exists because
        # account-chooser rows swallow synthetic and DOM clicks and
        # need a real mouse click at the element's center — a
        # distinction this fake cannot express, so no test against
        # this fake can tell a point-click apart from a label-click.
        return self.click_button(label)

    def fill_field(self, kind, value):
        if self.finished:
            return False
        if kind in self.script[self.index].get("fields", []):
            self.filled[kind] = value
            return True
        return False

    def submit(self):
        # Deliberate asymmetry with click_button: submit advances
        # UNCONDITIONALLY (any non-final screen), because in the
        # scripted world every non-final screen that the flow submits
        # on is a credential form, and a form's primary Next control
        # exists on every screen that shows the form — the flow only
        # calls submit after fill_field succeeded on that screen.
        # (The real page CAN fail to find a Next control and return
        # False — gemini_web.py:PlaywrightLoginPage.submit — that
        # failure mode is not simulated here.)
        if not self.finished:
            self.index += 1
            return True
        return False

    def wait(self, ms):
        # Record, never sleep. The real wait (gemini_web.py:
        # PlaywrightLoginPage.wait) genuinely pauses — page timeout,
        # falling back to time.sleep — because Google's next screen
        # needs time to render. Here, sleeping would only slow the
        # suite for zero fidelity; recording instead keeps the suite
        # hermetic and fast AND lets tests assert the flow's pacing
        # calls from `waits`. "Fixing" this to sleep is the one
        # cleanup that must never land.
        self.waits.append(ms)


class FakeGeminiSession:
    """The gemini_browser_engine session interface, scripted.

    `answer` may be a single string (returned for every ask) or a
    list of strings (returned in order, one per ask — the FIX-003 /
    FIX-011 guard tests script defection-then-answer sequences with
    it; asking past the end of the list repeats the last entry).

    The FIX-003/FIX-011 guard interface (Dec 15, 2026) is part of
    the session contract now, so the fake models it too:
    answer_diagnostics() reports a finished, idle page unless the
    test overrides `diagnostics`; _ensure_text_mode() returns
    `text_mode` (True unless a test sets False/None);
    _start_fresh_conversation() just records the reset;
    _rollback_resends_used mirrors the real sessions' counter."""

    def __init__(self, signed_in=True, answer="FAKE BROWSER ANSWER", login_page=None,
                 sign_in_after=None, diagnostics=None, text_mode=True):
        self._signed = signed_in
        self._answer = answer
        self._login_page = login_page
        self._sign_in_after = sign_in_after  # signed_in() turns True after N calls
        self._signed_calls = 0
        self.opened = False
        self.asked = []
        self.asked_models = []  # the model kwarg of each ask, in order
        self.closed = False
        self._rollback_resends_used = 0
        self._diagnostics = diagnostics or {
            "generation_active": False, "finished_affordances": True}
        self._text_mode = text_mode
        self.fresh_conversations = 0

    def open(self):
        self.opened = True

    def signed_in(self):
        self._signed_calls += 1
        if self._sign_in_after is not None and self._signed_calls > self._sign_in_after:
            return True
        if self._login_page is not None and self._login_page.finished:
            return True
        return self._signed

    def ask(self, prompt, timeout_s=300, model=None):
        self.asked.append(prompt)
        self.asked_models.append(model)
        if isinstance(self._answer, (list, tuple)):
            index = min(len(self.asked) - 1, len(self._answer) - 1)
            return self._answer[index]
        return self._answer

    def answer_diagnostics(self):
        return dict(self._diagnostics)

    def _ensure_text_mode(self):
        return self._text_mode

    def _start_fresh_conversation(self):
        self.fresh_conversations += 1

    def login_page(self):
        return self._login_page

    def close(self):
        self.closed = True


# -- reusable sign-in scripts ------------------------------------------------

def script_consent_identifier_passkey_password():
    """The full gauntlet variant: cookie consent first, then the
    identifier screen, then the passkey interstitial (which the flow
    must escape via "Try another way" -> "Enter your password"), then
    the password screen. The screen ORDER is the contract — the flow
    is a step machine, so a script that reorders these screens tests
    a flow Google never presents."""
    return [
        {"text": "Before you continue to Google — we use cookies. Accept all",
         "clicks": {"Accept all": True}},
        {"text": "Sign in to continue. Email or phone",
         "fields": ["email"]},
        {"text": "Use your passkey to confirm it's really you. Continue. Try another way",
         "clicks": {"Try another way": True}},
        {"text": "Choose how to verify it's you: Enter your password / Google prompt",
         "clicks": {"Enter your password": True}},
        {"text": "Welcome. Enter your password",
         "fields": ["password"]},
    ]


def script_identifier_password_method_code():
    """Identifier -> password -> a 2-Step METHOD-CHOICE screen
    (Authenticator vs text message) -> the code screen. Contrast
    script_identifier_password_code below: the two differ ONLY in
    that method-choice screen — here Google offers the choice and
    the flow must click one; there the code was already sent by text
    and there is nothing to choose. Both exist because the flow's
    _choose_2fa_method step must be exercised, and must also be
    proven harmless when the choice screen never appears."""
    return [
        {"text": "Sign in to continue. Email or phone",
         "fields": ["email"]},
        {"text": "Welcome. Enter your password",
         "fields": ["password"]},
        {"text": "2-Step Verification. Choose how to verify: Google Authenticator — get a code. Text message — get a code by text",
         "clicks": {"Google Authenticator": True, "Text message": True}},
        {"text": "Enter the 6-digit code from the Google Authenticator app",
         "fields": ["code"]},
    ]


def script_password_page_with_passkey_upsell():
    """The S10's password page (Dec 1 2026): challenge/pwd carrying a
    passkey upsell that mentions 'Try another way'. The flow must fill
    the password, never click the upsell."""
    return [
        {"text": "Sign in to continue. Email or phone",
         "fields": ["email"]},
        {"text": "Welcome. Select \"Try another way\" to use your passkey for an easier, more secure sign-in. Enter your password",
         "fields": ["password"],
         "clicks": {"Try another way": True}},
        {"text": "Enter the 6-digit code from the Google Authenticator app",
         "fields": ["code"]},
    ]


def script_identifier_password_code():
    """Identifier -> password -> code screen directly, the code
    already sent by text (no method-choice screen). See
    script_identifier_password_method_code for why both variants
    exist — the pair is the contract, not duplication."""
    return [
        {"text": "Sign in to continue. Email or phone",
         "fields": ["email"]},
        {"text": "Welcome. Enter your password",
         "fields": ["password"]},
        {"text": "A text message with a 6-digit verification code was sent to your phone. Enter the code",
         "fields": ["code"]},
    ]
