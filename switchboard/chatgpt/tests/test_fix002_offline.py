#!/usr/bin/env python3
"""Offline tests for the FIX-002 fix pass in browser_controller.py.

Run:  python3 switchboard/chatgpt/tests/test_fix002_offline.py

These tests drive the REAL controller code against a fake Playwright
page (no browser, no network, no playwright install): the fake
implements exactly the locator/handle surface the FIX-002 guards use,
so the binding, acceptance, pinning, census and completion logic is
exercised end to end at the Python level. What they cannot prove is
that the SELECTORS match the live ChatGPT markup — that is the live
bar's job (Mint VM first), and the census exists to catch the day
they stop matching.
"""

import asyncio
import os
import sys
import tempfile
import types
import unittest

# -- stubs for the two third-party imports the controller chain needs.
# The vendored server runs where playwright + dotenv are installed;
# this offline environment has neither, and the guards under test use
# no real browser machinery, so minimal stand-ins are honest.
_playwright = types.ModuleType("playwright")
_playwright_async = types.ModuleType("playwright.async_api")


class _StubTimeoutError(Exception):
    pass


_playwright_async.TimeoutError = _StubTimeoutError
_playwright_async.Browser = object
_playwright_async.BrowserContext = object
_playwright_async.Page = object
_playwright_async.async_playwright = lambda *a, **k: None
_playwright.async_api = _playwright_async
sys.modules.setdefault("playwright", _playwright)
sys.modules.setdefault("playwright.async_api", _playwright_async)

_dotenv = types.ModuleType("dotenv")
_dotenv.load_dotenv = lambda *a, **k: None
sys.modules.setdefault("dotenv", _dotenv)

# Config reads its dirs from the environment at import: point them at
# a throwaway tree so importing the controller never writes into the
# repo (and the census state file lands somewhere disposable).
_TMP = tempfile.mkdtemp(prefix="fix002-tests-")
os.environ["SESSION_DIR"] = os.path.join(_TMP, "sessions")
os.environ["SCREENSHOT_DIR"] = os.path.join(_TMP, "screenshots")
os.environ["EXPORT_DIR"] = os.path.join(_TMP, "exports")

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

from chatgpt_automation_mcp import browser_controller as bc  # noqa: E402
from chatgpt_automation_mcp.browser_controller import (  # noqa: E402
    ChatGPTBrowserController,
)

USER_UNION = bc.USER_TURN_SELECTOR
COMPOSER = bc.COMPOSER_SELECTOR
GEN1 = bc.ASSISTANT_TURN_SELECTORS_BY_GENERATION["gen1"]
GEN2 = bc.ASSISTANT_TURN_SELECTORS_BY_GENERATION["gen2"]
GEN3 = bc.ASSISTANT_TURN_SELECTORS_BY_GENERATION["gen3"]
EMPTY_STATE = bc.EMPTY_STATE_SELECTORS[0]
CONV_URL = "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc"
CONV_URL_2 = "https://chatgpt.com/c/87654321-4321-4321-4321-cba987654321"


class FakeElement:
    """One fake DOM node. `selectors` is the set of selector strings
    (exactly as the controller writes them) that match this node;
    `ordinal` is its document order, used by the DOM-order check."""

    def __init__(self, selectors=(), text="", attrs=None, ordinal=0,
                 visible=True, prose=0, markers=None, container_text=None,
                 has_copy_button=False, copy_text=None, on_click=None,
                 text_sequence=None):
        self.selectors = set(selectors)
        self.text = text
        self.attrs = attrs or {}
        self.ordinal = ordinal
        self.visible = visible
        self.prose = prose
        self.markers = markers or {}
        self.container_text = container_text
        self.has_copy_button = has_copy_button
        self.copy_text = copy_text
        self.on_click = on_click
        self.text_sequence = list(text_sequence) if text_sequence else None
        self.page = None

    def current_text(self):
        # A streaming node serves each queued text once, then holds
        # the last one — enough to prove stability detection.
        if self.text_sequence:
            if len(self.text_sequence) > 1:
                return self.text_sequence.pop(0)
            return self.text_sequence[0]
        return self.text


