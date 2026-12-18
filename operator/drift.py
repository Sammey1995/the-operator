"""Drift telemetry: make vendor/UI drift alarm by name, not by wedge.

FIX-097(b): a vendor label rename can make generating-detection never
true (or never false) and nothing said so -- drift was silent until a
consult truncated or hung.  This module is the pure, testable half:
given selector/label match counts or finished seat results, it names
alarms.  It deliberately does NOT probe browsers itself: a pre-consult
handshake that launches browsers would slow every consult and could
disturb sessions, so seats report counts when they already have a page
open and this code judges the counts identically everywhere.

Alarm rules, and why each is shaped as it is:

* zero-match: a KNOWN selector/label set whose every member matched
  zero is drift (the UI moved), while one member at zero is normal
  fallback behaviour and must not cry wolf;
* unknown counts (None / missing) are "not measured", never zero --
  treating an unrun probe as a zero would alarm on every API seat;
* classifier hits are structured (seat, rule, length, hash prefix),
  never answer text: telemetry must be safe to log and keep, and a
  private brief's answer does not belong in a drift log;
* rates need a floor of observations before they alarm, or one bad
  night with three asks reads as a trend.
"""

import hashlib

# Below this many judged answers a rate is anecdote, not telemetry.
MIN_RATE_SAMPLE = 8
# Suspicious/unverified above this share means a classifier or a route
# has moved, even if every individual record was handled honestly.
RATE_ALARM = 0.5


def selector_alarms(seat, counts):
    """Alarms for one seat's {set_name: {selector: count|None}} census.

    A flat {selector: count} mapping is also accepted (one unnamed
    set), because seat censuses in the wild have both shapes and the
    alarm rule is the same either way.
    """
    if not isinstance(counts, dict) or not counts:
        return []
    if all(not isinstance(v, dict) for v in counts.values()):
        counts = {"selectors": counts}
    alarms = []
    for set_name, members in sorted(counts.items()):
        if not isinstance(members, dict) or not members:
            continue
        measured = {k: v for k, v in members.items()
                    if isinstance(v, int) and not isinstance(v, bool)}
        if measured and all(v == 0 for v in measured.values()):
            alarms.append({
                "kind": "zero_match_selector_set", "seat": seat,
                "set": set_name, "selectors": sorted(measured),
                "detail": (f"{seat}: every known {set_name} selector/label "
                           "matched zero -- the vendor UI has likely "
                           "renamed or moved it; do not trust this seat's "
                           "completion detection until it is re-proven"),
            })
    return alarms


def classifier_hit(seat, res):
    """One structured telemetry event for a judged seat result, or
    None when nothing fired.  Hash prefix, never text (see header)."""
    if not isinstance(res, dict):
        return None
    rule = (res.get("incomplete_reason") or res.get("unverified_reason")
            or res.get("failure")
            or ("suspicious_padded_label" if res.get("suspicious_padded_label") else None)
            or res.get("substance_gate"))
    if not rule:
        return None
    answer = res.get("answer") or ""
    return {
        "kind": "classifier_hit", "seat": seat, "rule": str(rule),
        "status": res.get("status"), "answer_chars": len(answer),
        "answer_sha256_prefix": hashlib.sha256(
            answer.encode("utf-8")).hexdigest()[:12] if answer else None,
    }


def consult_alarms(answers):
    """All drift alarms visible in one finished consult's answers:
    zero-match censuses seats reported, markup warnings, transport
    sentinels, and dead seats.  Per-consult only -- rate alarms need
    history and live in rate_alarms() so a single round cannot fake a
    trend."""
    alarms = []
    for seat, res in sorted((answers or {}).items()):
        if not isinstance(res, dict):
            continue
        for key in ("selector_counts", "markup_census_counts", "label_counts"):
            alarms.extend(selector_alarms(seat, res.get(key)))
        for warning in res.get("markup_warnings") or []:
            alarms.append({"kind": "markup_warning", "seat": seat,
                           "detail": f"{seat}: {warning}"})
        if res.get("transport_error"):
            alarms.append({"kind": "transport_error", "seat": seat,
                           "detail": f"{seat}: page/transport state could "
                                     "not be read (explicit sentinel, not "
                                     "an empty state)"})
        if res.get("failure") == "seat_no_answer":
            alarms.append({"kind": "seat_no_answer", "seat": seat,
                           "detail": f"{seat}: no answer -- session expiry, "
                                     "page-structure change, or extraction "
                                     "drift; root cause is not proven by "
                                     "this alarm"})
    return alarms


def rate_alarms(events):
    """Suspicious/unverified rate alarms over classifier_hit history.

    ``events`` is a list of per-ask dicts carrying at least seat and
    status (hits and clean asks alike -- a hits-only list would always
    read 100%, so callers must pass the denominator too; the sample
    floor guards the rest).
    """
    by_seat = {}
    for event in events or []:
        if isinstance(event, dict) and event.get("seat"):
            by_seat.setdefault(event["seat"], []).append(event)
    alarms = []
    for seat, rows in sorted(by_seat.items()):
        if len(rows) < MIN_RATE_SAMPLE:
            continue
        bad = [r for r in rows if r.get("status") in ("unverified", "incomplete")
               or r.get("rule")]
        if len(bad) / len(rows) > RATE_ALARM:
            alarms.append({
                "kind": "classifier_rate", "seat": seat,
                "sample": len(rows), "flagged": len(bad),
                "detail": (f"{seat}: {len(bad)}/{len(rows)} recent asks "
                           "flagged -- a classifier, route, or vendor UI "
                           "has likely drifted"),
            })
    return alarms
