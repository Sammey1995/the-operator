"""Gemini web session driven through Firefox/Marionette.

This is the Gemini half of the Marionette backend (Samuel's direction,
Dec 14, 2026): the same job gemini_web.PlaywrightGeminiSession does
through Chromium — open gemini.google.com in a signed-in profile, put
the prompt in the composer, prove the turn started, wait for the new
turn's answer, apply and verify a model selection when one is asked
for — done here by driving Firefox through
switchboard/marionette_session.py instead.

Why this is a port and not a rewrite: the choreography in gemini_web.py
is the product of weeks of live failure analysis (the stale-answer
gate, the turn-started proof, the rollback fast-fail, the picker
read-back rule). Its page knowledge — the selectors, the in-page read
scripts, the picker state machine, the pure signature test — is all
transport-independent, so this module IMPORTS those pieces from
gemini_web and re-expresses only the transport operations (locator
clicks, visibility probes, keyboard fills) in Marionette terms. A
Gemini-side markup change still lands in exactly one place:
gemini_web's constants and scripts, which both sessions read.

The engine-facing interface is identical to PlaywrightGeminiSession —
open / signed_in / ask / login_page / close — so
gemini_browser_engine treats the two backends interchangeably and
chooses between them by config alone (`browser.backend`).

What does NOT port, stated plainly (the honest gaps):
- The send-path capture (gemini_web's MUSE_PANEL_SEND_CAPTURE
  diagnostic) is a Playwright/CDP instrument: network interception,
  CDP channel events, console/pageerror listeners, and a Playwright
  binding have no Marionette equivalent — Marionette offers no
  network or console event stream. The capture therefore stays a
  Playwright-route diagnostic; this session simply has no capture
  hooks. The ask's CORRECTNESS gates (baseline snapshot, turn-started
  proof, rollback signature) are DOM proofs, not capture, and are all
  ported — only the observational layer is missing.
- Trusted hover and trusted point-clicks: Playwright's mouse is a
  real input pipeline; this session layer exposes no pointer API, so
  the picker's submenu hover and the login adapter's point click use
  dispatched DOM mouse events at the element's center — the same
  event sequence a real hover/click produces, delivered synthetically.
  They are fallbacks in the same positions the Playwright code keeps
  its own fallbacks, and the picker's read-back verification (not the
  click mechanism) is what a selection's success is judged on.
- bring_to_front: the hazard it guards against is a Chromium tab
  throttled because another window owns the shared display. The
  Firefox this route drives has one window on its own virtual
  display, so there is no foreground to claim; the call is a
  deliberate no-op here (noted at the call site).

Sign-in honesty, as everywhere in this program: this route drives
whatever Firefox profile the route was launched with (on the Mint VM,
the muse-worker profile). It never signs in; a signed-out profile is
reported through signed_in() == False and the engine's needs_signin,
exactly as on the Playwright route.
"""

import time
import urllib.parse

# FIX-010 (Dec 15, 2026): the shared not-on-a-loop-thread guard. The
# Marionette branch starts no Playwright, so it can never produce the
# sync-in-async error — but its blocking socket I/O on a loop thread
# would freeze the loop SILENTLY (no exception, no capture), so it
# takes the same up-front refusal as the Playwright start.
from .playwright_guard import assert_not_on_loop_thread

from .gemini_web import (
    APP_URL,
    MODEL_SELECTIONS,
    ModelSelectionError,
    resolve_model_selection,
    _ACCOUNT_PROOF_JS,
    _ACCOUNT_SELECTORS,
    _ASK_BUDGET_SLACK_S,
    _COMPOSER_TEXT_JS,
    _DISMISS_DIALOG_JS,
    _DOM_SEND_JS,
    _EDITOR_SELECTORS,
    _FIELD_SELECTORS,
    _GENERATION_PROBE_CHECKS,
    _GENERATION_PROBE_PAUSE_S,
    _LEVEL_ITEM_SELECTOR,
    _MODE_ITEM_SELECTOR,
    _NEXT_SELECTORS,
    _PICKER_BUTTON_SELECTOR,
    _PICKER_DOM_CLICK_JS,
    _PICKER_STATE_JS,
    _PROBE_PHASES,
    _RESPONSE_COUNT_JS,
    _RESPONSE_SELECTORS,
    _RESPONSE_TEXT_JS,
    _ROLLBACK_MAX_RESENDS,
    _ROLLBACK_WATCH_SLICE_MAX_S,
    _ROLLBACK_WATCH_SLICE_S,
    _ROUND_ONE_WAIT_CAP_S,
    _SEND_SELECTORS,
    _SIGNIN_SELECTORS,
    _THINKING_ITEM_SELECTOR,
    _USER_TURN_SELECTORS,
    _USER_TURNS_JS,
    _level_key_of,
    _model_key_of,
    _rollback_signature_hit,
)
from .marionette_session import ENTER_KEY, MarionetteError, MarionetteSession, MarionetteUnavailable

# The CSS half of gemini_web's sign-in selectors. The other half uses
# Playwright's :text-is() engine syntax, which is not CSS and would
# make Firefox's selector parser reject the whole query; the 'Sign in'
# text control those two selectors name is probed in-page instead
# (_SIGNIN_TEXT_JS), with the same proof standard (a VISIBLE control
# whose text is exactly 'Sign in').
_SIGNIN_CSS_SELECTORS = tuple(s for s in _SIGNIN_SELECTORS if ":text-is" not in s)

# -- in-page probes (script BODIES for Marionette's ExecuteScript: the
# protocol runs the script as a function body with `arguments` bound,
# unlike Playwright's evaluate, which takes a function. gemini_web's
# own scripts are function expressions and go through _eval_fn below;
# the probes written for this module are bodies directly.)

_VISIBLE_JS = """
    /* mx-gemini-visible */
    const el = document.querySelector(arguments[0]);
    if (!el) return false;
    if (!el.getClientRects().length) return false;
    const style = window.getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
"""

_SIGNIN_TEXT_JS = """
    /* mx-gemini-signin-text */
    return [...document.querySelectorAll('a, button')]
        .some(e => e.getClientRects().length
                   && (e.textContent || '').trim() === 'Sign in');
"""

_GENERATING_JS = """
    /* mx-gemini-generating */
    const btn = document.querySelector(
        "button[aria-label*='Stop'], button[aria-label*='stop']");
    return !!(btn && btn.getClientRects().length);
"""

# FIX-011 probes (Dec 15, 2026): the same completion/text-mode
# evidence the Playwright session reports, in Marionette script-body
# form. The affordance count mirrors gemini_web.answer_diagnostics:
# Copy / Good / Bad response controls exist only under a COMPLETED
# response, so their presence is the page's own "this turn finished"
# signal — a status label scraped mid-generation has none.
_AFFORDANCES_JS = """
    /* mx-gemini-affordances */
    return document.querySelectorAll(
        "model-response button[aria-label*='Copy'], "
        + "model-response button[aria-label*='Good response'], "
        + "model-response button[aria-label*='Bad response']").length;
"""

# Text-mode probe: returns "no-composer" when the composer cannot be
# located (mode unverifiable — the caller must not submit), "clean"
# when no image tool pill is active, "clicked" when an active pill
# was found and clicked (the caller re-probes to verify it cleared).
_TEXT_MODE_JS = """
    /* mx-gemini-textmode */
    const ed = document.querySelector(
        "rich-textarea div[contenteditable='true']")
        || document.querySelector("div[contenteditable='true'][role='textbox']");
    if (!ed) return "no-composer";
    const pill = document.querySelector(
        "button[aria-pressed='true'][aria-label*='image' i], "
        + "button[aria-pressed='true'][aria-label*='Create images' i], "
        + "[data-test-id*='image' i][aria-pressed='true']");
    if (!pill) return "clean";
    pill.click();
    return "clicked";
"""

_TEXT_MODE_PILL_JS = """
    /* mx-gemini-textmode-pill */
    return !!document.querySelector(
        "button[aria-pressed='true'][aria-label*='image' i], "
        + "button[aria-pressed='true'][aria-label*='Create images' i], "
        + "[data-test-id*='image' i][aria-pressed='true']");
"""

# Prompt delivery into Gemini's Quill composer, one shot: focus the
# editor, select whatever it currently holds (a restored draft must be
# REPLACED, never appended to), then insert the whole prompt as a
# single editing operation. Two mechanisms, in order: execCommand
# insertText — the editing primitive a real paste/IME commit takes,
# which Quill's input handling consumes into its document model — and,
# when the browser refuses it, a synthetic insertText beforeinput
# event (the signal a keystroke produces; the route that carries
# Perplexity's Lexical composer, see perplexity_marionette). Which
# mechanism ran is returned for the log; whether it WORKED is never
# judged here — the caller re-reads the composer and compares, the
# verified-delivery gate this backend family exists because of
# (bulk SendKeys loses text in these editors; see _deliver_prompt).
_INSERT_TEXT_JS = """
    /* mx-gemini-insert */
    const sels = arguments[0];
    const text = arguments[1];
    let box = null;
    for (const s of sels) {
        box = document.querySelector(s);
        if (box) break;
    }
    if (!box) return "";
    box.focus();
    const selectAll = () => {
        const range = document.createRange();
        range.selectNodeContents(box);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
    };
    selectAll();
    let viaExec = false;
    try { viaExec = document.execCommand('insertText', false, text); }
    catch (e) { viaExec = false; }
    if (viaExec) return "execCommand";
    // execCommand refused (or is unavailable): re-select before the
    // event route — a refused execCommand can leave the selection
    // collapsed, and the event must still replace the whole draft.
    selectAll();
    box.dispatchEvent(new InputEvent('beforeinput', {
        inputType: 'insertText', data: text, bubbles: true, cancelable: true,
    }));
    return "event";
"""