class FakeHandle:
    def __init__(self, element):
        self.element = element

    async def evaluate(self, expression, arg=None):
        if "compareDocumentPosition" in expression:
            # el = this element, arg = the other handle. Bit 2
            # (DOCUMENT_POSITION_PRECEDING) describes the ARGUMENT:
            # set when the other node precedes this one.
            other = arg.element
            if other.ordinal < self.element.ordinal:
                return 2
            if other.ordinal > self.element.ordinal:
                return 4
            return 0
        raise AssertionError(f"unexpected evaluate: {expression}")

    async def query_selector(self, selector):
        if selector.startswith("xpath=ancestor"):
            if self.element.container_text is None:
                return None
            return FakeContainerHandle(self.element)
        return None

    async def inner_text(self):
        return self.element.current_text()

    async def is_visible(self):
        return self.element.visible


class FakeContainerHandle:
    """The turn-wrapper ancestor: carries the container text and the
    Copy button the completion / cross-checks look for."""

    def __init__(self, element):
        self.element = element

    async def inner_text(self):
        return self.element.container_text or ""

    async def query_selector(self, selector):
        if 'aria-label="Copy"' in selector and self.element.has_copy_button:
            return FakeButtonHandle(self.element)
        if 'aria-label="Good response"' in selector and self.element.has_copy_button:
            return FakeButtonHandle(self.element)
        return None


class FakeButtonHandle:
    def __init__(self, element):
        self.element = element

    async def is_visible(self):
        return True

    async def click(self):
        page = self.element.page
        if page is not None:
            page.clipboard_text = self.element.copy_text


class FakeLocator:
    def __init__(self, page, elements, scoped_counts=None):
        self.page = page
        self.elements = list(elements)
        self.scoped_counts = scoped_counts

    @property
    def first(self):
        return FakeLocator(self.page, self.elements[:1], self.scoped_counts)

    def nth(self, index):
        if 0 <= index < len(self.elements):
            return FakeLocator(self.page, [self.elements[index]], self.scoped_counts)
        return FakeLocator(self.page, [], self.scoped_counts)

    async def count(self):
        if self.scoped_counts is not None:
            return self.scoped_counts
        return len(self.elements)

    async def all(self):
        return [FakeLocator(self.page, [el], self.scoped_counts) for el in self.elements]

    def _head(self):
        if not self.elements:
            raise AssertionError("locator has no elements")
        return self.elements[0]

    async def inner_text(self, timeout=None):
        return self._head().current_text()

    async def text_content(self):
        return self._head().current_text()

    async def get_attribute(self, name):
        return self._head().attrs.get(name)

    async def is_visible(self):
        return bool(self.elements) and self._head().visible

    def locator(self, selector):
        head = self._head()
        if selector == bc.BLOCK_PROSE_SELECTOR:
            return FakeLocator(self.page, [], scoped_counts=head.prose)
        return FakeLocator(self.page, [], scoped_counts=head.markers.get(selector, 0))

    async def element_handle(self):
        if not self.elements:
            return None
        return FakeHandle(self._head())

    async def click(self, **kwargs):
        head = self._head()
        if head.on_click is not None:
            head.on_click(self.page, head)


