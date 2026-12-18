"""Google sign-in flow for the panel's browser engines (Dec 1, 2026).

This is the page-driving logic ONLY, written against a narrow page
interface so it can be unit-tested offline with a scripted fake page. A
real browser adapter (see gemini_web.PlaywrightLoginPage) implements the
same interface over Playwright:

    url() -> str                    current page URL
    text() -> str                   visible page text (state detection)
    click_button(*labels) -> bool   click the first visible button / link /
                                    list item matching any label
    click_text_at_point(label)      mouse-click the center of the element
                                    carrying the text (chooser rows whose
                                    handlers swallow synthetic clicks)
    fill_field(kind, value) -> bool kind is "email" | "password" | "code"
    submit() -> bool                the step's primary Next button
    wait(ms)                        pause

What the flow handles, per Sammey1995's spec:
  * cookie-consent walls ("Before you continue to Google" / banner):
    NEVER clicked (Samuel's final call, Dec 17, 2026, 23:42 CST:
    "no stop google consent clicking"). A detected wall stops the flow
    at once with a named NEEDS_MANUAL result ("consent_wall: ...") so
    Samuel clicks it himself if it appears — consent to cookies is the
    account owner's choice, not a step automation may take on his
    behalf, exactly as the Perplexity route already treated it;
  * the passkey interstitial ("Use your passkey to confirm it's really
    you"): Google tries to get ahead of the user with a passkey prompt —
    the flow clicks "Try another way" and then "Enter your password" so
    the password + 2FA path is what actually happens;
  * password entry from the credentials file (values are filled, never
    logged);
  * 2FA per the 'Use2FAGoogle' integer (see operator/credentials.py):
      0 = OFF — if Google still demands a code, that is a manual step;
      1 = Text Message 2FA Code — the flow picks the text-message option
          when Google offers a choice, reaches the code screen, and
          returns NEEDS_CODE; the caller collects the code from Sammey1995
          and hands it back via submit_code(). The panel cannot read his
          SMS — this hand-off is deliberate;
      2 = Google Authenticator/6 Digit Code — the code is generated at
          runtime by the injected totp_provider (the machine's own
          `oauthgen Google` route); keys are never read or stored here.
  * anything the flow does not recognize (CAPTCHA, Google prompt on a
    phone, recovery-email challenge, "verify it's you" walls) returns
    NEEDS_MANUAL: sign-in remains Sammey1995's step, and the flow says so
    instead of thrashing.

The flow never decides it is "done" by itself: the caller passes an
is_done() check (e.g. "the app UI is showing a signed-in session") that is
consulted between steps.
"""

import time

OK = "ok"
NEEDS_CODE = "needs_code"
NEEDS_MANUAL = "needs_manual"
ERROR = "error"

# Named marker for the consent-wall manual step. It prefixes the
# NEEDS_MANUAL detail rather than becoming a new status on purpose:
# every existing caller already routes NEEDS_MANUAL to Samuel with the
# detail intact (gemini_browser_engine.login), while a brand-new status
# would fall through those callers' branches into a generic "error" —
# the wall must arrive as a clear manual step, never as a failure.
CONSENT_WALL = "consent_wall"

# Consent-control labels, DETECTION ONLY. There is deliberately no list
# of labels to click anywhere in this module anymore: the old
# _CONSENT_LABELS click list was deleted outright (Dec 17, 2026) so no
# future edit can quietly re-wire a dismissal — re-adding consent
# clicking would have to be written from scratch, against Samuel's
# recorded call. "accept" alone is included only in combination with
# cookie/consent wording (see _consent_wall_present), because Google's
# banner variant offers a bare "Accept", while "accept" by itself also
# appears in ordinary sign-in prose.
_CONSENT_CONTROLS = ("accept all", "reject all", "i agree", "accept")
_PASSKEY_MARKERS = ("passkey", "security key", "face, fingerprint")
_MANUAL_MARKERS = (
    "not a robot",
    "recaptcha",
    "tap yes",
    "check your phone",
    "google prompt",
    "recovery email",
    "enter your phone number to get a code by text",  # phone enrollment wall, not a code screen
)


