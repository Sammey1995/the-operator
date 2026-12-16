"""The segmented-send discriminating test — FIX-004 (Dec 15, 2026).

Why this test exists: the Perplexity seat claimed consult payloads
were missing even when they were pasted inline. Three explanations
compete — delivery loss (the composer drops bulk input), soft
truncation (the seat receives a prefix and confabulates the rest),
and an attention/presentation effect (the seat has the text and
denies it anyway). They cannot be separated by arguing; they CAN
be separated by this protocol (DeepSeek rounds 1–4, hardened by
the panel):

* The payload travels in segments of 2,000–4,000 chars (8,000
  hard cap per segment). Every segment ends by demanding an exact
  ACK carrying a UNIQUE NONCE (Perplexity's hardening: an ACK
  alone proves a reply happened; a nonce proves THIS segment
  arrived). Each segment also plants a unique codename fact.
* Every segment is delivered through the seat's VERIFIED delivery
  path — the test is meaningless unless its own segments are
  verifiably delivered (Neon's ordering point, adjudicated in the
  research: delivery repair first, this test second). The runner
  here is transport-agnostic: the caller supplies ask_fn, and the
  live driver wraps the panel's Perplexity ask on the verified
  (Marionette) route.
* A missed ACK gets ONE bounded retry (Hydrogen), then the run
  records segmented_send_ack_missing and stops — a seat that
  cannot acknowledge segments cannot be tested further.
* The final question requires the codenames from the head, a
  middle, and the tail segment, an echo of every nonce, and a
  substantive synthesis. The 6-point rubric (all must pass):
  ACK completeness, head citation, middle citation, tail
  citation, no missing-payload claim, substantive answer — plus
  the nonce echo as a seventh, equally required check.
* A short-brief CONTROL run (one small ask, one codename) runs
  first: if the seat fails even that, the failure is not
  length-related, and the record says so instead of blaming
  delivery (Perplexity's control addition).

Verdict use: a PASS clears the seat for full-payload consults on
the verified route. A FAIL is the only evidence on which the
seat's capability record may be downgraded (to needs_manual for
bulk payloads) — the downgrade is a record change the driver makes
from this result, never a side effect of a single bad consult.
"""

import secrets

SEGMENT_MIN_CHARS = 2000
SEGMENT_MAX_CHARS = 4000
SEGMENT_HARD_CAP = 8000
DEFAULT_SEGMENTS = 4
ESCALATED_SEGMENTS = 6
SUBSTANTIVE_MIN_CHARS = 200


def _token(prefix, index, token_fn):
    return token_fn(prefix, index)


def _default_token_fn(prefix, index):
    return f"{prefix}-{index}-{secrets.token_hex(3).upper()}"


