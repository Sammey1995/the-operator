#!/usr/bin/env python3
"""FIX-069 regressions (Dec 17, 2026): Gemini API route seam.

Offline fakes and monkeypatched vendored call layers only; invented key
strings, no network, no credential files. Pins the probe shapes from
heartbeat-evidence/2026-12-17-1504/e-operator.md: process-wide stdout
hijack, decorative timeout_s, ignored GeminiAPIKey override, substring
classification ("rate" in "generated", token-count 401/403/429), silent
partial answers, env-smuggled key, model-validation bypass, loader
crashes, unbounded errors.
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401,E402
sys.path.insert(0, REPO)
import the_operator  # noqa: F401,E402
from the_operator.switchboard.gemini_engine import GeminiEngine, is_auth_failure  # noqa: E402

VENDORED = os.path.join(REPO, "switchboard", "gemini", "gemini.py")


def load_vendored():
    spec = importlib.util.spec_from_file_location("fix069_vendored", VENDORED)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def engine_with(module):
    engine = GeminiEngine({"script": VENDORED, "model": None}, lambda m: None)
    engine._module = module
    return engine


def fake_module(api_ask=None, api_models=None):
    module = types.SimpleNamespace(DEFAULT_MODEL="fake-model")
    module.api_ask = api_ask or (lambda m, p, timeout_s=60, api_key=None:
                                 {"ok": True, "text": "REAL ANSWER", "finish_reason": "STOP"})
    module.api_models = api_models or (lambda timeout_s=60, api_key=None:
                                       {"ok": True, "models": ["models/fake"], "source": "fake"})
    return module


def http_error(code, message):
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    return urllib.error.HTTPError("https://example.invalid/", code, "X", {}, io.BytesIO(body))


class StdoutHijackTests(unittest.TestCase):
    def test_concurrent_ping_reaches_wire_not_answer(self):
        def slow_ask(m, p, timeout_s=60, api_key=None):
            time.sleep(0.3)
            return {"ok": True, "text": "REAL ANSWER", "finish_reason": "STOP"}
        engine = engine_with(fake_module(api_ask=slow_ask))
        wire, result = io.StringIO(), {}
        with contextlib.redirect_stdout(wire):
            thread = threading.Thread(
                target=lambda: result.update(engine.ask("hi")))
            thread.start()
            time.sleep(0.05)  # ask in flight, as in the threaded MCP server
            sys.stdout.write('{"jsonrpc":"2.0","id":99,"result":"ping"}\n')
            sys.stdout.flush()
            thread.join()
        self.assertIn('"id":99', wire.getvalue())       # reply reached the wire
        self.assertEqual(result["answer"], "REAL ANSWER")  # and only the answer
        self.assertEqual(result["status"], "ok")

    def test_concurrent_stderr_log_not_error_detail(self):
        def slow_bad(m, p, timeout_s=60, api_key=None):
            time.sleep(0.2)
            raise http_error(400, "API key not valid")
        engine = engine_with(fake_module(api_ask=slow_bad))
        err, result = io.StringIO(), {}
        with contextlib.redirect_stderr(err):
            thread = threading.Thread(target=lambda: result.update(engine.ask("hi")))
            thread.start(); time.sleep(0.05)
            print("[panel] chatgpt ask finished ok", file=sys.stderr)
            thread.join()
        self.assertIn("API key not valid", result["error"])
        self.assertTrue(is_auth_failure(result))  # auth fallback can fire


class TimeoutAndKeyTests(unittest.TestCase):
    def test_adapter_passes_timeout_and_key_as_parameters(self):
        seen = {}

        def ask(m, p, timeout_s=60, api_key=None):
            seen.update(timeout_s=timeout_s, key_passed=bool(api_key),
                        env_has_key="GEMINI_API_KEY" in os.environ)
            return {"ok": True, "text": "ok", "finish_reason": "STOP"}
        engine = engine_with(fake_module(api_ask=ask))
        engine.api_key_override = "fake-override-key"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            engine.ask("hi", timeout_s=123)
        self.assertEqual(seen, {"timeout_s": 123, "key_passed": True, "env_has_key": False})

    def _vendored_with_opener(self, chunks, delay=0.0):
        module = load_vendored()
        captured = {}

        class Response:
            def __init__(self):
                self.chunks = list(chunks)

            def read(self, n=-1):
                time.sleep(delay)
                return self.chunks.pop(0) if self.chunks else b""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class Opener:
            def open(self, request, timeout=None):
                captured["timeout"] = timeout
                captured["header"] = request.get_header("X-goog-api-key")
                return Response()
        # Shim the module's urllib reference only — assigning into the
        # real stdlib urllib would pollute every later test in the suite.
        real = module.urllib
        module.urllib = types.SimpleNamespace(
            error=real.error,
            request=types.SimpleNamespace(Request=real.request.Request,
                                          build_opener=lambda *a: Opener()))
        return module, captured

    def test_total_deadline_beats_trickle(self):
        module, _ = self._vendored_with_opener([b"x"] * 100, delay=0.05)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            module.api_ask("fake-model", "hi", timeout_s=0.2, api_key="fake-key")
        self.assertLess(time.monotonic() - started, 0.7)

    def test_explicit_key_wins_over_credential_layer(self):
        body = json.dumps({"candidates": [{"finishReason": "STOP", "content":
                                           {"parts": [{"text": "hi"}]}}]}).encode()
        module, captured = self._vendored_with_opener([body])
        module._HAVE_CREDENTIAL_LAYER = True
        module.add_surrogate_to_request = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("surrogate must not be consulted"))
        result = module.api_ask("fake-model", "hi", api_key="fake-override-key")
        self.assertTrue(result["ok"])
        self.assertEqual(captured["header"], "fake-override-key")
        self.assertEqual(result["source"], "configured GeminiAPIKey")

    def test_surrogate_failure_falls_through_to_local_key(self):
        body = json.dumps({"models": [{"name": "models/fake"}]}).encode()
        module, _ = self._vendored_with_opener([body])
        module._HAVE_CREDENTIAL_LAYER = True

        def broken(*a, **k):
            raise module.DynamicCredentialError("connection not registered")
        module.add_surrogate_to_request = broken
        module._fallback_api_key = lambda: "fake-local-key"
        result = module.api_models()
        self.assertTrue(result["ok"])
        self.assertIn("local key", result["source"])


class ClassificationTests(unittest.TestCase):
    def ask_result(self, result):
        return engine_with(fake_module(
            api_ask=lambda m, p, timeout_s=60, api_key=None: result)).ask("hi")

    def test_empty_finishes_are_not_quota(self):
        for finish, want in (("SAFETY", "refused"), ("RECITATION", "refused"),
                             ("MAX_TOKENS", "error")):
            out = self.ask_result({"ok": False, "kind": "empty", "finish_reason": finish,
                                   "error": f"no text generated (finishReason: {finish})"})
            self.assertEqual(out["status"], want, finish)

    def test_token_counts_are_not_http_codes(self):
        def raiser(code, message):
            def ask(m, p, timeout_s=60, api_key=None):
                raise http_error(code, message)
            return engine_with(fake_module(api_ask=ask)).ask("hi")
        out = raiser(400, "input is 4290 tokens; keep the separate sections shorter")
        self.assertEqual(out["status"], "error")
        self.assertFalse(is_auth_failure(raiser(400, "prompt of 1401 tokens exceeds limit")))
        self.assertFalse(is_auth_failure(raiser(400, "4032 tokens too many")))
        self.assertFalse(is_auth_failure(raiser(500, "backend 1403 unavailable")))
        self.assertTrue(is_auth_failure(raiser(403, "PERMISSION_DENIED")))
        self.assertFalse(is_auth_failure(raiser(403, "quota exceeded")))
        self.assertEqual(raiser(429, "slow down")["status"], "unavailable")

    def test_partial_text_flagged_truncated(self):
        out = self.ask_result({"ok": True, "text": "half an ans", "truncated": True,
                               "finish_reason": "MAX_TOKENS"})
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["truncated"])
        self.assertEqual(out["finish_reason"], "MAX_TOKENS")

    def test_error_message_bounded(self):
        def ask(m, p, timeout_s=60, api_key=None):
            raise http_error(400, "y" * 2_000_000)
        out = engine_with(fake_module(api_ask=ask)).ask("hi")
        self.assertLess(len(out["error"]), 700)

    def test_zero_models_not_ready_and_source_named(self):
        engine = engine_with(fake_module(
            api_models=lambda timeout_s=60, api_key=None: {"ok": True, "models": []}))
        self.assertEqual(engine.status()["state"], "error")
        self.assertIn("source: fake", engine_with(fake_module()).status()["detail"])


class VendoredShapeTests(unittest.TestCase):
    def vendored(self, payload):
        module = load_vendored()
        module._call = lambda *a, **k: (payload, "fake")
        return module

    def test_shapes(self):
        self.assertEqual(self.vendored({"candidates": {"0": {}}}).api_ask("m", "p")["kind"], "shape")
        self.assertEqual(self.vendored({"models": "abc"}).api_models()["kind"], "shape")
        result = self.vendored({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [
            {"text": 7}, {"text": "thought", "thought": True}, {"text": "real"}]}}]}).api_ask("m", "p")
        self.assertEqual(result["text"], "real")
        self.assertTrue(result["truncated"])

    def test_model_validation_in_api_ask(self):
        module = load_vendored()
        module._call = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call"))
        for bad in ("../../files/secret?alt=json#", "m:countTokens?x=1", "a b", "-x", ""):
            self.assertEqual(module.api_ask(bad, "p")["kind"], "invalid_model", bad)

    def test_loader_failures_are_unavailable(self):
        for suffix, text in ((".py", "def broken(:\n"), (".txt", "not python\n")):
            fd, path = tempfile.mkstemp(suffix=suffix)
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
            engine = GeminiEngine({"script": path}, lambda m: None)
            self.assertEqual(engine.ask("hi")["status"], "unavailable")
            self.assertEqual(engine.status()["state"], "unavailable")


if __name__ == "__main__":
    unittest.main()
