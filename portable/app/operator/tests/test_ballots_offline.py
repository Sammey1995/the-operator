#!/usr/bin/env python3
"""Offline tests for the FIX-009 confirmation-ballot machinery
(operator/ballots.py, Dec 15, 2026).

The incident being pinned: a seat's round-2 confirmations garbled
and contradicted its round-1 positions, and only a human relay
judge reading carefully kept the consensus honest. The tests pin
the four load-bearing properties:

* the ballot quotes round 1 VERBATIM, and the recorded hash proves
  it after the fact (a tampered or paraphrased quote fails
  verification);
* a verdict change with a qualifying reason (>= 15 words, citing
  something new) is a legitimate delta, not a contradiction;
* a verdict change without one is flagged
  UNEXPLAINED_CONTRADICTION — including the padding attack (long
  reason, no citation) and the shrug attack (short reason);
* adjudication is bounded: one targeted re-ask, then round 1
  stands. And every artifact carries the seat_id — the car panel
  never recorded which seat garbled, and that gap is part of the
  bug.

Run:  python3 operator/tests/test_ballots_offline.py
"""

import os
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
from the_operator import ballots  # noqa: E402

POSITIONS = [
    {"item_id": "CAR-1", "verdict": "BUY",
     "quote": "CAR-1: BUY — the sedan's service history is complete and the price is under the ceiling."},
    {"item_id": "CAR-2", "verdict": "PASS",
     "quote": "CAR-2: PASS — rebuilt title with no pre-repair photos, which the criteria exclude."},
    {"item_id": "CAR-3", "verdict": "HOLD",
     "quote": "CAR-3: HOLD — pending a live re-check of the listing price before any verdict."},
]

GOOD_REASON = (
    "Perplexity's point about the rebuilt-title photo rule is new "
    "evidence I had not weighed in round one of this consult"
)
PADDED_REASON = (
    "I have thought about this more and I feel differently now "
    "and my view has changed quite a lot since before today overall"
)


class BallotBuildTests(unittest.TestCase):
    def test_ballot_quotes_round1_verbatim_and_hash_proves_it(self):
        ballot = ballots.build_ballot("gemini-neon", POSITIONS, question="Which car?")
        for pos in POSITIONS:
            self.assertIn(pos["quote"], ballot["prompt"])
        self.assertEqual(ballot["seat_id"], "gemini-neon")
        self.assertTrue(ballots.verify_ballot_quotes(ballot, POSITIONS))

    def test_tampered_quote_fails_verification(self):
        ballot = ballots.build_ballot("gemini-neon", POSITIONS)
        tampered = [dict(p) for p in POSITIONS]
        tampered[0]["quote"] = "CAR-1: BUY — a paraphrase of the position, not the words."
        self.assertFalse(ballots.verify_ballot_quotes(ballot, tampered))

    def test_ballot_states_the_reason_rules(self):
        # A seat that flips without a qualifying reason has been
        # told in the ballot itself that the flip will not count —
        # the rule is part of the ask, not a surprise at diff time.
        ballot = ballots.build_ballot("gemini-neon", POSITIONS)
        self.assertIn("unexplained contradiction", ballot["prompt"])
        self.assertIn(str(ballots.MIN_REASON_WORDS), ballot["prompt"])


