"""Minimal MCP stdio client (newline-delimited JSON-RPC 2.0).

Used by The Operator's operator to talk to the ChatGPT and Perplexity MCP
servers, which it starts as managed subprocesses. No third-party packages:
this must run anywhere Python 3 runs (Linux, Windows, Termux/proot).
"""

import json
import subprocess
import sys
import threading
import time

from .rpc_frames import valid_id as _shared_valid_id
from .rpc_frames import validate_frame


def _valid_rpc_id(mid):
    # FIX-036 (Dec 15, 2026): a JSON-RPC id is valid iff it is a string
    # or an integer — with Python's bool explicitly excluded, because
    # isinstance(True, int) is True and True == 1 / hash(True) ==
    # hash(1): a server frame carrying "id": true would otherwise pop
    # and silently corrupt pending request 1 (same trap for False/0
    # and 1.0/1). This is an ALLOWLIST, not a blocklist: dict/list ids
    # (the unhashable members of the invalid set) are merely the ones
    # that used to raise; the bool/float members are the ones that
    # used to MISDELIVER. Anything present-but-invalid is dropped by
    # the read loop; None never reaches this check (it is the
    # notification path, handled before it).
    return _shared_valid_id(mid)  # one copy: operator/rpc_frames.py


class McpError(Exception):
    pass


class McpTimeout(McpError):
    pass


