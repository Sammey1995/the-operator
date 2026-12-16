#!/usr/bin/env python3
"""Offline tests for FIX-036 (Dec 15, 2026): McpClient's read loop
must survive wrong-shaped server frames.

Before the fix, one non-object frame ([1,2], 42, null, ...) raised
AttributeError at msg.get("id"), the loop's outer `except: pass`
swallowed it and ENDED the loop, and the EOF epilogue mass-failed
every pending call with McpError("server closed stdout") — an error
that was false (the server never closed anything) — after which the
client sat zombie: reader dead, alive() True, every later request
burning its full timeout. A dict frame with an unhashable id died
the same way at the pending pop, and a bool/float id (True == 1,
1.0 == 1 in Python) would have popped and corrupted request 1.

Pinned here (FIX-036 as corrected by the Neon High review):
- the door check (non-object frame dropped, logged);
- the id ALLOWLIST (str, or int-but-not-bool) — {"id": true} while
  request 1 is pending must NOT complete it;
- the per-line guard + honest epilogue (genuine EOF still reports
  "server closed stdout"; that wording is now reserved for it);
- the bad-frame log rate limiter (first 10 in full, then summary
  cadence) in the unified format;
- a second request after the battery completes at normal speed —
  the reader thread is alive, no lingering zombie damage.

Run:  python3 operator/tests/test_fix036_offline.py
"""

import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (see
# test_offline.py's identical note).
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402  (shim)
from the_operator.mcp_client import McpClient, McpError, _valid_rpc_id  # noqa: E402

# The battery a hostile/broken server could emit ahead of a reply:
# five non-object frames, four bad-id frames (unhashable x2, bool,
# float — each carrying a poisoned "WRONG" result aimed at request
# 1), and one unparseable line.
BAD_FRAMES = [
    "[1,2]", "42", "null", '"string"', "true",
    '{"id": [1,2], "result": "WRONG"}',
    '{"id": {"a": 1}, "result": "WRONG"}',
    '{"id": true, "result": "WRONG"}',
    '{"id": 1.0, "result": "WRONG"}',
    "this is not json {",
]

STUB_TEMPLATE = '''import sys, json
BAD = {bad!r}
N_BAD = {n_bad}
for line in sys.stdin:
    req = json.loads(line)
    for bad in BAD[:N_BAD]:
        print(bad, flush=True)
    print(json.dumps({{"jsonrpc": "2.0", "id": req["id"],
                      "result": {{"echo": req.get("method")}}}}), flush=True)
'''


def _write_stub(n_bad):
    fd, path = tempfile.mkstemp(suffix=".py", prefix="fix036-stub-")
    with os.fdopen(fd, "w") as fh:
        fh.write(STUB_TEMPLATE.format(bad=BAD_FRAMES, n_bad=n_bad))
    return path


class McpClientBadFrameTests(unittest.TestCase):
    def _client(self, n_bad=len(BAD_FRAMES)):
        stub = _write_stub(n_bad)
        logs = []
        client = McpClient([sys.executable, stub], log=logs.append, name="fix036")
        self.addCleanup(client.stop)
        return client, logs

    def test_bad_frames_do_not_disturb_live_call(self):
        client, logs = self._client()
        result = client.request("ping_tool", timeout=15)
        # The poisoned frames did NOT complete request 1: the real
        # reply did. (Pre-fix, the first non-object frame killed the
        # reader and this raised the false "server closed stdout";
        # with only the bool frame, it would have returned "WRONG".)
        self.assertEqual(result, {"echo": "ping_tool"})
        dropped = [l for l in logs if "dropped" in l and "frame" in l]
        # All ten bad frames logged (the limiter's first-10 window),
        # in the unified format, with the right reasons.
        self.assertEqual(len(dropped), 10)
        self.assertEqual(sum("non-object" in l for l in dropped), 5)
        self.assertEqual(sum("bad-id" in l for l in dropped), 4)
        self.assertEqual(sum("non-JSON" in l for l in dropped), 1)
        self.assertTrue(any("type=bool" in l for l in dropped))
        self.assertTrue(any("preview=" in l for l in dropped))

    def test_second_request_fast_after_battery(self):
        client, _logs = self._client()
        self.assertEqual(client.request("one", timeout=15), {"echo": "one"})
        start = time.monotonic()
        self.assertEqual(client.request("two", timeout=15), {"echo": "two"})
        # Normal speed — not a 120 s timeout burn: the reader thread
        # survived the battery (the lingering-damage regression).
        self.assertLess(time.monotonic() - start, 5)

    def test_rate_limiter_caps_full_logs(self):
        # 25 bad frames ahead of the reply: only the first 10 log in
        # full; #25 is not a 100th and no 60 s have passed, so no
        # summary line lands either — the flood is capped at 10.
        many_bad = BAD_FRAMES + ["[9,9]"] * 15
        stub = _write_stub(0)
        with open(stub, "w") as fh:
            fh.write(STUB_TEMPLATE.format(bad=many_bad, n_bad=len(many_bad)))
        logs = []
        client = McpClient([sys.executable, stub], log=logs.append, name="fix036")
        self.addCleanup(client.stop)
        self.assertEqual(client.request("ping_tool", timeout=15), {"echo": "ping_tool"})
        dropped = [l for l in logs if "dropped" in l and "frame" in l]
        self.assertEqual(len(dropped), 10)
        self.assertIn("total=10", dropped[-1])

    def test_genuine_eof_still_reports_server_closed_stdout(self):
        fd, stub = tempfile.mkstemp(suffix=".py", prefix="fix036-eof-")
        with os.fdopen(fd, "w") as fh:
            fh.write("import time\ntime.sleep(0.5)\n")  # exits without replying
        client = McpClient([sys.executable, stub], log=lambda m: None, name="fix036")
        self.addCleanup(client.stop)
        with self.assertRaises(McpError) as ctx:
            client.request("anything", timeout=15)
        # The honest epilogue: stdout really closed, so the classic
        # wording is the TRUE one here — and only here.
        self.assertEqual(str(ctx.exception), "server closed stdout")


class ValidRpcIdTests(unittest.TestCase):
    def test_allowlist(self):
        self.assertTrue(_valid_rpc_id(1))
        self.assertTrue(_valid_rpc_id(0))
        self.assertTrue(_valid_rpc_id("req-1"))
        self.assertFalse(_valid_rpc_id(True))   # True == 1: would pop request 1
        self.assertFalse(_valid_rpc_id(False))  # False == 0
        self.assertFalse(_valid_rpc_id(1.0))    # 1.0 == 1: same collision
        self.assertFalse(_valid_rpc_id([1, 2]))  # unhashable
        self.assertFalse(_valid_rpc_id({"a": 1}))  # unhashable
        self.assertFalse(_valid_rpc_id(None))


if __name__ == "__main__":
    unittest.main()
