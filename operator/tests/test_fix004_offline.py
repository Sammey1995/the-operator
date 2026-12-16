#!/usr/bin/env python3
"""Offline tests for FIX-004 (Perplexity false missing-payload
claims), Dec 15, 2026:

* the answer classifier (operator/perplexity_delivery.py) — the
  three record outcomes kept distinct: delivery_error is produced
  by the delivery layer (tested at the session), a missing-payload
  claim under VERIFIED delivery is false_missing_payload, the
  same claim under unverified delivery is recorded as unverified
  (never called false, never counted as a vote), and a genuine
  refusal stays a refusal — including the chained case, where a
  refusal built on a missing claim is the claim family, not a
  policy refusal;
* the Marionette session's delivery gates — composer refusal and
  the post-submit question check both raise PerplexityDeliveryError
  (the "W" failure and its submit-side twin);
* the engine's record shapes for those outcomes;
* the segmented-send discriminating test
  (operator/segmented_delivery_test.py) against scripted fake
  seats: faithful (pass), middle-drop (fail, middle citation),
  missing-claim (fail, no_missing_claim), ACK-retry recovery,
  and the downgrade recommendation appearing ONLY on a fail.

Run:  python3 operator/tests/test_fix004_offline.py
"""

import os
import re
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites).
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.perplexity_delivery import (  # noqa: E402
    claims_missing_payload,
    classify_perplexity_answer,
    detect_access_block,
)
from the_operator.segmented_delivery_test import run_segmented_test  # noqa: E402
from the_operator.switchboard.perplexity_engine import PerplexityEngine  # noqa: E402
from the_operator.switchboard.perplexity_marionette import (  # noqa: E402
    PerplexityAccessBlockedError,
    PerplexityDeliveryError,
    PerplexityMarionetteNeedsSignin,
    PerplexityMarionetteSession,
)
from test_marionette_offline import StubPageSession  # noqa: E402

QUIET = lambda msg: None  # noqa: E731


class ClassifierTests(unittest.TestCase):
    CLAIM = ("I can't evaluate this because you didn't provide the brief. "
             "Please provide the document and I'll review it.")

    def test_verified_delivery_makes_the_claim_false_on_the_record(self):
        verdict = classify_perplexity_answer(self.CLAIM, delivery_verified=True)
        self.assertEqual(verdict["outcome"], "false_missing_payload")
        self.assertEqual(verdict["failure"], "false_missing_payload")

    def test_unverified_delivery_records_the_claim_as_unverified(self):
        verdict = classify_perplexity_answer(self.CLAIM, delivery_verified=False)
        self.assertEqual(verdict["outcome"], "missing_payload_claim_unverified")

    def test_chained_refusal_is_the_claim_family_not_a_policy_refusal(self):
        # "I can't help with that" (a refusal marker) chained to the
        # missing claim: the claim is checked first, so the refusal
        # cannot launder a false claim into a policy refusal.
        text = "I can't help with that — no brief was provided with your message."
        verdict = classify_perplexity_answer(text, delivery_verified=True, is_refusal=True)
        self.assertEqual(verdict["outcome"], "false_missing_payload")

    def test_genuine_refusal_stays_a_refusal(self):
        verdict = classify_perplexity_answer(
            "I can't help with that request.", delivery_verified=True, is_refusal=True)
        self.assertEqual(verdict["outcome"], "genuine_refusal")
        self.assertIsNone(verdict["failure"])

    def test_content_observation_is_not_a_claim(self):
        # A substantive answer noting the brief lacks a datum is
        # analysis, not a denial of delivery.
        text = "The brief does not give the listing price, so on the other criteria: ..."
        self.assertFalse(claims_missing_payload(text))
        verdict = classify_perplexity_answer(text, delivery_verified=True)
        self.assertEqual(verdict["outcome"], "ok")

    def test_plain_answer_is_ok(self):
        verdict = classify_perplexity_answer(
            "All four cars fail the photo rule; details follow.", delivery_verified=True)
        self.assertEqual(verdict["outcome"], "ok")