_FOCUS_JS = """
    /* mx-gemini-focus */
    const el = document.querySelector(arguments[0]);
    if (el) { el.focus(); return true; }
    return false;
"""

# Hover, for the mode picker's Thinking-level submenu (which opens on
# hover): dispatch the mouse-entry event sequence at the item's
# center. Synthetic — see the module docstring's honest-gaps list;
# the click fallback behind it is the same one the Playwright session
# keeps behind its trusted hover.
_HOVER_JS = """
    /* mx-gemini-hover */
    const el = document.querySelector(arguments[0]);
    if (!el || !el.getClientRects().length) return false;
    const rect = el.getBoundingClientRect();
    const opts = {
        bubbles: true, cancelable: true, view: window,
        clientX: rect.left + rect.width / 2,
        clientY: rect.top + rect.height / 2,
    };
    for (const type of ['pointerover', 'mouseover', 'pointerenter', 'mouseenter', 'mousemove']) {
        el.dispatchEvent(new MouseEvent(type, opts));
    }
    return true;
"""

# A point click at an element's center: the full press sequence
# dispatched on the element itself. Used where the Playwright code
# uses a real mouse point click (the picker button's last resort, the
# login flow's account-chooser rows) — the rows those exist for
# swallow plain DOM click() calls in some shells, and the press
# sequence is the part of a real click they were listening for.
_POINT_CLICK_JS = """
    /* mx-gemini-point-click */
    const el = document.querySelector(arguments[0]);
    if (!el || !el.getClientRects().length) return false;
    const rect = el.getBoundingClientRect();
    const opts = {
        bubbles: true, cancelable: true, view: window, button: 0,
        clientX: rect.left + rect.width / 2,
        clientY: rect.top + rect.height / 2,
    };
    el.dispatchEvent(new PointerEvent('pointerdown', opts));
    el.dispatchEvent(new MouseEvent('mousedown', opts));
    el.dispatchEvent(new PointerEvent('pointerup', opts));
    el.dispatchEvent(new MouseEvent('mouseup', opts));
    el.dispatchEvent(new MouseEvent('click', opts));
    return true;
"""

# The login page's point click is addressed by visible TEXT, not
# selector (the chooser rows carry the account name, not a stable
# selector): find the most specific visible element carrying the
# label and point-click it, in one in-page pass.
_POINT_CLICK_TEXT_JS = """
    /* mx-gemini-point-click-text */
    const label = arguments[0];
    const els = [...document.querySelectorAll('button, a, [role="button"], [role="link"], [role="option"], li, div')];
    const visible = els.filter(e => e.getClientRects().length);
    const containing = visible
        .filter(e => (e.textContent || '').includes(label))
        .sort((a, b) => (a.textContent || '').length - (b.textContent || '').length);
    if (!containing.length) return false;
    const el = containing[0];
    const rect = el.getBoundingClientRect();
    const opts = {
        bubbles: true, cancelable: true, view: window, button: 0,
        clientX: rect.left + rect.width / 2,
        clientY: rect.top + rect.height / 2,
    };
    el.dispatchEvent(new PointerEvent('pointerdown', opts));
    el.dispatchEvent(new MouseEvent('mousedown', opts));
    el.dispatchEvent(new PointerEvent('pointerup', opts));
    el.dispatchEvent(new MouseEvent('mouseup', opts));
    el.dispatchEvent(new MouseEvent('click', opts));
    return true;
"""

# Click a visible element by its exact text, whatever its tag — the
# 'Couldn't connect' banner's Reload control is not a <button> in
# Gemini's shell (a button-only search missed it live on the
# Playwright route), so this scan is tag-agnostic like the
# :text-is('Reload') locator it replaces.
_TEXT_CLICK_JS = """
    /* mx-gemini-text-click */
    const label = arguments[0];
    const els = [...document.querySelectorAll('button, a, [role="button"], div, span')];
    const target = els.find(e => e.getClientRects().length
                                 && (e.textContent || '').trim() === label);
    if (!target) return false;
    target.click();
    return true;
"""

_ESCAPE_JS = """
    /* mx-gemini-escape */
    document.dispatchEvent(new KeyboardEvent('keydown', {
        key: 'Escape', code: 'Escape', keyCode: 27, which: 27,
        bubbles: true, cancelable: true,
    }));
    return true;
"""


def _same_text(a, b):
    """Whitespace-insensitive comparison for the composer check:
    contenteditable boxes legitimately re-wrap/re-space text, so the
    check compares word sequences, not raw characters — but any
    missing or extra WORD (the 'W' failure on the Perplexity route)
    still fails it. Same helper, same reasoning, as
    perplexity_marionette._same_text."""
    return " ".join(str(a or "").split()) == " ".join(str(b or "").split())