class FakePage:
    def __init__(self, url="https://chatgpt.com/", elements=()):
        self.url = url
        self.elements = []
        self.clipboard_text = None
        self.goto_mode = "follow"
        for el in elements:
            self.add(el)

    def add(self, element):
        element.page = self
        self.elements.append(element)
        return element

    def locator(self, selector):
        matched = [el for el in self.elements if selector in el.selectors]
        matched.sort(key=lambda el: el.ordinal)
        return FakeLocator(self, matched)

    async def goto(self, url, **kwargs):
        if self.goto_mode == "follow":
            self.url = url

    async def evaluate(self, expression, arg=None):
        if "clipboard" in expression:
            return self.clipboard_text
        if "conversation-turn" in expression:  # census DOM snapshot
            return []
        raise AssertionError(f"unexpected page evaluate: {expression[:60]}")

    async def wait_for_selector(self, *a, **k):
        raise _StubTimeoutError("no such selector in the fake page")

    async def wait_for_load_state(self, *a, **k):
        return None

    async def title(self):
        return "ChatGPT"


def make_controller(page):
    ctrl = ChatGPTBrowserController()
    ctrl.page = page
    ctrl.error_recovery = None
    return ctrl


def user_turn(text, ordinal, gens=("gen1", "gen2")):
    selectors = {USER_UNION}
    for gen in gens:
        selectors.add(bc.USER_TURN_SELECTORS_BY_GENERATION[gen])
    return FakeElement(selectors=selectors, text=text, ordinal=ordinal)


def assistant_node(text, ordinal, gens=("gen1",), **kwargs):
    selectors = {bc.ASSISTANT_TURN_SELECTORS_BY_GENERATION[g] for g in gens}
    return FakeElement(selectors=selectors, text=text, ordinal=ordinal, **kwargs)


ANSWER = ("The panel should adopt the population split, because the two "
          "failure populations have different mechanisms and different fixes.")


class Layer1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_new_chat_fails_without_empty_state(self):
        # Zero turns + composer + fresh URL, but NO empty-state
        # element: the old absence-only check would pass this page;
        # the positive-evidence rule must not.
        page = FakePage(elements=[
            FakeElement(selectors={COMPOSER}, ordinal=1),
        ])
        ctrl = make_controller(page)
        with self.assertRaises(RuntimeError):
            await ctrl.new_chat()

    async def test_new_chat_ok_with_empty_state(self):
        page = FakePage(url=CONV_URL, elements=[
            FakeElement(selectors={'[data-testid="create-new-chat-button"]'},
                        ordinal=0, on_click=lambda pg, el: setattr(pg, "url", "https://chatgpt.com/")),
            FakeElement(selectors={COMPOSER}, ordinal=1),
            FakeElement(selectors={EMPTY_STATE}, ordinal=2),
        ])
        ctrl = make_controller(page)
        ctrl._pinned_conversation_id = "12345678-1234-1234-1234-123456789abc"
        result = await ctrl.new_chat()
        self.assertEqual(result, "New chat started")
        self.assertIsNone(ctrl._pinned_conversation_id)

    async def test_new_chat_ok_via_h1_fallback(self):
        # The greeting copy rotates ("Ready when you are." /
        # personalized variants), so no known-copy selector matches —
        # but a visible h1 with text exists only on the empty state.
        page = FakePage(elements=[
            FakeElement(selectors={COMPOSER}, ordinal=1),
            FakeElement(selectors={"h1"}, text="How can I help, Tester?", ordinal=2),
        ])
        ctrl = make_controller(page)
        result = await ctrl.new_chat()
        self.assertEqual(result, "New chat started")

    async def test_new_chat_fails_when_page_never_leaves_conversation(self):
        page = FakePage(url=CONV_URL, elements=[
            FakeElement(selectors={COMPOSER}, ordinal=1),
            FakeElement(selectors={EMPTY_STATE}, ordinal=2),
        ])
        page.goto_mode = "stick"  # navigation never lands: still on /c/<id>
        ctrl = make_controller(page)
        with self.assertRaises(RuntimeError):
            await ctrl.new_chat()


class VerifyOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_new_turn_reports_selectors_matched_nothing(self):
        page = FakePage(elements=[user_turn("earlier prompt", ordinal=1)])
        ctrl = make_controller(page)
        ok = await ctrl._verify_submission(1, timeout_ms=400, expected_text="hello world")
        self.assertFalse(ok)
        self.assertEqual(ctrl._last_verify_outcome, "no_new_turn")
        message = ctrl._submission_failure_message()
        self.assertIn("turn selectors matched nothing", message)

    async def test_hash_mismatch_has_distinct_message(self):
        page = FakePage(elements=[
            user_turn("earlier prompt", ordinal=1),
            user_turn("someone else's turn", ordinal=2),
        ])
        ctrl = make_controller(page)
        ok = await ctrl._verify_submission(1, timeout_ms=400, expected_text="hello world")
        self.assertFalse(ok)
        self.assertEqual(ctrl._last_verify_outcome, "hash_mismatch")
        message = ctrl._submission_failure_message()
        self.assertNotIn("turn selectors matched nothing", message)
        self.assertIn("does not match", message)

    async def test_verified_send_records_outcome(self):
        page = FakePage(elements=[
            user_turn("earlier prompt", ordinal=1),
            user_turn("hello world", ordinal=2),
        ])
        ctrl = make_controller(page)
        ok = await ctrl._verify_submission(1, timeout_ms=400, expected_text="hello world")
        self.assertTrue(ok)
        self.assertEqual(ctrl._last_verify_outcome, "verified")


class PinningTests(unittest.IsolatedAsyncioTestCase):
    async def test_pin_recorded_and_drift_detected(self):
        page = FakePage(url=CONV_URL)
        ctrl = make_controller(page)
        await ctrl._after_verified_send("prompt text", 0)
        self.assertEqual(ctrl._pinned_conversation_id,
                         "12345678-1234-1234-1234-123456789abc")
        self.assertTrue(await ctrl._check_conversation_pin())
        page.url = CONV_URL_2
        self.assertFalse(await ctrl._check_conversation_pin())

    async def test_send_refused_on_drifted_page(self):
        page = FakePage(url=CONV_URL_2)
        ctrl = make_controller(page)
        ctrl._pinned_conversation_id = "12345678-1234-1234-1234-123456789abc"
        with self.assertRaises(RuntimeError) as ctx:
            await ctrl.send_message("anything")
        self.assertIn("drifted", str(ctx.exception))