class McpClient:
    def __init__(self, command, cwd=None, env=None, log=None, name="mcp"):
        self.command = command
        self.cwd = cwd
        self.env = env
        self.log = log or (lambda msg: None)
        self.name = name
        self.proc = None
        self._next_id = 1
        self._pending = {}
        self._lock = threading.Lock()
        self._reader = None
        self._stderr_thread = None
        # Bad-frame log rate-limiter state (FIX-036): only the reader
        # thread ever touches these (via _log_bad_frame), so they
        # need no lock.
        self._bad_frames = 0
        self._bad_frame_last_log = 0.0

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        if self.proc and self.proc.poll() is None:
            # FIX-036: a live process is not enough. If the reader
            # thread died under a live server (the pre-fix zombie
            # state: alive() still True, start() no-oping, every
            # request burning its full 120–300 s timeout), restart
            # the reader on the same process rather than no-oping
            # over the dead one. The stderr drain gets no such check:
            # its death costs diagnostics, not liveness.
            if self._reader is not None and self._reader.is_alive():
                return
            self.log(f"[{self.name}] reader thread was dead under a live server; restarting it")
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()
            return
        self.log(f"[{self.name}] starting: {' '.join(self.command)}")
        self.proc = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            # Line buffering (only meaningful in text mode): the
            # protocol is one JSON object per line, so a request must
            # reach the server when its newline is written — with block
            # buffering a small request could sit in our buffer while
            # both sides wait on each other.
            bufsize=1,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True)
        self._stderr_thread.start()

    def stop(self):
        proc, self.proc = self.proc, None
        if not proc:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        # Fail every in-flight request explicitly: without this, a
        # caller whose server just died would sit out its full request
        # timeout waiting for a reply that can never arrive.
        with self._lock:
            pending, self._pending = self._pending, {}
        for entry in pending.values():
            entry["error"] = McpError("server stopped")
            entry["event"].set()

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    # -- plumbing ----------------------------------------------------------
    def _stderr_loop(self):
        # Drain stderr continuously on its own thread: the child writes
        # diagnostics there, and an unread pipe fills up — a server whose
        # stderr buffer is full blocks on its next log line and then
        # looks hung to every caller, so draining is liveness, not tidiness.
        try:
            for line in self.proc.stderr:
                self.log(f"[{self.name} stderr] {line.rstrip()}")
        except Exception:
            pass

    def _log_bad_frame(self, reason, raw, type_name):
        # The unified bad-frame log (FIX-036, combined pass): reason,
        # parsed type, byte length, escaped preview — the RAW line is
        # sliced BEFORE ascii() escapes it, never str()/repr() of the
        # parsed value (a huge frame must not materialize a full repr;
        # control characters must not forge log lines). Rate-limited
        # (Neon): a broken or hostile server must not turn the drop
        # path into a log flood — the first 10 bad frames log in
        # full, afterwards a line lands every 100th bad frame or
        # every 60 s, and every logged line carries the running
        # total, so the periodic line IS the summary count.
        self._bad_frames += 1
        now = time.monotonic()
        if (self._bad_frames <= 10 or self._bad_frames % 100 == 0
                or now - self._bad_frame_last_log >= 60):
            self._bad_frame_last_log = now
            self.log(f"[{self.name}] dropped {reason} frame "
                     f"(total={self._bad_frames}, type={type_name}, "
                     f"bytes={len(raw.encode('utf-8', 'replace'))}, "
                     f"preview={ascii(raw[:160])})")

    def _read_loop(self):
        # eof_reached separates this loop's two ways out (FIX-036):
        # the for loop ending normally means the server really closed
        # stdout; ANY other exit means the reader died while the
        # server may still be alive. Before the fix there was no
        # separation — one outer `except Exception: pass` swallowed
        # every death into the EOF epilogue, so a single bad frame
        # mass-failed every pending call with the FALSE error "server
        # closed stdout", and the client then sat zombie (reader dead,
        # alive() True, start() no-oping, every later request burning
        # its full timeout). The epilogue below now reports the real
        # cause, and start() restarts a dead reader.
        eof_reached = False
        try:
            for line in self.proc.stdout:
                # Per-line guard (FIX-036): no single line — however
                # malformed, and whatever an unforeseen handler bug
                # does with it — may kill the reader thread. The
                # bad-frame drops inside are the known shapes; this
                # except is the net under all of them, logging through
                # the same rate-limited path and CONTINUING the loop.
                try:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        self._log_bad_frame("non-JSON", line, "unparseable")
                        continue
                    # The door check: past this point the loop assumes
                    # msg is a dict. A non-object frame ([1,2], 42,
                    # null, ...) carries no id, so it provably cannot
                    # complete any pending call — completion is keyed
                    # solely by id — and dropping it strands nothing;
                    # letting it reach msg.get used to raise into the
                    # old outer handler, end the loop, and mass-fail
                    # every pending call under the false EOF cause.
                    frame = validate_frame(msg, kind="reply")
                    if frame["reason"] == "non_object":
                        self._log_bad_frame("non-object", line, type(msg).__name__)
                        continue
                    mid = msg.get("id")
                    if mid is None:
                        # A message with no id is a notification (or a
                        # server-initiated message): JSON-RPC gives it no
                        # reply slot, so there is no pending caller to wake
                        # — dropping it here is the protocol, not data loss.
                        continue
                    # The id allowlist (see _valid_rpc_id): unhashable
                    # ids (dict/list) raised TypeError in the pending
                    # pop below — the same loop death by a sibling
                    # shape — and bool/float ids are hashable but
                    # COLLIDE with the client's own integer ids
                    # (True == 1, 1.0 == 1) and would pop and corrupt
                    # a live request. Both classes drop here. An id
                    # that passes the allowlist but matches nothing
                    # pending keeps the unknown-id drop below.
                    if frame["reason"] == "bad_id":
                        self._log_bad_frame("bad-id", line, type(mid).__name__)
                        continue
                    with self._lock:
                        entry = self._pending.pop(mid, None)
                    if entry is None:
                        # A reply for an id nobody is waiting on (typically a
                        # late reply to a request that already timed out and
                        # was removed): there is no caller left to deliver it
                        # to, and inventing one would corrupt a later request.
                        continue
                    if "error" in msg:
                        entry["error"] = McpError(json.dumps(msg["error"])[:500])
                    else:
                        entry["result"] = msg.get("result")
                    entry["event"].set()
                except Exception as exc:  # noqa: BLE001 - one line must never kill the reader (see above)
                    self._log_bad_frame(f"line-error {type(exc).__name__}", line, type(exc).__name__)
                    continue
            eof_reached = True
        except Exception:
            pass
        # Fail everything still pending — with the error that matches
        # what actually happened (FIX-036): "server closed stdout"
        # only when stdout really closed; an abnormal reader exit
        # names itself, so the next diagnosis starts from the truth
        # instead of from a dead server that never died.
        with self._lock:
            pending, self._pending = self._pending, {}
        cause = McpError("server closed stdout") if eof_reached else McpError(
            "reader loop stopped unexpectedly (server may still be running)")
        for entry in pending.values():
            entry["error"] = cause
            entry["event"].set()

    def _send(self, obj):
        if not self.alive():
            raise McpError(f"{self.name} server is not running")
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None, timeout=120):
        self.start()
        # Register the pending entry BEFORE sending: a fast server can
        # reply within the gap, and the reader thread drops replies
        # with no pending entry — registering after the send would
        # race the reply and lose a perfectly good answer.
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            entry = {"event": threading.Event(), "result": None, "error": None}
            self._pending[rid] = entry
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        except Exception as exc:
            with self._lock:
                self._pending.pop(rid, None)
            raise McpError(f"send failed: {exc}") from exc
        if not entry["event"].wait(timeout):
            with self._lock:
                self._pending.pop(rid, None)
            raise McpTimeout(f"timeout after {timeout}s waiting for {method}")
        if entry["error"] is not None:
            raise entry["error"]
        return entry["result"]

    def notify(self, method, params=None):
        # Notifications are fire-and-forget by protocol (no reply is
        # ever coming), so a dead pipe here must not fail the caller —
        # e.g. initialize() has already succeeded by the time it sends
        # notifications/initialized.
        try:
            self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})
        except Exception:
            pass

    def initialize(self, timeout=60):
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "the-operator", "version": "1.0.0"},
            },
            timeout=timeout,
        )
        self.notify("notifications/initialized")
        return result

    def call_tool(self, tool, arguments, timeout=300):
        result = self.request(
            "tools/call", {"name": tool, "arguments": arguments}, timeout=timeout
        )
        return tool_text(result), result


def tool_text(result):
    """Extract the concatenated text content from an MCP tools/call result."""
    if not isinstance(result, dict):
        return "" if result is None else str(result)
    content = result.get("content")
    if not isinstance(content, list):
        return json.dumps(result)
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(item.get("text", ""))
    return "\n".join(parts)


def wait_until(predicate, timeout_s, interval=0.25):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    # One last check after the deadline rather than a bare False: the
    # predicate may have turned true during the final sleep, and
    # reporting failure then would be a timing technicality, not a fact.
    return predicate()
