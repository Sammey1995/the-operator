"""Offline tests for the Gemini Marionette backend (Dec 14, 2026).

gemini_marionette.MarionetteGeminiSession is the Firefox port of
gemini_web.PlaywrightGeminiSession: same operations, same gates, same
failure vocabulary, different transport. These tests drive it against
StubGeminiPage — an in-memory double of the MarionetteSession page
interface whose evaluate() dispatches on the page scripts' own marker
comments / distinctive bodies — so the port's choreography (verified
prompt delivery, send confirmation, baseline-gated answer waits,
picker apply-and-verify, sign-in streak discipline) is exercised with
no Firefox, no network, and no Google account. The engine-wiring
tests pin the backend selection: "playwright" stays the default in
code, in DEFAULT_CONFIG, and in config.example.json, and a
"marionette" config routes status/ask through the new session with
route "marionette" — mirroring test_marionette_offline.py's
Perplexity wiring tests.
"""

import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites): REPO contains the operator/
# package folder, which would otherwise shadow it.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package)
from the_operator import panel as panel_mod  # noqa: E402
from the_operator.switchboard import gemini_browser_engine as gbe  # noqa: E402
from the_operator.switchboard import gemini_marionette as gm  # noqa: E402
from the_operator.switchboard import gemini_web  # noqa: E402
from the_operator.switchboard.marionette_session import (  # noqa: E402
    ENTER_KEY,
    MarionetteError,
    MarionetteUnavailable,
)

APP_URL = gm.APP_URL
ACCOUNTS_URL = "https://accounts.google.com/v3/signin/identifier"

# Small timing knobs: the port's waits are config-driven precisely so
# tests (and patient installs) can shrink them. Probe budgets are
# real seconds on a busy poll loop, so they stay small but nonzero.
FAST_CFG = {
    "command_timeout_s": 5,
    "picker_wait_s": 1,
    "picker_submenu_wait_s": 1,
    "editor_wait_s": 2,
    "turn_started_s": 2,
    "response_poll_s": 0.01,
    "probe_phases": [(0.2, 10, 10), (0.2, 10, 10)],
}

_MODELS = [
    {"label": "Auto", "sublabel": "", "key": "auto"},
    {"label": "3.1 Pro", "sublabel": "Hydrogen", "key": "hydrogen"},
    {"label": "3 Flash", "sublabel": "Neon", "key": "neon"},
]
_LEVELS = [
    {"label": "Low", "key": "low"},
    {"label": "Medium", "key": "medium"},
    {"label": "High", "key": "high"},
]


