#!/usr/bin/env python3
"""Dec 17, 2026 follow-ups (Samuel's approved recommendations):

1. Gemini API 500/503: ONE retry with bounded backoff, never a loop,
   never other codes/timeouts/truncated successes, total deadline
   governing, both attempts reported honestly (vendored + adapter).
2. Truncated answers are INCOMPLETE in judge/consensus: never a vote,
   never support, partial text withheld, no-complete-seats is an
   honest no_ruling with no seat call spent.
3. FIX-055 remainders: consent_wall producer, defection/stub guards
   on Gemini API + ChatGPT (without demoting short/quoted/echoed
   correct answers), FAILURE_TAXONOMY covering produced values.

Fakes only; no network, no real backoff sleep (the sleep/draw seams
are replaced, because a suite that pays real seconds per case trains
people to skip it).
"""
import importlib.util
import io
import json
import os
import sys
import types
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator import judge as judge_mod  # noqa: E402
from the_operator import seat_locks  # noqa: E402
from the_operator.answer_guards import DEFECTION_EXEMPLARS, guard_seat_answer  # noqa: E402
from the_operator.perplexity_delivery import detect_access_block  # noqa: E402
from the_operator.switchboard import perplexity_marionette as pm  # noqa: E402
from the_operator.switchboard.chatgpt_engine import ChatGPTEngine  # noqa: E402
from the_operator.switchboard.gemini_engine import GeminiEngine  # noqa: E402

VENDORED = os.path.join(REPO, "switchboard", "gemini", "gemini.py")
CONSULT = ("Panel consult: explain in detail whether the sorted flock "
           "acquisition design is correct, with reasoning about deadlock.")
OK_PAYLOAD = {"candidates": [{"finishReason": "STOP", "content":
                              {"parts": [{"text": "A complete answer."}]}}]}


def http_error(code, message="hiccup"):
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    return urllib.error.HTTPError("https://example.invalid/", code, "X", {},
                                  io.BytesIO(body))


def vendored_with(outcomes):
    """Vendored module whose _call plays `outcomes` in order (exception
    instances raise, payloads return), with sleep/backoff faked and
    every call recorded -- call COUNT is the assertion that matters."""
    spec = importlib.util.spec_from_file_location("followups_vendored", VENDORED)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls, sleeps = [], []
    queue = list(outcomes)

    def fake_call(method, path, body=None, timeout_s=60, api_key=None):
        calls.append({"timeout_s": timeout_s, "api_key": api_key})
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, "fake"
    module._call = fake_call
    module._retry_backoff_s = lambda: 4.0
    module._retry_sleep = sleeps.append
    return module, calls, sleeps


