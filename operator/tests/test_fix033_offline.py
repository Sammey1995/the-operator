#!/usr/bin/env python3
"""Offline tests for FIX-033 (Dec 15, 2026): the real Gemini worker
daemon/worker must survive a request line that is valid JSON but not
an object ([1,2], 42, null, "string", true).

Before the fix, both production transports died on such a line, by
different mechanisms: on the socket path, req.get("op") sat outside
the read+parse guard, so the AttributeError escaped the accept loop,
the finally closed the listener and unlinked the socket file, and the
resident daemon (and its browser session) died; on the stdio path,
the error handler's own _reply() re-raised on req.get("id") inside
the handler and killed the worker. The fix is an isinstance(req, dict)
door check immediately after each loop's parse — a non-object frame
is a parse-class failure and takes the parse-failure path (silent
drop) — plus a hardened _reply and the _LifecycleLog rider (a parsed
line that is not a dict is skipped like an unparseable one).

The paired fake-side battery lives here too: the FIX-032 fakes widen
in the same change as production (fake_gemini_daemon.py,
fake_gemini_worker.py), and these tests pin that both fakes now drop
non-object lines silently and keep serving.

Run:  python3 -m unittest operator.tests.test_fix033_offline
or:   python3 operator/tests/test_fix033_offline.py
"""

