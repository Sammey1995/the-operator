"""One pure frame validator for every newline-JSON transport.

FIX-032..036 hardened four transports one at a time (MCP serve, MCP
client, Gemini worker stdio, Gemini daemon socket), each re-deriving
"a frame must be an object, an id must not be a bool, params must be
an object".  Sibling copies are how the next transport reintroduces
the loop-death one of them already fixed, so the SHAPE rules live here
once, as a pure function with one test-vector table.

What stays with each transport, deliberately: what to DO about a bad
frame.  Observables differ for real reasons -- the MCP server answers
an addressable bad request with -32600/-32602 (a client is waiting),
the client drops a bad reply (nothing is waiting on that id), and the
non-RPC worker daemon must not be forced into JSON-RPC error codes it
never spoke.  This module therefore returns a verdict, never a wire
reply: ``ok`` plus, on failure, a stable ``reason``, whether an id was
recoverable (recoverable id -> the transport may answer an error;
unrecoverable -> drop and log), and the parsed fields when sound.

The strict id rule (str, or int excluding bool) is an APPLICATION
restriction, not JSON-RPC 2.0 compliance: the spec permits null and
discourages-but-allows fractional ids.  We refuse them because in
Python ``True == 1`` and ``1.0 == 1`` with equal hashes, so a bool or
float id can pop and corrupt a live integer request (FIX-036, proven
shape) -- exactness over spec generosity, said plainly.
"""


def valid_id(value):
    """str or int-excluding-bool; see the header for why bool/float
    ids are misdelivery, not pedantry."""
    return isinstance(value, str) or (
        isinstance(value, int) and not isinstance(value, bool))


def validate_frame(msg, kind="jsonrpc"):
    """Judge one parsed frame.  ``kind`` is "jsonrpc" (method/params),
    "reply" (id-keyed result/error), or "op" (the worker's {id, op}
    envelope).  Returns a verdict dict; never raises on shape, because
    a validator that raises on the input it exists to judge would put
    the loop-death right back.
    """
    if not isinstance(msg, dict):
        return {"ok": False, "reason": "non_object", "id": None,
                "recoverable_id": False, "type": type(msg).__name__}
    mid = msg.get("id")
    has_id = "id" in msg and mid is not None
    if has_id and not valid_id(mid):
        # Present but unusable: answering it would echo an id that can
        # collide with a live request, so it is unrecoverable by
        # definition -- drop and log, never reply.
        return {"ok": False, "reason": "bad_id", "id": None,
                "recoverable_id": False, "type": type(mid).__name__}
    verdict = {"ok": True, "reason": None, "id": mid if has_id else None,
               "recoverable_id": bool(has_id),
               "notification": not has_id}
    if kind == "reply":
        if not has_id:
            verdict.update(ok=False, reason="missing_id")
        return verdict
    if kind == "op":
        # op is NOT type-gated here: the worker dispatch compares with
        # == (never hashes), so an unhashable/None op already degrades
        # to its "unknown op" envelope, and gating it would change a
        # settled observable for no safety gain.
        verdict["op"] = msg.get("op")
        return verdict
    # jsonrpc request/notification
    method = msg.get("method")
    if method is not None and not isinstance(method, str):
        # A missing method (None) is left to the transport's
        # long-standing method-not-found path; a PRESENT non-string
        # method must never reach dispatch (unhashable methods raise).
        verdict.update(ok=False, reason="bad_method",
                       type=type(method).__name__)
        return verdict
    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        # Never coerced to {}: coercion once let a garbage initialize
        # succeed with defaults (FIX-035).  Absent/null is valid and
        # becomes {} in the verdict, so transports share that too.
        verdict.update(ok=False, reason="bad_params",
                       type=type(params).__name__)
        return verdict
    verdict.update(method=method, params=params or {})
    return verdict
