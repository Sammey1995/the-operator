#!/usr/bin/env python3
"""Fake resident Gemini worker daemon for offline tests: serves the
fake session over a Unix socket with the REAL worker's daemon semantics
(one request per connection; 'close' is a no-op; 'shutdown' exits).
The ask result carries a per-process counter (FAKE BROWSER ANSWER #n)
so a test can prove two engine instances were served by the SAME daemon
process — the persistence property the daemon exists for.

Usage: fake_gemini_daemon.py [signedin|totp] --serve-socket PATH

CONTRACT — impersonates the daemon serving loop of the real worker,
operator/switchboard/gemini_web_worker.py:_serve_socket (and its
dispatch() op set, which this file's dispatch mirrors op-for-op).
Wire protocol: one JSON request per connection, terminated by a
newline; one JSON reply per request, {"id": ..., "ok": True,
"result": ...} or {"id": ..., "ok": False, "error": <str, <=500
chars>} — the same envelope the real worker's _reply builds.

LIFECYCLE / STATE: single process, single session, connections served
sequentially (the real daemon is likewise one-threaded per
connection). `ask_count` is mutable state retained across connections
for the process's whole life — that retention is the point (see
above). 'close' is idempotent in effect (a no-op; the process and
session survive any number of them); only 'shutdown' exits, and the
socket file is unlinked on the way out.

FAILURE CONTRACT: a dispatch exception becomes an ok:False reply with
the message truncated to 500 chars — it never kills the daemon,
mirroring the real loop's report-and-keep-serving guard. An empty
connection (client vanished before sending) is skipped silently,
also mirroring the real loop. A MALFORMED request line (unparseable
JSON or invalid UTF-8), a valid-JSON NON-OBJECT line ([1,2], 42,
null, ...), or a connection reset mid-request is dropped SILENTLY:
the connection closes with no reply frame at all, and the daemon
keeps serving with its session and ask_count untouched, mirroring
the read+parse guard in gemini_web_worker.py:_serve_socket (the
non-object class joined the guard in FIX-033, Dec 15, 2026 — the
real daemon's door check — and this fake widened in the same change,
per the terms its guard comment used to state). Parse failures get
silence; only dispatch failures get the ok:False envelope — that
asymmetry is deliberate in production and is part of this fake's
contract.

NOT simulated: the real daemon's graceful browser close on shutdown
(there is no browser; shutdown here just breaks the loop), its
lifecycle JSONL logging, cookie fingerprints, socket permissions
(chmod 0600), the request-size cap, and send-failure swallowing for
dead clients. The op set is also frozen at the common subset — newer
real ops (answer_diagnostics, fingerprints, ...) are absent, so a
test needing one cannot be written against this fake.
"""

import json
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from fake_gemini_web import (  # noqa: E402
    FakeGeminiSession,
    FakeLoginPage,
    script_identifier_password_method_code,
)

argv = sys.argv[1:]
sock_path = None
if "--serve-socket" in argv:
    sock_path = argv[argv.index("--serve-socket") + 1]
mode = next((a for a in argv if not a.startswith("--") and a != sock_path), "signedin")
if not sock_path:
    print("fake daemon: --serve-socket is required", file=sys.stderr)
    sys.exit(2)

if mode == "totp":
    page = FakeLoginPage(script_identifier_password_method_code())
    session = FakeGeminiSession(signed_in=False, login_page=page)
else:
    session = FakeGeminiSession(signed_in=True)

ask_count = 0


def dispatch(req):
    # Session ops only. 'close'/'shutdown' are deliberately NOT here:
    # in the real worker they are handled by the serving loops, not by
    # _Worker.dispatch, because they are connection/process lifecycle,
    # not session ops — routing them through dispatch would give them
    # session semantics (and, for the daemon, would end the session on
    # a client's disconnect). Keep the split when adding ops.
    global ask_count
    op = req.get("op")
    if op == "open":
        session.open()
        return True
    if op == "signed_in":
        return bool(session.signed_in())
    if op == "ask":
        session.ask(req.get("prompt", ""), timeout_s=int(req.get("timeout_s", 300)))
        # The counter increments ONLY on ask, and the numbered answer
        # replaces the session's own answer text: the number is the
        # same-process persistence proof (a fresh process would
        # restart at #1), so it must advance exactly when — and only
        # when — an ask is served by this process.
        ask_count += 1
        return f"FAKE BROWSER ANSWER #{ask_count}"
    if op == "page_url":
        return session.login_page().url()
    if op == "page_text":
        return session.login_page().text()
    if op == "page_click":
        return bool(session.login_page().click_button(*req.get("labels", [])))
    if op == "page_click_point":
        return bool(session.login_page().click_text_at_point(req.get("label", "")))
    if op == "page_fill":
        return bool(session.login_page().fill_field(req.get("kind", ""), req.get("value", "")))
    if op == "page_submit":
        return bool(session.login_page().submit())
    if op == "page_wait":
        session.login_page().wait(req.get("ms", 1000))
        return True
    raise ValueError(f"unknown op: {op}")