import io
import json
import os
import socket as socket_mod
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (see
# test_offline.py's identical note).
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402  (shim)
import the_operator.switchboard.gemini_web_worker as gww  # noqa: E402

NON_OBJECTS = [b"[1,2]", b"42", b"null", b'"string"', b"true"]


def _connect_when_listening(path, deadline_s=10):
    # Same bind/listen-gap retry as GeminiWorkerDaemonRobustnessTests:
    # the socket FILE appears at bind(), a moment before listen(); a
    # connect() landing in that window is refused even though the
    # daemon is healthy. Retry until the deadline; a daemon that never
    # comes up re-raises the last refusal and the test fails.
    deadline = time.time() + deadline_s
    while True:
        sock = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
        try:
            sock.connect(path)
            return sock
        except OSError:
            sock.close()
            if time.time() >= deadline:
                raise
            time.sleep(0.025)


def _read_reply_line(sock):
    buf = b""
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\n", 1)[0]


class _StubSession:
    """Minimal session for the real serving loops: only the ops the
    batteries use. close() returns a status dict like the real one."""

    def open(self):
        return None

    def signed_in(self):
        return True

    def close(self):
        return {"released": True, "waited_s": 0.0, "remaining_pids": []}


class RealSocketNonObjectTests(unittest.TestCase):
    """The five non-object inputs against the REAL _serve_socket:
    each is dropped silently (zero reply bytes, connection closed),
    and the daemon — listener, socket file, session — keeps serving.
    Before the fix the FIRST input killed the daemon thread."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="fix033-sock-")
        self.sock_path = os.path.join(self._tmp, "gw.sock")
        holder = gww._SessionHolder(_StubSession())
        self.thread = threading.Thread(
            target=gww._serve_socket, args=(holder, self.sock_path), daemon=True)
        self.thread.start()

    def tearDown(self):
        try:
            stop = _connect_when_listening(self.sock_path)
            stop.settimeout(10)
            stop.sendall(b'{"id": 99, "op": "shutdown"}\n')
            stop.recv(4096)
            stop.close()
        except OSError:
            pass
        self.thread.join(timeout=10)

    def _roundtrip(self, payload):
        conn = _connect_when_listening(self.sock_path)
        conn.settimeout(10)
        conn.sendall(payload + b"\n")
        data = b""
        try:
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
                if b"\n" in data:
                    break
        finally:
            conn.close()
        return data

    def test_non_object_frames_dropped_silently_daemon_survives(self):
        for payload in NON_OBJECTS:
            data = self._roundtrip(payload)
            # Silent drop: the connection closes having sent ZERO
            # reply bytes — the parse-failure observable, unchanged.
            self.assertEqual(data, b"", f"non-object frame {payload!r} got a reply")
            self.assertTrue(os.path.exists(self.sock_path))
            self.assertTrue(self.thread.is_alive())
        # Still serving: a valid request gets its normal ok reply.
        reply = json.loads(self._roundtrip(b'{"id": 2, "op": "open"}'))
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"])

    def test_close_still_acked_and_daemon_survives_after_battery(self):
        # The door check must not swallow close/shutdown handling:
        # both are dict frames and pass the check untouched. 'close'
        # after the bad battery is acked and the daemon survives it
        # (daemon-mode close is a no-op by design).
        for payload in NON_OBJECTS:
            self.assertEqual(self._roundtrip(payload), b"")
        reply = json.loads(self._roundtrip(b'{"id": 5, "op": "close"}'))
        self.assertTrue(reply["ok"])
        reply = json.loads(self._roundtrip(b'{"id": 6, "op": "open"}'))
        self.assertTrue(reply["ok"])
        self.assertTrue(self.thread.is_alive())


class RealStdioNonObjectTests(unittest.TestCase):
    """The five non-object lines against the REAL _serve_stdio, fed
    in-process with a stub session: no line produces a reply, the
    valid request after them is answered, and the loop returns 0 at
    EOF. Before the fix the first line killed the loop — via _reply
    re-raising inside the error handler, not at the .get site."""

    def test_non_object_lines_skipped_valid_request_answered(self):
        holder = gww._SessionHolder(_StubSession())
        lines = [p.decode() for p in NON_OBJECTS]
        lines.append('{"id": 7, "op": "open"}')
        fake_stdin = io.StringIO("\n".join(lines) + "\n")
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", fake_stdin), \
                mock.patch.object(sys, "stdout", out):
            rc = gww._serve_stdio(holder)
        self.assertEqual(rc, 0)
        replies = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["id"], 7)
        self.assertTrue(replies[0]["ok"])

    def test_reply_tolerates_non_dict_req(self):
        # _reply hardened (FIX-033, Neon): a non-dict req must not
        # re-raise inside an error handler; the id degrades to None.
        frame = gww._reply([1, 2], False, "boom")
        self.assertIsNone(frame["id"])
        self.assertFalse(frame["ok"])
        frame = gww._reply(None, True, 1)
        self.assertIsNone(frame["id"])
        self.assertTrue(frame["ok"])


class LifecycleLogRiderTests(unittest.TestCase):
    """The _LifecycleLog.last_record rider: a tail line that parses
    to a non-dict is skipped exactly like an unparseable line, so the
    caller (_assess_previous_exit) always gets a dict or None."""

    def _log_with(self, lines):
        tmp = tempfile.mkdtemp(prefix="fix033-lifecycle-")
        path = os.path.join(tmp, "worker-lifecycle.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
        return gww._LifecycleLog(path)

    def test_non_dict_tail_line_skipped(self):
        log = self._log_with([
            json.dumps({"kind": "browser_close", "planned": True}),
            "42",
        ])
        last = log.last_record()
        self.assertIsInstance(last, dict)
        self.assertEqual(last["kind"], "browser_close")

    def test_only_non_dict_lines_returns_none(self):
        log = self._log_with(["42", "[1,2]", "not json {"])
        self.assertIsNone(log.last_record())

    def test_assess_previous_exit_survives_non_dict_tail(self):
        tmp = tempfile.mkdtemp(prefix="fix033-assess-")
        path = os.path.join(tmp, "worker-lifecycle.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": "worker_start"}) + "\n")
            fh.write("42\n")
        lifecycle = gww._LifecycleLog(path)
        assessment = gww._assess_previous_exit(lifecycle, tmp)
        # The dict record under the junk line is what classifies:
        # a bare worker_start = unrecorded presumed kill.
        self.assertEqual(assessment["prev_exit"], "unrecorded_presumed_killed")


class FakeDaemonNonObjectTests(unittest.TestCase):
    """The coupled widening, fake side: fake_gemini_daemon.py drops
    non-object lines silently and keeps serving with its ask counter
    continuing — the same observable the real daemon now has."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="fix033-fake-daemon-")
        self.sock_path = os.path.join(self._tmp, "worker.sock")
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "fake_gemini_daemon.py"),
             "signedin", "--serve-socket", self.sock_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self._stop)

    def _stop(self):
        try:
            conn = _connect_when_listening(self.sock_path)
            conn.settimeout(5)
            conn.sendall(b'{"id": 1, "op": "shutdown"}\n')
            conn.recv(4096)
            conn.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def _roundtrip_raw(self, payload):
        conn = _connect_when_listening(self.sock_path)
        try:
            conn.settimeout(10)
            conn.sendall(payload + b"\n")
            data = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    return data
                data += chunk
                if b"\n" in data:
                    return data
        finally:
            conn.close()

    def test_non_object_lines_dropped_counter_continues(self):
        reply = json.loads(self._roundtrip_raw(b'{"id": 1, "op": "ask", "prompt": "one?"}'))
        self.assertIn("#1", reply["result"])
        for payload in NON_OBJECTS:
            self.assertEqual(self._roundtrip_raw(payload), b"")
            self.assertTrue(os.path.exists(self.sock_path))
        reply = json.loads(self._roundtrip_raw(b'{"id": 2, "op": "ask", "prompt": "two?"}'))
        self.assertIn("#2", reply["result"])  # same process, same session


class FakeWorkerNonObjectTests(unittest.TestCase):
    """fake_gemini_worker.py (stdio fake): non-object lines skipped
    silently, a valid request after them answered, 'close' still
    ends the process with its ack."""

    def test_non_object_lines_skipped_valid_answered(self):
        proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "fake_gemini_worker.py"), "signedin"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            lines = [p.decode() for p in NON_OBJECTS]
            lines.append('{"id": 3, "op": "signed_in"}')
            lines.append('{"id": 4, "op": "close"}')
            out, _ = proc.communicate("\n".join(lines) + "\n", timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
        replies = [json.loads(l) for l in out.splitlines() if l.strip()]
        self.assertEqual([r["id"] for r in replies], [3, 4])
        self.assertTrue(all(r["ok"] for r in replies))
        self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