class MarionetteGeminiSession:
    """One Firefox session against gemini.google.com, over Marionette.

    The interface mirrors PlaywrightGeminiSession exactly — the
    engine cannot tell the two apart — and the ask's internal
    structure (rounds, budget, baseline gating, rollback fast-fail)
    is the Playwright session's, step for step; where a step was a
    Playwright mechanism, the comment at the port names the Marionette
    mechanism standing in for it.

    `session_factory` is injectable for offline tests: production
    gets a real MarionetteSession for the configured host/port; tests
    pass a scripted fake implementing the same narrow interface
    (open, close, goto, url, evaluate, find_element, find_elements,
    click, clear, send_keys, element_text, click_button, wait).
    Config pacing knobs (picker_wait_s, editor_wait_s, turn_started_s,
    response_poll_s, probe_phases) exist mostly so the offline tests
    can run the loops at full speed; their defaults ARE the Playwright
    session's production values.
    """

    def __init__(self, cfg=None, log=None, session_factory=None):
        cfg = cfg or {}
        self.log = log or (lambda msg: None)
        self.host = cfg.get("host", "127.0.0.1")
        self.port = int(cfg.get("port", 2828))
        # Per-command socket timeout for the Marionette client. Page
        # navigations are the slow commands (the server answers when
        # the load lands), so this is generous; the ask enforces its
        # own overall budget separately.
        self.command_timeout_s = float(cfg.get("command_timeout_s", 120))
        self.picker_wait_s = float(cfg.get("picker_wait_s", 12))
        self.picker_submenu_wait_s = float(cfg.get("picker_submenu_wait_s", 10))
        self.editor_wait_s = float(cfg.get("editor_wait_s", 90))
        self.turn_started_s = float(cfg.get("turn_started_s", 30))
        self.response_poll_s = float(cfg.get("response_poll_s", 1.5))
        phases = cfg.get("probe_phases")
        self._probe_phases = (
            tuple(tuple(p) for p in phases) if phases else _PROBE_PHASES)
        self._session_factory = session_factory
        self._session = None
        # The ask's cross-call state, with the same lifetimes as the
        # Playwright session's: the most recent round's pre-send
        # baseline (kept so ask() can keep waiting on a still-
        # generating round-1 turn instead of reloading over its live
        # stream), its turn-started proof (the baseline alone only
        # shows a send was ATTEMPTED), and the per-ask rollback
        # re-send allowance (reset by ask() on entry — the cap is per
        # ask, not per round or per session).
        self._last_baseline = None
        self._last_turn_started = False
        self._rollback_resends_used = 0

    # -- lifecycle -----------------------------------------------------------

    def _ensure_session(self):
        if self._session is None:
            # FIX-010: the earliest Marionette touch point — every
            # path (open, ask, probes) funnels through here before
            # the socket opens. On a loop thread the blocking socket
            # I/O below would freeze the caller's loop without any
            # error surfacing; refuse with the named infra error
            # instead (SyncInAsyncContextError, classified
            # seat_infra_error by the engine, same as the Playwright
            # branch's refusal).
            assert_not_on_loop_thread(
                "MarionetteGeminiSession session open (blocking "
                "Marionette socket I/O)",
                seat="gemini session (marionette)",
                routing="in-process MarionetteGeminiSession._ensure_session",
            )
            if self._session_factory is not None:
                candidate = self._session_factory()
            else:
                candidate = MarionetteSession(
                    host=self.host, port=self.port, log=self.log,
                    timeout_s=self.command_timeout_s,
                )
            # FIX-058 (Dec 17, 2026): cache ONLY after open() succeeds.
            # Assigning self._session first meant a failed open (Firefox
            # down, "maximum active sessions", hello garbage) was cached
            # for the process lifetime: every later call reused the
            # unopened object and failed session-less even after Firefox
            # recovered, and no except clause downstream covered every
            # failure type. A failed candidate is closed best-effort and
            # forgotten, so the next call retries from scratch.
            try:
                candidate.open()
            except BaseException:
                try:
                    candidate.close()
                except Exception:
                    pass
                raise
            self._session = candidate
        return self._session

    def open(self):
        self._ensure_session()
        self._goto_app()

    def close(self):
        # Deletes the WebDriver session and closes the socket; the
        # route Firefox itself keeps running (it is the route's
        # browser, shared by every backend user — closing the panel's
        # session must not close Samuel's Firefox route).
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                # Teardown, like everywhere in this codebase: closing
                # must never mask the result that prompted it.
                pass
            self._session = None

    def _drop_session(self):
        """Forget a session whose transport died, so the next call
        rebuilds instead of reusing a corpse (the same discipline as
        the Perplexity backend's _drop_session)."""
        self.close()

    def _goto_app(self):
        session = self._ensure_session()
        try:
            if APP_URL not in session.url():
                session.goto(APP_URL)
            session.wait(1200)
        except MarionetteUnavailable:
            # Transport death is not a navigation hiccup: the caller
            # must hear 'unavailable', not poll a dead browser through
            # a 65-second sign-in probe and report a misleading
            # needs_signin.
            raise
        except MarionetteError as exc:
            self.log(f"gemini-marionette: navigation to {APP_URL} hiccup: {exc}")

    def _reload(self):
        """Reload the current page (the reload round's fresh load).
        Marionette has no reload command distinct from navigation;
        navigating to the current URL is the same full fresh load the
        Playwright session's page.reload() produces."""
        session = self._ensure_session()
        try:
            current = session.url()
            session.goto(current if current else APP_URL)
        except MarionetteUnavailable:
            raise
        except MarionetteError as exc:
            self.log(f"gemini-marionette: ask reload hiccup: {exc}")

    # -- transport helpers -----------------------------------------------------

    def _eval_fn(self, fn_js, *args):
        """Run one of gemini_web's function-expression scripts.

        Playwright's evaluate takes a FUNCTION and calls it with the
        argument; Marionette's ExecuteScript takes a script BODY with
        `arguments` bound. This adapter bridges the two without
        editing the shared scripts (editing them would fork the page
        knowledge the port exists to reuse): the body wraps the
        function expression and applies it to the same arguments, so
        `return (fn)(...arguments)` under Marionette is exactly
        `page.evaluate(fn, arg)` under Playwright."""
        if args:
            script = "return (%s)(...arguments);" % fn_js
        else:
            script = "return (%s)();" % fn_js
        return self._ensure_session().evaluate(script, *args)

    def _probe_js(self, script, timeout_ms, *args):
        """Poll an in-page boolean probe until it answers true or the
        timeout passes — the shape of Playwright's is_visible(timeout)
        checks, which wait for the state instead of sampling it once:
        on the loaded shells this panel serves, a single instant read
        is how a not-yet-painted control gets misread as absent (the
        Dec 6 2026 reload-over-a-live-turn failure began as exactly
        that misread). A probe whose read FAILS (page mid-navigation)
        is not evidence either way, so the poll continues to the
        deadline rather than answering false early."""
        session = self._ensure_session()
        deadline = time.time() + max(0, timeout_ms) / 1000.0
        while True:
            try:
                if session.evaluate(script, *args):
                    return True
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                pass
            if time.time() >= deadline:
                return False
            session.wait(100)

    def _visible(self, selector, timeout_ms=700):
        """True when the selector's first match is visible (rendered
        box, not display:none / visibility:hidden) — Playwright's
        locator(selector).first.is_visible(timeout) in Marionette
        terms."""
        return self._probe_js(_VISIBLE_JS, timeout_ms, selector)

    def _generating(self, timeout_ms=1000):
        # The Stop button is the page's own "still streaming" signal:
        # _await_response consults it so a response whose text pauses
        # mid-stream is not mistaken for a finished, stable one.
        return self._probe_js(_GENERATING_JS, timeout_ms)

    # -- session state ---------------------------------------------------------

    def signed_in(self):
        try:
            return self._signed_in_live()
        except MarionetteUnavailable:
            self._drop_session()
            raise

    def _signed_in_live(self):
        session = self._ensure_session()
        # Mid-sign-in the page sits on accounts.google.com, and the
        # login flow consults this check between steps: navigating
        # back to the app here would destroy the flow's page state on
        # every step (the bug that stalled the first live login
        # attempts, Dec 1 2026). A sign-in page is by definition not
        # a signed-in session.
        if "accounts.google.com" in session.url():
            return False
        self._goto_app()
        # Poll for a decisive signal (see the selector notes in
        # gemini_web): the account button proves a session; a 'Sign
        # in' control still visible on three consecutive checks proves
        # there is none (a single sighting can be a loading transient
        # while the signed-in shell hydrates). Neither signal within
        # the poll budget fails closed — never the editor.
        signin_streak = 0
        for phase, (budget_s, check_ms, pause_ms) in enumerate(self._probe_phases):
            deadline = time.time() + budget_s
            while True:
                for selector in _ACCOUNT_SELECTORS:
                    if self._visible(selector, check_ms):
                        return True
                if phase > 0 and self._dom_account_proof():
                    return True
                if self._signin_control_visible(check_ms):
                    signin_streak += 1
                    if signin_streak >= 3:
                        return False
                else:
                    signin_streak = 0
                if time.time() >= deadline:
                    break
                session.wait(pause_ms)
        return False

    def _signin_control_visible(self, check_ms):
        """Any sign-in control visible: the CSS selectors, or the
        exact-text 'Sign in' control the Playwright :text-is pair
        names, probed in-page (see _SIGNIN_CSS_SELECTORS)."""
        for selector in _SIGNIN_CSS_SELECTORS:
            if self._visible(selector, check_ms):
                return True
        try:
            return bool(self._ensure_session().evaluate(_SIGNIN_TEXT_JS))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False

    def _dom_account_proof(self):
        """Existence scan for the two positive session proofs anywhere
        in the page DOM (the patient poll phase's second net — see
        gemini_web's _ACCOUNT_PROOF_JS). True/False when the scan ran;
        None when it could not — an inconclusive scan changes nothing
        and the poll simply continues."""
        try:
            return bool(self._eval_fn(_ACCOUNT_PROOF_JS))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return None

    # -- model selection -----------------------------------------------------
    # The picker mechanics are gemini_web's (the state script, the
    # match helpers, the apply-and-verify discipline); only the click
    # and hover mechanisms differ, and they are named at each port.

    def _picker_state(self):
        """The picker's current state in one DOM read (see
        gemini_web's _PICKER_STATE_JS), or None when the read itself
        could not be made (renderer unreachable). An unreadable
        picker is proof of nothing: pollers treat None as "not there
        yet", and the apply path treats a picker that never reads as
        a failure — never as a state it may assume."""
        try:
            state = self._eval_fn(_PICKER_STATE_JS)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return None
        return state if isinstance(state, dict) else None

    def _wait_picker(self, predicate, timeout_s):
        """Poll the picker state until predicate(state) holds and
        return that state; None at the deadline. The waits in this
        section are all of this shape because the loaded shells this
        panel serves render the picker as slowly as everything else —
        a single fixed sleep would either race them or tax every
        healthy ask."""
        session = self._ensure_session()
        deadline = time.time() + timeout_s
        while True:
            state = self._picker_state()
            if state is not None and predicate(state):
                return state
            if time.time() >= deadline:
                return None
            session.wait(500)

    def _element_click_picker_button(self):
        # The first mechanism: a WebDriver element click on the
        # picker button — the driver-level click, standing in for the
        # Playwright locator click.
        session = self._ensure_session()
        try:
            element_id = session.find_element(_PICKER_BUTTON_SELECTOR)
            if not element_id:
                return False
            session.click(element_id)
            return True
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError as exc:
            self.log(f"gemini-marionette: model picker button click failed: {exc}")
            return False

    def _dom_click_picker_button(self):
        """DOM-click the picker button element itself — the
        mechanism _dom_send already relies on for shells where a
        synthesized driver click reports success and is swallowed."""
        try:
            return bool(self._eval_fn(_PICKER_DOM_CLICK_JS))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False

    def _point_click_picker_button(self):
        """A point click at the picker button's center — the last
        resort, standing in for the Playwright session's real mouse
        click (see the module docstring: the press sequence is
        dispatched synthetically at the same coordinates)."""
        try:
            return bool(self._ensure_session().evaluate(
                _POINT_CLICK_JS, _PICKER_BUTTON_SELECTOR))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False

    def _open_picker_menu(self):
        """Open the mode menu and wait until it reads open. The
        button toggles the menu, so a click is made only when the
        state read says the menu is closed — a blind click could
        close an already-open menu and every later read would chase
        a state that is not there.

        The attempts escalate across click mechanisms — element
        click, DOM click, element click again, point click — with a
        settle beat between them, because one mechanism landing is
        not guaranteed: in the Dec 6 2026 live work one open attempt
        found no menu at all across two clicks (the click is consumed
        by the closing overlay's click shield, or swallowed by a
        re-render the selection change triggered), while the same
        click moments later — or another mechanism — opened it.
        Each attempt is followed by a patient poll, never a single
        read, for the usual loaded-shell reason."""
        session = self._ensure_session()
        for attempt in (1, 2, 3, 4):
            state = self._picker_state()
            if state and state.get("menuOpen"):
                return True
            if attempt == 2:
                acted = self._dom_click_picker_button()
            elif attempt == 4:
                acted = self._point_click_picker_button()
            else:
                acted = self._element_click_picker_button()
            if acted and self._wait_picker(lambda s: bool(s.get("menuOpen")), self.picker_wait_s):
                return True
            session.wait(1000)
        state = self._picker_state()
        return bool(state and state.get("menuOpen"))

    def _open_thinking_submenu(self):
        """Open the Thinking level submenu inside the (already open)
        mode menu. Hover is what opens it — verified live in the
        Dec 6 2026 discovery — and a click on the item is the
        fallback for shells where the hover does not land. The hover
        here is the dispatched-event stand-in (see _HOVER_JS); the
        fallback order is the Playwright session's own."""
        session = self._ensure_session()
        for _attempt in (1, 2):
            state = self._picker_state()
            if state and state.get("submenuOpen"):
                return True
            try:
                session.evaluate(_HOVER_JS, _THINKING_ITEM_SELECTOR)
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                pass
            if self._wait_picker(lambda s: bool(s.get("submenuOpen")), self.picker_submenu_wait_s):
                return True
            try:
                element_id = session.find_element(_THINKING_ITEM_SELECTOR)
                if element_id:
                    session.click(element_id)
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                pass
            if self._wait_picker(lambda s: bool(s.get("submenuOpen")), self.picker_submenu_wait_s):
                return True
        state = self._picker_state()
        return bool(state and state.get("submenuOpen"))

    @staticmethod
    def _radio_index(items, key_of, wanted):
        """The index of the radio representing `wanted` within one
        menu's own radio list (the order _PICKER_STATE_JS reports,
        which is the order the element enumeration in
        _click_picker_radio walks), or None when the menu offers no
        such radio."""
        for index, item in enumerate(items or []):
            if key_of(item) == wanted:
                return index
        return None

    def _click_picker_radio(self, selector, index):
        session = self._ensure_session()
        try:
            ids = session.find_elements(selector)
            if index >= len(ids):
                return False
            session.click(ids[index])
            return True
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError as exc:
            self.log(f"gemini-marionette: model picker radio click failed: {exc}")
            return False

    def _picker_settle(self):
        """A short settle after a radio click: the click closes the
        whole menu, and a state read taken mid-switch can still show
        the outgoing selection (the Dec 6 2026 discovery caught the
        picker button briefly naming the previous model with the new
        model's level). Every verification read happens after this
        settle, never straight off the click."""
        self._ensure_session().wait(1200)

    def _picker_selection_verified(self, model_key, level_key):
        """Read-back proof that the picker now shows exactly the
        requested state: reopen the menu and compare the checked
        model radio, then (when a level is part of the selection)
        open the submenu and compare the checked level radio. The
        picker button's own label is NOT accepted as this proof —
        it omits the level when the level is Low, so it cannot
        distinguish neon-low from a neon selection whose level was
        never set."""
        if not self._open_picker_menu():
            return False
        state = self._picker_state()
        if state is None or _model_key_of(state.get("model") or {}) != model_key:
            return False
        if level_key is None:
            return True
        if not self._open_thinking_submenu():
            return False
        state = self._picker_state()
        return state is not None and _level_key_of(state.get("level") or {}) == level_key

    def _close_picker_menu(self):
        session = self._ensure_session()
        # Escape, the Playwright session's mechanism, two ways: the
        # WebDriver key to the body element (a real key event), and —
        # when no body element answers — a dispatched keydown, which
        # is what the menu's own dismissal listener reads.
        try:
            body = session.find_element("body")
            if body:
                session.send_keys(body, "\ue00c")  # WebDriver codepoint: Escape
                return
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass
        try:
            session.evaluate(_ESCAPE_JS)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass

    def _apply_model_selection(self, selection_key):
        """Drive the mode picker to MODEL_SELECTIONS[selection_key]
        and verify the result by reading the picker's checked radios
        back. Raises ModelSelectionError when the target state
        cannot be reached or cannot be verified — the ask then fails
        loudly instead of being served by the wrong model. Radios
        already showing the requested state are not clicked: an
        ask whose selection is already in force costs only the
        read-backs. Two full passes are allowed, because a first
        pass can lose a click to a page that is still settling after
        a model switch; a state that still does not verify after
        the second pass is a failure, not a third guess."""
        model_key, level_key = MODEL_SELECTIONS[selection_key]
        self._goto_app()
        for pass_no in (1, 2):
            # -- the model radio --
            if not self._open_picker_menu():
                raise ModelSelectionError(
                    f"model selection {selection_key!r}: the mode picker menu would not open")
            state = self._picker_state()
            if state is None:
                raise ModelSelectionError(
                    f"model selection {selection_key!r}: the mode picker state could not be read")
            if _model_key_of(state.get("model") or {}) != model_key:
                index = self._radio_index(state.get("models"), _model_key_of, model_key)
                if index is None:
                    offered = [(i.get("label"), i.get("sublabel")) for i in state.get("models") or []]
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the mode menu offers no "
                        f"{model_key!r} radio (it offers: {offered})")
                if not self._click_picker_radio(_MODE_ITEM_SELECTOR, index):
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the {model_key!r} radio could not be clicked")
                self._picker_settle()
            # -- the thinking-level radio --
            if level_key is not None:
                if not self._open_picker_menu():
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the mode picker menu would not reopen for the thinking level")
                if not self._open_thinking_submenu():
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the Thinking level submenu would not open")
                state = self._picker_state()
                if state is None:
                    raise ModelSelectionError(
                        f"model selection {selection_key!r}: the thinking level state could not be read")
                if _level_key_of(state.get("level") or {}) != level_key:
                    index = self._radio_index(state.get("levels"), _level_key_of, level_key)
                    if index is None:
                        offered = [(i.get("label"), i.get("sublabel")) for i in state.get("levels") or []]
                        raise ModelSelectionError(
                            f"model selection {selection_key!r}: the thinking submenu offers no "
                            f"{level_key!r} radio (it offers: {offered})")
                    if not self._click_picker_radio(_LEVEL_ITEM_SELECTOR, index):
                        raise ModelSelectionError(
                            f"model selection {selection_key!r}: the {level_key!r} radio could not be clicked")
                    self._picker_settle()
            # -- verify by read-back before anything is sent --
            if self._picker_selection_verified(model_key, level_key):
                self.log(f"gemini-marionette: model selection applied and verified: {selection_key}")
                self._close_picker_menu()
                return
            self.log(f"gemini-marionette: model selection {selection_key!r} did not verify on pass {pass_no}"
                     + ("; retrying once" if pass_no == 1 else ""))
        raise ModelSelectionError(
            f"model selection {selection_key!r} could not be verified after two passes "
            "(the picker would not settle on the requested model/thinking level)")

    # -- ask -------------------------------------------------------------------

    def ask(self, prompt, timeout_s=300, model=None):
        try:
            return self._ask_live(prompt, timeout_s=timeout_s, model=model)
        except MarionetteUnavailable:
            self._drop_session()
            raise

    def _ask_live(self, prompt, timeout_s=300, model=None):
        self._ensure_session()
        if model is not None:
            # A requested selection is applied and verified BEFORE
            # anything is sent (see _apply_model_selection): an ask
            # that cannot prove it is talking to the requested model
            # fails loudly here instead of being quietly served by
            # the profile's leftover selection. The session accepts
            # only canonical selection keys — resolving caller text
            # (and ignoring API-route model names) is the engine's
            # job, so a value that does not resolve to a key here is
            # a programming error and raises as one. With model=None
            # the picker is never touched: the pre-Dec-6 behavior,
            # exactly.
            try:
                key = resolve_model_selection(model)
            except ValueError as exc:
                raise ModelSelectionError(str(exc)) from exc
            if key is None:
                raise ModelSelectionError(
                    f"ask got model={model!r}, which is not a Gemini web model selection "
                    f"(one of: {', '.join(sorted(MODEL_SELECTIONS))})")
            self._apply_model_selection(key)
        # Two rounds: if the first round's send never confirms or its
        # response never stabilizes, reload the app and ask again.
        # The app instance a login flow lands on can render the full
        # signed-in shell while its composer accepts text whose send
        # silently never starts a turn (verified live on the S24 and
        # the S9+, Dec 2 2026 — repeated 315 s no-answer asks with the
        # prompt left sitting in the composer, in browsers whose next
        # lifetime asked fine); a reload gives the shell a fresh,
        # post-auth load, which is what a user would do.
        # The response waits share one budget: timeout_s plus the
        # _ASK_BUDGET_SLACK_S allowance for the send phases and the
        # reload. Round 1's wait is capped (_ROUND_ONE_WAIT_CAP_S) so
        # a page instance that will never render its response cannot
        # eat the whole window — the caller's own op timeout is
        # timeout_s + 120, and an ask that outlasts it is reported
        # as a dead daemon while it is still running (verified live
        # on the Laptop VM guest, Dec 2 2026).
        started = time.time()
        budget = float(timeout_s)  # FIX-086: timeout_s is the TOTAL deadline; the old +90 slack is exactly the live overrun (120s cap -> 228s). Send/reload phases spend from it
        # A fresh ask gets a fresh rollback re-send allowance (see
        # _await_turn_answer): the counter lives on the session
        # because _ask_once and its wait are separate calls, but
        # its lifetime is exactly this ask.
        self._rollback_resends_used = 0
        for round_no in (1, 2):
            remaining = budget - (time.time() - started)
            if remaining <= 15:
                break
            # FIX-086 reserve: round 1 may not eat the whole total
            # deadline, or the live-turn wait and any legitimate
            # reload round have nothing left (the old +90 slack was
            # that reserve, added OUTSIDE the cap).  A generating
            # turn keeps its live wait below, so slow-but-alive asks
            # lose nothing; a dead one leaves time to act.
            reserve = min(90.0, max(15.0, budget * 0.25))
            wait_s = (min(_ROUND_ONE_WAIT_CAP_S, max(15.0, remaining - reserve))
                      if round_no == 1 and remaining > 30 else remaining)
            answer = self._ask_once(prompt, wait_s, reload_first=(round_no == 2))
            if answer:
                return answer
            if round_no == 1:
                # Never reload over a turn that is still generating:
                # the reload tears down the in-flight response stream,
                # so a slow-but-alive round-1 turn is guaranteed never
                # to answer, and the ask is pushed into the reload
                # round whose hazards (stale baseline, unposted turn)
                # the Dec 5 2026 Laptop VM guest failure ran through
                # end to end. While the page shows active generation,
                # keep waiting on the live turn with its own baseline
                # instead. Two Dec 6 2026 hardenings of this gate:
                # the turn must be one _ask_once VERIFIED started
                # (_last_turn_started — the baseline alone is set
                # before the send, so gating on it could park the ask
                # on a stream no turn of ours owns), and generation is
                # judged by the multi-check _generation_active probe,
                # not one Stop-control lookup.
                if self._last_baseline is not None and self._last_turn_started \
                        and self._generation_active():
                    self.log("gemini-marionette: ask round 1 produced no answer yet but the page is still generating; waiting on the live turn instead of reloading")
                    answer = self._wait_on_live_turn(budget, started)
                    if answer:
                        return answer
                    if self._generation_active():
                        # The budget ran out with the stream still
                        # live. Reloading now would tear it down, so
                        # the honest result is no answer — never a
                        # reload into a live stream.
                        self.log("gemini-marionette: ask gave up: the round 1 turn is still generating and the budget is spent; not reloading over a live stream")
                        return ""
                    # The stream ended during the live wait; the
                    # answer it carried may have rendered in those
                    # final moments. Collect it against round 1's own
                    # baseline before falling through to the reload
                    # round, because after a reload that same text is
                    # the PREVIOUS turn's answer and the stale gate
                    # would correctly refuse it.
                    answer = self._await_response(10, self._last_baseline)
                    if answer:
                        return answer
                if self._last_turn_started and not getattr(self, '_last_rollback_proven', False):
                    # FIX-096 idempotency: round 1's turn VERIFIABLY
                    # posted and no answer could be collected.  The
                    # send may have committed server-side with the read
                    # failing, so a reload-and-resend would duplicate
                    # the turn and could bind the wrong answer.
                    # Ambiguous/committed = fail closed, never a blind
                    # resend.  (A turn that never started, and a proven
                    # rollback with the draft restored verbatim, keep
                    # their existing recovery paths -- those are proof
                    # of NON-delivery, which is what makes them safe.)
                    self.log("gemini-marionette: round 1 turn started but no answer was collectable; NOT resending (duplicate-turn guard)")
                    self._drain_send_capture("ask_return") if hasattr(self, "_drain_send_capture") else None
                    return ""
                self.log("gemini-marionette: ask round 1 produced no answer; reloading the app and retrying")
        return ""

    def _wait_on_live_turn(self, budget, started):
        """Keep waiting for round 1's still-generating turn, in
        bounded slices, holding back a reserve so a reload round
        stays possible if the stream dies without answering. Each
        slice is a normal baseline-gated wait; when a slice ends
        because generation stopped, one final short wait collects the
        answer the stream was carrying (it renders as generation
        ends) before the caller falls through to the reload round.
        The generation checks inside this loop are deliberately
        single-shot (_generating): they repeat every slice, so a
        transient miss only ends the slices a little early and hands
        the decision back to the caller, whose multi-check
        _generation_active probe is the actual reload gatekeeper —
        no reload can slip through on one bad read here."""
        reserve_s = 45
        while True:
            remaining = budget - (time.time() - started)
            if remaining <= reserve_s:
                return ""
            answer = self._await_response(min(15, remaining - reserve_s), self._last_baseline)
            if answer:
                return answer
            if not self._generating():
                return self._await_response(10, self._last_baseline)

    def _ask_once(self, prompt, timeout_s, reload_first=False):
        # This round has not (yet) verified a turn of its own; the
        # flag is set only past the _turn_started gate below, and
        # ask()'s no-reload decision trusts it — a stale True from a
        # previous ask must never protect a round that posted
        # nothing.
        self._last_turn_started = False
        once_started = time.time()  # FIX-086: send phases spend from this round budget
        if reload_first:
            self._reload()
        self._goto_app()
        # No bring-to-front step: the Playwright session claims the
        # shared display's foreground because a backgrounded Chromium
        # tab can have its response stream throttled. The route
        # Firefox's single window IS its display's only client (see
        # the module docstring), so there is nothing to claim.
        # A blocking dialog left up by earlier activity (the "Try a
        # short break" interstitial) can sit over the composer too;
        # clear it before doing anything else.
        self._dismiss_blocking_dialog()
        editor = self._find_editor()
        if editor is None:
            self.log("gemini-marionette: ask found no composer editor")
            return ""
        # Deliver the prompt through the verified gate (see
        # _deliver_prompt): the composer must provably hold the exact
        # prompt before anything is sent. A delivery that cannot be
        # verified raises, exactly as a failed Playwright fill()
        # raises out of the Playwright session's _ask_once.
        self._deliver_prompt(editor, prompt)
        # Snapshot the conversation's responses BEFORE the send:
        # _await_response accepts only an answer that belongs to the
        # new turn, never a text the conversation already held (the
        # stale-answer hazard — see _await_response).
        if reload_first:
            # The reload round's snapshot needs more than a single
            # read: just after a reload the conversation may not have
            # re-rendered yet, and a snapshot taken then (few or no
            # response elements) makes the pre-existing answers
            # "appear" during the wait and register as the new turn's
            # — the exact stale-answer failure verified live on the
            # Laptop VM guest, Dec 5 2026. Wait for the rendered
            # conversation to settle and snapshot THAT; when it never
            # settles, no baseline can be trusted, so the round
            # honestly does not send at all rather than risk
            # borrowing an earlier answer.
            stab_started = time.time()
            baseline = self._wait_for_conversation_stable(
                deadline_s=min(60, max(10, timeout_s // 2)))
            if baseline is None:
                self.log("gemini-marionette: ask round 2 not sent: the conversation never settled after the reload, so no baseline can be trusted")
                return ""
            # The stabilization wait is part of this round's budget:
            # deduct it so the response wait cannot overrun the
            # caller's window by the time spent settling.
            timeout_s = max(10, timeout_s - (time.time() - stab_started))
        else:
            baseline = self._response_snapshot()
        # The pre-send user-turn snapshot pairs with the baseline:
        # _turn_started uses it to prove the send posted a turn.
        turns_before = self._user_turns_snapshot()
        self._last_baseline = baseline
        if not self._send_and_confirm(editor, prompt):
            self.log("gemini-marionette: ask send never confirmed; composer still holds the prompt")
            return ""
        # The interstitial can be served the moment the turn starts;
        # dismiss it before settling into the wait (the wait polls
        # for it too).
        self._dismiss_blocking_dialog()
        # A confirmed send (the composer emptied) is not proof the
        # turn started: the Dec 5 reload round's composer cleared
        # while no turn ever appeared in the conversation, and the
        # wait that followed could only ever harvest a stale answer
        # or nothing. Verify a turn actually posted before waiting
        # on its answer; a send that posted nothing fails the round
        # here, promptly and honestly.
        turn_started = self._turn_started(turns_before, baseline, prompt)
        if not turn_started:
            self.log("gemini-marionette: ask send confirmed but no turn started in the conversation; treating the round as unanswered")
            return ""
        # The turn is verified started (the check fails open, and its
        # positive verdicts are what this records — the same standard
        # the round itself is judged by). ask() may now owe this
        # turn's live stream protection from the reload.
        self._last_turn_started = True
        # The wait is rollback-aware (Dec 7, 2026): a send the app
        # silently rolled back passes the gate above (its phantom
        # turn "started"), so waiting out the plain response wait
        # would burn the round's whole budget on a turn that will
        # never answer. _await_turn_answer polls the rollback
        # signature between bounded slices of the ordinary wait and
        # re-sends the restored draft when the signature is proven.
        # What navigation/fill/send/turn-proof already spent is gone
        # from the wait: the round budget is total, not wait-only.
        timeout_s = max(5.0, float(timeout_s) - (time.time() - once_started))
        answer = self._await_turn_answer(timeout_s, baseline, prompt, editor)
        if not answer:
            self.log("gemini-marionette: ask turn started but no response text stabilized")
        return answer

    # -- composer delivery and send ------------------------------------------

    def _find_editor(self, deadline_s=None):
        """Wait for the composer editor, sweeping the selectors until
        the deadline; returns (selector, element_id) or None. The
        first sweep resolves healthy shells at once; the long
        deadline exists because the wait doubles as the app-load
        wait — after a navigation (or the reload round) a loaded
        shell can take far longer than a few seconds to render the
        composer at all (verified live on the S9+, Dec 2 2026: a
        fixed ~4 s of editor checks found no composer on a page that
        was still loading, and the ask failed in 20 s without ever
        typing). The Playwright session returns a locator; the port
        returns the winning selector WITH the element id, because
        Marionette addresses elements by id, and the selector is
        still needed to re-find the element after a re-render."""
        if deadline_s is None:
            deadline_s = self.editor_wait_s
        session = self._ensure_session()
        deadline = time.time() + deadline_s
        while True:
            for selector in _EDITOR_SELECTORS:
                if self._visible(selector, 2000):
                    element_id = session.find_element(selector)
                    if element_id:
                        self.log(f"gemini-marionette: ask editor via {selector}")
                        return (selector, element_id)
            if time.time() >= deadline:
                return None
            session.wait(800)

    def _focus_editor(self, editor):
        """Focus the composer: a WebDriver element click first (the
        driver-level focus), a DOM focus() as the fallback — the
        Playwright session's order, for its reason: a driver click
        can be refused on a crawling renderer, while a DOM focus
        needs no actionability."""
        selector, element_id = editor
        session = self._ensure_session()
        try:
            session.click(element_id)
            return
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass
        try:
            session.evaluate(_FOCUS_JS, selector)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass

    def _clear_composer(self, editor):
        """Best-effort emptying of the composer via keyboard
        (Ctrl+A, Backspace — WebDriver key codes, NULL releases the
        modifier). ElementClear does not reliably clear these
        contenteditable editors (verified live on the Perplexity
        route), so the keyboard route is used; the caller's re-read
        is the judge of whether it worked."""
        selector, element_id = editor
        session = self._ensure_session()
        try:
            session.click(element_id)
            session.send_keys(element_id, "\ue009" + "a" + "\ue000" + "\ue003")
            session.wait(150)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass

    def _deliver_prompt(self, editor, prompt):
        """Make the composer hold exactly the prompt, or raise.

        This is the Marionette stand-in for the Playwright session's
        editor.fill() — except that fill() can be trusted in a way
        Marionette delivery into a rich-text editor cannot (the
        Perplexity route's Dec 14 lesson: bulk keystrokes race the
        editor's re-renders and a one-character question went out).
        So delivery here is gated exactly as there: routes are tried
        in order, each VERIFIED by re-reading the composer, and a
        prompt the box will not verifiably hold is never submitted —
        the refusal raises, which is also what a failed Playwright
        fill() does to its ask.

        Routes: (1) one synthetic insert (execCommand insertText,
        falling back in-page to an insertText beforeinput event —
        see _INSERT_TEXT_JS); (2) per-character SendKeys, re-finding
        the element for every character because the editor
        re-renders as it accepts text and a held element reference
        goes stale; (3) refuse.
        """
        selector, element_id = editor
        session = self._ensure_session()
        self._focus_editor(editor)
        if _same_text(self._composer_text(), prompt):
            return
        try:
            via = session.evaluate(_INSERT_TEXT_JS, list(_EDITOR_SELECTORS), prompt)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            via = None
        session.wait(250)
        if _same_text(self._composer_text(), prompt):
            if via:
                self.log(f"gemini-marionette: prompt delivered via {via}")
            return
        self.log("gemini-marionette: one-shot insert did not take; "
                 "falling back to per-character typing")
        self._clear_composer(editor)
        for ch in prompt:
            fresh = session.find_element(selector) or element_id
            session.send_keys(fresh, ch)
        session.wait(250)
        if not _same_text(self._composer_text(), prompt):
            raise MarionetteError(
                "Gemini's composer did not accept the prompt text "
                "(it holds %r); refusing to submit a different question."
                % (str(self._composer_text())[:60],))

    def _click_send(self):
        """Click the composer's send control; True when one was
        clicked. Two passes over the send selectors, brisk then
        patient, for the same loaded-shell reason as the editor
        search."""
        session = self._ensure_session()
        for check_ms in (900, 2500):
            for selector in _SEND_SELECTORS:
                if self._visible(selector, check_ms):
                    element_id = session.find_element(selector)
                    if element_id:
                        try:
                            session.click(element_id)
                            return True
                        except MarionetteUnavailable:
                            # Transport death propagates (module docstring).
                            raise
                        except MarionetteError:
                            continue
        return False

    def _composer_text(self):
        """The composer's current text read in the DOM, or None when
        the read is unavailable. inner_text alone is not trustworthy
        on the loaded proot shells (verified live on the S9+, Dec 2
        2026: it read empty while the prompt sat visibly in the
        composer, so the first send-confirm passed spuriously and
        the ask burned its full response wait on a turn that never
        began); an evaluate round-trip answers on the same shells
        where the signed_in() existence scan does."""
        try:
            text = self._eval_fn(_COMPOSER_TEXT_JS, list(_EDITOR_SELECTORS))
            if isinstance(text, str):
                return " ".join(text.split())
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass
        return None

    def _composer_holds(self, editor, needle):
        """True while the composer still holds the unsent prompt
        text. Prefers the DOM read; falls back to the element's own
        text, where an unreadable composer (the shell re-rendered
        the element on send) counts as NOT holding: the turn has
        taken the text."""
        text = self._composer_text()
        if text is None:
            try:
                text = " ".join(
                    (self._ensure_session().element_text(editor[1]) or "").split())
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                return False
        return bool(needle) and needle in text

    def _dom_send(self):
        """Send via the DOM: click the send button element itself,
        or — when it is missing or still disabled — dispatch the
        Enter key events on the composer element. The same mechanism
        the login adapter's click relies on: on the proot Chromium
        builds a synthesized trusted click can report success and
        be swallowed, while a DOM click navigates/acts as expected
        (verified live on the S9+, Dec 2 2026, where trusted clicks
        and trusted Enter presses never started the turn)."""
        try:
            return bool(self._eval_fn(_DOM_SEND_JS))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False

    def _send_and_confirm(self, editor, prompt):
        """Send the delivered prompt and confirm the turn actually
        started (the composer emptied). Firing one click — or one
        Enter — and assuming the send is the failure this guards
        against (verified live on the S9+, Dec 2 2026: repeated asks
        burned their full 315 s response waits with the prompt still
        sitting in the composer). Escalates driver click -> DOM send
        -> both plus a driver Enter, confirming after each attempt."""
        session = self._ensure_session()
        needle = " ".join(prompt.strip().split("\n")[0].split())[:60]
        for attempt in (1, 2, 3):
            if attempt in (1, 3):
                clicked = self._click_send()
                self.log(f"gemini-marionette: ask send attempt {attempt}: driver click {'landed' if clicked else 'found no button'}")
            if attempt == 2:
                dom = self._dom_send()
                self.log(f"gemini-marionette: ask send attempt 2: DOM send {'acted' if dom else 'found nothing'}")
            if attempt == 3:
                try:
                    session.send_keys(editor[1], ENTER_KEY)
                except MarionetteUnavailable:
                    # Transport death propagates (module docstring).
                    raise
                except MarionetteError:
                    pass
            for _ in range(6):
                if not self._composer_holds(editor, needle):
                    self.log(f"gemini-marionette: ask send confirmed on attempt {attempt}")
                    return True
                session.wait(700)
        return not self._composer_holds(editor, needle)

    # -- response reads ---------------------------------------------------------

    def _response_text(self):
        # DOM read first (the LAST response element's text — see
        # gemini_web's _RESPONSE_TEXT_JS): element round-trips are
        # the slowest path on a starved renderer and timed out for a
        # full 300 s wait on the S9+ while the answer sat rendered
        # in the page (Dec 2 2026); the in-page read is the route
        # that kept answering there. The element pass remains as the
        # fallback.
        session = self._ensure_session()
        try:
            text = self._eval_fn(_RESPONSE_TEXT_JS, list(_RESPONSE_SELECTORS))
            if isinstance(text, str) and text.strip():
                return text.strip()
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass
        for selector in _RESPONSE_SELECTORS:
            try:
                ids = session.find_elements(selector)
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                continue
            if ids:
                try:
                    text = (session.element_text(ids[-1]) or "").strip()
                except MarionetteUnavailable:
                    # Transport death propagates (module docstring).
                    raise
                except MarionetteError:
                    continue
                if text:
                    return text
        return ""

    def _response_count(self):
        """How many response elements the conversation currently
        holds, or None when the count cannot be read at all. The
        baseline and the polls use the same read, so the comparison
        in _await_response stays apples-to-apples."""
        try:
            n = self._eval_fn(_RESPONSE_COUNT_JS, list(_RESPONSE_SELECTORS))
            if isinstance(n, int):
                return n
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            pass
        return None

    def _response_snapshot(self):
        """(count, text) of the conversation's responses right now.
        Taken before a send so _await_response can tell the new
        turn's answer from whatever the conversation already held."""
        return (self._response_count(), self._response_text())

    def _user_turns_snapshot(self):
        """(count, last_text) of the conversation's user turns, or
        None when the read cannot be made at all (evaluate failed or
        returned an unexpected shape). Callers treat None as "cannot
        judge" and fail open — an unreadable turn list must never by
        itself fail an ask whose other gates are sound."""
        try:
            result = self._eval_fn(_USER_TURNS_JS, list(_USER_TURN_SELECTORS))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return None
        if isinstance(result, dict) and isinstance(result.get("count"), int):
            last = result.get("last")
            return (result["count"], last.strip() if isinstance(last, str) else "")
        return None

    def _conversation_snapshot(self):
        """The full rendered-conversation state in one read set:
        (response_count, response_text, user_turns). The reload
        round's stabilization poll compares these whole tuples, so a
        conversation that is still painting in ANY of its parts —
        responses or the user turns above them — keeps the poll
        unsettled until the render is actually finished."""
        count, text = self._response_snapshot()
        return (count, text, self._user_turns_snapshot())

    def _wait_for_conversation_stable(self, deadline_s=60):
        """Poll the conversation snapshot until the rendered
        conversation stops changing, and return the settled response
        snapshot (count, text) for use as the round's baseline.

        This exists for the reload round: a snapshot taken while the
        reloaded page is still re-rendering its history understates
        the conversation (verified live on the Laptop VM guest,
        Dec 5 2026: the snapshot read an empty conversation, the
        pre-existing "4" painted in during the wait, and the wait
        accepted it as the new turn's fresh answer). Three
        consecutive identical polls are required, and a poll only
        counts when both reads actually landed (a response count of
        None, or an unreadable user-turn list, is a page whose
        render state cannot be judged at all). Returns None when the
        deadline passes without a settled snapshot — the caller then
        refuses to send, because an untrusted baseline is exactly
        how a previous turn's answer gets borrowed."""
        session = self._ensure_session()
        deadline = time.time() + max(5, deadline_s)
        last = None
        streak = 0
        while True:
            snap = self._conversation_snapshot()
            count, _text, turns = snap
            if count is not None and turns is not None:
                if snap == last:
                    streak += 1
                    if streak >= 3:
                        return (snap[0], snap[1])
                else:
                    streak = 1
                    last = snap
            else:
                streak = 0
                last = None
            if time.time() >= deadline:
                return None
            session.wait(1200)

    def _turn_started(self, turns_before, resp_before, prompt, timeout_s=None):
        """Prove the confirmed send actually posted a turn in the
        conversation before the caller waits on its answer.

        _send_and_confirm proves only that the composer emptied. On
        the Laptop VM guest (Dec 5 2026) a reload round's composer
        cleared while no turn ever appeared in the conversation —
        the shell took the text and started nothing — and every
        downstream wait was then meaningless. A turn counts as
        started when the user-turn count grows past the pre-send
        snapshot, when the last user turn newly carries the prompt
        (virtualized lists can swap elements without growing the
        count), or when the page shows active generation (only a
        posted turn generates). The check FAILS OPEN — returns True
        — whenever it cannot judge: no pre-send snapshot, a snapshot
        that reads empty on a conversation the response baseline
        proves is not empty (the turn markup is unreadable on this
        shell), or a post-send read that breaks. Only a readable
        conversation that plainly gains no turn within the deadline
        fails the round."""
        if timeout_s is None:
            timeout_s = self.turn_started_s
        if turns_before is None:
            return True
        base_count, base_last = turns_before
        if base_count == 0 and not base_last and resp_before is not None \
                and (resp_before[0] or 0) > 0:
            return True
        session = self._ensure_session()
        needle = " ".join(prompt.strip().split("\n")[0].split())[:60]
        deadline = time.time() + max(5, timeout_s)
        while True:
            self._dismiss_blocking_dialog()
            snap = self._user_turns_snapshot()
            if snap is None:
                return True
            count, last = snap
            if count > base_count:
                return True
            if needle and needle in last and (last != base_last or needle not in base_last):
                return True
            if self._generating():
                return True
            if time.time() >= deadline:
                return False
            session.wait(1000)

    def _dismiss_blocking_dialog(self):
        """Dismiss a blocking modal dialog if one is up (Gemini's
        "Try a short break" usage interstitial — see gemini_web's
        _DISMISS_DIALOG_JS); True when one was dismissed. While that
        dialog is up a sent turn's answer never renders, and the ask
        otherwise waits out its full budget against a gate that one
        click clears (verified live on the Laptop VM guest, Dec 2
        2026). Each dismissal is logged so the event is visible in
        the session log."""
        try:
            label = self._eval_fn(_DISMISS_DIALOG_JS)
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False
        if isinstance(label, str) and label:
            self.log(f"gemini-marionette: ask dismissed a blocking dialog: {label}")
            return True
        return False

    def _generation_active(self):
        """Generation verdict for the reload decision: several
        Stop-control checks with patient per-check timeouts, spread
        over a few seconds, True on the first positive.

        The single-shot version of this check is what let the Dec 6
        2026 Laptop VM asks reload over still-generating round-1
        turns: one is_visible(timeout=1000) against a renderer so
        starved that every poll runs late can time out or read a
        not-yet-painted control as absent, and the ask then tore down
        a live stream on that one bad read. A decision this
        destructive (the reload guarantees the in-flight answer is
        lost and doubles the wait) is not made on a single 1 s probe
        again: any one positive across the spread settles it, and
        only a full spread of negatives — each given 2.5 s to answer —
        counts as "not generating"."""
        session = self._ensure_session()
        for attempt in range(_GENERATION_PROBE_CHECKS):
            if self._generating(timeout_ms=2500):
                return True
            if attempt + 1 < _GENERATION_PROBE_CHECKS:
                session.wait(int(_GENERATION_PROBE_PAUSE_S * 1000))
        return False

    # -- FIX-011 probes (Dec 15, 2026) --------------------------------------
    # The Marionette mirrors of gemini_web's probes, with the same
    # contract: unknown evidence is None, never a guessed boolean,
    # and transport death (MarionetteUnavailable) propagates — a dead
    # route is 'unavailable', not an unverifiable mode or a stub.

    def answer_diagnostics(self):
        """Completion evidence for the last extracted answer:
        {generation_active, finished_affordances} — see the
        Playwright session's answer_diagnostics for why these two
        signals are the completion test."""
        diag = {"generation_active": None, "finished_affordances": None}
        try:
            diag["generation_active"] = bool(self._generating(timeout_ms=1500))
        except MarionetteUnavailable:
            raise
        except Exception:
            pass
        try:
            n = self._ensure_session().evaluate(_AFFORDANCES_JS)
            if isinstance(n, int):
                diag["finished_affordances"] = n > 0
        except MarionetteUnavailable:
            raise
        except Exception:
            pass
        return diag

    def _ensure_text_mode(self):
        """Verify the composer is in plain-text mode (FIX-011
        pre-send check): True when verified (no image pill, or a
        pill found, clicked off, and re-verified gone), False when a
        pill is active and could not be cleared, None when the
        composer cannot be located (mode unverifiable)."""
        session = self._ensure_session()
        try:
            state = session.evaluate(_TEXT_MODE_JS)
        except MarionetteUnavailable:
            raise
        except MarionetteError:
            return None
        if state == "no-composer":
            self.log("gemini-marionette: text-mode check — composer not locatable (mode unverifiable)")
            return None
        if state == "clean":
            return True
        if state == "clicked":
            session.wait(400)
            try:
                still = session.evaluate(_TEXT_MODE_PILL_JS)
            except MarionetteUnavailable:
                raise
            except MarionetteError:
                return None
            if still:
                self.log("gemini-marionette: text-mode check — image pill still active after the clear attempt")
                return False
            self.log("gemini-marionette: text-mode check — image pill cleared; text mode verified")
            return True
        return None

    def _start_fresh_conversation(self):
        """Reset to a fresh conversation for the FIX-011
        reset-and-retry: navigate to the app root and wait for the
        composer. Raises on failure — a retry that could not actually
        reset must not silently re-ask in the contaminated
        conversation."""
        session = self._ensure_session()
        session.goto(APP_URL)
        deadline = time.time() + 15
        while time.time() < deadline:
            for selector in _EDITOR_SELECTORS:
                if self._visible(selector, 700):
                    return
            session.wait(300)
        raise MarionetteError("fresh conversation composer did not appear after navigation")

    def _await_response(self, timeout_s, baseline=None):
        """Wait for the NEW turn's answer, gated on the pre-send
        baseline snapshot (count, text). A text counts as the new
        turn's only when a response element appeared after the send
        (count grew) or the last element's text changed from the
        snapshot; the deadline returns "" — never a text the
        conversation already held. The ungated version returned the
        previous turn's answer for a turn that was never answered
        (verified live on the Laptop VM guest, Dec 2 2026: the
        primes list handed back for a "banana" ask whose turn sat
        blocked behind the break interstitial). Each poll also
        dismisses that interstitial if it has been served."""
        base_count, base_text = baseline if baseline is not None else (None, None)
        deadline = time.time() + max(10, timeout_s)
        last_fresh = ""
        stable = 0
        while time.time() < deadline:
            self._dismiss_blocking_dialog()
            text = self._response_text()
            fresh = False
            if text:
                if base_count is not None:
                    count = self._response_count()
                    if count is not None:
                        fresh = count > base_count or (
                            count == base_count and bool(base_text) and text != base_text)
                    else:
                        fresh = text != base_text
                else:
                    fresh = text != base_text
            if fresh:
                if text == last_fresh and not self._generating():
                    stable += 1
                    if stable >= 2:
                        return text
                else:
                    stable = 0
                    last_fresh = text
            else:
                stable = 0
            time.sleep(self.response_poll_s)
        # Deadline: a fresh text that belongs to the new turn but
        # never polled stable (its text kept flickering while
        # generation finished) may still be returned; anything else
        # is "" — a blocked turn is an honest no-answer, not the
        # previous turn's answer wearing the new turn's clothes.
        if last_fresh and not self._generating():
            return last_fresh
        return ""

    # -- rollback fast-fail (Dec 7, 2026, ported with the ask) ------------------

    def _rollback_detected(self, prompt):
        """One poll of the rollback signature against the live page
        (see gemini_web's _rollback_signature_hit for the signature
        itself — the pure test is shared verbatim).

        The reads are ordered cheapest-and-most-discriminating
        first, deliberately: the path is a local string check; the
        composer text is the discriminating signal, so it is read
        next and the generation probe — an element round-trip that
        on a starved renderer can take its full timeout — runs
        only when the first two already match. A poll whose reads
        fail (page mid-navigation, composer unreadable) judges
        NOTHING and returns False: the fast-fail acts only on
        positive proof of the full signature, never on an absence
        of evidence, because a spurious re-send would post the
        prompt a second time into a conversation whose turn may
        merely be slow."""
        session = self._ensure_session()
        url = session.url()
        if not url:
            return False
        try:
            path = urllib.parse.urlsplit(url).path
        except Exception:
            return False
        if path.rstrip("/") != "/app":
            return False
        text = self._composer_text()
        if text is None:
            return False
        if not _rollback_signature_hit(path, False, text, prompt):
            return False
        return not self._generating()

    def _await_turn_answer(self, timeout_s, baseline, prompt, editor):
        """Wait for this round's answer while watching for the
        client rollback, re-sending the restored draft when one is
        proven. Returns the answer text, or "" when the wait
        produced none — including when the rollback kept recurring
        past the re-send cap, which is a dropped ask and surfaces
        through exactly the same no-answer path as any other
        unanswered round (ask() then applies its own live-turn /
        reload judgment to the round as a whole).

        Why slices: the rollback lands seconds after the send and
        then sits stable forever (the app restores the draft and
        never re-submits), so the wait polls the signature between
        bounded _await_response slices — the same slice pattern
        _wait_on_live_turn already uses — instead of waiting out
        the round's full budget before looking. The slices share
        the round's one deadline: time spent detecting and
        re-sending comes out of the same budget the plain wait
        would have burned, so the fast-fail can only ever make an
        ask faster, never longer. A take is structurally immune:
        its answer is collected by the ordinary slice logic, and
        the signature it would have to match (bare landing +
        generation cleared + draft restored) never occurs on a
        take — see _rollback_signature_hit."""
        deadline = time.time() + max(10, timeout_s)
        slice_s = _ROLLBACK_WATCH_SLICE_S
        while True:
            remaining = deadline - time.time()
            if remaining <= slice_s + 2:
                # No room for another slice plus a meaningful
                # re-send: spend what is left on one plain wait,
                # exactly the pre-fast-fail behavior.
                return self._await_response(max(10, remaining), baseline)
            answer = self._await_response(slice_s, baseline)
            if answer:
                return answer
            if not self._rollback_detected(prompt):
                # No rollback yet: lengthen the next slice (see
                # the constants in gemini_web) — the early, short
                # slices have had their chance at the fast rollback,
                # and the wait's remaining budget belongs to the
                # answer.
                slice_s = min(slice_s * 2, _ROLLBACK_WATCH_SLICE_MAX_S)
                continue
            if self._rollback_resends_used >= _ROLLBACK_MAX_RESENDS:
                # The app has now rolled back the original send AND
                # every automatic re-send this ask is allowed. More
                # re-sends would be a loop, not a recovery — the
                # seat is in a rollback phase, and the honest result
                # is a dropped ask, surfaced as "" like any other
                # unanswered round.
                self.log(f"gemini-marionette: ask send rolled back by the app again, but the automatic re-send cap ({_ROLLBACK_MAX_RESENDS} per ask) is spent; surfacing the ask as dropped")
                return ""
            self._rollback_resends_used += 1
            self.log(f"gemini-marionette: ask send rolled back by the app (bare /app, generation cleared, draft restored verbatim); automatically re-sending the restored draft (re-send {self._rollback_resends_used} of {_ROLLBACK_MAX_RESENDS})")
            baseline = self._resend_after_rollback(prompt, editor)
            if baseline is None:
                return ""
            self._last_rollback_proven = False  # a send is live again
            # The re-send is a brand-new send: if IT is rolled
            # back, that lands fast (the same ~seconds as the
            # original), so the slice growth restarts with it.
            slice_s = _ROLLBACK_WATCH_SLICE_S

    def _resend_after_rollback(self, prompt, editor):
        """Re-send the draft a proven rollback restored, and verify
        the re-send the same way the original send was verified.
        Returns the re-send round's fresh response baseline on
        success (and records it as _last_baseline), or None when
        the re-send could not be made or posted no turn — the
        caller then ends the round unanswered rather than waiting
        on a send that never happened.

        The baseline is re-snapshotted from the POST-rollback page,
        never reused from before the original send: the rollback
        reset the app to a brand-new session on the bare landing,
        so the conversation the re-send posts into is not the one
        the original baseline described — reusing it would gate the
        re-send's answer against a stranger conversation's contents
        and could refuse the answer as stale (or worse, borrow
        one). The editor is re-found for the same reason: the
        session reset re-rendered the shell, and the pre-rollback
        element reference can be pointing at a detached element; the
        fresh find falls back to the passed editor when no composer
        can be found at all, so a transient render gap costs one
        attempt, not the recovery."""
        baseline = self._response_snapshot()
        turns_before = self._user_turns_snapshot()
        self._last_baseline = baseline
        fresh_editor = self._find_editor(deadline_s=15)
        if fresh_editor is not None:
            editor = fresh_editor
        if not self._send_and_confirm(editor, prompt):
            self.log("gemini-marionette: ask rollback re-send never confirmed; composer still holds the prompt")
            return None
        self._dismiss_blocking_dialog()
        turn_started = self._turn_started(turns_before, baseline, prompt)
        if not turn_started:
            self.log("gemini-marionette: ask rollback re-send confirmed but no turn started in the conversation; treating the round as unanswered")
            return None
        self._last_turn_started = True
        return baseline

    # -- login -------------------------------------------------------------------

    def login_page(self):
        """Navigate to the app and return the login-flow page
        adapter.

        A signed-out profile is NOT redirected to the Google
        sign-in any more (verified live on the Mint VM, Dec 1 2026):
        the app shows a guest view with 'Sign in' controls, and the
        login flow's first step lives behind one of them. Follow
        the control so the flow starts on the real Google sign-in
        page."""
        try:
            session = self._ensure_session()
            # While the flow sits on the Google sign-in page,
            # navigating back to the app would destroy it, so the
            # whole follow-the-control step is skipped there and the
            # adapter is returned as-is. (The engine's login paths
            # may re-call this when a previous call's navigation
            # demonstrably did not take, so this guard is
            # load-bearing, not merely defensive.)
            if "accounts.google.com" in session.url():
                return MarionetteLoginPage(self)
            self._goto_app()
            if not self.signed_in():
                if not self._follow_signin_control():
                    self.log("gemini-marionette: signed out but no 'Sign in' control found on the app page")
            return MarionetteLoginPage(self)
        except MarionetteUnavailable:
            self._drop_session()
            raise

    def _follow_signin_control(self):
        """Click the app page's 'Sign in' control; True when clicked.

        When no control is found but the shell is showing its
        'Couldn't connect' banner — the app loads in that degraded
        state on the proot Chromium builds (verified live on the
        S24, Dec 2 2026: the first load renders no 'Sign in' control
        at all, and one Reload renders the full guest shell) — click
        Reload once and look again. The text-labelled controls are
        reached through the session's text click (the Marionette
        stand-in for Playwright's :text-is locator, which matched
        any element carrying the label)."""
        session = self._ensure_session()
        for attempt in (1, 2):
            for selector in _SIGNIN_CSS_SELECTORS:
                if self._visible(selector, 700):
                    element_id = session.find_element(selector)
                    if element_id:
                        try:
                            session.click(element_id)
                        except MarionetteUnavailable:
                            # Transport death propagates (module docstring).
                            raise
                        except MarionetteError:
                            continue
                        session.wait(2500)
                        return True
            # The 'Sign in' text control (the :text-is pair in
            # gemini_web's selectors): the session's text-matched
            # DOM click covers the same elements.
            if session.click_button("Sign in"):
                session.wait(2500)
                return True
            if attempt == 1:
                try:
                    reloaded = bool(session.evaluate(_TEXT_CLICK_JS, "Reload"))
                except MarionetteUnavailable:
                    # Transport death propagates (module docstring).
                    raise
                except MarionetteError:
                    reloaded = False
                if not reloaded:
                    return False
                session.wait(3500)
        return False


class MarionetteLoginPage:
    """The google_login.LoginPage interface over a Marionette
    session — the same adapter contract as gemini_web's
    PlaywrightLoginPage, so GoogleLoginFlow drives a Firefox sign-in
    page with the choreography it already has. (Driving it remains
    the engine's supervised login path; this adapter only supplies
    the page operations.)"""

    def __init__(self, gemini_session):
        self._g = gemini_session

    def _session(self):
        return self._g._ensure_session()

    def url(self):
        # Both accessors degrade to '' instead of raising: the login
        # flow polls them between steps while pages are navigating,
        # and a page mid-navigation is a normal state there — ''
        # simply matches no step's markers, so the flow waits and
        # re-checks. (MarionetteSession's own accessors already
        # degrade this way.)
        return self._session().url()

    def text(self):
        return self._session().text()

    def click_button(self, *labels):
        # The session's text-matched DOM click — the same mechanism
        # and matching order (exact label first, then the most
        # specific containing element) as the Playwright page's
        # _js_click, which the flow's steps were written against.
        return self._session().click_button(*labels)

    def click_text_at_point(self, label):
        """Point-click the visible element carrying this text. The
        account-chooser rows need it (verified live on the S24,
        Dec 1 2026): they are plain jsaction divs whose handlers
        swallow both locator clicks and DOM clicks in some Chromium
        builds, while a real point click on the row navigates as
        expected. The Marionette form dispatches the press sequence
        at the element's center in-page (see _POINT_CLICK_TEXT_JS
        and the module docstring's honest-gaps list)."""
        try:
            return bool(self._session().evaluate(_POINT_CLICK_TEXT_JS, label))
        except MarionetteUnavailable:
            # Transport death propagates (module docstring).
            raise
        except MarionetteError:
            return False

    def fill_field(self, kind, value):
        session = self._session()
        for selector in _FIELD_SELECTORS.get(kind, ()):
            if not self._g._visible(selector, 600):
                continue
            element_id = session.find_element(selector)
            if not element_id:
                continue
            try:
                session.click(element_id)
                try:
                    session.clear(element_id)
                except MarionetteUnavailable:
                    # Transport death propagates (module docstring).
                    raise
                except MarionetteError:
                    # Some inputs refuse ElementClear; typing into a
                    # fresh sign-in field is the normal case, and the
                    # flow re-reads the page after every step, so a
                    # refused clear is not fatal here.
                    pass
                session.send_keys(element_id, value)
                return True
            except MarionetteUnavailable:
                # Transport death propagates (module docstring).
                raise
            except MarionetteError:
                continue
        return False

    def submit(self):
        session = self._session()
        for selector in _NEXT_SELECTORS:
            for candidate in (f"{selector} button", selector):
                if not self._g._visible(candidate, 600):
                    continue
                element_id = session.find_element(candidate)
                if not element_id:
                    continue
                try:
                    session.click(element_id)
                    return True
                except MarionetteUnavailable:
                    # Transport death propagates (module docstring).
                    raise
                except MarionetteError:
                    continue
        return self.click_button("Next")

    def wait(self, ms):
        self._session().wait(ms)