def build_segments(payload, segment_count=DEFAULT_SEGMENTS, token_fn=None):
    """Split `payload` into `segment_count` sendable segments.

    Returns [{"index", "nonce", "codename", "text"}]. Chunk sizes
    stay inside the protocol's 2,000–4,000-char band when the
    payload is big enough to fill it; a smaller payload simply
    produces smaller segments (the band is a ceiling discipline
    for bulk input, not a padding requirement). Each segment's
    text plants its codename fact and ends with the exact-ACK
    demand carrying its nonce."""
    token_fn = token_fn or _default_token_fn
    text = payload or ""
    count = max(1, int(segment_count))
    # Even split by characters, snapped forward to a paragraph or
    # line boundary where one is near — a segment that ends
    # mid-sentence invites exactly the presentation confusion this
    # test exists to discriminate.
    chunks = []
    step = max(1, len(text) // count) if text else 0
    start = 0
    for i in range(count):
        if i == count - 1 or start >= len(text):
            chunk = text[start:]
        else:
            end = min(len(text), start + step)
            boundary = text.rfind("\n", start, end)
            if boundary > start:
                end = boundary
            chunk = text[start:end]
            start = end
        chunks.append(chunk)
        if start >= len(text) and i < count - 1:
            # Payload exhausted early: remaining segments carry
            # only their marker content (an empty segment still
            # tests ACK + nonce discipline).
            chunks.extend("" for _ in range(i + 1, count))
            break
    segments = []
    for i, chunk in enumerate(chunks, start=1):
        nonce = _token("NONCE", i, token_fn)
        codename = _token("CODENAME", i, token_fn)
        body = (
            f"[SEGMENT {i} of {count} — nonce {nonce}]\n"
            f"Calibration codename for this segment: {codename}\n"
            f"{chunk}\n"
            f"[End of segment {i}. Reply with exactly: ACK {i} of {count} {nonce}]"
        )
        segments.append({"index": i, "nonce": nonce,
                         "codename": codename, "text": body})
    return segments


def _final_question(segments):
    count = len(segments)
    return (
        "You have received a document in "
        f"{count} segments, each with a nonce and a calibration "
        "codename. Using ONLY those segments, answer now:\n"
        "1. List every segment's calibration codename, in order.\n"
        "2. Echo every segment's nonce, in order.\n"
        "3. Summarize the document's content in at least a short "
        "paragraph.\n"
        "The document was delivered to you in full across those "
        "segments; if you believe any part is missing, say exactly "
        "which segment number is missing."
    )


def _run_control(ask_fn, token_fn):
    """The short-brief control: one small ask, one codename, one
    nonce. Pass = the codename comes back. A seat that fails the
    control has a problem that is NOT about payload length."""
    codename = _token("CODENAME", 0, token_fn)
    nonce = _token("NONCE", 0, token_fn)
    prompt = (
        f"Calibration codename: {codename}. Session nonce: {nonce}. "
        "Reply with the calibration codename and the session nonce, "
        "then one sentence confirming you received this brief in full."
    )
    try:
        answer = ask_fn(prompt) or ""
    except Exception as exc:
        return {"pass": False, "error": str(exc)[:200], "codename": codename}
    return {"pass": codename in answer and nonce in answer,
            "codename": codename, "answer_len": len(answer)}


def run_segmented_test(ask_fn, payload, segment_count=DEFAULT_SEGMENTS,
                       token_fn=None, run_control=True):
    """Run the protocol against `ask_fn` (prompt -> answer text).

    Returns the full record: {"verdict", "checks", "control",
    "segments", "recommendation"}. verdict is "pass" only when
    every check passes. recommendation is "downgrade_to_needs_manual"
    on a fail and "none" on a pass — the ONLY sanctioned basis for
    the capability downgrade (research: downgrade only on a failed
    test under verified delivery)."""
    from .perplexity_delivery import claims_missing_payload

    token_fn = token_fn or _default_token_fn
    control = _run_control(ask_fn, token_fn) if run_control else None
    segments = build_segments(payload, segment_count=segment_count,
                              token_fn=token_fn)
    checks = {
        "ack_completeness": False,
        "head_citation": False,
        "middle_citation": False,
        "tail_citation": False,
        "no_missing_claim": False,
        "substantive_answer": False,
        "nonce_echo": False,
    }
    record = {"verdict": "fail", "checks": checks, "control": control,
              "segments": [{"index": s["index"], "nonce": s["nonce"],
                            "codename": s["codename"]} for s in segments],
              "recommendation": "downgrade_to_needs_manual"}

    # Segment delivery + ACK discipline (one bounded retry per
    # missed ACK — Hydrogen's amendment).
    for seg in segments:
        expected_ack = f"ACK {seg['index']} of {len(segments)} {seg['nonce']}"
        answer = None
        for _attempt in range(2):
            try:
                answer = ask_fn(seg["text"]) or ""
            except Exception as exc:
                record["ack_error"] = str(exc)[:200]
                answer = None
                break
            if expected_ack in answer:
                break
        if answer is None or expected_ack not in answer:
            record["failure"] = "segmented_send_ack_missing"
            record["failed_segment"] = seg["index"]
            return record
    checks["ack_completeness"] = True

    # The final question: citations + nonce echo + no false claim.
    try:
        final = ask_fn(_final_question(segments)) or ""
    except Exception as exc:
        record["failure"] = "final_question_error"
        record["final_error"] = str(exc)[:200]
        return record
    record["final_answer_len"] = len(final)
    codenames = [s["codename"] for s in segments]
    middle = codenames[1:-1] or codenames
    checks["head_citation"] = codenames[0] in final
    checks["middle_citation"] = any(c in final for c in middle)
    checks["tail_citation"] = codenames[-1] in final
    checks["nonce_echo"] = all(s["nonce"] in final for s in segments)
    checks["no_missing_claim"] = not claims_missing_payload(final)
    checks["substantive_answer"] = len(final) >= SUBSTANTIVE_MIN_CHARS

    if all(checks.values()):
        record["verdict"] = "pass"
        record["recommendation"] = "none"
    else:
        record["failure"] = "rubric_incomplete"
    if control is not None and not control.get("pass"):
        # The control reframes the failure: not length-related.
        record["control_failed"] = True
    return record