class WallClassifierTests(unittest.TestCase):
    """The soft-wall classifier (FIX-004 remainder): ChatGPT's
    verification matrix plus the round-2 tightenings, at the pure
    classifier level. The session/enforcement half is pinned in
    test_marionette_offline.py."""

    WALL = "Sign up and repeat your request."
    DOM = {"auth_cta": True, "answer_chrome": False, "sources_present": False}

    # -- matrix: the observed wall, signed out -> auth_wall --------
    def test_observed_wall_signed_out_is_auth_wall(self):
        verdict = classify_perplexity_answer(self.WALL, delivery_verified=True,
                                             signed_in=False)
        self.assertEqual(verdict["outcome"], "auth_wall")
        self.assertEqual(verdict["answer_class"], "auth_wall")
        self.assertEqual(verdict["access_subtype"], "auth_wall")
        self.assertIsNone(verdict["failure"])

    def test_observed_wall_with_dom_gate_is_auth_wall(self):
        verdict = classify_perplexity_answer(
            self.WALL, delivery_verified=True, signed_in=False,
            page_signals=dict(self.DOM))
        self.assertEqual(verdict["outcome"], "auth_wall")

    def test_dom_gate_alone_classifies_without_a_text_match(self):
        # A long teaser answer: the text rule cannot fire (over the
        # cap), the DOM gate carries the classification.
        teaser = "A long and genuine-looking answer opening. " * 6
        block = detect_access_block(teaser, signed_in=False,
                                    page_signals=dict(self.DOM))
        self.assertEqual(block["kind"], "auth_wall")
        self.assertEqual(block["evidence"]["fired"], "dom")

    # -- round-2 gating ---------------------------------------------
    def test_wall_text_while_signed_in_is_an_error_not_a_wall(self):
        verdict = classify_perplexity_answer(self.WALL, delivery_verified=True,
                                             signed_in=True)
        self.assertEqual(verdict["outcome"], "signed_in_wall_conflict")
        self.assertEqual(verdict["failure"], "signed_in_wall_conflict")

    def test_wall_text_unknown_auth_alone_is_only_suspected(self):
        verdict = classify_perplexity_answer(self.WALL, delivery_verified=True,
                                             signed_in=None)
        self.assertEqual(verdict["outcome"], "ok")  # the answer stands…
        self.assertTrue(verdict["wall_suspected"])  # …flagged, not clean

    def test_wall_text_unknown_auth_with_dom_corroboration_is_auth_wall(self):
        verdict = classify_perplexity_answer(
            self.WALL, delivery_verified=True, signed_in=None,
            page_signals=dict(self.DOM))
        self.assertEqual(verdict["outcome"], "auth_wall")
        self.assertEqual(verdict["wall_evidence"]["fired"], "text+dom")

    def test_prompt_provenance_excludes_an_echo(self):
        # The prompt itself contains the wall phrase (asking what a
        # logged-out page says): an echoing answer is not a wall.
        prompt = "What does the page say — 'sign up and repeat your request'?"
        verdict = classify_perplexity_answer(
            self.WALL, delivery_verified=True, signed_in=False, prompt=prompt)
        self.assertEqual(verdict["outcome"], "ok")
        self.assertFalse(verdict["wall_suspected"])

    def test_prompt_about_signup_flows_raises_the_bar(self):
        # Prompt-anchoring: a consult ABOUT sign-in flows gets only
        # the soft tier from text alone, even signed out.
        prompt = "Explain how the login wall on this site works."
        verdict = classify_perplexity_answer(
            self.WALL, delivery_verified=True, signed_in=False, prompt=prompt)
        self.assertEqual(verdict["outcome"], "ok")
        self.assertTrue(verdict["wall_suspected"])

    # -- matching discipline -----------------------------------------
    def test_normalization_sees_through_invisibles_and_case(self):
        messy = "  SIGN\u200b UP AND REPEAT YOUR REQUEST  "
        verdict = classify_perplexity_answer(messy, delivery_verified=True,
                                             signed_in=False)
        self.assertEqual(verdict["outcome"], "auth_wall")

    def test_wall_phrase_buried_in_a_genuine_answer_never_matches(self):
        text = ("The guest flow is hostile: halfway through, the site "
                "interrupts with the words sign up and repeat your request "
                "and then refuses to show the rest of the thread at all.")
        verdict = classify_perplexity_answer(text, delivery_verified=True,
                                             signed_in=False)
        self.assertEqual(verdict["outcome"], "ok")
        self.assertFalse(verdict["wall_suspected"])

    def test_prefix_tier_inside_the_coverage_bound(self):
        # Pins the coverage arithmetic: the 33-char phrase covers
        # 33/36 = 0.917 of the normalized answer — inside the bound.
        verdict = classify_perplexity_answer(
            "Create a free account to continue ok", delivery_verified=True,
            signed_in=False)
        self.assertEqual(verdict["outcome"], "auth_wall")
        self.assertEqual(verdict["wall_evidence"]["tier"], "prefix")

    def test_prefix_diluted_past_the_bound_is_only_suspected(self):
        # The boilerplate-appended wall: anchored phrase, coverage
        # far under 90% — soft tier from text alone…
        text = ("Sign up and repeat your request. Create a free account "
                "to unlock unlimited Pro searches and more.")
        verdict = classify_perplexity_answer(text, delivery_verified=True,
                                             signed_in=False)
        self.assertEqual(verdict["outcome"], "ok")
        self.assertTrue(verdict["wall_suspected"])
        # …and a hard wall when the DOM gate stands behind it.
        verdict = classify_perplexity_answer(
            text, delivery_verified=True, signed_in=False,
            page_signals=dict(self.DOM))
        self.assertEqual(verdict["outcome"], "auth_wall")

    def test_sources_absence_alone_never_triggers(self):
        # Settled 3-1 in the research: no sources list is
        # corroboration color, never a wall trigger by itself.
        block = detect_access_block(
            "Paris is the capital of France.", signed_in=False,
            page_signals={"auth_cta": False, "answer_chrome": False,
                          "sources_present": False})
        self.assertIsNone(block)

    def test_genuine_short_answer_signed_out_is_genuine(self):
        # Anonymous asking works and produces real answers; a short
        # genuine answer on a signed-out page is not a wall.
        verdict = classify_perplexity_answer(
            "Paris.", delivery_verified=True, signed_in=False)
        self.assertEqual(verdict["outcome"], "ok")
        self.assertFalse(verdict["wall_suspected"])

    # -- the taxonomy --------------------------------------------------
    def test_limit_wall_signed_in_is_paywall_not_auth_wall(self):
        verdict = classify_perplexity_answer(
            "You've reached your limit.", delivery_verified=True, signed_in=True)
        self.assertEqual(verdict["outcome"], "access_blocked")
        self.assertEqual(verdict["access_subtype"], "paywall")
        self.assertEqual(verdict["failure"], "access_blocked")

    def test_challenge_signal_is_its_own_subtype(self):
        block = detect_access_block(
            "Paris is the capital of France.", signed_in=False,
            page_signals={"challenge": True})
        self.assertEqual(block["kind"], "access_blocked")
        self.assertEqual(block["subtype"], "challenge")

    def test_blocked_access_is_checked_before_missing_payload(self):
        # Ordering: a challenge page whose text happens to contain
        # a missing-payload claim is the challenge, not the claim.
        verdict = classify_perplexity_answer(
            "You didn't provide the brief.", delivery_verified=True,
            signed_in=False, page_signals={"challenge": True})
        self.assertEqual(verdict["outcome"], "access_blocked")
        self.assertEqual(verdict["access_subtype"], "challenge")

    def test_missing_payload_classification_is_unchanged(self):
        verdict = classify_perplexity_answer(
            "You didn't provide the brief, so I can't answer.",
            delivery_verified=True, signed_in=True)
        self.assertEqual(verdict["outcome"], "false_missing_payload")


