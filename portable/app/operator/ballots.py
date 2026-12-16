"""Round-2 confirmation ballots — the FIX-009 machinery (Dec 15, 2026).

Why this module exists: in the Dec 14, 2026 car panel, a Gemini
seat's round-2 "confirmations" came back garbled and contradicted
its own round-1 positions without giving reasons. The relay judge
caught it by hand and let round 1 stand — a save that depended on a
human reading carefully. The seat's identity was never even recorded
in that consult's record, a record-keeping gap in its own right.
The settled fix is driver-side (the panel runs one round; rounds
beyond it are the driver's work, and this is the driver's kit):

* A round-2 ballot quotes the seat's OWN round-1 positions
  VERBATIM — never a paraphrase or a compressed restatement. A
  paraphrase is what let the seat "confirm" positions it had never
  taken: it agreed with the summary, not with itself.
* The quote is hashed (sha256 over the whitespace-normalized text,
  the FIX-002 normalization discipline) and the hash travels with
  the ballot, so the record can PROVE the quote was verbatim
  (Perplexity's hardening) rather than assert it.
* The seat answers per item: HOLD, or NEW with a reason. A reason
  must run at least 15 words AND cite something new — another
  seat's point or new evidence (Perplexity again: a bare word
  count is paddable; a citation requirement is not).
* The driver diffs the reply deterministically into a delta table
  (ITEM | R1 | R2 | REASON | FLAGS). A changed verdict without a
  qualifying reason is flagged UNEXPLAINED_CONTRADICTION.
* Adjudication is bounded: ONE targeted re-ask on the flagged
  items, then the round-1 positions stand (Perplexity's cap — this
  must not become another unbounded retry loop).
* Every artifact — ballot, delta table, adjudication — carries the
  seat_id. The car panel's missing seat identity is the reason
  this is a field, not a convention.

Positions are structured data supplied by the driver:
[{"item_id": ..., "verdict": ..., "quote": <verbatim round-1 text
for that item>}]. Verdict comparison is case-insensitive and
whitespace-normalized; quotes are compared by hash, never by eye.
"""

import hashlib
import re

# A change of position must be explained in at least this many
# words (panel position, Dec 15, 2026). Shorter is not an
# explanation; it is a shrug with punctuation.
MIN_REASON_WORDS = 15

# Markers that a reason CITES something new — another seat (by its
# label or a generic reference) or new evidence. Heuristic by
# design and documented as such: the gate's job is to make an
# unexplained flip impossible to file silently, not to grade the
# argument's quality — that stays with the judge.
_CITATION_MARKERS = (
    "seat", "point", "evidence", "argued", "argument", "noted",
    "raised", "shows", "showed", "because the", "in round",
    "chatgpt", "perplexity", "gemini", "hydrogen", "neon", "deepseek",
    "another", "other seats", "the panel",
)

_FLAG_UNEXPLAINED = "UNEXPLAINED_CONTRADICTION"
_FLAG_SHORT_REASON = "REASON_TOO_SHORT"
_FLAG_NO_CITATION = "REASON_CITES_NOTHING_NEW"
_FLAG_MISSING = "MISSING_FROM_BALLOT_REPLY"
_FLAG_UNKNOWN = "UNKNOWN_ITEM"


def quote_hash(text):
    """Hash of a verbatim quote, normalized as in FIX-002
    (whitespace collapsed): the UI and the record may re-wrap a
    text, but they may not change its words — the hash is over the
    words."""
    return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()


def _norm_verdict(verdict):
    return " ".join(str(verdict or "").split()).strip().lower()


def build_ballot(seat_id, positions, question=""):
    """Build the round-2 confirmation ballot for one seat.

    Returns {"seat_id", "prompt", "quote_hashes": {item_id: hash}}.
    The prompt quotes each position's round-1 text verbatim under
    its item id, states the reply format, and states the reason
    rules up front — a seat that changes a verdict without a
    qualifying reason has been told, in the ballot itself, that the
    change will not be counted."""
    lines = []
    if question:
        lines.append(f"Consult question: {question}")
        lines.append("")
    lines.append(
        f"CONFIRMATION BALLOT for seat {seat_id}. Below are YOUR OWN "
        "round-1 positions, quoted verbatim (each quote's hash is "
        "recorded, so the quote is provably yours). For each item, "
        "reply with exactly one line:"
    )
    lines.append("")
    lines.append("  ITEM_ID | HOLD")
    lines.append("  ITEM_ID | NEW: <new verdict> | REASON: <your reason>")
    lines.append("")
    lines.append(
        f"A NEW verdict counts only with a reason of at least "
        f"{MIN_REASON_WORDS} words that cites something new — another "
        "seat's point or new evidence. A change without one is "
        "recorded as an unexplained contradiction and the round-1 "
        "position stands."
    )
    lines.append("")
    hashes = {}
    for pos in positions:
        item_id = str(pos["item_id"])
        quote = str(pos.get("quote") or "")
        hashes[item_id] = quote_hash(quote)
        lines.append(f"--- {item_id} (your round-1 verdict: {pos.get('verdict')}) ---")
        lines.append(quote)
        lines.append("")
    return {"seat_id": seat_id, "prompt": "\n".join(lines).strip(),
            "quote_hashes": hashes}


