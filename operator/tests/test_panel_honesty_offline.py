#!/usr/bin/env python3
"""Dec 18, 2026 panel improvements: delivery honesty + provenance
contract (FIX-084/087/089/097), total deadlines and the dead-seat
breaker (FIX-086/091/093/094), classifier corpus both directions,
drift alarms, RPC frame validator, config near-miss errors, bounded
TokenCrunch stderr (FIX-046), chrome-by-provenance pins (FIX-088),
independence labelling (FIX-090).  Fakes only, no network, no seats.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator import drift, judge as judge_mod, provenance  # noqa: E402
from the_operator import panel as panel_mod  # noqa: E402
from the_operator.rpc_frames import validate_frame  # noqa: E402
from the_operator.switchboard.tokencrunch_engine import _BoundedStderr  # noqa: E402

FULL = {"auth": True, "verified_send": True, "bound_turn": True,
        "positive_completion": True, "basis": "test attestation"}


class CorpusTests(unittest.TestCase):
    def test_corpus_both_directions_zero_errors(self):
        with open(os.path.join(HERE, "fixtures", "classifier_corpus",
                               "corpus.json"), encoding="utf-8") as fh:
            cases = json.load(fh)["cases"]
        false_demotions = false_acceptances = 0
        for case in cases:
            out = provenance.apply_provenance_gate(
                dict(case["res"]), case["prompt"], attestation=FULL)
            ok = (out["status"] == case["expect_status"]
                  and bool(out["consensus_eligible"]) == case["eligible"])
            if not ok and case["direction"] == "accept":
                false_demotions += 1
            if not ok and case["direction"] == "reject":
                false_acceptances += 1
            self.assertTrue(ok, f"{case['name']}: {out}")
            # Evidence is never discarded, whichever way it was judged.
            if case["res"].get("answer", "").strip():
                self.assertEqual(out["answer"], case["res"]["answer"])
        self.assertEqual((false_demotions, false_acceptances), (0, 0))
        self.assertGreaterEqual(len(cases), 18)

    def test_unattested_ok_is_never_counted(self):
        # A future seat emitting bare ok text, with nobody having
        # written down what its route proves.
        out = provenance.apply_provenance_gate(
            {"status": "ok", "answer": "A perfectly plausible answer."},
            "Explain it.")
        self.assertEqual(out["status"], "unverified")
        self.assertFalse(out["consensus_eligible"])
        self.assertIn("unattested", out["unverified_reason"])
        self.assertEqual(len(out["provenance"]["prompt_sha256"]), 64)

    def test_explicit_false_beats_attestation(self):
        out = provenance.apply_provenance_gate(
            {"status": "ok", "answer": "text", "delivery_verified": False,
             "answer_class": "genuine"}, "q", attestation=FULL)
        self.assertEqual(out["answer_class"], "unverified")
        self.assertEqual(out["seat_answer_class"], "genuine")

    def test_old_records_not_grandfathered(self):
        rounds = [{"round": 0, "answers": {
            "perplexity": {"status": "ok", "answer": "fragment",
                           "delivery_verified": False},
            "chatgpt": {"status": "ok", "answer": "real answer"},
            "gemini-api": {"status": "incomplete", "answer": "AGREE WITH CHANGE",
                           "incomplete_reason": "conditional_ballot_without_condition"},
        }}]
        self.assertEqual(judge_mod.consensus_eligible_seats(rounds), ["chatgpt"])
        prompt = judge_mod.build_judge_prompt("q", rounds)
        self.assertIn("UNVERIFIED", prompt)
        self.assertNotIn("fragment", prompt)  # withheld from judge
        self.assertIn("AGREE WITH CHANGE", prompt)  # prose visible, non-voting


class ConfigTests(unittest.TestCase):
    def test_near_miss_is_config_error_unknown_warns(self):
        for cfg in ({"gemini": {"enabld": False}},
                    {"gemini": {"Enabled": False}},
                    {"Gemini": False},
                    {"gemini": {"browser": {"profil_dir": "/x"}}},
                    {"chatgpt": {"cdp_ur": "http://x"}}):
            with self.assertRaises(panel_mod.ConfigError, msg=str(cfg)):
                panel_mod._normalize_config(cfg, "t")
        logs = []
        with mock.patch.object(panel_mod, "log", logs.append):
            out = panel_mod._normalize_config(
                {"gemini": {"future_knob_xyz": 1, "enabled": True},
                 "_comment": {"enabld": "prose"}}, "t")
        self.assertEqual(out["gemini"]["future_knob_xyz"], 1)
        self.assertTrue(any("future_knob_xyz" in m for m in logs))


class RpcFrameTests(unittest.TestCase):
    VECTORS = [
        ([1, 2], "jsonrpc", False, "non_object"),
        (None, "op", False, "non_object"),
        ({"id": True, "method": "ping"}, "jsonrpc", False, "bad_id"),
        ({"id": 1.0, "method": "ping"}, "jsonrpc", False, "bad_id"),
        ({"id": [], "op": "ask"}, "op", False, "bad_id"),
        ({"id": 1, "method": []}, "jsonrpc", False, "bad_method"),
        ({"id": 1, "method": "x", "params": [1]}, "jsonrpc", False, "bad_params"),
        ({"method": "x", "params": "y"}, "jsonrpc", False, "bad_params"),
        ({"id": 1, "method": "ping"}, "jsonrpc", True, None),
        ({"id": "a", "op": "ask"}, "op", True, None),
        ({"op": ["unhashable"]}, "op", True, None),  # dispatch == chain
        ({"result": 1}, "reply", False, "missing_id"),
        ({"id": 2, "result": 1}, "reply", True, None),
        ({"id": 1}, "jsonrpc", True, None),  # missing method: transport path
    ]

    def test_vector_table(self):
        for msg, kind, ok, reason in self.VECTORS:
            verdict = validate_frame(msg, kind=kind)
            self.assertEqual((verdict["ok"], verdict["reason"]), (ok, reason),
                             f"{msg} {kind}")
        self.assertTrue(validate_frame({"id": 1, "method": []})["recoverable_id"])
        self.assertFalse(validate_frame({"id": True, "method": "x"})["recoverable_id"])


class DriftTests(unittest.TestCase):
    def test_zero_match_renamed_label_alarms_by_name(self):
        alarms = drift.selector_alarms("gemini-neon", {
            "generating": {"button[aria-label='Stop']": 0, ".stop": 0},
            "response": {"model-response": 3, ".old": 0},
            "unmeasured": {"x": None}})
        self.assertEqual(len(alarms), 1)
        self.assertEqual(alarms[0]["set"], "generating")
        self.assertIn("gemini-neon", alarms[0]["detail"])

    def test_rate_floor_and_hit_has_no_text(self):
        hit = drift.classifier_hit("chatgpt", {
            "status": "incomplete", "incomplete_reason": "missing_vote",
            "answer": "private brief text here"})
        self.assertNotIn("private", json.dumps(hit))
        events = [{"seat": "x", "status": "unverified"}] * 3
        self.assertEqual(drift.rate_alarms(events), [])  # anecdote floor
        events = ([{"seat": "x", "status": "unverified"}] * 6
                  + [{"seat": "x", "status": "ok"}] * 2)
        self.assertEqual(len(drift.rate_alarms(events)), 1)


class StderrTests(unittest.TestCase):
    def test_hard_byte_bound_while_alive(self):
        ring = _BoundedStderr(cap=8192)
        for _ in range(200):
            ring.feed(b"w" * 4096)
            self.assertLessEqual(len(ring), 8192)  # every instant, not at death
        ring.feed(b"CRASH-TAIL")
        self.assertTrue(ring.tail().endswith("CRASH-TAIL"))
        self.assertGreater(ring.total_bytes, 800000)


def _panel(tmp):
    panel = panel_mod.Panel({"panel": {}})
    panel._lock_base = tmp
    panel._breaker_file = lambda: os.path.join(tmp, "breaker.json")
    return panel


def _result(seat, status="ok", answer="A real, complete answer.", **kw):
    res = {"seat": seat, "label": seat, "engine": "x", "status": status,
           "answer": answer, "error": None, "elapsed_s": 0.01, "model": None,
           "consensus_eligible": status == "ok"}
    res.update(kw)
    return res


class ConsultTests(unittest.TestCase):
    def test_partial_output_breaker_independence_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            panel = _panel(tmp)
            seen, progress = [], os.path.join(tmp, "progress.json")
            long_text = ("Delivery honesty first, bounded stderr second, "
                         "and the corpus in both directions third. " * 6)
            answers = {
                "gemini-hydrogen": _result("gemini-hydrogen", answer=long_text),
                "gemini-neon": _result("gemini-neon", answer=long_text + " "),
                "chatgpt": _result("chatgpt"),
                "perplexity": _result("perplexity", status="unverified",
                                      consensus_eligible=False,
                                      delivery_verified=False),
            }
            panel.ask_seat = lambda seat, prompt, **kw: dict(answers[seat])
            res = panel.panel_consult(
                "q", seats=list(answers),
                on_seat=lambda seat, ans: seen.append(seat),
                progress_file=progress)
            self.assertEqual(seen, list(answers))  # as each finished
            with open(progress, encoding="utf-8") as fh:
                self.assertTrue(json.load(fh)["complete"])
            self.assertEqual(res["outcome"], "partial")
            self.assertEqual(res["independence"]["eligible_families"],
                             ["chatgpt", "gemini"])
            self.assertEqual(res["independence"]["near_identical"],
                             ["gemini-hydrogen", "gemini-neon"])
            self.assertFalse(res["rounds"][0]["answers"]["perplexity"]
                             ["consensus_eligible"])

    def test_dead_seat_fails_fast_after_two_and_direct_probe_clears(self):
        with tempfile.TemporaryDirectory() as tmp:
            panel = _panel(tmp)
            calls = []

            def dead(seat, prompt, **kw):
                calls.append(seat)
                return _result(seat, status="error", answer=None,
                               failure="seat_no_answer",
                               consensus_eligible=False)
            panel.ask_seat = dead
            for _ in range(2):
                panel.panel_consult("q", seats=["gemini-neon"])
            self.assertEqual(len(calls), 2)
            started = time.time()
            res = panel.panel_consult("q", seats=["gemini-neon"])
            self.assertLess(time.time() - started, 2)  # not another timeout
            self.assertEqual(len(calls), 2)  # seat not re-paid
            self.assertEqual(res["answers"]["gemini-neon"]["failure"],
                             "seat_dead_cooldown")
            self.assertEqual(res["outcome"], "no_usable_seat")

    def test_exit_semantics(self):
        # 0 complete / 3 partial usable record / 1 nothing usable.
        for outcome, code in (("complete", 0), ("partial", 3),
                              ("no_usable_seat", 1)):
            fake = mock.Mock()
            fake.panel_consult.return_value = {
                "outcome": outcome, "seats": [], "answers": {}}
            with mock.patch.object(panel_mod, "Panel", return_value=fake), \
                    mock.patch("builtins.print"):
                self.assertEqual(
                    panel_mod.main(["consult", "q", "--json"]), code)


class DeadlineAndChromePins(unittest.TestCase):
    def test_no_transport_padding_or_slack_remains(self):
        # The live overruns had exact arithmetic causes; pin their
        # absence so a future "preserve the tool's wording" edit has
        # to argue with this test instead of silently re-adding +60.
        for rel in ("switchboard/chatgpt_engine.py",
                    "switchboard/perplexity_engine.py",
                    "switchboard/gemini_browser_engine.py"):
            with open(os.path.join(REPO, "operator", rel), encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("timeout_s + 60", src, rel)
            self.assertNotIn("timeout_s + 120", src, rel)
        for rel in ("switchboard/gemini_web.py",
                    "switchboard/gemini_marionette.py"):
            with open(os.path.join(REPO, "operator", rel), encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("budget = timeout_s + _ASK_BUDGET_SLACK_S", src)
            self.assertIn("duplicate-turn guard", src)  # FIX-096

    def test_chrome_stripped_by_node_not_string(self):
        with open(os.path.join(REPO, "operator/switchboard/gemini_web.py"),
                  encoding="utf-8") as fh:
            src = fh.read()
        js = src[src.index("_RESPONSE_TEXT_JS"):src.index("_RESPONSE_COUNT_JS")]
        self.assertIn("mat-chip", js)
        self.assertIn("cloneNode", js)
        # The leaked label may be named in the comment, never deleted
        # as text: a consult quoting it must keep the quote.
        self.assertNotIn('replace("Muse Panel Dev"', js)
        self.assertNotIn("replace(/Muse Panel Dev", js)

    def test_chatgpt_mismatch_never_resends(self):
        path = os.path.join(REPO, "switchboard/chatgpt/src/"
                            "chatgpt_automation_mcp/browser_controller.py")
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("Show more", src)
        self.assertIn("duplicate-turn guard", src)
        self.assertIn("rendered_is_prefix", src)


if __name__ == "__main__":
    unittest.main()