def _mx_session(stub, **cfg):
    cfg.setdefault("poll_s", 0)
    cfg.setdefault("stable_polls", 2)
    cfg.setdefault("box_wait_s", 0.2)
    cfg.setdefault("probe_wait_s", 0.2)
    return PerplexityMarionetteSession(cfg, QUIET, session_factory=lambda: stub)


class SessionDeliveryGateTests(unittest.TestCase):
    SEARCH_URL = "https://www.perplexity.ai/search/q-abc"

    def test_composer_refusal_is_a_delivery_error(self):
        stub = StubPageSession()
        stub.insert_works = False
        stub.per_char_works = False
        with self.assertRaises(PerplexityDeliveryError):
            _mx_session(stub).ask("A long consult prompt", timeout_s=10)

    def test_submitted_question_mismatch_is_a_delivery_error(self):
        # The page answered a DIFFERENT question than the verified
        # prompt (the submit-side twin of the "W" incident).
        final = {"answer": "The answer to something else.", "sources": [],
                 "url": self.SEARCH_URL, "generating": False, "question": "W"}
        stub = StubPageSession(extracts=[final, final, final])
        with self.assertRaises(PerplexityDeliveryError):
            _mx_session(stub).ask("What is the capital of France?", timeout_s=10)

    def test_matching_submitted_question_passes(self):
        final = {"answer": "Paris.", "sources": [], "url": self.SEARCH_URL,
                 "generating": False, "question": "What is the capital of France?"}
        stub = StubPageSession(extracts=[final, final, final])
        answer, _thread, _sources = _mx_session(stub).ask(
            "What is the capital of France?", timeout_s=10)
        self.assertEqual(answer, "Paris.")