class BoundReadTests(unittest.IsolatedAsyncioTestCase):
    PROMPT = "What should the panel do about the split?"

    def _setup(self, new_nodes, baseline=None, prompt=None):
        prompt = prompt or self.PROMPT
        page = FakePage(url=CONV_URL)
        page.add(user_turn("an earlier question", ordinal=1))
        page.add(assistant_node("an earlier answer", ordinal=2, gens=("gen1", "gen2"), prose=1))
        page.add(user_turn(prompt, ordinal=3))
        for node in new_nodes:
            page.add(node)
        ctrl = make_controller(page)
        ctrl._sent_text_hash = ctrl._text_hash(prompt)
        ctrl._sent_turn_index = 1
        ctrl._sent_prompt_text = prompt
        ctrl._assistant_counts_before = baseline or {"gen1": 1, "gen2": 1, "gen3": 0}
        ctrl._active_generation_before = "gen1"
        return ctrl

    async def test_happy_path_returns_bound_answer(self):
        node = assistant_node(ANSWER, ordinal=4, gens=("gen1", "gen2"), prose=2,
                              container_text="ChatGPT said: " + ANSWER,
                              has_copy_button=True, copy_text=ANSWER)
        ctrl = self._setup([node])
        result = await ctrl.get_last_response(timeout_s=5)
        self.assertEqual(result, ANSWER)

    async def test_two_new_nodes_fail(self):
        nodes = [
            assistant_node(ANSWER, ordinal=4, gens=("gen1",), prose=1),
            assistant_node(ANSWER + " (variant)", ordinal=5, gens=("gen1",), prose=1),
        ]
        ctrl = self._setup(nodes)
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_error_node_rejected(self):
        node = assistant_node("Something went wrong. Please try again.",
                              ordinal=4, gens=("gen1",), prose=1,
                              attrs={"role": "alert"})
        ctrl = self._setup([node])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_error_text_rejected_without_role(self):
        node = assistant_node("Something went wrong. Please try again.",
                              ordinal=4, gens=("gen1",), prose=1)
        ctrl = self._setup([node])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_prompt_echo_rejected(self):
        node = assistant_node(self.PROMPT, ordinal=4, gens=("gen1",), prose=1)
        ctrl = self._setup([node])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=2))

    async def test_no_prose_rejected(self):
        node = assistant_node("Loading placeholder text here", ordinal=4,
                              gens=("gen1",), prose=0)
        ctrl = self._setup([node])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=2))

    async def test_node_before_user_turn_rejected(self):
        node = assistant_node(ANSWER, ordinal=0, gens=("gen1", "gen2"), prose=1)
        ctrl = self._setup([node])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_generation_flip_fails(self):
        page = FakePage(url=CONV_URL)
        page.add(user_turn(self.PROMPT, ordinal=1))
        page.add(assistant_node(ANSWER, ordinal=2, gens=("gen2",), prose=1))
        ctrl = make_controller(page)
        ctrl._sent_text_hash = ctrl._text_hash(self.PROMPT)
        ctrl._sent_turn_index = 0
        ctrl._sent_prompt_text = self.PROMPT
        ctrl._assistant_counts_before = {"gen1": 1, "gen2": 0, "gen3": 0}
        ctrl._active_generation_before = "gen1"
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_generation_disagreement_fails(self):
        nodes = [
            assistant_node(ANSWER, ordinal=4, gens=("gen1",), prose=1),
            assistant_node("extra block one", ordinal=5, gens=("gen2",), prose=1),
            assistant_node("extra block two", ordinal=6, gens=("gen2",), prose=1),
        ]
        ctrl = self._setup(nodes, baseline={"gen1": 1, "gen2": 0, "gen3": 0})
        self.assertIsNone(await ctrl.get_last_response(timeout_s=5))

    async def test_short_genuine_answers_accepted(self):
        # Dec 17, 2026 live failure: "Reply with exactly: OK" got a
        # correct two-character "OK" in a paragraph, and the old
        # 8-char floor refused it for the whole poll ("no response"
        # while the answer was on the page). Short verdicts are real
        # panel answers, so each must come back verbatim.
        for verdict in ("OK", "Yes", "No", "42", "7"):
            with self.subTest(verdict=verdict):
                node = assistant_node(verdict, ordinal=4, gens=("gen1",),
                                      prose=1, has_copy_button=True,
                                      copy_text=verdict)
                ctrl = self._setup([node], prompt="Reply with exactly: " + verdict)
                self.assertEqual(await ctrl.get_last_response(timeout_s=5), verdict)

    async def test_placeholder_only_rejected(self):
        # The protection the length floor claimed, kept by shape:
        # "Thinking…" (9 chars — it PASSED the old floor) and bare
        # ellipsis must never be returned as an answer, even with
        # prose markup and a copy button faked around them.
        for placeholder in ("Thinking…", "Generating...", "…"):
            with self.subTest(placeholder=placeholder):
                node = assistant_node(placeholder, ordinal=4, gens=("gen1",),
                                      prose=1, has_copy_button=True)
                ctrl = self._setup([node])
                self.assertIsNone(await ctrl.get_last_response(timeout_s=1))

    async def test_no_new_node_times_out_loudly(self):
        ctrl = self._setup([])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=1))


class WaitForResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_stable_text_is_positive_evidence(self):
        page = FakePage(elements=[
            assistant_node(ANSWER, ordinal=1, gens=("gen1",), prose=1),
        ])
        ctrl = make_controller(page)
        self.assertTrue(await ctrl.wait_for_response(10))

    async def test_changing_text_never_completes(self):
        node = assistant_node("", ordinal=1, gens=("gen1",), prose=1,
                              text_sequence=["partial one", "partial two",
                                             "partial three", "partial four",
                                             "partial five", "partial six"])
        page = FakePage(elements=[node])
        ctrl = make_controller(page)
        self.assertFalse(await ctrl.wait_for_response(2))

    async def test_error_node_is_not_completion(self):
        page = FakePage(elements=[
            assistant_node("Something went wrong.", ordinal=1, gens=("gen1",),
                           prose=1, attrs={"role": "alert"}),
        ])
        ctrl = make_controller(page)
        self.assertFalse(await ctrl.wait_for_response(5))


class CensusTests(unittest.IsolatedAsyncioTestCase):
    def _chat_page(self, assistant_gens, user_gens=("gen2",), structural=2):
        page = FakePage(url=CONV_URL)
        page.add(FakeElement(selectors={COMPOSER}, ordinal=0))
        for i, gen in enumerate(user_gens):
            page.add(user_turn("q", ordinal=1 + i, gens=(gen,)))
        for i, gen in enumerate(assistant_gens):
            page.add(assistant_node("a", ordinal=10 + i, gens=(gen,), prose=1))
        for i in range(structural):
            page.add(FakeElement(selectors={'main article'}, ordinal=20 + i))
        return page

    async def test_fallback_warning_and_latching(self):
        page = self._chat_page(assistant_gens=("gen2",))
        ctrl = make_controller(page)
        report = await ctrl.markup_census(force=True)
        self.assertIn("WARN_MARKUP_FALLBACK", report["warnings"])
        report2 = await ctrl.markup_census(force=True)
        self.assertEqual(report2["warnings"], [])
        self.assertIn("WARN_MARKUP_FALLBACK", report2["latched"])

    async def test_unknown_generation_warning(self):
        page = self._chat_page(assistant_gens=(), user_gens=())
        ctrl = make_controller(page)
        report = await ctrl.markup_census(force=True)
        self.assertIn("WARN_MARKUP_UNKNOWN", report["warnings"])

    async def test_healthy_page_no_warnings(self):
        # Healthy = the CURRENT generation per role (Dec 17, 2026):
        # user gen2 (the bubble) + assistant gen1 (the dil body). This
        # test used user gen1 until the live false alarm showed the
        # census had the user side backwards.
        page = self._chat_page(assistant_gens=("gen1",), user_gens=("gen2",))
        ctrl = make_controller(page)
        report = await ctrl.markup_census(force=True)
        self.assertEqual(report["warnings"], [])

    async def test_auth_suppresses_markup_alerts(self):
        page = self._chat_page(assistant_gens=(), user_gens=())
        page.add(FakeElement(selectors={'button:has-text("Log in")'}, ordinal=99))
        ctrl = make_controller(page)
        report = await ctrl.markup_census(force=True)
        self.assertEqual(report.get("auth"), "AUTH_REQUIRED")
        self.assertEqual(report["warnings"], [])

    async def test_canary_content_mismatch(self):
        page = FakePage(url=CONV_URL)
        page.add(user_turn("a different prompt entirely", ordinal=1))
        page.add(assistant_node(ANSWER, ordinal=2, gens=("gen1",), prose=2))
        ctrl = make_controller(page)
        canary = {
            "prompt_hash": ctrl._text_hash(bc.CANARY_PROMPT),
            "response_hash": ctrl._text_hash(ANSWER),
            "markers": [], "paragraphs": 0,
        }
        codes = await ctrl._canary_checks(canary)
        self.assertIn("WARN_CANARY_CONTENT", codes)

    async def test_canary_healthy(self):
        page = FakePage(url=CONV_URL)
        page.add(user_turn(bc.CANARY_PROMPT, ordinal=1))
        page.add(assistant_node(ANSWER, ordinal=2, gens=("gen1",), prose=2))
        ctrl = make_controller(page)
        canary = {
            "prompt_hash": ctrl._text_hash(bc.CANARY_PROMPT),
            "response_hash": ctrl._text_hash(ANSWER),
            "markers": [], "paragraphs": 0,
        }
        codes = await ctrl._canary_checks(canary)
        self.assertEqual(codes, [])