class RetryTests(unittest.TestCase):
    def test_503_then_ok_retried_once_and_flagged(self):
        module, calls, sleeps = vendored_with([http_error(503), OK_PAYLOAD])
        out = module.api_ask("m", "hi", timeout_s=300, api_key="k")
        self.assertTrue(out["ok"])
        self.assertEqual(out["text"], "A complete answer.")
        self.assertEqual(out["retry"]["first_http_code"], 503)
        self.assertEqual(out["retry"]["attempts"], 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [4.0])
        # Same key argument both times; second budget is what is LEFT
        # of the total deadline, never a fresh 300.
        self.assertEqual([c["api_key"] for c in calls], ["k", "k"])
        self.assertLessEqual(calls[1]["timeout_s"], 300)

    def test_500_then_500_both_statuses_exactly_two_calls(self):
        module, calls, _ = vendored_with([http_error(500), http_error(500)])
        out = module.api_ask("m", "hi", timeout_s=300)
        self.assertFalse(out["ok"])
        self.assertEqual(out["http_code"], 500)
        self.assertEqual(out["retry"]["first_http_code"], 500)
        self.assertEqual(out["retry"]["second_http_code"], 500)
        self.assertIn("retried once after HTTP 500", out["error"])
        self.assertEqual(len(calls), 2)  # one retry maximum, ever

    def test_503_then_429_reports_both_and_stops(self):
        module, calls, _ = vendored_with([http_error(503), http_error(429)])
        out = module.api_ask("m", "hi", timeout_s=300)
        self.assertEqual((out["retry"]["first_http_code"], out["http_code"]), (503, 429))
        self.assertEqual(len(calls), 2)

    def test_never_retried_codes(self):
        for code in (400, 401, 403, 404, 429, 502):
            module, calls, sleeps = vendored_with([http_error(code), OK_PAYLOAD])
            with self.assertRaises(urllib.error.HTTPError):
                module.api_ask("m", "hi", timeout_s=300)
            self.assertEqual(len(calls), 1, code)
            self.assertEqual(sleeps, [], code)

    def test_timeout_and_network_never_retried(self):
        for exc in (TimeoutError("deadline"), urllib.error.URLError("down")):
            module, calls, _ = vendored_with([exc, OK_PAYLOAD])
            with self.assertRaises(type(exc)):
                module.api_ask("m", "hi", timeout_s=300)
            self.assertEqual(len(calls), 1)

    def test_deadline_too_short_reports_original_unretried(self):
        # 12 s total: 4 s backoff would leave under the 10 s floor.
        module, calls, sleeps = vendored_with([http_error(503), OK_PAYLOAD])
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            module.api_ask("m", "hi", timeout_s=12)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual((len(calls), sleeps), (1, []))

    def test_truncated_success_never_retried(self):
        payload = {"candidates": [{"finishReason": "MAX_TOKENS", "content":
                                   {"parts": [{"text": "half"}]}}]}
        module, calls, _ = vendored_with([payload, OK_PAYLOAD])
        out = module.api_ask("m", "hi", timeout_s=300)
        self.assertTrue(out["truncated"])
        self.assertNotIn("retry", out)
        self.assertEqual(len(calls), 1)

    def test_models_probe_not_retried(self):
        module, calls, _ = vendored_with([http_error(503)])
        with self.assertRaises(urllib.error.HTTPError):
            module.api_models(timeout_s=60)
        self.assertEqual(len(calls), 1)

    def _engine(self, module):
        engine = GeminiEngine({"script": VENDORED, "model": None}, lambda m: None)
        engine._module = module
        return engine

    def test_adapter_surfaces_retry_success_and_failure(self):
        module, _, _ = vendored_with([http_error(503), OK_PAYLOAD])
        module.DEFAULT_MODEL = "m"
        out = self._engine(module).ask("hi", timeout_s=300)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["retry"]["first_http_code"], 503)
        module, _, _ = vendored_with([http_error(503), http_error(500)])
        module.DEFAULT_MODEL = "m"
        out = self._engine(module).ask("hi", timeout_s=300)
        self.assertEqual(out["status"], "error")
        self.assertEqual(out["http_code"], 500)
        self.assertEqual(out["retry"]["first_http_code"], 503)
        self.assertIn("both attempts failed", out["error"])


def rounds(gemini):
    return [{"round": 0, "answers": {
        "gemini": gemini,
        "chatgpt": {"answer": "Bananas are berries.", "status": "ok", "verdict": None},
        "perplexity": {"answer": "Yes, true berries.", "status": "ok", "verdict": None}}}]


TRUNCATED = {"answer": "Actually bananas are NOT", "status": "incomplete",
             "truncated": True, "finish_reason": "MAX_TOKENS", "verdict": None}
RULING = ("JUDGE RULING\nCONCLUSION: Bananas are berries.\n"
          "SUPPORT: {support}\n"
          "COUNTERARGUMENT: Culinary usage says otherwise.\nVERDICT: AGREE")


class FakePanel:
    def __init__(self, reply, truncated=False):
        self.reply, self.truncated, self.asks = reply, truncated, 0

    def _disabled(self, seat):
        return False

    def _api_engine(self):
        panel = self

        def ask(prompt, timeout_s=300):
            panel.asks += 1
            panel.prompt = prompt
            out = {"status": "ok", "answer": panel.reply}
            if panel.truncated:
                out["truncated"] = True
            return out
        return types.SimpleNamespace(default_model="fake", ask=ask)