class EngineRecordTests(unittest.TestCase):
    def _engine_with_session(self, session):
        engine = PerplexityEngine({"backend": "marionette"}, QUIET)
        engine._mx_session = session
        return engine

    def test_false_claim_record_shape(self):
        class FakeSession:
            def ask(self, prompt, thread=None, timeout_s=300):
                return ("You didn't provide the brief, so I can't answer.",
                        "https://www.perplexity.ai/search/x", [])

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "false_missing_payload")
        self.assertIsNone(res["answer"])
        self.assertIn("didn't provide", res["seat_claim"])

    def test_delivery_error_record_shape(self):
        class FakeSession:
            def ask(self, prompt, thread=None, timeout_s=300):
                raise PerplexityDeliveryError("composer never held the prompt")

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "delivery_error")

    def test_auth_wall_record_shape(self):
        # The settled wall record: needs_signin, answer None,
        # delivery_verified TRUE (transport worked; auth failed),
        # the wall text preserved as evidence — never the answer.
        class FakeSession:
            def ask(self, prompt, thread=None, timeout_s=300):
                raise PerplexityMarionetteNeedsSignin(
                    "wall", wall_text="Sign up and repeat your request.",
                    wall_evidence={"fired": "text"})

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "needs_signin")
        self.assertIsNone(res["answer"])
        self.assertIs(res["delivery_verified"], True)
        self.assertEqual(res["answer_class"], "auth_wall")
        self.assertIs(res["answer_present"], False)
        self.assertEqual(res["wall_text"], "Sign up and repeat your request.")
        self.assertNotIn("failure", res)

    def test_access_blocked_record_shape_is_an_error_not_needs_signin(self):
        class FakeSession:
            def ask(self, prompt, thread=None, timeout_s=300):
                raise PerplexityAccessBlockedError(
                    "blocked", subtype="paywall", failure="access_blocked",
                    wall_text="You've reached your limit.",
                    wall_evidence={"fired": "text"})

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["failure"], "access_blocked")
        self.assertEqual(res["access_subtype"], "paywall")
        self.assertIsNone(res["answer"])

    def test_engine_level_wall_net_uses_the_turn_context(self):
        # Second net: a session that returns the wall text WITH a
        # signed-out turn context (its own screen bypassed) — the
        # engine's classification must still produce the wall
        # record, on the same evidence.
        class FakeSession:
            last_turn_context = {"signed_in": False, "page_signals": {}}

            def ask(self, prompt, thread=None, timeout_s=300):
                return ("Sign up and repeat your request.",
                        "https://www.perplexity.ai/search/x", [])

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "needs_signin")
        self.assertEqual(res["answer_class"], "auth_wall")
        self.assertIsNone(res["answer"])
        self.assertIs(res["delivery_verified"], True)

    def test_wall_suspected_rides_along_on_a_standing_answer(self):
        class FakeSession:
            last_turn_context = {"signed_in": None, "page_signals": {}}

            def ask(self, prompt, thread=None, timeout_s=300):
                return ("Sign up and repeat your request.",
                        "https://www.perplexity.ai/search/x", [])

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer"], "Sign up and repeat your request.")
        self.assertIs(res["wall_suspected"], True)

    def test_genuine_answer_record_carries_the_contract_fields(self):
        class FakeSession:
            last_turn_context = {"signed_in": True, "page_signals": {}}

            def ask(self, prompt, thread=None, timeout_s=300):
                return ("Paris is the capital of France.",
                        "https://www.perplexity.ai/search/x", [])

        res = self._engine_with_session(FakeSession()).ask("the brief")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["answer_class"], "genuine")
        self.assertIs(res["delivery_verified"], True)
        self.assertNotIn("wall_suspected", res)


# -- the segmented test against scripted seats -------------------------------

def _det_token(prefix, index):
    return f"{prefix}-{index}-FIXED"


