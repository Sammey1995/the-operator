"""Fake browser pieces for offline tests of the Gemini browser route and
the Google login flow — no Playwright, no network, no real accounts.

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
        if self.finished:
            return "https://gemini.google.com/app"
        return "https://accounts.google.com/v3/signin/identifier"

    def text(self):
        if self.finished:
            return ""
        return self.script[self.index].get("text", "")

    def click_button(self, *labels):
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
        return self.click_button(label)

    def fill_field(self, kind, value):
        if self.finished:
            return False
        if kind in self.script[self.index].get("fields", []):
            self.filled[kind] = value
            return True
        return False

    def submit(self):
        if not self.finished:
            self.index += 1
            return True
        return False

    def wait(self, ms):
        self.waits.append(ms)


class FakeGeminiSession:
    """The gemini_browser_engine session interface, scripted."""

    def __init__(self, signed_in=True, answer="FAKE BROWSER ANSWER", login_page=None, sign_in_after=None):
        self._signed = signed_in
        self._answer = answer
        self._login_page = login_page
        self._sign_in_after = sign_in_after  # signed_in() turns True after N calls
        self._signed_calls = 0
        self.opened = False
        self.asked = []
        self.asked_models = []  # the model kwarg of each ask, in order
        self.closed = False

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
        return self._answer

    def login_page(self):
        return self._login_page

    def close(self):
        self.closed = True


# -- reusable sign-in scripts ------------------------------------------------

def script_consent_identifier_passkey_password():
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
    return [
        {"text": "Sign in to continue. Email or phone",
         "fields": ["email"]},
        {"text": "Welcome. Enter your password",
         "fields": ["password"]},
        {"text": "A text message with a 6-digit verification code was sent to your phone. Enter the code",
         "fields": ["code"]},
    ]