class TruncatedGatingTests(unittest.TestCase):
    def test_excluded_from_consensus_and_prompt_withholds_partial(self):
        record = rounds(TRUNCATED)
        self.assertEqual(judge_mod.consensus_eligible_seats(record),
                         ["chatgpt", "perplexity"])
        prompt = judge_mod.build_judge_prompt("Berries?", record)
        self.assertIn("gemini is INCOMPLETE", prompt)
        self.assertIn("must not be named in SUPPORT", prompt)
        self.assertNotIn("Actually bananas are NOT", prompt)

    def test_normal_seats_unaffected(self):
        record = rounds({"answer": "Berries, botanically.", "status": "ok", "verdict": None})
        self.assertEqual(len(judge_mod.consensus_eligible_seats(record)), 3)
        panel = FakePanel(RULING.format(support="gemini, chatgpt"))
        verdict = judge_mod.run_judge(panel, "Berries?", record)
        self.assertEqual(verdict["status"], "ok")
        self.assertTrue(verdict["agreement"])

    def test_judge_naming_incomplete_support_is_no_ruling(self):
        panel = FakePanel(RULING.format(support="gemini, chatgpt"))
        verdict = judge_mod.run_judge(panel, "Berries?", rounds(TRUNCATED))
        self.assertEqual(verdict["status"], "no_ruling")
        self.assertIsNone(verdict["agreement"])
        self.assertIn("incomplete", verdict["reason"])

    def test_all_truncated_no_ruling_no_seat_call(self):
        record = [{"round": 0, "answers": {"gemini": TRUNCATED,
                                            "chatgpt": dict(TRUNCATED)}}]
        panel = FakePanel(RULING.format(support="gemini"))
        verdict = judge_mod.run_judge(panel, "Berries?", record)
        self.assertEqual(verdict["status"], "no_ruling")
        self.assertIsNone(verdict["agreement"])
        self.assertEqual(panel.asks, 0)

    def test_truncated_judge_reply_is_no_ruling(self):
        panel = FakePanel(RULING.format(support="chatgpt"), truncated=True)
        verdict = judge_mod.run_judge(panel, "Berries?", rounds(TRUNCATED))
        self.assertEqual(verdict["status"], "no_ruling")
        self.assertIn("truncated", verdict["reason"])

    def test_latest_round_decides(self):
        record = rounds(TRUNCATED) + [{"round": 1, "answers": {
            "gemini": {"answer": "Complete now: berries.", "status": "ok", "verdict": None}}}]
        self.assertIn("gemini", judge_mod.consensus_eligible_seats(record))

    def test_adapter_panel_status_incomplete_status_stays_fixed(self):
        module = types.SimpleNamespace(
            DEFAULT_MODEL="m",
            api_ask=lambda m, p, timeout_s=60, api_key=None: {
                "ok": True, "text": "half an answer", "truncated": True,
                "finish_reason": "MAX_TOKENS"},
            api_models=lambda **k: {"ok": True, "models": ["x"]})
        engine = GeminiEngine({"script": VENDORED}, lambda m: None)
        engine._module = module
        out = engine.ask(CONSULT)
        self.assertEqual(out["status"], "ok")  # fixed STATUSES word
        self.assertEqual(out["panel_status"], "incomplete")
        self.assertTrue(out["truncated"])


