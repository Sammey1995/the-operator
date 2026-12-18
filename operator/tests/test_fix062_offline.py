#!/usr/bin/env python3
"""FIX-062 regression tests: TokenCrunch adapter trust floors.

Evidence: heartbeat-evidence/2026-12-17-1304/e-operator.md. Each test
pins one proven masquerade: a verify crash reading as valid=False, a
typo'd mode as NO-GAIN, unfloored OK/NO-GAIN shapes, close() during a
call resurrecting Node, bad arguments killing the warm driver, status
advertising modes it never exercised, missing WASM disabling TOON, and
verify having no size cap. Fake replies drive the floors exactly; the
real Node driver covers the warm-driver and round-trip paths where it
exists. No network, no AI, no devices.

Run:  python3 operator/tests/test_fix062_offline.py
"""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402
from the_operator.switchboard import tokencrunch_engine as tc  # noqa: E402

SHA = "a" * 64
GOOD_VERIFY = {
    "job_id": 1, "status": "VERIFY", "valid": True,
    "checks": {"token_gain": True, "toon_round_trip": "strict",
               "ccr_scan": True},
    "in_tokens": 100, "out_tokens": 40,
    "in_sha256": SHA, "out_sha256": "b" * 64,
    "detail": "all decode-side proofs pass",
}
GOOD_OK = {
    "job_id": 1, "status": "OK", "reason_code": "ok", "output": "x[1]: 1",
    "in_tokens": 100, "out_tokens": 40,
    "in_sha256": SHA, "out_sha256": "b" * 64,
}


def _engine(cfg=None):
    return tc.TokenCrunchEngine(cfg or {}, lambda msg: None)


def _fake_reply(engine, reply):
    """Route every driver call to one canned reply (copy per call, since
    the verbs pop fields); proc None so a floor drop is a no-op."""
    engine._call_with_driver = lambda job, timeout_s=None: (dict(reply), None)
    return engine


class VerifyTriStateTests(unittest.TestCase):
    def test_engine_exception_is_could_not_check_not_invalid(self):
        eng = _fake_reply(_engine(), {
            "job_id": 1, "status": "ERROR",
            "reason_code": "engine-exception",
            "reason": "TypeError: boom"})
        res = eng.verify("toon", "{}", "x")
        self.assertEqual(res["status"], "error")
        self.assertIsNone(res["valid"])          # never False
        self.assertIn("engine-exception", res["error"])
        self.assertIn("TypeError: boom", res["error"])

    def test_string_false_missing_and_bare_true_all_refused(self):
        for reply in (dict(GOOD_VERIFY, valid="false"),
                      {k: v for k, v in GOOD_VERIFY.items() if k != "valid"},
                      {"job_id": 1, "status": "VERIFY", "valid": True},
                      dict(GOOD_VERIFY, checks={"token_gain": True,
                                                "ccr_scan": True}),
                      dict(GOOD_VERIFY, out_tokens=100)):
            res = _fake_reply(_engine(), reply).verify("toon", "{}", "x")
            self.assertEqual(res["status"], "error", reply)
            self.assertIsNone(res["valid"], reply)

    def test_good_true_and_genuine_false_pass(self):
        res = _fake_reply(_engine(), GOOD_VERIFY).verify("toon", "{}", "x")
        self.assertEqual((res["status"], res["valid"]), ("ok", True))
        failed = dict(GOOD_VERIFY, valid=False,
                      checks={"token_gain": False}, out_tokens=100,
                      detail="no token gain")
        res = _fake_reply(_engine(), failed).verify("toon", "{}", "x")
        self.assertEqual((res["status"], res["valid"]), ("ok", False))
        self.assertIn("no token gain", res["detail"])

    def test_unknown_marker_is_not_checked(self):
        res = _fake_reply(_engine(), {"job_id": 1, "status": "WAT"}).verify(
            "toon", "{}", "x")
        self.assertEqual(res["status"], "error")
        self.assertIsNone(res["valid"])


class CompressFloorTests(unittest.TestCase):
    def test_unfloored_shapes_refused_and_payload_suppressed(self):
        cases = [
            dict(GOOD_OK, output=None),
            dict(GOOD_OK, output=""),
            dict(GOOD_OK, output=42, in_tokens=1, out_tokens=99),
            dict(GOOD_OK, out_tokens=100),
            dict(GOOD_OK, in_tokens=100.0),
            dict(GOOD_OK, out_sha256="nope"),
            {"job_id": 1, "status": "NO-GAIN", "output": "smuggled",
             "in_tokens": 10, "out_tokens": 10},
            {"job_id": 1, "status": "NO-GAIN", "output": None,
             "in_tokens": 10, "out_tokens": 5},
            {"job_id": 1, "status": "SORT-OF", "output": "x"},
            {"job_id": 1, "status": "ERROR", "reason_code": "x",
             "output": "smuggled"},
        ]
        for reply in cases:
            res = _fake_reply(_engine(), reply).compress("{}", mode="toon")
            self.assertEqual(res["status"], "error", reply)
            self.assertIsNone(res["output"], reply)
            self.assertIn("trust floor", res["error"])

    def test_good_ok_and_no_gain_pass(self):
        res = _fake_reply(_engine(), GOOD_OK).compress("{}", mode="toon")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["output"], "x[1]: 1")
        res = _fake_reply(_engine(), {
            "job_id": 1, "status": "NO-GAIN", "reason_code": "no-gain",
            "output": None, "in_tokens": 10, "out_tokens": 10,
        }).compress("prose", mode="toon")
        self.assertEqual(res["status"], "ok")
        self.assertIsNone(res["output"])


