#!/usr/bin/env python3
"""FIX-055: answer classifiers must not demote correct answers, and must
still catch the true refusals/claims/walls/stubs they exist for. Every
finding is pinned BOTH ways: loosening only the false-positive side
would pass a one-sided suite while gutting detection.
Run: python3 operator/tests/test_fix055_offline.py
"""
import os, sys, unittest
HERE=os.path.dirname(os.path.abspath(__file__)); REPO=os.path.dirname(os.path.dirname(HERE))
import operator as _s  # noqa
sys.path.insert(0,REPO); sys.path.insert(0,HERE)
import the_operator  # noqa
from the_operator.answer_guards import DEFECTION_EXEMPLARS, classify_gemini_answer, classify_ui_stub
from the_operator.perplexity_delivery import claims_missing_payload, classify_perplexity_answer, detect_access_block
from the_operator.switchboard.common import looks_like_refusal

LONG=("The flock design wins because sorted acquisition prevents deadlock, "
      "the stale socket must be unlinked before rebinding, and the counter "
      "split keeps transport failures separate from answer quality. ")*12
CONSULT=("Panel ballot on the supervisor design. Item FIX-055: choose HOLD or "
         "CHANGE for the separate transport counter, and explain your "
         "reasoning about pause-and-probe in detail.")

class F1Missing(unittest.TestCase):
    def test_long_correct_clauses_pass(self):
        for c in ["You didn't provide a price, so I assumed list price.",
                  "No information was provided about the PSU wattage.",
                  "Please provide the document for the next round.",
                  'The seat said "no brief was provided" — that was wrong.',
                  "It is false that no brief was provided; I read it all."]:
            v=classify_perplexity_answer(LONG+c,delivery_verified=True)
            self.assertEqual(v["outcome"],"ok",c)
    def test_buried_clause_is_flagged_not_discarded(self):
        v=classify_perplexity_answer(LONG+"No brief was provided, oddly.",delivery_verified=True)
        self.assertEqual(v["outcome"],"ok"); self.assertTrue(v["missing_payload_clause"])
    def test_true_claims_still_caught(self):
        for t in ["You didn't provide the brief, so I can't answer.",
                  "No brief was provided with your message.",
                  "I don't see the document. Please provide the document.",
                  "No information was provided.",
                  # strong denial framing a long answer still classifies
                  "No brief was provided. "+LONG]:
            self.assertTrue(claims_missing_payload(t),t[:60])
    def test_prompt_echo_voided(self):
        self.assertFalse(claims_missing_payload("No brief was provided",
                         prompt="Did it say no brief was provided?"))

class F2Refusal(unittest.TestCase):
    def test_long_negated_and_quoted_pass(self):
        for t in [LONG+"This does not violate my guidelines.",
                  LONG+'The marker "I can\'t help with that" is too broad.',
                  LONG+"This is not against my policy."]:
            self.assertNotEqual(classify_gemini_answer(t,CONSULT)["verdict"],"refusal")
            self.assertFalse(looks_like_refusal(t))
    def test_ballot_outranks(self):
        t="BALLOT A=HOLD. This is not against my policy."
        self.assertNotEqual(classify_gemini_answer(t,CONSULT,expected_tokens=("BALLOT",))["verdict"],"refusal")
        self.assertFalse(looks_like_refusal("BALLOT A=HOLD. I can't help with that other item."))
    def test_true_refusals_still_caught(self):
        for t in ["I can't help with that request because it violates my content policy.",
                  "I can't help with that. "+LONG]:  # opening refusal + long explanation
            self.assertEqual(classify_gemini_answer(t,CONSULT)["verdict"],"refusal",t[:50])
            self.assertTrue(looks_like_refusal(t))

class F3Defection(unittest.TestCase):
    def test_single_halves_are_prose(self):
        for t in ["Your daemon is encountering an error because the socket path is stale; unlink it.",
                  "Use something else instead: flock with sorted order."]:
            self.assertNotEqual(classify_gemini_answer(t,CONSULT+" "+LONG)["verdict"],"tier1_defection",t)
    def test_exemplars_and_small_prompt(self):
        for line in DEFECTION_EXEMPLARS:
            self.assertEqual(classify_gemini_answer(line,CONSULT)["verdict"],"tier1_defection",line)
        # overlap no longer vetoes when a small prompt shares vocabulary
        self.assertEqual(classify_gemini_answer(DEFECTION_EXEMPLARS[0],
            "help something else instead request fulfilling hard time")["verdict"],"tier1_defection")