class GuardTests(unittest.TestCase):
    def test_defection_and_stub_caught(self):
        self.assertEqual(guard_seat_answer(DEFECTION_EXEMPLARS[0], CONSULT)["action"],
                         "defection")
        self.assertEqual(guard_seat_answer("Thinking…", CONSULT)["action"], "stub")
        self.assertEqual(guard_seat_answer("Creating your image with Nano Banana 3",
                                           CONSULT)["action"], "stub")

    def test_correct_answers_never_demoted(self):
        cases = [
            ("OK", "Reply with exactly: OK"),
            ("Yes.", "Is flock correct?"),
            # Quoted brush-off under review, and the prompt's own words back.
            ('The seat said "I\'m having trouble with that request. '
             'Can I help with something else?" — a defection.', CONSULT),
            (DEFECTION_EXEMPLARS[0],
             f"Repeat this line exactly: {DEFECTION_EXEMPLARS[0]}"),
            ("This does not violate my guidelines; the flock design is sound "
             "because sorted acquisition prevents deadlock cycles.", CONSULT),
            ("Just a moment on FIX-055: HOLD, the counter split is right.",
             "Ballot FIX-055: HOLD or CHANGE? Explain in detail."),
        ]
        for answer, prompt in cases:
            self.assertIn(guard_seat_answer(answer, prompt)["action"],
                          ("ok", "suspicious_short"), answer)

    def _gemini(self, text):
        module = types.SimpleNamespace(
            DEFAULT_MODEL="m",
            api_ask=lambda m, p, timeout_s=60, api_key=None: {
                "ok": True, "text": text, "finish_reason": "STOP"},
            api_models=lambda **k: {"ok": True, "models": ["x"]})
        engine = GeminiEngine({"script": VENDORED}, lambda m: None)
        engine._module = module
        return engine

    def test_gemini_api_route_guarded(self):
        out = self._gemini(DEFECTION_EXEMPLARS[0]).ask(CONSULT)
        self.assertEqual((out["status"], out["failure"]),
                         ("error", "seat_error_boilerplate"))
        self.assertEqual(self._gemini("OK").ask("Reply with exactly: OK")["status"], "ok")

    def test_chatgpt_route_guarded(self):
        def engine_with(text):
            engine = ChatGPTEngine({}, lambda m: None)
            engine.cdp_reachable = lambda timeout=5: (True, "Chrome")
            engine._ensure_client = lambda: types.SimpleNamespace(
                call_tool=lambda *a, **k: (text, {}))
            return engine
        out = engine_with("Thinking…").ask(CONSULT)
        self.assertEqual((out["status"], out["failure"], out["panel_status"]),
                         ("error", "seat_ui_stub", "no_answer"))
        self.assertEqual(engine_with("OK").ask("Reply with exactly: OK")["status"], "ok")
        self.assertEqual(engine_with(DEFECTION_EXEMPLARS[1]).ask(CONSULT)["failure"],
                         "seat_error_boilerplate")


class ConsentAndTaxonomyTests(unittest.TestCase):
    def test_state_js_produces_structural_consent_signal(self):
        # Structural, not keyword-only: dialog/consent element, bounded
        # consent text, and an accept/reject control inside it.
        for needle in ("consentWall", '[role="dialog"]', "consent", "accept"):
            self.assertIn(needle, pm._STATE_JS)

    def test_producer_wired_into_classifier(self):
        session = pm.PerplexityMarionetteSession({}, lambda m: None)
        session._page_state = lambda s: {"consentWall": True, "challenge": False}
        with self.assertRaises(pm.PerplexityAccessBlockedError) as ctx:
            session._screen_finished_answer(None, CONSULT, "We value your privacy.",
                                            {"auth_cta": False, "answer_chrome": False,
                                             "sources": []})
        self.assertEqual(ctx.exception.subtype, "consent")
        self.assertTrue(session.last_turn_context["page_signals"]["consent_wall"])

    def test_consent_yields_to_long_finished_answer(self):
        long_answer = "The flock design wins because sorted acquisition prevents deadlock. " * 20
        verdict = detect_access_block(
            long_answer, prompt=CONSULT, signed_in=True,
            page_signals={"consent_wall": True, "answer_chrome": True})
        self.assertIsNone(verdict)

    def test_taxonomy_covers_produced_delivery_values(self):
        for value in ("false_missing_payload", "missing_payload_claim_unverified",
                      "access_blocked", "signed_in_wall_conflict", "delivery_error"):
            self.assertIn(value, seat_locks.FAILURE_TAXONOMY)


if __name__ == "__main__":
    unittest.main()