class BallotDiffTests(unittest.TestCase):
    def test_all_hold_is_clean(self):
        answer = "CAR-1 | HOLD\nCAR-2 | HOLD\nCAR-3 | HOLD"
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual(diff["contradictions"], [])
        self.assertEqual(ballots.adjudicate(diff)["action"], "accept")

    def test_change_with_qualifying_reason_is_a_legitimate_delta(self):
        answer = (
            "CAR-1 | HOLD\n"
            f"CAR-2 | NEW: BUY | REASON: {GOOD_REASON}\n"
            "CAR-3 | HOLD"
        )
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual(diff["contradictions"], [])
        row = [r for r in diff["rows"] if r["item_id"] == "CAR-2"][0]
        self.assertEqual(row["r1"], "PASS")
        self.assertEqual(row["r2"], "BUY")
        self.assertEqual(row["flags"], [])

    def test_change_with_short_reason_is_unexplained_contradiction(self):
        answer = (
            "CAR-1 | NEW: PASS | REASON: changed my mind\n"
            "CAR-2 | HOLD\nCAR-3 | HOLD"
        )
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual([r["item_id"] for r in diff["contradictions"]], ["CAR-1"])
        row = diff["contradictions"][0]
        self.assertIn("UNEXPLAINED_CONTRADICTION", row["flags"])
        self.assertIn("REASON_TOO_SHORT", row["flags"])

    def test_padded_reason_without_citation_is_still_unexplained(self):
        # The padding attack Perplexity named: word count alone is
        # gameable, so a long reason citing nothing new still flags.
        answer = (
            f"CAR-1 | NEW: PASS | REASON: {PADDED_REASON}\n"
            "CAR-2 | HOLD\nCAR-3 | HOLD"
        )
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual([r["item_id"] for r in diff["contradictions"]], ["CAR-1"])
        self.assertIn("REASON_CITES_NOTHING_NEW", diff["contradictions"][0]["flags"])

    def test_missing_item_is_flagged_never_assumed_hold(self):
        # Silence is data, never agreement: an item the reply never
        # addresses is a flagged gap, not an implicit HOLD.
        answer = "CAR-1 | HOLD\nCAR-2 | HOLD"
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual([r["item_id"] for r in diff["contradictions"]], ["CAR-3"])
        self.assertIn("MISSING_FROM_BALLOT_REPLY", diff["contradictions"][0]["flags"])

    def test_prose_reply_counts_as_all_missing(self):
        # The garbled-confirmation shape itself: fluent prose that
        # addresses nothing in the ballot format diffs to all-missing.
        answer = "Yes, I confirm everything I said before, it all still stands."
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual(len(diff["contradictions"]), 3)

    def test_same_verdict_new_is_not_a_contradiction(self):
        # Re-stating the same verdict as NEW (a seat re-deriving its
        # own position) changes nothing; with a short reason it is
        # still not a contradiction — nothing was contradicted.
        answer = (
            "CAR-1 | NEW: BUY | REASON: same view\n"
            "CAR-2 | HOLD\nCAR-3 | HOLD"
        )
        diff = ballots.diff_ballot("gemini-neon", POSITIONS, answer)
        self.assertEqual(diff["contradictions"], [])


class AdjudicationTests(unittest.TestCase):
    def _contradictory_diff(self):
        answer = "CAR-1 | NEW: PASS | REASON: changed my mind\nCAR-2 | HOLD\nCAR-3 | HOLD"
        return ballots.diff_ballot("gemini-neon", POSITIONS, answer)

    def test_first_contradiction_gets_one_targeted_reask(self):
        adj = ballots.adjudicate(self._contradictory_diff(), reask_used=False)
        self.assertEqual(adj["action"], "reask_once")
        self.assertEqual(adj["flagged_items"], ["CAR-1"])
        self.assertEqual(adj["seat_id"], "gemini-neon")

    def test_after_reask_round1_stands(self):
        adj = ballots.adjudicate(self._contradictory_diff(), reask_used=True)
        self.assertEqual(adj["action"], "fallback_round1")
        self.assertEqual(adj["flagged_items"], ["CAR-1"])


class PanelWrapperTests(unittest.TestCase):
    def test_panel_wrappers_round_trip(self):
        import the_operator.panel as panel_mod
        panel = panel_mod.Panel(config={})
        ballot = panel.build_confirmation_ballot("chatgpt", POSITIONS, question="Which car?")
        self.assertTrue(ballots.verify_ballot_quotes(ballot, POSITIONS))
        out = panel.check_confirmation_ballot(
            "chatgpt", POSITIONS, "CAR-1 | HOLD\nCAR-2 | HOLD\nCAR-3 | HOLD")
        self.assertEqual(out["adjudication"]["action"], "accept")
        self.assertEqual(out["diff"]["seat_id"], "chatgpt")


if __name__ == "__main__":
    unittest.main(verbosity=2)