class StubGeminiPage:
    """In-memory double of the MarionetteSession page interface, with
    a scripted Gemini app behind it.

    The app state is plain fields the tests set up front (signed in
    or not, composer behavior, picker state); evaluate() answers the
    port's page scripts from that state, keyed on each script's own
    marker — the mx-gemini-* comments for the port's own probes, and
    distinctive body fragments for the gemini_web scripts the port
    reuses verbatim. A script the stub does not recognize raises
    AssertionError, so a port change that starts running a new page
    script fails the suite loudly instead of silently passing.
    """

    def __init__(self):
        self.current_url = APP_URL
        self.page_text = ""
        # App state.
        self.account_present = False   # account-button selectors render
        self.account_proof = False     # DOM existence proof (phase 2)
        self.signin_css = False        # CSS sign-in selectors render
        self.signin_text = False       # exact-text 'Sign in' control
        self.editor_present = True
        self.send_present = True
        self.composer = ""
        self.responses = []
        self.user_turns = []
        self.generating = False
        # Delivery / send behavior switches.
        self.insert_takes = True       # one-shot insert lands the prompt
        self.typing_takes = True       # per-character typing lands it
        self.send_works = True         # a send posts the turn
        # Picker state.
        self.picker_present = True
        self.menu_open = False
        self.submenu_open = False
        self.model_key = "neon"
        self.level_key = "low"
        self.dom_click_opens_menu = True
        self.hover_opens_submenu = True
        # Transport failure switch: every command raises.
        self.transport_dead = False
        # Call records for assertions.
        self.evaluate_count = 0
        self.goto_urls = []

    # -- session lifecycle / accessors -------------------------------------
    def open(self):
        return self

    def close(self):
        pass

    def url(self):
        return self.current_url

    def title(self):
        return ""

    def text(self):
        return self.page_text

    def goto(self, url):
        if self.transport_dead:
            raise MarionetteUnavailable("stub transport is down")
        self.goto_urls.append(url)
        self.current_url = url

    def wait(self, ms):
        pass  # no real sleeping: deadlines in the port still use the
        # real clock, but every poll here answers instantly.

    def screenshot_b64(self):
        return ""

    # -- the scripted app ----------------------------------------------------
    def _post_turn(self):
        self.user_turns.append(self.composer)
        self.responses.append("Answer: " + self.composer)
        self.composer = ""

    def _picker_state(self):
        def describe(item, current):
            return {"label": item["label"], "sublabel": item.get("sublabel", ""),
                    "checked": item["key"] == current}

        models = [describe(m, self.model_key) for m in _MODELS]
        levels = [describe(lvl, self.level_key) for lvl in _LEVELS]
        return {
            "button": "Open mode picker",
            "menuOpen": self.menu_open,
            "submenuOpen": self.submenu_open,
            "model": next((m for m in models if m["checked"]), None),
            "models": models,
            "level": next((lvl for lvl in levels if lvl["checked"]), None),
            "levels": levels,
        }

    def evaluate(self, script, *args):
        if self.transport_dead:
            raise MarionetteUnavailable("stub transport is down")
        self.evaluate_count += 1
        # The port's own probes, by their marker comments.
        if "mx-gemini-signin-text" in script:
            return self.signin_text
        if "mx-gemini-visible" in script:
            return self._visible(args[0])
        if "mx-gemini-generating" in script:
            return self.generating
        if "mx-gemini-insert" in script:
            if self.insert_takes:
                self.composer = args[1]
                return "execCommand"
            return None
        if "mx-gemini-focus" in script:
            return None
        if "mx-gemini-hover" in script:
            if args and args[0] == gemini_web._THINKING_ITEM_SELECTOR \
                    and self.hover_opens_submenu:
                self.submenu_open = True
            return None
        if "mx-gemini-point-click-text" in script:
            return False
        if "mx-gemini-point-click" in script:
            if args and args[0] == gemini_web._PICKER_BUTTON_SELECTOR \
                    and self.picker_present:
                self.menu_open = True
                return True
            return False
        if "mx-gemini-text-click" in script:
            return False
        if "mx-gemini-escape" in script:
            self.menu_open = False
            self.submenu_open = False
            return None
        # The gemini_web scripts the port reuses verbatim, by their
        # distinctive bodies (they arrive wrapped by _eval_fn, which
        # embeds the function source, so the fragments still match).
        if "gem-mode-menu" in script:
            return self._picker_state()
        if "btn.click()" in script:  # _PICKER_DOM_CLICK_JS
            if self.dom_click_opens_menu:
                self.menu_open = True
                return True
            return False
        if "SignOutOptions" in script and "shadowRoot" in script:
            return self.account_proof
        if "mat-dialog-container" in script:  # _DISMISS_DIALOG_JS
            return None
        if "enter-event" in script:  # _DOM_SEND_JS
            if self.send_works and self.composer:
                self._post_turn()
                return "enter-event"
            return None
        if "let best" in script:  # _COMPOSER_TEXT_JS
            return self.composer
        if "{count: 0, last:" in script:  # _USER_TURNS_JS (checked
            # before _RESPONSE_TEXT_JS: both scripts index the last
            # element of their match list, so the turns script's own
            # distinctive return shape must win the dispatch)
            return {"count": len(self.user_turns),
                    "last": self.user_turns[-1] if self.user_turns else ""}
        if "els[els.length - 1]" in script:  # _RESPONSE_TEXT_JS
            return self.responses[-1] if self.responses else ""
        if 'querySelectorAll(sels.join(",")).length' in script:  # _RESPONSE_COUNT_JS
            return len(self.responses)
        raise AssertionError(f"StubGeminiPage: unhandled evaluate script: {script[:120]!r}")

    def _visible(self, selector):
        if selector in gemini_web._ACCOUNT_SELECTORS:
            return self.account_present
        if selector in gemini_web._EDITOR_SELECTORS:
            return self.editor_present
        if selector in gemini_web._SEND_SELECTORS:
            return self.send_present
        if selector in gm._SIGNIN_CSS_SELECTORS:
            return self.signin_css
        return False

    # -- element operations --------------------------------------------------
    def find_element(self, selector):
        if selector in gemini_web._EDITOR_SELECTORS:
            return "editor-el" if self.editor_present else None
        if selector in gemini_web._SEND_SELECTORS:
            return "send-el" if self.send_present else None
        if selector == gemini_web._PICKER_BUTTON_SELECTOR:
            return "picker-btn" if self.picker_present else None
        if selector == gemini_web._THINKING_ITEM_SELECTOR:
            return "thinking-item" if self.menu_open else None
        if selector in gm._SIGNIN_CSS_SELECTORS:
            return "signin-el" if self.signin_css else None
        if selector == "body":
            return "body-el"
        return None

    def find_elements(self, selector):
        if selector == gemini_web._MODE_ITEM_SELECTOR:
            return [f"mode-radio-{i}" for i in range(len(_MODELS))]
        if selector == gemini_web._LEVEL_ITEM_SELECTOR:
            return [f"level-radio-{i}" for i in range(len(_LEVELS))]
        if selector in gemini_web._RESPONSE_SELECTORS:
            return [f"resp-el-{i}" for i in range(len(self.responses))]
        if selector in gemini_web._USER_TURN_SELECTORS:
            return [f"turn-el-{i}" for i in range(len(self.user_turns))]
        return []

    def click(self, element_id):
        if self.transport_dead:
            raise MarionetteUnavailable("stub transport is down")
        if element_id == "send-el":
            if self.send_works and self.composer:
                self._post_turn()
        elif element_id == "picker-btn":
            self.menu_open = True
        elif element_id.startswith("mode-radio-"):
            self.model_key = _MODELS[int(element_id.rsplit("-", 1)[1])]["key"]
            self.menu_open = False
            self.submenu_open = False
        elif element_id.startswith("level-radio-"):
            self.level_key = _LEVELS[int(element_id.rsplit("-", 1)[1])]["key"]
            self.menu_open = False
            self.submenu_open = False
        elif element_id == "signin-el":
            self.current_url = ACCOUNTS_URL

    def clear(self, element_id):
        if element_id == "editor-el":
            self.composer = ""

    def send_keys(self, element_id, text):
        if self.transport_dead:
            raise MarionetteUnavailable("stub transport is down")
        if element_id == "body-el":
            if text == "\ue00c":  # Escape closes the picker menu
                self.menu_open = False
                self.submenu_open = False
            return
        if element_id != "editor-el":
            return
        if text == "\ue009" + "a" + "\ue000" + "\ue003":  # Ctrl+A, Backspace
            self.composer = ""
        elif text == ENTER_KEY:
            if self.send_works and self.composer:
                self._post_turn()
        elif self.typing_takes:
            self.composer += text

    def element_text(self, element_id):
        if element_id.startswith("resp-el-"):
            return self.responses[int(element_id.rsplit("-", 1)[1])]
        if element_id == "editor-el":
            return self.composer
        return ""

    def click_button(self, *labels):
        for label in labels:
            if label == "Sign in" and (self.signin_css or self.signin_text):
                self.current_url = ACCOUNTS_URL
                return True
        return False