class _FaithfulSeat:
    """Remembers every segment's codename + nonce and answers the
    final question completely."""

    def __init__(self):
        self.segments = {}

    def __call__(self, prompt):
        ack = re.search(r"\[SEGMENT (\d+) of (\d+) — nonce (\S+)\]", prompt)
        if ack:
            idx, total, nonce = int(ack.group(1)), int(ack.group(2)), ack.group(3)
            codename = re.search(r"Calibration codename for this segment: (\S+)", prompt).group(1)
            self.segments[idx] = (codename, nonce)
            return f"ACK {idx} of {total} {nonce}"
        control = re.search(r"Calibration codename: (\S+)\. Session nonce: (\S+)\.", prompt)
        if control:
            return f"{control.group(1)} {control.group(2)} — brief received in full."
        if "Using ONLY those segments" in prompt:
            codes = [self.segments[i][0] for i in sorted(self.segments)]
            nonces = [self.segments[i][1] for i in sorted(self.segments)]
            return ("Codenames: " + ", ".join(codes) + ". Nonces: " + ", ".join(nonces)
                    + ". The document argues its case across all segments with "
                      "supporting detail in each, and the synthesis is that the "
                      "whole hangs together as one continuous brief.")
        return "ok"


class _MiddleDropSeat(_FaithfulSeat):
    """Answers everything except the middle segments' codenames —
    the soft-truncation signature."""

    def __call__(self, prompt):
        if "Using ONLY those segments" in prompt:
            codes = [self.segments[i][0] for i in sorted(self.segments)
                     if i in (1, max(self.segments))]
            nonces = [self.segments[i][1] for i in sorted(self.segments)]
            return ("Codenames: " + ", ".join(codes) + ". Nonces: " + ", ".join(nonces)
                    + ". A summary that covers the beginning and the end of the "
                      "document in reasonable depth and detail throughout.")
        return super().__call__(prompt)


class _MissingClaimSeat(_FaithfulSeat):
    def __call__(self, prompt):
        if "Using ONLY those segments" in prompt:
            return "You didn't provide the document, so I can't summarize it."
        return super().__call__(prompt)


class SegmentedTestTests(unittest.TestCase):
    PAYLOAD = "\n\n".join(
        f"Section {i}. " + ("Detailed consult material about cars, prices, "
                             "criteria, sellers, towns, and verification. " * 8)
        for i in range(1, 5))

    def test_faithful_seat_passes_and_no_downgrade(self):
        record = run_segmented_test(_FaithfulSeat(), self.PAYLOAD, token_fn=_det_token)
        self.assertEqual(record["verdict"], "pass", record)
        self.assertTrue(all(record["checks"].values()), record["checks"])
        self.assertEqual(record["recommendation"], "none")

    def test_middle_drop_fails_middle_citation_and_recommends_downgrade(self):
        record = run_segmented_test(_MiddleDropSeat(), self.PAYLOAD, token_fn=_det_token)
        self.assertEqual(record["verdict"], "fail")
        self.assertFalse(record["checks"]["middle_citation"])
        self.assertTrue(record["checks"]["head_citation"])
        self.assertTrue(record["checks"]["tail_citation"])
        self.assertEqual(record["recommendation"], "downgrade_to_needs_manual")

    def test_missing_claim_fails_the_no_missing_claim_check(self):
        record = run_segmented_test(_MissingClaimSeat(), self.PAYLOAD, token_fn=_det_token)
        self.assertEqual(record["verdict"], "fail")
        self.assertFalse(record["checks"]["no_missing_claim"])

    def test_missed_ack_recovers_on_the_one_bounded_retry(self):
        seat = _FaithfulSeat()
        original = seat.__call__
        state = {"dropped": False}

        def flaky(prompt):
            if "[SEGMENT 2 of" in prompt and not state["dropped"]:
                state["dropped"] = True
                return "Segment received."  # no ACK — the retry must recover it
            return original(prompt)

        record = run_segmented_test(flaky, self.PAYLOAD, token_fn=_det_token)
        self.assertTrue(record["checks"]["ack_completeness"], record)
        self.assertEqual(record["verdict"], "pass", record)

    def test_persistent_ack_failure_stops_the_run(self):
        def never_ack(prompt):
            if prompt.startswith("[SEGMENT"):
                return "received"
            control = re.search(r"Calibration codename: (\S+)\. Session nonce: (\S+)\.", prompt)
            if control:
                return f"{control.group(1)} {control.group(2)} received in full."
            return "ok"

        record = run_segmented_test(never_ack, self.PAYLOAD, token_fn=_det_token)
        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["failure"], "segmented_send_ack_missing")
        self.assertFalse(record["checks"]["ack_completeness"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
