"""Shared types for The Operator's switchboard adapters."""

import time

STATUSES = ("ok", "error", "refused", "needs_signin", "unavailable")


def response(engine, status, answer=None, thread=None, sources=None, error=None, started=None):
    # The one response shape every engine returns, so callers (Panel,
    # CLI, MCP front door) never guess which keys an engine provides.
    # thread/sources are added only when they carry something: presence
    # of the key is the signal, so consumers test for the key rather
    # than for an empty list. elapsed_s is 0.0 when the caller did not
    # supply a start time (synthetic/unavailable replies).
    out = {
        "engine": engine,
        "status": status,
        "answer": answer,
        "error": error,
        "elapsed_s": round(time.time() - started, 2) if started else 0.0,
    }
    if thread:
        out["thread"] = thread
    if sources:
        out["sources"] = sources
    return out


# Phrases that mean the AI itself declined, as opposed to a technical failure.
REFUSAL_MARKERS = (
    "i can't help with that",
    "i cannot help with that",
    "i'm unable to help with that",
    "i am unable to help with that",
    "i can't assist with that",
    "i cannot assist with that",
)


def looks_like_refusal(text):
    # Substring match on a deliberately SHORT marker list: the cost of a
    # false 'refused' is misreporting a real answer, so only the model's
    # canonical refusal openers count — a long, speculative list would
    # eventually match an answer that merely discusses refusing.
    if not text:
        return False
    low = text.lower()
    return any(marker in low for marker in REFUSAL_MARKERS)
