#!/usr/bin/env python3
"""Fake MCP server for offline tests: speaks newline JSON-RPC on stdio.

Tools:
  chatgpt_status              -> {"status":"ready","ready":true,"current_model":"fake"}
  chatgpt_send_and_get_response -> echoes "FAKE ANSWER to: <message>"
  chatgpt_new_chat            -> "ok"
  login                       -> "Already authenticated on Perplexity.ai."
  search                      -> answer + Sources + Thread lines (patched format)
  continue_thread             -> same shape

CONTRACT — impersonates TWO real MCP servers behind one protocol,
because the client under test (operator/mcp_client.py:McpClient) is
shared: the chatgpt-automation-mcp server (chatgpt_* tools) and the
PATCHED perplexity-web-mcp server (login/search/continue_thread —
the patch lives in the perplexity-web install, e.g.
custom.perplexity-web/patched/index.js). Reply shape for tools/call
is the MCP standard the engines unwrap: {"content": [{"type":
"text", "text": ...}], "isError": False}.

LIFECYCLE / STATE: stateless and reusable — no session, no memory
between calls, no ordering assumptions; every request is answered
from its own arguments alone. (The real servers are stateful —
browser sessions, real threads — so no test can assert cross-call
state against this fake.)

FAILURE / ERROR CONTRACT: malformed JSON lines and valid-JSON
non-object lines ([1,2], 42, null, ...) are swallowed silently
(the loop continues) — the non-object class was added in FIX-034
(Dec 15, 2026): the real servers survive such frames (both
frameworks validate inbound frames as JSON-RPC message objects;
the exact wire behavior — -32600 / -32700 / silent transport
onerror — is unverified, the frameworks' parse paths not having
been read on this machine; if a test ever needs the real error
frame, read the SDK on a device install and change this fake in
that pass). Silence is this fake's choice because no consumer can
be waiting on a reply to a frame that carries no id. An
ADDRESSABLE frame (a dict carrying an id) whose params — or, in
tools/call, whose arguments — is present but not an object is a
different class: it gets a -32602 error reply, NEVER silence,
mirroring panel.py serve()'s corrected params discipline
(FIX-035): silently dropping an addressable request would strand
the client waiting on that id. (Panel reaches its own -32603 for
bad arguments one level down, inside its guarded dispatch; this
fake has no second level, so -32602 at the door is its
equivalent.) A request with an id but an unknown method gets the
JSON-RPC error shape {"code": -32601, "message": "nope"} — the
shape matters, not the text: operator/mcp_client.py wraps any
reply carrying an "error" key into McpError(json.dumps(
error)[:500]), so tests see that serialized object. Unknown TOOLS
are not errors here: they answer isError:False with the text
"unknown tool", matching how the engines treat tool-level text as
data to classify, not as protocol failure.

NOT simulated: real tool side effects and latency, streaming or
partial replies, protocol-version negotiation (initialize returns a
fixed 2024-11-05 result), authentication flows (login is a canned
sentinel — see its comment), and any error from inside a real tool.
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
    # The door check (FIX-034, Dec 15, 2026): a line that parses but
    # is not an object carries no method and no id — nothing
    # dispatchable, nothing addressable — so it takes the same
    # silent path as an unparseable line. Before this check it
    # reached msg.get("method") and killed the fake with
    # AttributeError, teaching tests a fragility the real servers
    # do not have (they survive this class by framework schema
    # validation — see the FAILURE CONTRACT's evidence note). No
    # -32700/-32600 frame is invented: its exact shape is
    # unverified, and no consumer can be waiting on a reply to an
    # id-less frame in any case.
    if not isinstance(msg, dict):
        continue
    method = msg.get("method")
    mid = msg.get("id")
    # The params discipline (FIX-034, aligned with panel serve()'s
    # corrected FIX-035 rule): an addressable frame whose params is
    # present but not an object gets a -32602 reply — never silence
    # (a waiting client would strand) and never coercion to {} (a
    # garbage request must not silently succeed). A notification
    # (no id) with bad params is dropped silently: nothing is
    # waiting on it. Absent/null params stay valid and become {}.
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        if mid is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}) + "\n")
            sys.stdout.flush()
        continue
    if params is None:
        params = {}
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake", "version": "0"}}
    elif method == "tools/list":
        # An EMPTY tool list, deliberately: operator/mcp_client.py
        # never calls tools/list — it goes straight from initialize
        # to tools/call — so the list's content gates nothing, and
        # populating it would only create a second copy of the tool
        # surface to keep in sync. Do not "fix" this into a real
        # list; if a future client starts gating on tools/list, that
        # is a client change the fake then follows.
        result = {"tools": []}
    elif method == "tools/call":
        name = params.get("name")
        # The arguments sibling of the params check above (FIX-034):
        # a present, non-dict arguments gets the same -32602
        # treatment on an addressable frame (panel reaches -32603
        # for this shape one level down, inside its guarded
        # dispatch; this fake has no second level, so -32602 at the
        # door is its equivalent — see the FAILURE CONTRACT).
        # Before this check, a truthy non-dict arguments reached
        # args.get(...) below and killed the fake.
        args = params.get("arguments")
        if args is not None and not isinstance(args, dict):
            if mid is not None:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "arguments must be an object"}}) + "\n")
                sys.stdout.flush()
            continue
        if args is None:
            args = {}
        if name == "chatgpt_status":
            text = json.dumps({"status": "ready", "ready": True, "current_model": "fake-model"})
        elif name == "chatgpt_send_and_get_response":
            text = f"FAKE ANSWER to: {args.get('message', '')}"
        elif name == "chatgpt_new_chat":
            text = "ok"
        elif name == "login":
            # The REAL patched server's authenticated reply, verbatim
            # (perplexity-web-mcp patch, login tool): the Perplexity
            # engine's status check keys off this text (it tests for
            # the "already authenticated" substring, case-insensitive,
            # in operator/switchboard/perplexity_engine.py), so
            # paraphrasing it would silently change what the status
            # tests prove. It is a parse contract, not sample prose.
            text = "Already authenticated on Perplexity.ai."
        elif name in ("search", "search_advanced", "continue_thread"):
            # The reply SHAPE is a verbatim parse contract, copied
            # from the patched server's formatter: answer, then
            # "\n\nSources:\n" + numbered "[title](url)" lines, then
            # "\n\nThread: <url>". perplexity_engine.py:_parse splits
            # on exactly those markers (partition on "\n\nSources:\n";
            # the thread regex anchors "\n\nThread:" at end of text),
            # so changing a label, the numbering, or the blank-line
            # layout silently degrades the parser tests' fidelity
            # while they still pass. Treat any edit here as a parser
            # change, not a text tweak.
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
