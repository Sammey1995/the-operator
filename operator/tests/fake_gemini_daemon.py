#!/usr/bin/env python3
"""Fake resident Gemini worker daemon for offline tests: serves the
fake session over a Unix socket with the REAL worker's daemon semantics
(one request per connection; 'close' is a no-op; 'shutdown' exits).
The ask result carries a per-process counter (FAKE BROWSER ANSWER #n)
so a test can prove two engine instances were served by the SAME daemon
process — the persistence property the daemon exists for.

Usage: fake_gemini_daemon.py [signedin|totp] --serve-socket PATH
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
    global ask_count
    op = req.get("op")
    if op == "open":
        session.open()
        return True
    if op == "signed_in":
        return bool(session.signed_in())
    if op == "ask":
        session.ask(req.get("prompt", ""), timeout_s=int(req.get("timeout_s", 300)))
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
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                continue
            req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
            rid = req.get("id")
            op = req.get("op")
            if op in ("close", "shutdown"):
                conn.sendall(json.dumps({"id": rid, "ok": True, "result": True}).encode() + b"\n")
                if op == "shutdown":
                    break
                continue
            try:
                result = dispatch(req)
                conn.sendall(json.dumps({"id": rid, "ok": True, "result": result}).encode() + b"\n")
            except Exception as exc:  # noqa: BLE001
                conn.sendall(json.dumps({"id": rid, "ok": False, "error": str(exc)[:500]}).encode() + b"\n")
finally:
    srv.close()
    if os.path.exists(sock_path):
        os.unlink(sock_path)