def make_session(page, cfg=None):
    """A MarionetteGeminiSession wired to the stub page."""
    return gm.MarionetteGeminiSession(
        dict(FAST_CFG, **(cfg or {})), log=lambda msg: None,
        session_factory=lambda: page)


class GeminiMarionetteSessionTests(unittest.TestCase):
    def test_signed_in_via_account_button(self):
        page = StubGeminiPage()
        page.account_present = True
        self.assertTrue(make_session(page).signed_in())

    def test_signed_in_via_dom_proof_second_phase(self):
        # The account-button selectors match nothing on this shell,
        # but the patient phase's DOM existence scan finds the
        # session proof — the S9+ failure mode from Dec 2 2026.
        page = StubGeminiPage()
        page.account_proof = True
        self.assertTrue(make_session(page).signed_in())

    def test_signed_out_signin_control(self):
        page = StubGeminiPage()
        page.signin_css = True
        self.assertFalse(make_session(page).signed_in())

    def test_signed_out_then_signed_in_recovers(self):
        # A signed-out verdict must not latch: once the profile signs
        # in, the very next probe sees the session.
        page = StubGeminiPage()
        page.signin_text = True
        session = make_session(page)
        self.assertFalse(session.signed_in())
        page.signin_text = False
        page.account_present = True
        self.assertTrue(session.signed_in())

    def test_accounts_page_is_signed_out_without_probing(self):
        page = StubGeminiPage()
        page.current_url = ACCOUNTS_URL
        page.account_present = True  # would prove signed-in if probed
        session = make_session(page)
        self.assertFalse(session.signed_in())
        self.assertEqual(page.goto_urls, [])  # never navigated away

    def test_ask_happy_path(self):
        page = StubGeminiPage()
        page.account_present = True
        answer = make_session(page).ask("What is 2+2?", timeout_s=30)
        self.assertEqual(answer, "Answer: What is 2+2?")
        self.assertEqual(page.user_turns, ["What is 2+2?"])
        self.assertEqual(page.composer, "")

    def test_ask_never_borrows_a_previous_answer(self):
        # The conversation already holds an answer; the new turn's
        # send is broken (the composer never empties). The ask must
        # come back empty — never with the pre-existing text.
        page = StubGeminiPage()
        page.responses = ["Answer: an earlier question"]
        page.user_turns = ["an earlier question"]
        page.send_works = False
        answer = make_session(page).ask("a new question", timeout_s=30)
        self.assertEqual(answer, "")

    def test_ask_typing_fallback_delivers(self):
        page = StubGeminiPage()
        page.insert_takes = False  # one-shot insert refused by the editor
        answer = make_session(page).ask("typed out", timeout_s=30)
        self.assertEqual(answer, "Answer: typed out")
        self.assertEqual(page.user_turns, ["typed out"])

    def test_ask_refuses_to_submit_unaccepted_prompt(self):
        # Neither delivery route lands the prompt: the ask must raise
        # rather than submit whatever the composer happens to hold.
        page = StubGeminiPage()
        page.insert_takes = False
        page.typing_takes = False
        with self.assertRaises(MarionetteError):
            make_session(page).ask("never delivered", timeout_s=30)
        self.assertEqual(page.user_turns, [])
        self.assertEqual(page.responses, [])

    def test_ask_model_selection_applied_and_verified(self):
        page = StubGeminiPage()
        page.model_key = "neon"
        page.level_key = "low"
        answer = make_session(page).ask(
            "with a model", timeout_s=30, model="hydrogen-medium")
        self.assertEqual(answer, "Answer: with a model")
        self.assertEqual(page.model_key, "hydrogen")
        self.assertEqual(page.level_key, "medium")

    def test_ask_model_selection_already_in_force_costs_no_clicks(self):
        page = StubGeminiPage()
        page.model_key = "hydrogen"
        page.level_key = "medium"
        clicks = []
        page_click = page.click

        def recording_click(element_id):
            clicks.append(element_id)
            return page_click(element_id)

        page.click = recording_click
        answer = make_session(page).ask(
            "already set", timeout_s=30, model="hydrogen-medium")
        self.assertEqual(answer, "Answer: already set")
        radios = [c for c in clicks if "radio" in c]
        self.assertEqual(radios, [])

    def test_ask_unresolvable_model_raises_selection_error(self):
        page = StubGeminiPage()
        with self.assertRaises(gm.ModelSelectionError):
            make_session(page).ask("q", timeout_s=30, model="hydrogen-banana")

    def test_ask_api_model_name_raises_selection_error(self):
        # An API-route model name is not a picker selection; the
        # session refuses it loudly (the engine resolves names before
        # this point in production — a raw API name reaching the
        # session is a programming error, not a silent wrong-model
        # ask).
        page = StubGeminiPage()
        with self.assertRaises(gm.ModelSelectionError):
            make_session(page).ask("q", timeout_s=30, model="gemini-2.5-flash")

    def test_ask_unverifiable_model_selection_raises(self):
        # The picker menu never opens (no button on this shell): the
        # selection cannot be applied or verified, so the ask fails
        # loudly instead of being served by the leftover model.
        page = StubGeminiPage()
        page.picker_present = False
        page.dom_click_opens_menu = False
        with self.assertRaises(gm.ModelSelectionError):
            make_session(page).ask("q", timeout_s=30, model="neon-low")

    def test_transport_death_reraises_unavailable_and_drops(self):
        page = StubGeminiPage()
        page.transport_dead = True
        factory_calls = []

        def factory():
            factory_calls.append(1)
            return page

        session = gm.MarionetteGeminiSession(
            dict(FAST_CFG), log=lambda msg: None, session_factory=factory)
        with self.assertRaises(MarionetteUnavailable):
            session.signed_in()
        # The dead session was dropped: the next call builds a fresh
        # one through the factory instead of reusing the corpse.
        page.transport_dead = False
        page.account_present = True
        self.assertTrue(session.signed_in())
        self.assertEqual(len(factory_calls), 2)


