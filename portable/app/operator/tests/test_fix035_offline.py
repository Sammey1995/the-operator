#!/usr/bin/env python3
"""Offline tests for FIX-035 (Dec 15, 2026): the panel's own MCP
serve() loop (operator/panel.py) must survive wrong-shaped frames.

Before the fix, serve() had no door check and no try/finally: a
client frame that was valid JSON but not an object raised
AttributeError at msg.get("method"), escaped the loop, skipped
panel.close(), and exited the process — all eight tools and every
in-flight call gone on one wrong-shaped line. A truthy non-dict
params killed it the same way at the branch sites.

The corrected discipline pinned here (FIX-035 as corrected by the
Neon High review):
- non-object frame -> silent drop (this loop's parse-failure path),
  one unified-format line in the panel log;
- params absent/null -> {}; params present but non-dict -> -32602
  "params must be an object" on an addressable frame (NEVER coerced
  to {} — coercion silently let a garbage initialize succeed — and
  never silently dropped, which would strand the waiting client);
  on a notification (no id) -> log + drop;
- non-string method on an addressable frame -> -32600;
- stdin EOF -> panel.close() ran and the process exits 0 (the
  try/finally keeps the orderly close on every path).

The harness drives the REAL panel.py serve as a subprocess, like
McpServeTests in test_offline.py. Interleaving is the assertion:
each bad line is followed by an id'd ping, and the next frame read
must be that ping's reply — any reply produced by a bad line would
desync the id sequence and fail the test.

Run:  python3 operator/tests/test_fix035_offline.py
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (see
# test_offline.py's identical note).
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from test_offline import EMPTY_CONF, fake_config  # noqa: E402

NON_OBJECTS = ["[1,2]", "42", "null", '"string"', "true"]


class ServeNonObjectTests(unittest.TestCase):
    def setUp(self):
        cfg = fake_config()
        fd, self._cfg_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            json.dump(cfg, fh)
        # The panel log is where dropped frames are recorded: point
        # it at a temp file so the battery can assert on it, and run
        # verbose so serve()'s stderr is diagnosable on failure.
        fd, self._log_path = tempfile.mkstemp(suffix=".log")
        os.close(fd)
        env = dict(os.environ)
        env["PANEL_CONFIG"] = self._cfg_path
        env["PANEL_CREDENTIALS"] = EMPTY_CONF
        env["PANEL_LOG_FILE"] = self._log_path
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(REPO, "panel.py"), "serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, env=env)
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
        self.assertTrue(line, "serve process produced no reply (died?)")
        return json.loads(line)

    def _ping(self, rid):
        reply = self._rpc({"jsonrpc": "2.0", "id": rid, "method": "ping"})
        self.assertEqual(reply["id"], rid)
        self.assertEqual(reply["result"], {})

    def test_handshake_still_works(self):
        init = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "the-operator")
        tools = self._rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertEqual(len(tools["result"]["tools"]), 8)

    def test_non_object_frames_dropped_silently_loop_survives(self):
        self._ping(1)
        for i, bad in enumerate(NON_OBJECTS):
            self._send(bad)
            # The very next frame must be THIS ping's reply: a reply
            # to the bad line would arrive first and desync the id.
            self._ping(100 + i)
            self.assertIsNone(self.proc.poll())
        # A full handshake still completes after the battery.
        init = self._rpc({"jsonrpc": "2.0", "id": 200, "method": "initialize",
                          "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")

    def test_dropped_frames_logged_in_unified_format(self):
        for bad in NON_OBJECTS:
            self._send(bad)
        self._ping(1)  # ordering: log lines land before the reply is read
        with open(self._log_path, encoding="utf-8") as fh:
            log_text = fh.read()
        self.assertEqual(log_text.count("dropped non-object frame"), 5)
        self.assertIn("type=list", log_text)
        self.assertIn("type=NoneType", log_text)
        self.assertIn("preview='[1,2]'", log_text)

    def test_bad_params_get_32602_never_coerced_never_dropped(self):
        # initialize with truthy non-dict params: -32602, NOT a
        # successful initialize with defaults (the overturned
        # coercion) and NOT silence (the client is addressable).
        reply = self._rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": [1, 2]})
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(reply["error"]["message"], "params must be an object")
        # tools/call with scalar params: same treatment.
        reply = self._rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": "x"})
        self.assertEqual(reply["error"]["code"], -32602)
        # Absent params remain valid: initialize answers with the
        # default protocolVersion, ping answers.
        reply = self._rpc({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")
        self._ping(4)
        self.assertIsNone(self.proc.poll())

    def test_bad_params_notification_logged_and_dropped(self):
        # No id -> nothing is waiting -> no reply; the loop survives
        # and the drop is in the log.
        self._send(json.dumps({"jsonrpc": "2.0", "method": "tools/call",
                               "params": [1, 2]}))
        self._ping(1)
        with open(self._log_path, encoding="utf-8") as fh:
            self.assertIn("dropped notification with non-object params",
                          fh.read())

    def test_non_string_method_gets_32600(self):
        reply = self._rpc({"jsonrpc": "2.0", "id": 1, "method": []})
        self.assertEqual(reply["error"]["code"], -32600)
        self._ping(2)
        self.assertIsNone(self.proc.poll())

    def test_eof_exits_zero_close_ran(self):
        self._ping(1)
        self.proc.stdin.close()
        rc = self.proc.wait(timeout=10)
        # Exit 0 is the orderly path: EOF ended the loop and the
        # finally ran panel.close(). Before the fix, the battery
        # tests above died mid-loop; this pins that the NORMAL path
        # is unchanged (one close, clean exit).
        self.assertEqual(rc, 0)
        with open(self._log_path, encoding="utf-8") as fh:
            self.assertIn("MCP serve exiting", fh.read())


if __name__ == "__main__":
    unittest.main()
