#!/usr/bin/env python3
"""FIX-055 padded label (Samuel's call, Dec 17, 2026, recommendation (b)).

A status label padded past the 200-char stub cap is flagged suspicious
for the driver/judge, but the answer is kept whole and the seat is
never rejected on this alone. Length alone flags nothing: a genuine
long answer opening with label words, and a long answer with no label
at all, must both stay clean. Fakes only, no network.
"""
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator import judge as judge_mod  # noqa: E402
from the_operator.answer_guards import classify_ui_stub, guard_seat_answer  # noqa: E402
from the_operator.switchboard.chatgpt_engine import ChatGPTEngine  # noqa: E402
from the_operator.switchboard.gemini_engine import GeminiEngine  # noqa: E402

VENDORED = os.path.join(REPO, "switchboard", "gemini", "gemini.py")
CONSULT = ("Panel consult: explain in detail whether the sorted flock "
           "acquisition design is correct, with reasoning about deadlock.")
PADDED = ("Creating your image with Nano Banana 3. Please wait while we "
          "bring your idea to life. This may take a few moments. Hang "
          "tight, your artwork is on its way and will be ready shortly. "
          "Thanks for your patience while we finish the final details "
          "for you.")
GENUINE_LABEL_OPENING = (
    "Creating your image is not the task here, so I will answer the "
    "locking question directly. The daemon should hold an advisory "
    "flock for the whole read-modify-write cycle, fsync the temporary "
    "file before rename, and treat a stale sidecar as unverifiable "
    "rather than free. That prevents two drivers from interleaving "
    "updates, preserves the previous record after a crash, and makes "
    "contention visible in the log instead of silently losing a round.")
GENUINE_LONG = (
    "Sorted acquisition is correct because every driver requests the "
    "same locks in the same total order, so no wait cycle can form. "
    "The remaining risks are a holder dying mid-write, which the "
    "temporary-file rename covers, and an unverifiable sidecar, which "
    "must fail closed rather than read as free. Log contention with "
    "the consult id so a slow round is diagnosable afterwards.")


class ClassifierTests(unittest.TestCase):
    def test_padded_boilerplate_flagged_not_stub(self):
        self.assertGreater(len(PADDED), 200)
        verdict = classify_ui_stub(PADDED)
        self.assertFalse(verdict["stub"])  # long is never a stub
        self.assertTrue(verdict["suspicious_padded_label"])
        self.assertIn("status_phrase_family", verdict["suspicious_basis"])

    def test_repetition_and_filler_padding_flagged(self):
        # The old long-never-stub exemplar is literally repetition:
        # still not a stub, now visibly suspicious.
        repeated = classify_ui_stub(
            "Creating your image " + "with analysis. " * 40,
            generation_active=True, finished_affordances=False)
        self.assertFalse(repeated["stub"])
        self.assertTrue(repeated["suspicious_padded_label"])
        self.assertIn("repetitive_padding", repeated["suspicious_basis"])
        dots = classify_ui_stub("Creating your image with Nano Banana 3" + " ." * 120)
        self.assertTrue(dots["suspicious_padded_label"])

    def test_structural_signal_flags_label_but_keeps_it(self):
        # Mid-generation / chrome provenance: suspicion is honest even
        # when the text reads substantive, and keeping it is the point.
        for kwargs in ({"generation_active": True},
                       {"provenance": "aria-live"}):
            verdict = classify_ui_stub(GENUINE_LABEL_OPENING, **kwargs)
            self.assertFalse(verdict["stub"], kwargs)
            self.assertTrue(verdict["suspicious_padded_label"], kwargs)
        # Missing affordances alone are a DOM guess and flag nothing.
        self.assertFalse(classify_ui_stub(
            GENUINE_LABEL_OPENING,
            finished_affordances=False)["suspicious_padded_label"])

    def test_genuine_long_answers_clean(self):
        # Length alone, and label words alone, flag nothing.
        for text in (GENUINE_LABEL_OPENING, GENUINE_LONG,
                     GENUINE_LONG * 4):
            verdict = classify_ui_stub(text)
            self.assertFalse(verdict["stub"])
            self.assertFalse(verdict["suspicious_padded_label"], text[:60])

    def test_ballot_shaped_long_text_exempt(self):
        verdict = classify_ui_stub(
            "Just a moment on FIX-055: HOLD. " + GENUINE_LONG,
            generation_active=True)
        self.assertFalse(verdict["suspicious_padded_label"])

    def test_short_label_behaviour_unchanged(self):
        verdict = classify_ui_stub("Creating your image with Nano Banana 3")
        self.assertTrue(verdict["stub"])
        self.assertFalse(verdict["suspicious_padded_label"])
        self.assertTrue(classify_ui_stub("Thinking…")["stub"])
        self.assertFalse(classify_ui_stub(
            "Thinking through it: HOLD on A, because flock wins.")["stub"])


