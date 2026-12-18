#!/usr/bin/env python3
"""Hybrid consent detection (panel consult Dec 17, 2026; Samuel's
pick Dec 18, 2026) -- offline half.

The DOM predicates themselves are proven in a real browser engine
by the staged test in the operator fix packet (a fake DOM would
only prove the fake). What belongs HERE is the Python contract
around them, because that is where the safety argument lives:

* the hookless heuristic runs ONLY after a failure/short/suspicious
  ask -- a complete answer must never even trigger the read, which
  is what makes a false positive harmless by construction;
* its result annotates (flag + bounded summary) and never changes
  the verdict, blocks an answer, or masks the original error;
* a diagnostic read that itself fails is None, not a new failure;
* the shadow walk in the shipped JS stays bounded (global budget,
  depth, time) and consent is never clicked -- pinned as strings so
  a future edit that loosens them fails loudly here first.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator.switchboard import perplexity_marionette as pm  # noqa: E402

POSSIBLE = {"possible": True, "flag": "possible_hookless_consent_wall",
            "summary": {"tag": "div", "id": "ot-banner", "terms": ["cookie", "privacy"]},
            "rejections": {}, "visited": 10, "budgetExhausted": False}
LONG = "The flock design wins because sorted acquisition prevents deadlock. " * 20


class FakeSession:
    """Counts hookless reads: the gate proof is that a complete
    answer produces ZERO of them, not merely an ignored result."""

    def __init__(self, hookless=POSSIBLE, raises=False):
        self.hookless = hookless
        self.raises = raises
        self.hookless_reads = 0

    def evaluate(self, script, *args):
        if "mx-hookless-consent" in script:
            self.hookless_reads += 1
            if self.raises:
                raise RuntimeError("page went away")
            return dict(self.hookless) if self.hookless else None
        return None

    def text(self):
        return ""


def _session(state=None):
    s = pm.PerplexityMarionetteSession({}, lambda m: None)
    s._page_state = lambda sess: state or {"challenge": False, "consentWall": False,
                                           "accountVisible": True}
    return s


def _screen(s, fake, answer, chrome=True):
    s._screen_finished_answer(fake, "a consult prompt", answer,
                              {"auth_cta": False, "answer_chrome": chrome,
                               "sources": []})


class HooklessGateTests(unittest.TestCase):
    def test_complete_answer_never_triggers_the_read(self):
        # Banner beside a good answer: answer kept AND heuristic
        # never even consulted.
        s, fake = _session(), FakeSession()
        _screen(s, fake, LONG)
        self.assertEqual(fake.hookless_reads, 0)
        self.assertNotIn("hookless_consent", s.last_turn_context)

    def test_short_answer_flagged_but_kept(self):
        s, fake = _session(), FakeSession()
        _screen(s, fake, "Paris.")  # no raise: the answer stands
        self.assertEqual(fake.hookless_reads, 1)
        diag = s.last_turn_context["hookless_consent"]
        self.assertTrue(diag["possible"])
        self.assertEqual(diag["trigger"], "short_answer")
        self.assertEqual(diag["summary"]["id"], "ot-banner")

    def test_primary_consent_hit_skips_heuristic(self):
        s = _session({"challenge": False, "consentWall": True})
        fake = FakeSession()
        with self.assertRaises(pm.PerplexityAccessBlockedError) as ctx:
            _screen(s, fake, "We value your privacy.", chrome=False)
        self.assertEqual(ctx.exception.subtype, "consent")
        self.assertEqual(fake.hookless_reads, 0)

    def test_hard_verdict_carries_hookless_evidence(self):
        # A paywall verdict plus a hookless banner: outcome unchanged,
        # evidence attached to the exception's record.
        s, fake = _session(), FakeSession()
        with self.assertRaises(pm.PerplexityAccessBlockedError) as ctx:
            _screen(s, fake, "You have reached your limit.",
                    chrome=False)
        self.assertEqual(fake.hookless_reads, 1)
        self.assertIn("possible_hookless_consent_wall",
                      ctx.exception.wall_evidence or {})

    def test_diagnostic_failure_never_masks_the_ask(self):
        s, fake = _session(), FakeSession(raises=True)
        _screen(s, fake, "Paris.")  # still no raise
        self.assertNotIn("hookless_consent", s.last_turn_context)
        self.assertIsNone(s._hookless_consent_diagnostic(None, "timeout"))

    def test_no_ask_box_error_annotated_not_changed(self):
        s, fake = _session(), FakeSession()
        with self.assertRaises(pm.MarionetteError) as ctx:
            s._raise_for_wall(fake, "ask box")
        self.assertIn("not found", str(ctx.exception))
        self.assertIn("possible hookless consent wall", str(ctx.exception))

    def test_consent_diagnostic_rides_turn_context(self):
        diag = {"found": False, "source": None, "candidates": 2,
                "rejections": {"hidden": 1, "text_bound": 0, "terms": 1, "control": 0},
                "shadowRoots": 3, "visited": 40, "budgetExhausted": False}
        s = _session({"challenge": False, "consentWall": False,
                      "accountVisible": True, "consentDiagnostic": diag})
        _screen(s, FakeSession(), LONG)
        self.assertEqual(s.last_turn_context["consent_diagnostic"], diag)


class ShippedJsContractTests(unittest.TestCase):
    def test_shadow_walk_bounded_and_open_only(self):
        js = pm._STATE_JS
        for needle in ("el.shadowRoot", "depth >= 5", "visited >= 2000",
                       "budgetExhausted", "consentDiagnostic",
                       "rejections"):
            self.assertIn(needle, js)
        # Closed roots / iframes are explicitly not now.
        self.assertNotIn(".attachShadow(", js)  # the word may appear in why-comments
        self.assertNotIn("contentDocument", js)

    def test_hookless_conjunction_and_no_clicks(self):
        js = pm._HOOKLESS_CONSENT_JS
        for needle in ("possible_hookless_consent_wall", "a[href]",
                       '[role="button"]', "terms.length < 2",
                       "main.contains(e)", "footprint"):
            self.assertIn(needle, js)
        # Consent is never clicked, in either detector.
        for script in (pm._STATE_JS, js):
            self.assertNotIn(".click(", script)
            self.assertNotIn("dispatchEvent", script)


if __name__ == "__main__":
    unittest.main()
