#!/usr/bin/env python3
"""Fake Gemini web worker for offline tests: speaks the exact JSON-lines
protocol of operator/switchboard/gemini_web_worker.py, backed by the scripted
fakes in fake_gemini_web.py. Usage: fake_gemini_worker.py [signedin|totp]

CONTRACT — impersonates the real worker's STDIO serving loop,
operator/switchboard/gemini_web_worker.py:_serve_stdio (op semantics
from its _Worker.dispatch). Wire protocol: one JSON request per stdin
line; one JSON reply per request on stdout, {"id": ..., "ok": True,
"result": ...} or {"id": ..., "ok": False, "error": <str, <=500
chars>} — the real worker's _reply envelope.

LIFECYCLE / STATE: one process serves ONE session over one pipe, in
request order, until 'close' or stdin EOF. The session is stateful
across requests (the login page's script advances), exactly like the
real session-scoped worker. 'close' is single-use and terminal: it
acks, then the process exits — the opposite of the daemon fake (see
the 'close' branch below).

FAILURE CONTRACT: a garbled line — and, since FIX-033 (Dec 15,
2026), a valid-JSON non-object line ([1,2], 42, null, ...), which
the real stdio loop's door check puts in the same parse-failure
class — is skipped silently, and an op exception becomes an
ok:False reply; neither kills the loop. Only 'close'/EOF ends the
process.

NOT simulated: the graceful browser close behind the real 'close'
(full-exit wait + profile-release verification — there is no
browser), the lifecycle JSONL log, the newer real ops
(answer_diagnostics, fingerprints, ...), and the daemon transport —
that is fake_gemini_daemon.py's half of the pair.
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from fake_gemini_web import (  # noqa: E402
    FakeGeminiSession,
    FakeLoginPage,
    script_identifier_password_method_code,
)

mode = sys.argv[1] if len(sys.argv) > 1 else "signedin"
if mode == "totp":
    page = FakeLoginPage(script_identifier_password_method_code())
    session = FakeGeminiSession(signed_in=False, login_page=page)
else:
    session = FakeGeminiSession(signed_in=True)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        req = json.loads(line)
    except ValueError:
        # Mirror the real worker: a garbled line is skipped, never fatal —
        # the protocol stream must survive one bad frame.
        continue
    # The door check (FIX-033, Dec 15, 2026), mirroring the real stdio
    # loop's identical line after its parse guard: a line that parses
    # but is not an object has no op and no id, so it belongs to the
    # parse-failure class and is skipped silently. Before production
    # got the check, this fake deliberately lacked it too — the real
    # worker died on such a line (its error handler's _reply
    # re-raised), and a fake more robust than its subject would have
    # been a reversed divergence. Production widened in FIX-033; this
    # fake widened in the same change. Past this line req is a dict.
    if not isinstance(req, dict):
        continue
    rid = req.get("id")
    op = req.get("op")
    try:
        if op == "open":
            session.open()
            result = True
        elif op == "signed_in":
            result = bool(session.signed_in())
        elif op == "ask":
            result = session.ask(req.get("prompt", ""), timeout_s=int(req.get("timeout_s", 300)))
        elif op == "page_url":
            result = session.login_page().url()
        elif op == "page_text":
            result = session.login_page().text()
        elif op == "page_click":
            result = bool(session.login_page().click_button(*req.get("labels", [])))
        elif op == "page_click_point":
            result = bool(session.login_page().click_text_at_point(req.get("label", "")))
        elif op == "page_fill":
            result = bool(session.login_page().fill_field(req.get("kind", ""), req.get("value", "")))
        elif op == "page_submit":
            result = bool(session.login_page().submit())
        elif op == "page_wait":
            session.login_page().wait(req.get("ms", 1000))
            result = True
        elif op == "close":
            # THE worker/daemon asymmetry, verified against production
            # (Dec 15, 2026): here 'close' closes the session, acks,
            # and the process EXITS — mirroring the real stdio worker
            # (gemini_web_worker.py:_serve_stdio, where close runs the
            # graceful close, replies, and returns). The daemon is the
            # opposite: its 'close' is a no-op and only 'shutdown'
            # exits (gemini_web_worker.py:_serve_socket; see
            # fake_gemini_daemon.py). Do not "align" them — a stdio
            # worker that survived close would hang the engine, which
            # waits for this process to end.
            session.close()
            print(json.dumps({"id": rid, "ok": True, "result": True}), flush=True)
            break
        else:
            raise ValueError(f"unknown op: {op}")
        print(json.dumps({"id": rid, "ok": True, "result": result}), flush=True)
    except Exception as exc:  # noqa: BLE001
        # Error envelope: str(exc) truncated to 500 chars, mirroring
        # the real worker's _reply — the reply is a protocol frame,
        # and a browser exception can carry a whole page dump. The
        # loop continues after sending it (report, never crash the
        # pipe), as the real stdio loop does.
        print(json.dumps({"id": rid, "ok": False, "error": str(exc)[:500]}), flush=True)
