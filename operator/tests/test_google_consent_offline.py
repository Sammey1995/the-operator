#!/usr/bin/env python3
"""Google consent is never clicked (Samuel's final call, Dec 17, 2026,
23:42 CST: "no stop google consent clicking").

The old google_login._dismiss_consent clicked Accept all / I agree /
Accept / Reject all during sign-in. Now a detected wall stops the flow
with a named NEEDS_MANUAL ("consent_wall: ...") so Samuel clicks it
himself, and the module carries no consent click list at all. These
tests prove the wall cases make ZERO click attempts (a spy page records
attempts, not just successful clicks — a flow that tried and missed
must fail here too), that a wall beside a usable form and a wall
mid-flow both stop, and that no-wall sign-in is unchanged, including
pages that merely mention cookies. Fakes only, no network.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
import the_operator  # noqa: F401,E402
from fake_gemini_web import FakeLoginPage  # noqa: E402
from the_operator.credentials import LoginSettings  # noqa: E402
from the_operator.switchboard.google_login import (  # noqa: E402
    CONSENT_WALL,
    NEEDS_MANUAL,
    OK,
    GoogleLoginFlow,
)


class SpyLoginPage(FakeLoginPage):
    """FakeLoginPage that also records every click ATTEMPT and submit.

    The base fake records only clicks a screen accepted; proving
    "consent never clicked" needs the stronger fact that the flow never
    even asked, so attempts are logged before delegating."""

    def __init__(self, script, url=None):
        super().__init__(script)
        self.click_attempts = []
        self.submits = 0
        self._url_override = url

    def url(self):
        return self._url_override or super().url()

    def click_button(self, *labels):
        self.click_attempts.extend(labels)
        return super().click_button(*labels)

    def click_text_at_point(self, label):
        # Base collapses this to click_button, which would double-log;
        # record once here and call the base click machinery directly.
        self.click_attempts.append(label)
        return FakeLoginPage.click_button(self, label)

    def submit(self):
        self.submits += 1
        return super().submit()


def _flow(page, mode=0, **kwargs):
    settings = LoginSettings(
        "gemini", username="fake@fakemail.com", password="notrealfakepass",
        use_login_with_google=True, use2fa_google=mode)
    return GoogleLoginFlow(page, settings, is_done=lambda: page.finished, **kwargs)


SIGN_IN = [
    {"text": "Sign in to continue. Email or phone", "fields": ["email"]},
    {"text": "Welcome. Enter your password", "fields": ["password"]},
]


class ConsentWallTests(unittest.TestCase):
    def _assert_wall(self, page, res):
        self.assertEqual(res.status, NEEDS_MANUAL)
        self.assertTrue(res.detail.startswith(CONSENT_WALL + ":"),
                        f"detail must carry the named marker: {res.detail!r}")
        self.assertIn("never clicked", res.detail)
        self.assertIn("click it yourself", res.detail)

    def test_before_you_continue_wall_zero_clicks(self):
        page = SpyLoginPage([
            {"text": "Before you continue to Google — we use cookies. Accept all. Reject all",
             "clicks": {"Accept all": True, "Reject all": True}},
        ] + SIGN_IN)
        res = _flow(page).run()
        self._assert_wall(page, res)
        self.assertEqual(page.click_attempts, [])  # not even attempted
        self.assertEqual(page.clicked, [])
        self.assertEqual(page.filled, {})
        self.assertEqual(page.submits, 0)
        self.assertEqual(page.index, 0)  # flow went nowhere past the wall

    def test_cookie_banner_variants_stop(self):
        for text in (
            "We use cookies to improve your experience. Accept all",
            "Cookie consent: Reject all or manage options",
            "This site uses cookies. I agree",
            "We use cookies. Accept",
        ):
            with self.subTest(text=text):
                page = SpyLoginPage([{"text": text,
                                      "clicks": {"Accept all": True, "Accept": True,
                                                 "I agree": True, "Reject all": True}}] + SIGN_IN)
                res = _flow(page).run()
                self._assert_wall(page, res)
                self.assertEqual(page.click_attempts, [])
                self.assertEqual(page.filled, {})

    def test_consent_host_url_stops_even_without_wall_words(self):
        page = SpyLoginPage(
            [{"text": "Google Privacy Terms", "fields": []}] + SIGN_IN,
            url="https://consent.google.com/m?continue=https://gemini.google.com")
        res = _flow(page).run()
        self._assert_wall(page, res)
        self.assertEqual(page.click_attempts, [])

    def test_wall_beside_usable_form_still_stops(self):
        # A banner over a working identifier form must not be routed
        # around by filling credentials past it.
        page = SpyLoginPage([
            {"text": "Sign in. Email or phone. We use cookies. Accept all",
             "fields": ["email"], "clicks": {"Accept all": True}},
        ] + SIGN_IN)
        res = _flow(page).run()
        self._assert_wall(page, res)
        self.assertEqual(page.filled, {})
        self.assertEqual(page.click_attempts, [])

    def test_wall_mid_flow_stops_there(self):
        page = SpyLoginPage([
            SIGN_IN[0],
            {"text": "Before you continue to Google — cookies. Accept all",
             "clicks": {"Accept all": True}},
            SIGN_IN[1],
        ])
        res = _flow(page).run()
        self._assert_wall(page, res)
        self.assertEqual(page.filled, {"email": "fake@fakemail.com"})
        self.assertNotIn("Accept all", page.click_attempts)

    def test_no_consent_click_list_in_module(self):
        # The click list was deleted, not merely unused: re-adding
        # dismissal must be a visible new decision, not a re-wire.
        import the_operator.switchboard.google_login as gl
        self.assertFalse(hasattr(gl, "_CONSENT_LABELS"))
        self.assertFalse(hasattr(GoogleLoginFlow, "_dismiss_consent"))


class NoWallUnchangedTests(unittest.TestCase):
    def test_plain_sign_in_unchanged(self):
        page = SpyLoginPage(list(SIGN_IN))
        res = _flow(page).run()
        self.assertEqual(res.status, OK)
        self.assertEqual(page.filled["email"], "fake@fakemail.com")
        self.assertEqual(page.filled["password"], "notrealfakepass")

    def test_cookies_mention_without_control_is_not_a_wall(self):
        # Footer/prose mention: the old dismissal fired on this; the
        # stop-for-Samuel consequence must not.
        page = SpyLoginPage([
            {"text": "Sign in to continue. Email or phone. Privacy. Terms. Cookies policy",
             "fields": ["email"]},
            SIGN_IN[1],
        ])
        res = _flow(page).run()
        self.assertEqual(res.status, OK)

    def test_accept_word_without_cookie_wording_is_not_a_wall(self):
        page = SpyLoginPage([
            {"text": "Sign in to continue. Email or phone. By continuing you accept the Terms",
             "fields": ["email"]},
            SIGN_IN[1],
        ])
        res = _flow(page).run()
        self.assertEqual(res.status, OK)

    def test_totp_flow_unchanged(self):
        page = SpyLoginPage(list(SIGN_IN) + [
            {"text": "Enter the 6-digit code from the Google Authenticator app",
             "fields": ["code"]},
        ])
        res = _flow(page, mode=2, totp_provider=lambda: "123456").run()
        self.assertEqual(res.status, OK)
        self.assertEqual(page.filled["code"], "123456")


if __name__ == "__main__":
    unittest.main()