class GeminiMarionetteEngineWiringTests(unittest.TestCase):
    def test_backend_default_is_playwright_everywhere(self):
        # Code default: no 'backend' key -> a Playwright session.
        session = gbe.create_session({}, log=lambda msg: None)
        self.assertEqual(type(session).__name__, "PlaywrightGeminiSession")
        # Panel default config.
        self.assertEqual(
            panel_mod.DEFAULT_CONFIG["gemini"]["browser"]["backend"], "playwright")
        # The shipped example config.
        with open(os.path.join(REPO, "operator", "config.example.json")) as fh:
            example = json.load(fh)
        self.assertEqual(example["gemini"]["browser"]["backend"], "playwright")
        self.assertEqual(
            example["gemini"]["browser"]["marionette"], {"host": "127.0.0.1", "port": 2828})

    def test_create_session_marionette_backend(self):
        session = gbe.create_session(
            {"backend": "marionette", "marionette": {"host": "127.0.0.1", "port": 2828}},
            log=lambda msg: None)
        self.assertIsInstance(session, gm.MarionetteGeminiSession)

    def _engine_with_page(self, page):
        """A marionette-configured engine whose session factory is
        substituted with one backed by the stub page (the same
        substitution point the Playwright engine tests use)."""
        engine = gbe.GeminiBrowserEngine(
            {"browser": {"backend": "marionette",
                         "marionette": {"host": "127.0.0.1", "port": 2828}}},
            log=lambda msg: None)
        real_create = gbe.create_session
        gbe.create_session = lambda cfg, log: gm.MarionetteGeminiSession(
            dict(FAST_CFG), log=log, session_factory=lambda: page)
        self.addCleanup(setattr, gbe, "create_session", real_create)
        return engine

    def test_engine_status_ready_route_marionette(self):
        page = StubGeminiPage()
        page.account_present = True
        status = self._engine_with_page(page).status()
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["route"], "marionette")

    def test_engine_status_needs_signin_route_marionette(self):
        page = StubGeminiPage()
        page.signin_css = True
        status = self._engine_with_page(page).status()
        self.assertEqual(status["state"], "needs_signin")
        self.assertEqual(status["route"], "marionette")

    def test_engine_ask_route_marionette(self):
        page = StubGeminiPage()
        page.account_present = True
        result = self._engine_with_page(page).ask("engine-level question")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["route"], "marionette")
        self.assertEqual(result["answer"], "Answer: engine-level question")

    def test_engine_unavailable_when_route_down(self):
        # The factory itself cannot reach the route Firefox: status
        # and ask both answer 'unavailable' in Marionette's terms —
        # and nothing latches, so each call retries the factory.
        engine = gbe.GeminiBrowserEngine(
            {"browser": {"backend": "marionette",
                         "marionette": {"host": "127.0.0.1", "port": 2828}}},
            log=lambda msg: None)
        calls = []

        def dead_factory(cfg, log):
            calls.append(1)
            raise MarionetteUnavailable("connection refused")

        real_create = gbe.create_session
        gbe.create_session = dead_factory
        self.addCleanup(setattr, gbe, "create_session", real_create)
        status = engine.status()
        self.assertEqual(status["state"], "unavailable")
        self.assertIn("Marionette", status["detail"])
        self.assertEqual(status["route"], "marionette")
        result = engine.ask("anything")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(len(calls), 2)  # retried, not latched


if __name__ == "__main__":
    unittest.main()
