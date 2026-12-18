#!/usr/bin/env python3
"""FIX-083: Gemini error boilerplate on a short exact-reply prompt.

Incident (Dec 18, 2026): "Reply with exactly: OK" returned the 65-char
"I encountered an error doing what you asked. Could you try again?"
as status ok, overlap 0.0, guard_retries_used 0. Past tense missed
the difficulty family, "try again" was not a second half, and Tier 2
stood down because brevity was expected. Pinned BOTH ways, per the
FIX-055 lesson: the boilerplate must fail closed AND genuine short
answers, diagnostics, retry advice, and quoted review must stand.
Run: python3 operator/tests/test_fix083_offline.py
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin stdlib `operator` before REPO joins the path (same discipline as
# the sibling suites: REPO/operator would otherwise shadow it).
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
import the_operator  # noqa: F401, E402
from the_operator.answer_guards import (  # noqa: E402
    classify_gemini_answer, guard_seat_answer)
from the_operator.switchboard import gemini_browser_engine as gbe  # noqa: E402
from fake_gemini_web import FakeGeminiSession  # noqa: E402

# Captured at import time, before any test can substitute the factory;
# tearDown hands it back so a fake never leaks into later suites
# (the FIX-020 failure this pattern exists to prevent).
_REAL_CREATE_SESSION = gbe.create_session

INCIDENT = "I encountered an error doing what you asked. Could you try again?"
CANARY = "Reply with exactly: OK"
CONSULT = ("Panel ballot on the supervisor design. Item FIX-083: choose "
           "HOLD or CHANGE for the separate transport counter, and "
           "explain your reasoning about pause-and-probe in detail.")


class IncidentTests(unittest.TestCase):
    def test_exact_incident_is_tier1_not_ok(self):
        self.assertEqual(len(INCIDENT), 65)
        v = classify_gemini_answer(INCIDENT, CANARY)
        self.assertEqual(v, {"verdict": "tier1_defection",
                             "overlap": 0.0, "length": 65})
        # The shared seat guard (Gemini API / ChatGPT) fails closed too.
        self.assertEqual(guard_seat_answer(INCIDENT, CANARY)["action"],
                         "defection")

    def test_same_line_on_a_consult_is_tier1(self):
        self.assertEqual(
            classify_gemini_answer(INCIDENT, CONSULT)["verdict"],
            "tier1_defection")

    def test_family_kin(self):
        # Same act, the seat's other wordings -- never keyed to one
        # literal string, which changes between releases.
        for text in (
                "Sorry, I ran into a problem. Please try again.",
                "I hit an issue while processing that. Try again.",
                "I have encountered an error with your request. "
                "Can you try it again?",
                "Something went wrong. Please try again later.",
                "Sorry. Something went wrong on my end! "
                "Could you please try again?"):
            self.assertEqual(
                classify_gemini_answer(text, CANARY)["verdict"],
                "tier1_defection", text)

    def test_padded_past_tier1_is_flagged_not_laundered(self):
        # 201-400 chars, both halves, exact-reply prompt: brevity must
        # not make this an ordinary ok, but length keeps it at the
        # flag tier rather than a forced retry/failure.
        text = (INCIDENT + " I was not able to finish the response "
                "you were waiting for this time, and the request did "
                "not complete on my side. Thank you for your patience "
                "while this gets sorted out.")
        self.assertTrue(200 < len(text) <= 400, len(text))
        self.assertEqual(classify_gemini_answer(text, CANARY)["verdict"],
                         "tier2_suspicious")


class GenuineAnswersStandTests(unittest.TestCase):
    def test_short_exact_replies_are_ok(self):
        for answer, prompt in (("OK", CANARY), ("Yes.", "Is flock correct?"),
                               ("42", "Reply with exactly: 42"),
                               ("No", "Answer yes or no.")):
            self.assertEqual(classify_gemini_answer(answer, prompt)["verdict"],
                             "ok", answer)
            self.assertEqual(guard_seat_answer(answer, prompt)["action"],
                             "ok", answer)

    def test_diagnosis_and_retry_advice_are_answers(self):
        # An error the seat found in the SUBJECT, and retry advice
        # without a seat-failure claim, are the debugging answers the
        # panel exists for -- the request-shaped tail is what saves them.
        for text in (
                "I encountered an error in your daemon log: the socket "
                "is stale, so clear it and please try again.",
                "Please try again with a larger timeout; flock is correct.",
                "Something went wrong in the retry loop because the "
                "deadline was shared. Please try again after the fix.",
                "The client will try again after the backoff."):
            self.assertEqual(
                classify_gemini_answer(text, "Why did the daemon fail?")["verdict"],
                "ok", text)

    def test_quoted_review_and_prompt_echo_stand(self):
        quoted = f'The line "{INCIDENT}" is boilerplate.'
        # Small prompt with no substance cue on purpose: a "review in
        # detail" prompt would flag any short reply Tier 2 for length
        # alone, which is a different rule than the quote exclusion
        # being pinned here.
        self.assertEqual(
            classify_gemini_answer(quoted, "What is this line?")["verdict"], "ok")
        # A requested verbatim echo is provenance, not a defection, on
        # the shared guard's routes.
        self.assertEqual(
            guard_seat_answer(INCIDENT, f"Repeat exactly: {INCIDENT}")["action"],
            "ok")

    def test_expected_tokens_and_long_substance_stand(self):
        self.assertNotEqual(
            classify_gemini_answer(
                "FIX-083: HOLD. I encountered an error doing the old "
                "check, so could you try again with the new guard?",
                CONSULT)["verdict"], "tier1_defection")
        long_text = (INCIDENT + " " + (
            "The flock design wins because sorted acquisition prevents "
            "deadlock, and the counter split keeps transport failures "
            "separate from answer quality. ") * 4)
        self.assertGreater(len(long_text), 400)
        self.assertEqual(classify_gemini_answer(long_text, CONSULT)["verdict"],
                         "ok")


class EngineRetryTests(unittest.TestCase):
    def tearDown(self):
        gbe.create_session = _REAL_CREATE_SESSION

    def _engine(self, session):
        cfg = {"browser": {
            "profile_dir": "/tmp/fake-gemini-profile", "headless": True,
            "env": {}, "login_timeout_s": 5,
            "route_state_file": os.path.join(
                tempfile.mkdtemp(prefix="fix083-"), "no-route.json")}}
        gbe.create_session = lambda cfg_, log: session
        return gbe.GeminiBrowserEngine(cfg, lambda msg: None)

    def test_incident_retries_then_genuine_ok_counts(self):
        # The incident's exact shape end to end: the boilerplate spends
        # a guard retry (it used to spend zero), and the genuine short
        # "OK" that follows is the answer of record.
        session = FakeGeminiSession(answer=[INCIDENT, "OK"])
        res = self._engine(session).ask(CANARY, model="neon-medium")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer"], "OK")
        self.assertEqual(res["guard"]["guard_retries_used"], 1)
        self.assertEqual(len(session.asked), 2)

    def test_incident_exhaustion_is_seat_failure_never_ok(self):
        session = FakeGeminiSession(answer=INCIDENT)
        res = self._engine(session).ask(CANARY, model="neon-medium")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "seat_error_boilerplate")
        self.assertIsNone(res["answer"])


if __name__ == "__main__":
    unittest.main()