class ArgumentTests(unittest.TestCase):
    def test_typo_mode_is_an_error_not_no_gain(self):
        for mode in ("bogus", "TOON", "json", None, 3):
            eng = _engine()
            eng._call_with_driver = mock.Mock(
                side_effect=AssertionError("driver must not be touched"))
            res = eng.compress("{}", mode=mode)
            self.assertEqual(res["status"], "error", mode)
            self.assertIn("unknown tokencrunch mode", res["error"])
            res = eng.verify(mode, "{}", "x")
            self.assertEqual(res["status"], "error", mode)
            self.assertIsNone(res["valid"])

    def test_bad_types_timeout_and_caps_refused_before_driver(self):
        eng = _engine()
        eng._call_with_driver = mock.Mock(
            side_effect=AssertionError("driver must not be touched"))
        self.assertEqual(eng.compress(None)["status"], "error")
        self.assertEqual(eng.compress("{}", timeout_s=0)["status"], "error")
        self.assertEqual(eng.compress("{}", timeout_s="soon")["status"], "error")
        big = "x" * (tc.INPUT_CAP_BYTES + 1)
        self.assertIn("too-large", eng.compress(big)["error"])
        # Verify is capped on BOTH texts now, not just compress input.
        self.assertIsNone(eng.verify("toon", big, "x")["valid"])
        self.assertIn("too-large", eng.verify("toon", "{}", big)["error"])
        # Byte cap, not character cap: multibyte text under the char
        # count but over the byte cap is still refused.
        self.assertIn("too-large",
                      eng.compress("é" * (tc.INPUT_CAP_BYTES // 2 + 1))["error"])

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_bad_argument_keeps_the_warm_driver(self):
        eng = _engine()
        try:
            self.assertEqual(eng.compress("prose", mode="toon")["status"], "ok")
            pid = eng._proc.pid
            eng.compress("{}", timeout_s=0)
            eng.compress(None)
            eng.compress("{}", mode="bogus")
            self.assertIsNotNone(eng._proc)
            self.assertEqual(eng._proc.pid, pid)
            self.assertIsNone(eng._proc.poll())
        finally:
            eng.close()


class CloseRaceTests(unittest.TestCase):
    def test_close_during_call_is_terminal_and_never_raises(self):
        # A slow fake driver (python standing in for node) that counts
        # its own spawns: close() mid-call must end the call as an
        # error, spawn NO successor, and not raise — the three proven
        # outcomes of the old race were resurrection, successor drop,
        # and AttributeError out of close() itself.
        with tempfile.TemporaryDirectory() as tmp:
            spawns = os.path.join(tmp, "spawns")
            driver = os.path.join(tmp, "drive.py")
            with open(driver, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, sys, time\n"
                    f"open({spawns!r}, 'a').write('x')\n"
                    "for line in sys.stdin:\n"
                    "    job = json.loads(line)\n"
                    "    time.sleep(0.5)\n"
                    "    print(json.dumps({'job_id': job['job_id'],"
                    " 'status': 'NO-GAIN', 'reason_code': 'no-gain',"
                    " 'output': None, 'in_tokens': 5, 'out_tokens': 5}),"
                    " flush=True)\n")
            eng = _engine({"node": sys.executable})
            with mock.patch.object(tc, "_DRIVER", driver):
                box = {}
                call = threading.Thread(
                    target=lambda: box.update(
                        eng.compress("{}", mode="toon", timeout_s=10)))
                call.start()
                time.sleep(0.2)          # driver up, job in flight
                eng.close()              # must not raise
                call.join(timeout=10)
                self.assertFalse(call.is_alive())
                self.assertEqual(box["status"], "error")
                self.assertIsNone(eng._proc)
                with open(spawns, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "x")   # no successor
                # Terminal: later calls refuse instead of respawning,
                # and a second close is a no-op.
                self.assertEqual(eng.compress("{}", mode="toon")["status"],
                                 "error")
                eng.close()
                with open(spawns, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), "x")


class StatusTests(unittest.TestCase):
    def _dispatch(self, engine, selftest, canary_ok=True):
        seen = []

        def fake(job, timeout_s=None):
            seen.append((job, timeout_s))
            if job.get("selftest"):
                return dict(selftest), None
            if "verify" in job:
                mode = job["verify"]["mode"]
                checks = {"token_gain": True, "ccr_scan": True}
                if mode == "toon":
                    checks["toon_round_trip"] = "strict"
                else:
                    checks["headroom_recovery"] = True
                if mode == "pipeline":
                    checks["final_form"] = "headroom"
                return dict(GOOD_VERIFY, checks=checks), None
            if canary_ok:
                return dict(GOOD_OK), None
            return {"job_id": 1, "status": "ERROR",
                    "reason_code": "crusher-unavailable", "output": None}, None

        engine._call_with_driver = fake
        return seen

    def test_error_selftest_keeps_its_reason(self):
        eng = _engine()
        self._dispatch(eng, {"job_id": 1, "status": "ERROR",
                             "reason_code": "engine-exception",
                             "reason": "Error: wasm gone"})
        st = eng.status()
        self.assertEqual(st["state"], "error")
        self.assertIn("wasm gone", st["detail"])
        self.assertNotIn("gate ids mismatch", st["detail"])

    def test_float_gate_ids_and_unknown_crusher_refused(self):
        eng = _engine()
        self._dispatch(eng, {"job_id": 1, "status": "SELFTEST",
                             "gate_ids": [float(i) for i in tc.GATE_IDS],
                             "crusher": "ready"})
        self.assertEqual(eng.status()["state"], "error")
        eng = _engine()
        self._dispatch(eng, {"job_id": 1, "status": "SELFTEST",
                             "gate_ids": list(tc.GATE_IDS), "crusher": "???"})
        st = eng.status()
        self.assertEqual(st["state"], "error")
        self.assertIn("crusher", st["detail"])

    def test_canary_failure_is_not_ready_and_budget_is_configured(self):
        eng = _engine({"timeout_s": 7})
        seen = self._dispatch(eng, {"job_id": 1, "status": "SELFTEST",
                                    "gate_ids": list(tc.GATE_IDS),
                                    "crusher": "ready"}, canary_ok=False)
        st = eng.status()
        self.assertEqual(st["state"], "error")
        self.assertIn("canary", st["detail"])
        # Every leg spent from the configured 7 s, never a hardcoded 30.
        self.assertTrue(all(t <= 7 for _job, t in seen), seen)

    def test_ready_exercises_every_advertised_mode(self):
        eng = _engine()
        seen = self._dispatch(eng, {"job_id": 1, "status": "SELFTEST",
                                    "gate_ids": list(tc.GATE_IDS),
                                    "crusher": "ready"})
        st = eng.status()
        self.assertEqual(st["state"], "ready", st["detail"])
        modes = [j.get("mode") for j, _t in seen if j.get("mode")]
        self.assertEqual(modes, ["toon", "headroom", "pipeline"])
        verifies = [j["verify"]["mode"] for j, _t in seen if "verify" in j]
        self.assertEqual(verifies, ["toon", "headroom", "pipeline"])


class AvailabilityTests(unittest.TestCase):
    def test_missing_wasm_degrades_to_toon_not_unavailable(self):
        with mock.patch.object(tc, "_WASM", "/nonexistent/crusher.wasm"):
            eng = _fake_reply(_engine(), GOOD_OK)
            self.assertEqual(eng.compress("{}", mode="toon")["status"], "ok")
            for mode in ("headroom", "pipeline"):
                res = eng.compress("{}", mode=mode)
                self.assertEqual(res["status"], "unavailable", mode)
                self.assertIn("crusher", res["error"])
            # Headroom VERIFY is decode-side only; pipeline verify is
            # the one that recomputes the crusher stage.
            eng = _fake_reply(_engine(), dict(GOOD_VERIFY, checks={
                "token_gain": True, "ccr_scan": True,
                "headroom_recovery": True}))
            self.assertEqual(eng.verify("headroom", "{}", "x")["status"], "ok")
            self.assertEqual(eng.verify("pipeline", "{}", "x")["status"],
                             "unavailable")

    def test_bogus_configured_node_is_unavailable_named(self):
        for node in ("/nonexistent/node", tempfile.gettempdir()):
            st = _engine({"node": node}).status()
            self.assertEqual(st["state"], "unavailable", node)
            self.assertIn("node", st["detail"])

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_real_status_and_round_trip_still_clean(self):
        eng = _engine()
        try:
            st = eng.status()
            self.assertEqual(st["state"], "ready", st["detail"])
            self.assertIn("toon/headroom/pipeline", st["detail"])
            # The original proven crash shape, now refused up front:
            # null input is could-not-check, never valid=False.
            res = eng.verify("toon", None, "x")
            self.assertEqual(res["status"], "error")
            self.assertIsNone(res["valid"])
        finally:
            eng.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
