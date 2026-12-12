#!/usr/bin/env python3
"""Fake Gemini web worker for offline tests: speaks the exact JSON-lines
protocol of operator/switchboard/gemini_web_worker.py, backed by the scripted
fakes in fake_gemini_web.py. Usage: fake_gemini_worker.py [signedin|totp]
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
            session.close()
            print(json.dumps({"id": rid, "ok": True, "result": True}), flush=True)
            break
        else:
            raise ValueError(f"unknown op: {op}")
        print(json.dumps({"id": rid, "ok": True, "result": result}), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"id": rid, "ok": False, "error": str(exc)[:500]}), flush=True)