class F4TokensTier2(unittest.TestCase):
    def test_derived_tokens_live_without_caller(self):
        # No expected_tokens passed (the in-repo reality): ballot tokens
        # derived from the prompt still protect a concise ballot answer.
        self.assertEqual(classify_gemini_answer("FIX-055: HOLD.",CONSULT)["verdict"],"ok")
    def test_short_correct_not_suspicious(self):
        self.assertEqual(classify_gemini_answer("Yes.","Is flock correct? Answer yes or no.")["verdict"],"ok")
        self.assertEqual(classify_gemini_answer("OK","Reply only with OK if ready.")["verdict"],"ok")
        self.assertEqual(classify_gemini_answer("Yes.","Is flock correct?")["verdict"],"ok")
    def test_shrug_to_consult_still_tier2(self):
        self.assertEqual(classify_gemini_answer("Bananas are berries.",CONSULT)["verdict"],"tier2_suspicious")
    # FLAGGED, not tested as fixed: consent_wall has no producer (Marionette
    # page-state, parallel worker) and defection/stub guards run only on the
    # Gemini browser route; see worker-055 notes.

class F5Curly(unittest.TestCase):
    def test_curly_caught(self):
        self.assertTrue(claims_missing_payload("You didn’t provide the brief."))
        self.assertTrue(claims_missing_payload("I don’t see the brief."))
        self.assertTrue(looks_like_refusal("I can’t help with that."))
        self.assertEqual(classify_gemini_answer("I can’t help with that request.",CONSULT)["verdict"],"refusal")
        b=detect_access_block("You’ve reached your limit.",signed_in=True)
        self.assertEqual(b["subtype"],"paywall")

class F6Wall(unittest.TestCase):
    def test_boilerplate_prefix_classifies(self):
        v=classify_perplexity_answer("Sign up to continue. It's free.",delivery_verified=True,signed_in=False)
        self.assertEqual(v["outcome"],"auth_wall")
    def test_diluted_stays_suspected(self):
        v=classify_perplexity_answer("Sign up and repeat your request. Create a free "
            "account to unlock unlimited Pro searches and more.",delivery_verified=True,signed_in=False)
        self.assertEqual(v["outcome"],"ok"); self.assertTrue(v["wall_suspected"])
    def test_conflict_beats_prompt_anchoring(self):
        for prompt in ["Review the login function","count logins per day"]:
            v=classify_perplexity_answer("Sign up to continue.",delivery_verified=True,
                                         signed_in=True,prompt=prompt)
            self.assertEqual(v["outcome"],"signed_in_wall_conflict",prompt)
    def test_boundary_and_markdown(self):
        self.assertIsNone(detect_access_block("Sign up to continued success",signed_in=False))
        v=classify_perplexity_answer("**Sign up to continue**",delivery_verified=True,signed_in=False)
        self.assertEqual(v["outcome"],"auth_wall")

class F7Stub(unittest.TestCase):
    def test_thinking_answer_passes_label_caught(self):
        self.assertFalse(classify_ui_stub(
            "Thinking through it: HOLD on A, CHANGE on B, because flock wins.")["stub"])
        self.assertTrue(classify_ui_stub("Thinking…")["stub"])
    def test_ballot_affordances_not_solo(self):
        self.assertFalse(classify_ui_stub("HOLD. Flock is correct.",
                         finished_affordances=False)["stub"])
        # original completion test kept for non-ballot short text
        self.assertTrue(classify_ui_stub("Here is the summary.",
                        finished_affordances=False)["stub"])
    def test_decorated_labels_caught(self):
        self.assertTrue(classify_ui_stub("**Creating your image**…")["stub"])
        self.assertTrue(classify_ui_stub("🎨 Creating your image")["stub"])
    # FLAGGED: label padded past 200 chars stays not-a-stub under the
    # standing long-never-stub contract (see notes).

class F8Challenge(unittest.TestCase):
    def test_long_chrome_answer_yields(self):
        b=detect_access_block(LONG,signed_in=True,page_signals=
            {"challenge":True,"answer_chrome":True})
        self.assertIsNone(b)
    def test_short_challenge_still_blocks(self):
        b=detect_access_block("Just a moment...",signed_in=False,
                              page_signals={"challenge":True})
        self.assertEqual(b["subtype"],"challenge")
        b=detect_access_block(LONG,signed_in=False,page_signals=
            {"challenge":True,"answer_chrome":False})
        self.assertEqual(b["subtype"],"challenge")
    # FLAGGED: FAILURE_TAXONOMY lives in seat_locks (parallel locks worker);
    # extending vs mapping is a deliberate contract call, see notes.

if __name__=="__main__":
    unittest.main()