class LoginResult:
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail

    def __repr__(self):
        return f"LoginResult({self.status!r}, {self.detail!r})"


class GoogleLoginFlow:
    def __init__(self, page, settings, is_done, log=None, totp_provider=None, max_steps=24):
        self.page = page
        self.settings = settings
        self.is_done = is_done
        self.log = log or (lambda msg: None)
        self.totp_provider = totp_provider
        self.max_steps = max_steps
        self._pending_code_mode = None  # set when run() returns NEEDS_CODE

    # -- public ------------------------------------------------------------
    def run(self, supplied_code=None):
        """Drive the sign-in as far as it goes. supplied_code is a 2FA code
        the caller already collected (e.g. Sammey1995 read his text message
        before starting); when it is None and an SMS code is demanded, the
        result is NEEDS_CODE and submit_code() finishes the job."""
        return self._drive(supplied_code)

    def submit_code(self, code):
        """Continue after a NEEDS_CODE result with the code Sammey1995 supplied."""
        if self._pending_code_mode is None:
            return LoginResult(ERROR, "submit_code called but no code was requested")
        return self._drive(code)

    # -- state helpers -------------------------------------------------------
    def _text(self):
        try:
            return (self.page.text() or "").lower()
        except Exception:
            return ""

    def _consent_wall_present(self, text):
        """True when the page is showing a Google cookie-consent wall.

        Detection only — this method (and this module) has no consent
        click path. The old dismissal fired on "cookies" alone, which
        was tolerable when the consequence was one click attempt; now
        the consequence is stopping sign-in for Samuel, so the test
        must not fire on a footer cookie mention or ordinary prose:
          * "before you continue" is Google's own consent-page title
            ("Before you continue to Google") — unambiguous alone;
          * a consent.google.com URL is the consent host itself;
          * otherwise cookie/consent wording AND a consent control
            label must appear together — a banner always carries both,
            while a mention of cookies without a control is not a wall
            blocking anyone, and "accept" without cookie wording is
            ordinary sign-in text.
        Text-only is the page interface's limit (no DOM here), so a
        wall rendered without these words would be missed — it then
        presents as an unrecognized screen and the flow still stops
        NEEDS_MANUAL rather than guessing. Failing to NAME a wall is
        acceptable; clicking one never is."""
        if "before you continue" in text:
            return True
        try:
            url = self.page.url() or ""
        except Exception:
            url = ""
        if "consent.google.com" in url:
            return True
        return ("cookies" in text or "consent" in text) and any(
            label in text for label in _CONSENT_CONTROLS
        )

    def _at_code_screen(self, text):
        # Grouping is pinned with explicit parentheses (and binds
        # tighter than or): the first three are whole phrases that
        # only appear on a code screen, while "authenticator" alone
        # also appears on the method-choice screen — it counts only
        # together with "code". The parentheses keep a future edit
        # that adds a clause from silently regrouping the pair and
        # rerouting this screen test to the wrong branch.
        return (
            "enter the 6-digit code" in text
            or "enter the code" in text
            or "verification code" in text
            or ("authenticator" in text and "code" in text)
            or "text message with" in text
        )

    def _choose_2fa_method(self, text):
        """On Google's method-choice screen, pick the configured method.
        Returns True when a choice was clicked."""
        mode = self.settings.use2fa_google
        if mode == 1:
            labels = ("Text message", "Get a verification code", "Text")
        elif mode == 2:
            labels = ("Google Authenticator", "Authenticator app", "Enter a code")
        else:
            return False
        # The options are list rows of the same jsaction kind as the
        # account-chooser rows: try the point click first (some Chromium
        # builds swallow synthetic clicks on these rows), then the
        # regular button strategies.
        for label in labels:
            if self.page.click_text_at_point(label):
                self.log(f"google-login: chose 2FA method for mode {mode}")
                self.page.wait(800)
                return True
        if self.page.click_button(*labels):
            self.log(f"google-login: chose 2FA method for mode {mode}")
            self.page.wait(800)
            return True
        return False

    # -- main loop -----------------------------------------------------------
    def _drive(self, supplied_code):
        page = self.page
        settings = self.settings
        code = supplied_code
        for _step in range(self.max_steps):
            if self.is_done():
                self._pending_code_mode = None
                return LoginResult(OK, "signed in")
            text = self._text()

            # Consent wall, before every other branch — including the
            # password fill. A banner can sit beside a usable sign-in
            # form, and filling credentials around it would be treating
            # Samuel's consent choice as an obstacle to route past; his
            # call (Dec 17, 2026) is that the wall is reported plainly
            # and he clicks it himself. Checking here, every step, also
            # covers a wall that appears mid-flow, not just up front.
            # Nothing is clicked, filled, or submitted on this screen.
            if self._consent_wall_present(text):
                self.log("google-login: cookie-consent wall present; stopping for Samuel (consent is never clicked)")
                return LoginResult(
                    NEEDS_MANUAL,
                    f"{CONSENT_WALL}: Google presented a cookie-consent wall — consent is never clicked automatically; click it yourself in the browser window, then run the sign-in again",
                )

            # Password step FIRST: Google's password page can itself
            # carry a passkey upsell ('Select "Try another way" to use
            # your passkey...') — verified live on the S10, Dec 1 2026,
            # where checking the passkey branch first looped the flow
            # pwd -> selection -> pwd forever. The true passkey
            # challenge has no password field, so a successful fill is
            # unambiguous: this IS the password step.
            if page.fill_field("password", settings.password):
                self.log("google-login: entered the account password")
                page.submit()
                page.wait(900)
                continue

            # Passkey interstitial: navigate away to the password path.
            # The challenge SELECTION page also mentions passkeys (they are
            # one of the listed options) and carries a 'Try another way'
            # control — clicking it there just re-renders the list and can
            # cycle the session toward account recovery (verified live on
            # the Windows PC, Dec 1 2026), so this branch must not fire
            # once the selection is showing: the method choice below owns
            # that page.
            if any(marker in text for marker in _PASSKEY_MARKERS) and "try another way" in text and "choose how" not in text:
                if page.click_button("Try another way"):
                    self.log("google-login: passkey prompt shown; chose 'Try another way'")
                    page.wait(800)
                    continue
            # Account chooser: the profile remembers the account but the
            # session is signed out (Google lists it as 'Signed out') —
            # pick the account to continue to the password step. Verified
            # live on the S24, Dec 1 2026: without this branch the flow
            # stalls here, as the chooser has no email field to fill.
            if "choose an account" in text and (
                page.click_text_at_point(settings.username) or page.click_button(settings.username)
            ):
                self.log("google-login: picked the remembered account from the chooser")
                page.wait(900)
                continue

            # Identifier step. fill_field only succeeds when the field is
            # actually on screen, and the email field exists only here.
            if page.fill_field("email", settings.username) and self._email_just_filled(text):
                self.log("google-login: entered the account email")
                page.submit()
                page.wait(900)
                continue

            # (The password step itself runs at the top of the loop —
            # see the note there. What remains here is the challenge-
            # choice list, which carries the 'Enter your password'
            # label but no password input.)
            if "enter your password" in text and (
                page.click_text_at_point("Enter your password") or page.click_button("Enter your password")
            ):
                self.log("google-login: selected 'Enter your password' from the challenge list")
                page.wait(800)
                continue

            # 2FA method-choice screen. (Google's current wording is
            # 'Choose how you want to sign in'; the older phrasings stay
            # covered by the other clauses.) The grouping is pinned
            # with explicit parentheses: "choose how" alone identifies
            # the screen, but the older wording needs all three markers
            # together as one unit — "2-step verification" also appears
            # in the code screen's own text, which the code branch
            # below must own. Without the parentheses, a future edit
            # adding a clause could silently regroup the three markers
            # and hand this screen to the wrong branch.
            if "choose how" in text or ("2-step verification" in text and "authenticator" in text and "text" in text):
                if settings.use2fa_google == 0:
                    return LoginResult(
                        NEEDS_MANUAL,
                        "Google requires 2-Step Verification but 'Use2FAGoogle' is OFF (0) — sign in manually or set the mode in credentials.conf",
                    )
                if self._choose_2fa_method(text):
                    continue

            # 2FA code screen.
            if self._at_code_screen(text):
                mode = settings.use2fa_google
                if mode == 0:
                    return LoginResult(
                        NEEDS_MANUAL,
                        "Google asked for a verification code but 'Use2FAGoogle' is OFF (0) — sign in manually or set the mode in credentials.conf",
                    )
                if mode == 2 and code is None:
                    code = self._totp()
                    if code is None:
                        return LoginResult(
                            NEEDS_MANUAL,
                            "could not generate a Google Authenticator code on this machine (the TOTP command failed) — sign in manually",
                        )
                if code is None:
                    # SMS mode with no code yet: the clean hand-off point.
                    self._pending_code_mode = mode
                    return LoginResult(
                        NEEDS_CODE,
                        "Google sent a text-message 2FA code — the panel cannot read SMS; supply the code to finish signing in",
                    )
                if page.fill_field("code", code):
                    self.log("google-login: entered the 2FA code")
                    page.submit()
                    page.wait(900)
                    code = None
                    self._pending_code_mode = None
                    continue
                if self.is_done():
                    # The previous submit landed and the sign-in completed;
                    # the settling page still shows code-step text but its
                    # field is gone (verified live on the Windows PC, Dec 1
                    # 2026 — an error was reported for a session that had
                    # in fact just signed in).
                    self._pending_code_mode = None
                    return LoginResult(OK, "signed in")
                if self._choose_2fa_method(text):
                    # We were actually on the method-choice screen, whose
                    # text also mentions codes — the choice click moves us
                    # to the real code screen; retry with the same code.
                    continue
                return LoginResult(ERROR, "the 2FA code field was not found on the code screen")

            # Google's automation rejection ("This browser or app may not
            # be secure", the /signin/rejected page): no amount of step
            # retries gets past it, so name it precisely and stop.
            if "may not be secure" in text or "signin/rejected" in (page.url() or ""):
                return LoginResult(
                    NEEDS_MANUAL,
                    "Google rejected this browser ('This browser or app may not be secure') — the automated sign-in cannot proceed on this device; sign in manually in the browser window",
                )

            # Unrecognized verification walls are Sammey1995's step.
            if any(marker in text for marker in _MANUAL_MARKERS):
                return LoginResult(
                    NEEDS_MANUAL,
                    "Google presented a verification step the flow does not handle (device prompt / CAPTCHA / recovery challenge) — sign in manually in the browser window",
                )

            # Nothing matched this screen; give the page a beat and re-check
            # (redirects and interstitials often resolve on their own).
            page.wait(700)

        if self.is_done():
            self._pending_code_mode = None
            return LoginResult(OK, "signed in")
        return LoginResult(
            NEEDS_MANUAL,
            f"sign-in did not complete after {self.max_steps} steps — the flow stopped rather than guessing; finish it manually in the browser window",
        )

    def _email_just_filled(self, text):
        """fill_field('email') succeeding is the identifier step only when
        the page is the sign-in identifier screen (the field's presence is
        the adapter's signal); this guard keeps later screens that merely
        contain an email-looking field from looping. The adapter returns
        False for absent fields, so a True here plus an accounts.google.com
        URL (or an identifier prompt in the text) is the step."""
        url = ""
        try:
            url = self.page.url() or ""
        except Exception:
            pass
        return "accounts.google.com" in url or "email or phone" in text or "sign in" in text

    def _totp(self):
        if self.totp_provider is None:
            return None
        try:
            return self.totp_provider()
        except Exception:
            return None


def run_google_login(page, settings, is_done, log=None, totp_provider=None, supplied_code=None):
    """One-shot convenience wrapper around GoogleLoginFlow."""
    flow = GoogleLoginFlow(page, settings, is_done, log=log, totp_provider=totp_provider)
    return flow.run(supplied_code=supplied_code)


def _unused():  # keep the time import meaningful for future pacing tweaks
    return time.time()