# Remove a stale socket file left by a previous fake daemon: bind()
# would fail with EADDRINUSE on the leftover file even though no process
# is listening on it anymore.
if os.path.exists(sock_path):
    os.unlink(sock_path)
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(8)
try:
    while True:
        conn, _ = srv.accept()
        with conn:
            # The read + parse are guarded as ONE block, mirroring
            # the per-connection guard in the real daemon's
            # _serve_socket (gemini_web_worker.py): a malformed
            # request line (unparseable JSON, invalid UTF-8) or a
            # client that resets the connection mid-request (recv
            # raising ConnectionResetError) must drop THIS
            # connection silently and leave the daemon serving —
            # never propagate into the finally below, which closes
            # the listener and unlinks the socket file, i.e. kills
            # the fake and its session. No reply is sent on this
            # path: in production the ok:False envelope is
            # dispatch-only, and parse failures get silence.
            #
            # The guard covers read + decode + parse + the FIX-033
            # door check below, and nothing after them: the req.get
            # extraction stays outside, now safe BY CONSTRUCTION —
            # past the door check, req is guaranteed a dict. History
            # (FIX-032 → FIX-033): this guard originally stopped at
            # the parse because production's own req.get("op") sat
            # outside its guard too, and a valid-JSON non-object line
            # killed the real daemon and this fake identically —
            # widening the fake first would have been a reversed
            # divergence. FIX-033 (Dec 15, 2026) fixed production's
            # placement (door check in both transports), and this
            # fake widened in the same change, as the old comment
            # promised. Keep the two placements in step: if the real
            # guard's shape changes again, this one follows it.
            try:
                # Read-until-newline framing: one request per
                # connection, but a request may arrive split across
                # recv chunks, so the bytes are reassembled BEFORE
                # parsing — parsing a partial chunk would fail on
                # exactly the large requests most worth testing.
                # Mirrors the real daemon's _read_line in
                # gemini_web_worker.py.
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    continue
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                # The door check (FIX-033): a parsed value that is
                # not an object is a parse-class failure — no op, no
                # id — so it takes the silent-drop path via this
                # guard's except, exactly as the real daemon's door
                # check routes it. Raising here (rather than a
                # separate branch) keeps ONE bad-frame path in this
                # fake, mirroring the real loop's single guard.
                if not isinstance(req, dict):
                    raise ValueError("non-object request frame")
            except Exception:  # noqa: BLE001 - drop the connection, keep serving (see above)
                continue
            rid = req.get("id")
            op = req.get("op")
            if op in ("close", "shutdown"):
                # THE daemon/worker asymmetry, verified against
                # production (Dec 15, 2026): in the real daemon
                # (gemini_web_worker.py:_serve_socket) 'close' is
                # acked and the process CONTINUES — a panel process
                # finishing must not end the resident session, which
                # is the daemon's whole reason to exist — and only
                # 'shutdown' exits. The stdio worker is the opposite:
                # its 'close' ends the process (see
                # fake_gemini_worker.py). Do not "align" the two
                # fakes; the contrast IS the contract, and the
                # persistence tests depend on it.
                conn.sendall(json.dumps({"id": rid, "ok": True, "result": True}).encode() + b"\n")
                if op == "shutdown":
                    break
                continue
            try:
                result = dispatch(req)
                conn.sendall(json.dumps({"id": rid, "ok": True, "result": result}).encode() + b"\n")
            except Exception as exc:  # noqa: BLE001
                # Error envelope: str(exc) truncated to 500 chars,
                # mirroring the real worker's _reply — a browser
                # exception can carry a whole page dump, and the reply
                # is a protocol frame the caller must parse, not a
                # log. The daemon keeps serving after sending it.
                conn.sendall(json.dumps({"id": rid, "ok": False, "error": str(exc)[:500]}).encode() + b"\n")
finally:
    srv.close()
    if os.path.exists(sock_path):
        os.unlink(sock_path)