def verify_ballot_quotes(ballot, positions):
    """Recompute the quote hashes for `positions` and compare with
    the ones the ballot recorded. True only when every position's
    current text hashes to the recorded value — the proof that the
    ballot quoted round 1 verbatim, checkable after the fact from
    the record alone."""
    recorded = (ballot or {}).get("quote_hashes") or {}
    for pos in positions:
        item_id = str(pos["item_id"])
        if recorded.get(item_id) != quote_hash(str(pos.get("quote") or "")):
            return False
    return True


_BALLOT_LINE = re.compile(
    r"^\s*(?P<item>[A-Za-z0-9_\-\.]+)\s*\|\s*(?P<body>.*?)\s*$")


def parse_ballot_reply(answer):
    """Parse a seat's ballot reply into {item_id: entry}, where an
    entry is {"action": "hold"} or {"action": "new", "verdict": ...,
    "reason": ...}. Lines that do not match the ballot format are
    ignored by design: a seat that answers in prose has answered
    nothing countable, and the diff will flag every item missing —
    silence is data, never agreement."""
    entries = {}
    for line in (answer or "").splitlines():
        match = _BALLOT_LINE.match(line)
        if not match:
            continue
        item_id = match.group("item")
        body = match.group("body")
        if body.strip().lower() == "hold":
            entries[item_id] = {"action": "hold"}
            continue
        new_match = re.match(r"new\s*:\s*(?P<rest>.*)$", body, re.I)
        if new_match:
            rest = new_match.group("rest")
            verdict, _, reason = rest.partition("|")
            reason_match = re.search(r"reason\s*:\s*(?P<r>.*)$", reason, re.I)
            entries[item_id] = {
                "action": "new",
                "verdict": verdict.strip(),
                "reason": (reason_match.group("r").strip() if reason_match
                           else reason.strip()),
            }
    return entries


def _reason_flags(reason):
    """The flags a NEW verdict's reason earns. A qualifying reason
    (>= MIN_REASON_WORDS and citing something new) earns none."""
    flags = []
    words = [w for w in re.findall(r"[A-Za-z0-9']+", reason or "") if w]
    if len(words) < MIN_REASON_WORDS:
        flags.append(_FLAG_SHORT_REASON)
    low = (reason or "").lower()
    if not any(marker in low for marker in _CITATION_MARKERS):
        flags.append(_FLAG_NO_CITATION)
    return flags


def diff_ballot(seat_id, positions, answer):
    """Diff a ballot reply against the round-1 positions.

    Returns {"seat_id", "rows": [...], "contradictions": [...]}.
    Each row: {"item_id", "r1", "r2", "reason", "flags"} — the
    delta table the consult record keeps. r2 is the round-1 verdict
    for HOLD, the new verdict for NEW, and None for an item the
    reply never addressed. A row is a contradiction when its
    verdict changed and its reason earned any flag (or it has no
    reason at all)."""
    entries = parse_ballot_reply(answer)
    known = {str(p["item_id"]) for p in positions}
    rows = []
    contradictions = []
    for pos in positions:
        item_id = str(pos["item_id"])
        r1 = pos.get("verdict")
        entry = entries.get(item_id)
        if entry is None:
            row = {"item_id": item_id, "r1": r1, "r2": None,
                   "reason": "", "flags": [_FLAG_MISSING]}
        elif entry["action"] == "hold":
            row = {"item_id": item_id, "r1": r1, "r2": r1,
                   "reason": "", "flags": []}
        else:
            flags = _reason_flags(entry.get("reason"))
            changed = _norm_verdict(entry.get("verdict")) != _norm_verdict(r1)
            if changed and flags:
                flags = flags + [_FLAG_UNEXPLAINED]
            row = {"item_id": item_id, "r1": r1, "r2": entry.get("verdict"),
                   "reason": entry.get("reason") or "", "flags": flags}
        rows.append(row)
        if _FLAG_UNEXPLAINED in row["flags"] or _FLAG_MISSING in row["flags"]:
            contradictions.append(row)
    for item_id in entries:
        if item_id not in known:
            rows.append({"item_id": item_id, "r1": None,
                         "r2": entries[item_id].get("verdict"),
                         "reason": entries[item_id].get("reason") or "",
                         "flags": [_FLAG_UNKNOWN]})
    return {"seat_id": seat_id, "rows": rows, "contradictions": contradictions}


def adjudicate(diff, reask_used=False):
    """The bounded adjudication (Perplexity's cap): with no
    contradictions, the ballot stands; with contradictions and the
    one targeted re-ask still available, re-ask ONLY the flagged
    items; with the re-ask spent, the round-1 positions stand for
    the flagged items and the rest of the ballot stands.

    Returns {"action": "accept"|"reask_once"|"fallback_round1",
    "flagged_items": [...], "seat_id": ...}."""
    flagged = [row["item_id"] for row in diff.get("contradictions") or []]
    if not flagged:
        return {"action": "accept", "flagged_items": [], "seat_id": diff.get("seat_id")}
    if not reask_used:
        return {"action": "reask_once", "flagged_items": flagged,
                "seat_id": diff.get("seat_id")}
    return {"action": "fallback_round1", "flagged_items": flagged,
            "seat_id": diff.get("seat_id")}