class PresentedNodeTests(unittest.IsolatedAsyncioTestCase):
    """Dec 17, 2026 live failure, as synthetic fixtures (no personal
    data): the current UI keeps a hidden paragen transition copy of
    the newest answer, so raw counts read one answer as two and the
    exactly-one binding refused a correct "OK" already on the page."""

    def _setup(self, new_nodes, prompt="Reply with exactly: OK"):
        # Reuse BoundReadTests' page shape: one earlier exchange
        # (baseline 1/1/0), then our verified prompt as turn index 1.
        return BoundReadTests("test_happy_path_returns_bound_answer")._setup(
                                     new_nodes, prompt=prompt)

    async def test_hidden_transition_copy_does_not_break_the_read(self):
        presented = assistant_node("OK", ordinal=4, gens=("gen1", "gen2"),
                                   prose=1, has_copy_button=True, copy_text="OK")
        hidden = assistant_node("OK", ordinal=5, gens=("gen1", "gen2"),
                                prose=1, visible=False)
        ctrl = self._setup([presented, hidden])
        self.assertEqual(await ctrl._assistant_generation_counts(),
                         {"gen1": 2, "gen2": 2, "gen3": 0})
        self.assertEqual(await ctrl.get_last_response(timeout_s=5), "OK")

    async def test_hidden_copy_alone_is_never_an_answer(self):
        # Filtering must not invent an answer: if only the hidden
        # copy exists there is no presented node, so no response.
        ctrl = self._setup([assistant_node("OK", ordinal=4, gens=("gen1",),
                                           prose=1, visible=False)])
        self.assertIsNone(await ctrl.get_last_response(timeout_s=1))

    async def test_transient_ambiguity_resolves_before_deadline(self):
        # Both copies presented for a moment (the visibility swap),
        # then the copy hides: the poll must wait it out, while a
        # PERSISTENT pair still fails (test_two_new_nodes_fail).
        presented = assistant_node("OK", ordinal=4, gens=("gen1",), prose=1,
                                   has_copy_button=True, copy_text="OK")
        copy = assistant_node("OK", ordinal=5, gens=("gen1",), prose=1)
        ctrl = self._setup([presented, copy])

        async def hide_soon():
            await asyncio.sleep(0.7)
            copy.visible = False
        task = asyncio.create_task(hide_soon())
        try:
            self.assertEqual(await ctrl.get_last_response(timeout_s=8), "OK")
        finally:
            await task

    async def test_current_generations_and_virtualized_turn_are_healthy(self):
        counts = {"user": {"gen1": 0, "gen2": 2},
                  "assistant": {"gen1": 2, "gen2": 2, "gen3": 0},
                  "structural": 2, "composer": 1,
                  "active_user_generation": "gen2",
                  "active_assistant_generation": "gen1"}
        self.assertEqual(
            ChatGPTBrowserController._census_warnings(counts, fixture_page=False), [])
        self.assertIn("[data-virtualized-turn]", bc.STRUCTURAL_TURN_SELECTORS)

    async def test_fallback_only_when_current_generation_absent(self):
        base = {"user": {"gen1": 1, "gen2": 0},
                "assistant": {"gen1": 1, "gen2": 1, "gen3": 0},
                "structural": 1, "composer": 1,
                "active_user_generation": "gen1",
                "active_assistant_generation": "gen1"}
        self.assertIn("WARN_MARKUP_FALLBACK",
                      ChatGPTBrowserController._census_warnings(base, fixture_page=False))

    async def test_canary_fixture_survives_an_appended_exchange(self):
        page = FakePage(url=CONV_URL)
        page.add(user_turn(bc.CANARY_PROMPT, ordinal=1))
        page.add(assistant_node(ANSWER, ordinal=2, gens=("gen1",), prose=2))
        page.add(user_turn("Reply with exactly: OK", ordinal=3))
        page.add(assistant_node("OK", ordinal=4, gens=("gen1",), prose=1))
        page.add(assistant_node("OK", ordinal=5, gens=("gen1",), prose=1,
                                visible=False))
        ctrl = make_controller(page)
        canary = {"prompt_hash": ctrl._text_hash(bc.CANARY_PROMPT),
                  "response_hash": ctrl._text_hash(ANSWER),
                  "markers": [], "paragraphs": 0}
        self.assertEqual(await ctrl._canary_checks(canary), [])

    async def test_send_on_canary_thread_starts_fresh_chat_first(self):
        page = FakePage(url=CONV_URL)
        ctrl = make_controller(page)
        ctrl._load_census_state = lambda: {"canary": {
            "conversation_id": ctrl._conversation_id_from_url(CONV_URL)}}
        calls = []

        async def fake_new_chat():
            calls.append(True)
            raise RuntimeError("sentinel: fresh chat requested")
        ctrl.new_chat = fake_new_chat
        with self.assertRaisesRegex(RuntimeError, "sentinel"):
            await ctrl.send_message("hello")
        self.assertEqual(calls, [True])

    async def test_census_restores_the_previous_page(self):
        page = FakePage(url=CONV_URL_2)
        page.add(FakeElement(selectors={COMPOSER}, ordinal=0))
        page.add(user_turn(bc.CANARY_PROMPT, ordinal=1, gens=("gen2",)))
        page.add(assistant_node(ANSWER, ordinal=2, gens=("gen1",), prose=2))
        ctrl = make_controller(page)
        state = {"canary": {"url": CONV_URL,
                            "conversation_id": ctrl._conversation_id_from_url(CONV_URL),
                            "prompt_hash": ctrl._text_hash(bc.CANARY_PROMPT),
                            "response_hash": ctrl._text_hash(ANSWER),
                            "markers": [], "paragraphs": 0}}
        ctrl._load_census_state = lambda: state
        ctrl._save_census_state = lambda s: None
        report = await ctrl.markup_census(force=True)
        self.assertTrue(report["canary"])
        self.assertEqual(page.url, CONV_URL_2)

    async def test_composer_model_picker_label_is_reported(self):
        page = FakePage(url=CONV_URL)
        page.add(FakeElement(selectors={"[data-composer-model-picker] button"},
                             text="Think", ordinal=1))
        ctrl = make_controller(page)
        self.assertEqual(await ctrl.get_current_model(), "Think")


