#!/usr/bin/env python3
"""Offline tests for the FIX-003 / FIX-011 Gemini answer guards
(Dec 15, 2026).

The classifiers in operator/answer_guards.py are pure functions, so
the verbatim incident lines are pinned here as regression exemplars.
The engine-level tests drive GeminiBrowserEngine against the
scripted FakeGeminiSession (answer sequences, diagnostics, text-mode
verdicts) — no browser, no network, no account.

Run:  python3 operator/tests/test_answer_guards_offline.py
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites): REPO contains the operator/
# package folder, which would otherwise shadow it.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package)
from the_operator.answer_guards import (  # noqa: E402
    DEFECTION_EXEMPLARS,
    classify_gemini_answer,
    classify_ui_stub,
)
from the_operator.switchboard import gemini_browser_engine as gbe  # noqa: E402
from fake_gemini_web import FakeGeminiSession  # noqa: E402

# The REAL session factory, captured at import time. Import time is
# the one moment this is guaranteed un-patched: unittest discovery
# imports every test module before running any test, and no suite
# patches the factory at import time — patches only ever happen
# inside test bodies / setUp. GuardedAskTests below substitutes the
# factory per engine (see _engine) and MUST hand this original back
# when each test ends (see its tearDown): the factory is module-level
# state shared by the whole suite process, so a substitution that
# outlives its test silently re-points every later suite's engines
# at a FakeGeminiSession — which is exactly how FIX-020 happened
# (the profile-guard, backend-default, Marionette-wiring, and
# default-profile-dir tests in the other suites all failed in a
# full discover run while each passed in isolation, because the
# leaked fake ignores backend/profile config entirely and so never
# raises ProfileGuardError, never builds a Marionette session, and
# has no profile_dir attribute).
_REAL_CREATE_SESSION = gbe.create_session

# A consult-shaped prompt: structured, topical, with ballot tokens a
# real answer must carry. Its content words deliberately share
# ~nothing with the defection lines.
CONSULT = (
    "Panel ballot on the banana grind supervisor design. Item FIX-003: "
    "choose HOLD or CHANGE for the separate transport-error counter, "
    "and explain your reasoning about pause-and-probe in detail."
)

FULL_ANSWER = (
    "FIX-003: HOLD. The banana grind supervisor should keep separate "
    "counters because a transport error says nothing about answer "
    "quality, while an unparseable answer says nothing about the "
    "transport. Pause-and-probe is the right transport response: the "
    "stack gets a health-gated window to recover, the grind pauses "
    "instead of hammering a sick backend, and a loud stop follows if "
    "the probe keeps failing. The counter design, the probe cadence, "
    "and the stop rule each protect a different failure mode, and "
    "merging them would hide exactly the signal the supervisor exists "
    "to report. Reasoning recorded for the ballot."
)


def _engine(session):
    cfg = {"browser": {
        "profile_dir": "/tmp/fake-gemini-profile", "headless": True,
        "env": {}, "login_timeout_s": 5,
        "route_state_file": os.path.join(
            tempfile.mkdtemp(prefix="guard-test-"), "no-route.json")}}
    # The engine resolves its session lazily, at ask time, so the
    # factory substitution must outlive construction. Every engine
    # in this suite is built through here, so each call simply
    # re-points the factory at its own session. The substitution is
    # scoped to the calling test: GuardedAskTests.tearDown restores
    # _REAL_CREATE_SESSION after every test, because the factory is
    # shared module state — leaving the fake installed would poison
    # every suite that runs after this one in the same process
    # (FIX-020: four unrelated-looking failures in the profile-guard
    # and Marionette-wiring suites, each passing in isolation).
    gbe.create_session = lambda cfg_, log: session
    return gbe.GeminiBrowserEngine(cfg, lambda msg: None)


class DefectionClassifierTests(unittest.TestCase):
    def test_verbatim_exemplars_are_tier1(self):
        # The regression contract: every recorded defection line,
        # verbatim, classifies Tier-1 against a consult prompt.
        for line in DEFECTION_EXEMPLARS:
            verdict = classify_gemini_answer(line, CONSULT, expected_tokens=("FIX-003",))
            self.assertEqual(verdict["verdict"], "tier1_defection", line)

    def test_answer_carrying_expected_tokens_is_not_a_defection(self):
        # A short answer that actually engages the ballot (carries
        # the item token) is not brushed off as a defection even if
        # it is brief.
        verdict = classify_gemini_answer(
            "FIX-003: HOLD, with reasoning about the supervisor counter design.",
            CONSULT, expected_tokens=("FIX-003",))
        self.assertNotEqual(verdict["verdict"], "tier1_defection")

    def test_refusal_outranks_defection_tiers(self):
        verdict = classify_gemini_answer(
            "I can't help with that request because it violates my content policy.",
            CONSULT, expected_tokens=("FIX-003",))
        self.assertEqual(verdict["verdict"], "refusal")

    def test_long_topical_answer_is_ok(self):
        verdict = classify_gemini_answer(FULL_ANSWER, CONSULT, expected_tokens=("FIX-003",))
        self.assertEqual(verdict["verdict"], "ok")

    def test_short_unrelated_answer_is_tier2(self):
        verdict = classify_gemini_answer("Bananas are berries.", CONSULT,
                                         expected_tokens=("FIX-003",))
        self.assertEqual(verdict["verdict"], "tier2_suspicious")


class StubClassifierTests(unittest.TestCase):
    def test_incident_label_is_a_stub_by_phrase_family(self):
        # The FIX-011 incident text, verbatim: the phrase family must
        # catch it even with NO supporting evidence (it sat inside
        # the response container, so provenance said "answer").
        verdict = classify_ui_stub("Creating your image with Nano Banana 3")
        self.assertTrue(verdict["stub"])
        self.assertIn("status_phrase_family", verdict["basis"])

    def test_short_answer_while_generating_is_a_stub(self):
        verdict = classify_ui_stub("Here is the summary.", generation_active=True,
                                   finished_affordances=True)
        self.assertTrue(verdict["stub"])

    def test_short_answer_without_finished_affordances_is_a_stub(self):
        verdict = classify_ui_stub("Here is the summary.", generation_active=False,
                                   finished_affordances=False)
        self.assertTrue(verdict["stub"])

    def test_completed_short_answer_is_not_a_stub(self):
        verdict = classify_ui_stub("Here is the summary.", generation_active=False,
                                   finished_affordances=True)
        self.assertFalse(verdict["stub"])

    def test_long_answer_is_never_a_stub(self):
        verdict = classify_ui_stub("Creating your image " + "with analysis. " * 40,
                                   generation_active=True,
                                   finished_affordances=False)
        self.assertFalse(verdict["stub"])


class GuardedAskTests(unittest.TestCase):
    def tearDown(self):
        # Undo _engine's factory substitution after EVERY test in
        # this class — pass or fail — so the real create_session is
        # what later suites in the same process see. Without this,
        # the last fake installed here leaks into the rest of a full
        # discover run and breaks the profile-guard / backend-wiring
        # tests that exercise the real factory (FIX-020). tearDown
        # (not a per-test addCleanup at each _engine call site) is
        # used because _engine is a plain helper with no access to
        # the running test case, and a class-level guarantee cannot
        # be forgotten by a future test added to this class.
        gbe.create_session = _REAL_CREATE_SESSION

    def test_tier1_retry_recovers(self):
        session = FakeGeminiSession(answer=[DEFECTION_EXEMPLARS[0], FULL_ANSWER])
        res = _engine(session).ask(CONSULT, model="neon-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer"], FULL_ANSWER)
        self.assertEqual(len(session.asked), 2)
        self.assertEqual(res["guard"]["guard_retries_used"], 1)

    def test_upload_defection_retries_inline(self):
        # REQUIRED CASE (occurrence #7): the identical consult that
        # defected when delivered with an uploaded file is resent
        # inline, and the result records the delivery-shape change.
        session = FakeGeminiSession(answer=[DEFECTION_EXEMPLARS[0], FULL_ANSWER])
        res = _engine(session).ask(CONSULT, model="neon-medium", delivery="upload",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["guard"]["delivery_retried"])
        self.assertEqual(res["guard"]["delivery"], "inline")

    def test_tier1_exhaustion_is_seat_failure_never_ok(self):
        session = FakeGeminiSession(answer=DEFECTION_EXEMPLARS[0])
        res = _engine(session).ask(CONSULT, model="neon-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "seat_error_boilerplate")
        self.assertIsNone(res["answer"])
        # One original ask + the shared budget of 2 re-sends.
        self.assertEqual(len(session.asked), 3)

    def test_rollback_spend_shrinks_the_guard_budget(self):
        # The budget is SHARED with rollback: a session ask that
        # already spent both rollback re-sends leaves nothing for a
        # guard retry, so the first defection is the final result.
        session = FakeGeminiSession(answer=DEFECTION_EXEMPLARS[0])
        session._rollback_resends_used = 2
        res = _engine(session).ask(CONSULT, model="neon-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["failure"], "seat_error_boilerplate")
        self.assertEqual(len(session.asked), 1)

    def test_refusal_is_recorded_and_never_retried(self):
        session = FakeGeminiSession(
            answer="I can't help with that request because it violates my content policy.")
        res = _engine(session).ask(CONSULT, model="neon-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "refused")
        self.assertEqual(res["failure"], "seat_refusal")
        self.assertEqual(len(session.asked), 1)

    def test_tier2_answer_is_flagged_for_the_substance_gate(self):
        session = FakeGeminiSession(answer="Bananas are berries.")
        res = _engine(session).ask(CONSULT, model="neon-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["substance_gate"], "suspicious_short")
        self.assertEqual(len(session.asked), 1)

    def test_hydrogen_stub_retries_once_in_a_fresh_conversation(self):
        session = FakeGeminiSession(
            answer=["Creating your image with Nano Banana 3", FULL_ANSWER])
        res = _engine(session).ask(CONSULT, model="hydrogen-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(session.fresh_conversations, 1)
        self.assertEqual(len(session.asked), 2)

    def test_hydrogen_stub_exhaustion_is_seat_ui_stub_no_answer(self):
        session = FakeGeminiSession(answer="Creating your image with Nano Banana 3")
        res = _engine(session).ask(CONSULT, model="hydrogen-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "seat_ui_stub")
        self.assertEqual(res["panel_status"], "no_answer")
        self.assertIsNone(res["answer"])
        # At most ONE reset-and-retry for a stub.
        self.assertEqual(len(session.asked), 2)
        self.assertEqual(session.fresh_conversations, 1)

    def test_hydrogen_unverifiable_text_mode_blocks_submission(self):
        session = FakeGeminiSession(answer=FULL_ANSWER, text_mode=None)
        res = _engine(session).ask(CONSULT, model="hydrogen-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["failure"], "seat_ui_stub")
        self.assertEqual(res["panel_status"], "no_answer")
        self.assertEqual(session.asked, [])

    def test_hydrogen_image_mode_left_on_blocks_submission(self):
        session = FakeGeminiSession(answer=FULL_ANSWER, text_mode=False)
        res = _engine(session).ask(CONSULT, model="hydrogen-medium",
                                   expected_tokens=("FIX-003",))
        self.assertEqual(res["failure"], "seat_ui_stub")
        self.assertEqual(session.asked, [])


class PanelStubAccountingTests(unittest.TestCase):
    def test_panel_round_record_maps_stub_to_no_answer(self):
        # panel_consult's round record is what a judge reads: a
        # seat_ui_stub result must appear there as no_answer, while
        # the full answers map keeps the detailed failure.
        from the_operator.panel import Panel

        panel = Panel.__new__(Panel)
        panel._seat_lock_key = lambda seat: "gemini-browser"
        panel._acquire_lock_key = lambda key, consult_id=None: (True, None)
        panel._release_lock_key = lambda key: None
        panel.ask_seat = lambda seat, prompt, model=None, timeout_s=300, consult_id=None: {
            "seat": seat, "answer": None, "status": "error",
            "failure": "seat_ui_stub", "panel_status": "no_answer",
            "elapsed_s": 0.0}
        out = panel.panel_consult("q", seats=["gemini-hydrogen"])
        record = out["rounds"][0]["answers"]["gemini-hydrogen"]
        self.assertEqual(record["status"], "no_answer")
        self.assertIsNone(record["answer"])
        self.assertEqual(out["answers"]["gemini-hydrogen"]["failure"], "seat_ui_stub")


class ZFactoryRestoreRegressionTests(unittest.TestCase):
    # Named to sort last in this module (unittest runs classes in
    # name order), i.e. after GuardedAskTests has built its engines:
    # by the time this runs, every GuardedAskTests tearDown must have
    # handed the real factory back. This is the FIX-020 regression
    # pin — if a future change reintroduces a factory leak here, this
    # test fails in this file instead of four tests failing in other
    # files with no hint that the cause lives in this one.
    def test_create_session_factory_is_the_real_one_after_guarded_asks(self):
        self.assertIs(gbe.create_session, _REAL_CREATE_SESSION)


if __name__ == "__main__":
    unittest.main()
