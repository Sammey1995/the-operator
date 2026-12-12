#!/usr/bin/env python3
"""Fake MCP server for offline tests: speaks newline JSON-RPC on stdio.

Tools:
  chatgpt_status              -> {"status":"ready","ready":true,"current_model":"fake"}
  chatgpt_send_and_get_response -> echoes "FAKE ANSWER to: <message>"
  chatgpt_new_chat            -> "ok"
  login                       -> "Already authenticated on Perplexity.ai."
  search                      -> answer + Sources + Thread lines (patched format)
  continue_thread             -> same shape
"""
import json
import sys

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    try:
        msg = json.loads(raw)
    except ValueError:
        continue
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        result = {"tools": []}
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "chatgpt_status":
            text = json.dumps({"status": "ready", "ready": True, "current_model": "fake-model"})
        elif name == "chatgpt_send_and_get_response":
            text = f"FAKE ANSWER to: {args.get('message', '')}"
        elif name == "chatgpt_new_chat":
            text = "ok"
        elif name == "login":
            text = "Already authenticated on Perplexity.ai."
        elif name in ("search", "search_advanced", "continue_thread"):
            text = (
                f"FAKE PPLX ANSWER to: {args.get('query', '')}\n\n"
                "Sources:\n1. [Example](https://example.com/a)\n2. [Two](https://example.org/b)\n\n"
                "Thread: https://www.perplexity.ai/search/fake-thread"
            )
        else:
            text = "unknown tool"
        result = {"content": [{"type": "text", "text": text}], "isError": False}
    elif mid is None:
        # No id = a notification (e.g. notifications/initialized): the
        # protocol sends no reply to one, so the fake stays silent too —
        # replying would teach the client tests a wrong protocol.
        continue
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "nope"}}) + "\n")
        sys.stdout.flush()
        continue
    if mid is not None:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
        sys.stdout.flush()