class AcceptanceTextTests(unittest.TestCase):
    def test_short_error_notice_matches(self):
        self.assertTrue(ChatGPTBrowserController._text_is_error_notice(
            "Something went wrong. Please try again."))

    def test_long_answer_discussing_error_passes(self):
        text = ("The migration failed because a lock file was stale. "
                "Something went wrong in the cleanup phase specifically, "
                "and the rest of this long analysis explains the ordering "
                "guarantee that the recovery path relies on in detail "
                "across several subsystems of the deployment pipeline "
                "and the monitoring stack that watches over it daily.")
        self.assertGreater(len(text), bc.ERROR_TEXT_SHORT_LIMIT)
        self.assertFalse(ChatGPTBrowserController._text_is_error_notice(text))

    def test_long_text_starting_with_error_matches(self):
        text = ("Something went wrong while generating this response, "
                "and the system has a great deal more to say about the "
                "circumstances, the retry policy, the fallback model, "
                "the incident record, the follow-up actions, and the "
                "review process that will examine this failure mode "
                "in considerable depth over the coming days and weeks.")
        self.assertGreater(len(text), bc.ERROR_TEXT_SHORT_LIMIT)
        self.assertTrue(ChatGPTBrowserController._text_is_error_notice(text))


if __name__ == "__main__":
    unittest.main(verbosity=2)
