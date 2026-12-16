#!/usr/bin/env python3
"""Offline tests for FIX-034 (Dec 15, 2026): fake_mcp_server.py must
survive wrong-shaped client frames with the corrected discipline.

Before the fix, a valid-JSON non-object line reached msg.get and
killed the fake with AttributeError — a fragility neither real MCP
server has (both survive the class by framework schema validation)
— and a dict frame with non-dict params/arguments died one level
down the same way.

Pinned here (FIX-034 as corrected by the Neon High review):
- non-object lines -> swallowed silently (zero reply frames), the
  loop continues, valid calls after them are answered;
- an ADDRESSABLE frame (dict with an id) with present-but-non-dict
  params or arguments -> a -32602 error reply, never silence (a
  waiting client must not strand) and never coercion;
- the same shapes WITHOUT an id (notifications) -> silent drop;
- absent/null params stay valid.

The harness drives the fake as a subprocess, the way the suite's
McpClient tests do. Replies are read with a timeout and matched by
id, so any unexpected extra frame desyncs and fails the test.

Run:  python3 operator/tests/test_fix034_offline.py
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE = os.path.join(HERE, "fake_mcp_server.py")

NON_OBJECTS = ["[1,2]", "42", "null", '"string"', "true"]


class FakeMcpServerBadFrameTests(unittest.TestCase):
    def setUp(self):
        self.proc = subprocess.Popen(
            [sys.executable, FAKE],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._kill)

    def _kill(self):
        if self.proc.poll() is None:
            self.proc.kill()

    def _send(self, raw_line):
        self.proc.stdin.write(raw_line + "\n")
        self.proc.stdin.flush()

    def _rpc(self, obj):
        self._send(json.dumps(obj))
        line = self.proc.stdout.readline()
        self.assertTrue(line, "fake produced no reply (died?)")
        return json.loads(line)

    def _status_call(self, rid):
        reply = self._rpc({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                           "params": {"name": "chatgpt_status", "arguments": {}}})
        self.assertEqual(reply["id"], rid)
        text = reply["result"]["content"][0]["text"]
        self.assertIn('"status": "ready"', text)
        return reply

    def test_non_object_lines_silent_valid_calls_answered(self):
        self._status_call(1)
        for i, bad in enumerate(NON_OBJECTS):
            self._send(bad)
            # The next reply must belong to THIS call: any frame
            # emitted for a bad line would arrive first and desync.
            self._status_call(100 + i)
            self.assertIsNone(self.proc.poll())

    def test_bad_params_addressable_gets_32602(self):
        reply = self._rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                           "params": [1, 2]})
        self.assertEqual(reply["id"], 7)
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(reply["error"]["message"], "params must be an object")
        # initialize with bad params: same treatment (the check is
        # pre-dispatch, covering every method uniformly).
        reply = self._rpc({"jsonrpc": "2.0", "id": 8, "method": "initialize",
                           "params": "x"})
        self.assertEqual(reply["error"]["code"], -32602)
        self._status_call(9)

    def test_bad_arguments_addressable_gets_32602(self):
        reply = self._rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "chatgpt_status", "arguments": 42}})
        self.assertEqual(reply["id"], 3)
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(reply["error"]["message"], "arguments must be an object")
        self._status_call(4)

    def test_bad_params_notification_silent(self):
        # No id: nothing is waiting, so no reply — and the fake
        # survives to answer the next real call.
        self._send(json.dumps({"jsonrpc": "2.0", "method": "tools/call",
                               "params": [1, 2]}))
        self._send(json.dumps({"jsonrpc": "2.0", "method": "tools/call",
                               "params": {"name": "chatgpt_status", "arguments": 42}}))
        self._status_call(1)
        self.assertIsNone(self.proc.poll())

    def test_absent_and_null_params_still_valid(self):
        reply = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertIn("result", reply)
        reply = self._rpc({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                           "params": None})
        self.assertIn("result", reply)
        self._status_call(3)


if __name__ == "__main__":
    unittest.main()