class RouteAndJudgeTests(unittest.TestCase):
    def test_guard_keeps_answer_with_warning(self):
        guarded = guard_seat_answer(PADDED, CONSULT)
        # Flag tiers only (Tier-2 may co-fire at 200-400 chars):
        # never stub/defection, never rejected on this alone.
        self.assertIn(guarded["action"], ("ok", "suspicious_short"))
        self.assertEqual(guarded["warning"]["kind"], "suspicious_padded_label")
        self.assertNotIn("warning", guard_seat_answer(GENUINE_LONG, CONSULT))
        long_padded = guard_seat_answer(
            "Creating your image " + "with analysis. " * 40, CONSULT)
        self.assertEqual(long_padded["action"], "ok")
        self.assertEqual(long_padded["warning"]["kind"],
                         "suspicious_padded_label")

    def test_gemini_api_and_chatgpt_surface_warning(self):
        module = types.SimpleNamespace(
            DEFAULT_MODEL="m",
            api_ask=lambda m, p, timeout_s=60, api_key=None: {
                "ok": True, "text": PADDED, "finish_reason": "STOP"},
            api_models=lambda **k: {"ok": True, "models": ["x"]})
        gemini = GeminiEngine({"script": VENDORED}, lambda m: None)
        gemini._module = module
        out = gemini.ask(CONSULT)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["answer"], PADDED)  # kept whole
        self.assertTrue(out["suspicious_padded_label"])
        self.assertEqual(out["warning"]["kind"], "suspicious_padded_label")

        chatgpt = ChatGPTEngine({}, lambda m: None)
        chatgpt.cdp_reachable = lambda timeout=5: (True, "Chrome")
        chatgpt._ensure_client = lambda: types.SimpleNamespace(
            call_tool=lambda *a, **k: (PADDED, {}))
        out = chatgpt.ask(CONSULT)
        self.assertEqual((out["status"], out["answer"]), ("ok", PADDED))
        self.assertTrue(out["suspicious_padded_label"])

    def test_judge_told_and_consensus_still_counts(self):
        record = [{"round": 0, "answers": {
            "gemini": {"answer": PADDED, "status": "ok",
                       "suspicious_padded_label": True,
                       "warning": {"kind": "suspicious_padded_label",
                                   "basis": ["status_phrase_family",
                                             "wait_boilerplate_dominates"]}},
            "chatgpt": {"answer": GENUINE_LONG, "status": "ok"}}}]
        # Counted unless the driver refuses it -- and the driver can
        # see exactly which counted vote carries the warning.
        self.assertEqual(judge_mod.consensus_eligible_seats(record),
                         ["chatgpt", "gemini"])
        self.assertEqual(judge_mod.suspicious_padded_label_seats(record),
                         ["gemini"])
        prompt = judge_mod.build_judge_prompt("Flock?", record)
        self.assertIn("SUSPICIOUS: gemini's long text opens with a "
                      "status label", prompt)
        self.assertIn(PADDED, prompt)  # kept, never withheld
        self.assertNotIn("SUSPICIOUS: chatgpt", prompt)


if __name__ == "__main__":
    unittest.main()
